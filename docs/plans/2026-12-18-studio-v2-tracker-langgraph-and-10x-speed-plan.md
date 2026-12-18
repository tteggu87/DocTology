# Studio v2 주간 트래커 10x 고속화 + LangGraph + 관제데크(DAG·칸반) 풀 업그레이드 구현 계획

- 작성일: 2026-12-18
- 기준 HEAD: `1994a65`
- 목표: 주간 트래커 추출 체감 속도 **5~10배 단축**, 위키 파일 추가(`WikiIngestGraph` + `pipeline_deck.js`)와 동일한 **LangGraph 6단계 DAG + 워커 레인 + 4컬럼 칸반 관제데크** 통합.

## 1. 현행 병목 분석 (코드 근거)

1. **추론 강도 무지정 상속 (`studio/core/weekly_tracker.py:320-331`, `studio/core/llm.py:118`)**
   - `_extract()`가 `LLMRequest`에 `reasoning_effort`를 지정하지 않아 `None`이 전달되고, Studio의 기본 `default_reasoning_effort`(예: `high`/`medium`)를 그대로 상속한다. `max_tokens`도 기본 `16384` 그대로다.
2. **1메일 = 1 LLM 호출 + 0-LLM 사전 스킵 부재 (`weekly_tracker.py:429-476`)**
   - 짧은 주간보고 50~100통도 매 통마다 별도 LLM 왕복을 수행해 원격 RPM 제한(`_DEFAULT_REMOTE_MAX_RPM = 45.0`)과 프롬프트 오버헤드에 걸린다. "특이사항 없음" 같은 빈 보고서도 LLM을 호출한다.
3. **고정 4워커 + 종료 후 무음 블로킹 재투영 + 전체 제목 ONNX 매번 재임베딩 (`weekly_tracker.py:461, 513`, `store.py:1425-1426`)**
   - `reproject_tracker()`가 진행률 이벤트 없이 전체 고유 제목을 매번 ONNX로 재임베딩하고 tie-break까지 직렬로 실행해 UI가 마지막에 얼어붙은 것처럼 보인다.
4. **절차형 실행 + `<progress>` 1줄 UI (`weekly_tracker.py`, `tracker.js:972-980`)**
   - `studio/graphs/`의 LangGraph를 쓰지 않아 단계별 DAG 상태·워커 슬롯·소요 시간·토큰/캐시 히트율·칸반 보드가 없다.

## 2. 불변 제약 (Hard Constraints)

- `.agents/skills/*` 절대 수정 금지.
- 트래커 코드는 `raw/`·`wiki/` 원문을 절대 수정·삭제하지 않음 (읽기 전용).
- 신규 외부 Python/JS 의존성 0개 (기존 설치된 `langgraph` 및 Python stdlib, 기존 `pipeline_deck.js` 활용).
- 엄격 CSP 준수 (`studio/web/*.js`, `studio/web/index.html`에서 `innerHTML`, `outerHTML`, `.style.`, `style=`, `setAttribute("style", ...)` 금지).
- 기존 `WikiIngestGraph` 및 `pipeline_deck.js` 인제스트 기본 동작 100% 하위 호환 유지.
- 기존 `/api/v2/tracker/*` 보안 가드(`expectedRoot`, `X-Studio-Token`, `Origin`, `Host`, wiki 모드 전용 403) 유지.

## 3. 상세 구현 슬라이스

### Slice 1 — 5~10x 추출 고속화 엔진 (`studio/core/weekly_tracker.py`, `studio/core/store.py`, `studio/core/tracker_projection.py`)

1. **비추론 고속 추출 기본값**
   - `_extract()` 및 배치 추출 `LLMRequest`에 `reasoning_effort=""`(호출자 오버라이드 없을 시), `max_tokens=4096`을 명시한다.
2. **0-LLM 빈 보고서 사전 필터 (`_is_empty_report_body`)**
   - `_preprocess_report()` 직후 본문이 비어 있거나, 헤더/인사말 제외 실질 내용이 `"특이사항 없음"`, `"금주 보고 사항 없음"`, `"보고 사항 없음"`, `"해당 없음"`, `"없음"`, `"N/A"`, `"None"` 등 무작업 단문인 경우 LLM 호출 0회로 `observations=[]`, `skipped_empty=True` 처리한다.
3. **토큰 예산 기반 마이크로배치 추출 (`_build_extraction_batches`, `_extract_batch`)**
   - 동일 `sha256` 중복 제거 후, 전처리 본문이 짧은 보고서들을 **최대 4통 · 합계 10,000자 이내** 단위로 묶어 1회 LLM 호출로 추출한다.
   - 응답 포맷: `{"reports": [{"source_id": "R1", "items": [...]}]}`.
   - 각 보고서의 근거 인용 검증(`_verify_extracted_items`)은 기존과 동일하게 **해당 보고서 원문에 대해 개별 수행**한다.
   - 배치 JSON 파싱 실패나 특정 `source_id` 누락 시, 누락/실패한 개별 보고서만 자동으로 단건 `_extract()`로 폴백해 데이터 유실을 막는다.
4. **제목 ONNX 임베딩 SQLite 영구 캐시 (`tracker_title_vectors` 테이블)**
   - `store.py` 스키마에 `tracker_title_vectors(workspace_root TEXT, model_key TEXT, title_hash TEXT, vector_json TEXT, updated_at REAL, PRIMARY KEY(workspace_root, model_key, title_hash))` 추가.
   - `tracker_title_vectors()`가 캐시 조회 후 미캐시 제목만 ONNX 배치 임베딩하고 결과를 저장한다.

### Slice 2 — `TrackerSyncGraph` LangGraph 6단계 DAG (`studio/graphs/tracker_graph.py`, `studio/graphs/registry.py`, `studio/api/routes_tracker.py`, `studio/api/server.py`)

1. **6단계 LangGraph `StateGraph` + `Send` 팬아웃**
   - 노드 구성:
     1. `scan_and_batch`: 대상 폴더 스캔, SHA-256 증분 스킵(`skipped`), 0-LLM 빈 보고서 스킵, 마이크로배치 편성.
     2. `extract_batch` (`Send` 병렬 팬아웃, `parallelism` 1~8, 기본 4): 워커 슬롯(`workerSlot` 1..N) 배정, 마이크로배치 LLM 추출, 소요 시간(`durationMs`) 및 `merge_usage_summary` 토큰·캐시 히트율 누적.
     3. `verify_and_store`: 보고서별 근거 검증·격리 경고 집계 및 `store.replace_tracker_source(..., reproject=False)` 원장 저장 (취소 시 완료분 보존).
     4. `embed_and_cluster`: SQLite 캐시 증분 ONNX 제목 임베딩 + 로컬 클러스터링(`cluster_tracker_observations`).
     5. `tie_break_links`: 경계 유사도 쌍 배치 LLM 판정(`resolve_tracker_pairs`).
     6. `project_radar`: 결정 저장 + `_project_tracker` + `invalidate_tracker_alibis` + 최종 리포트 요약.
2. **하위 호환 및 SSE 스트리밍 계약**
   - `sync_tracker()`는 내부적으로 `TrackerSyncGraph`를 실행하되 기존 반환 구조(`completed`, `total`, `cancelled`, `failures`) + 확장 메타(`skipped`, `emptySkipped`, `batches`, `llmUsage`, `stageTimings`, `runId`)를 반환해 기존 호출자와 테스트를 100% 유지한다.
   - `/api/v2/tracker/sync/stream`은 기존 `start` / `progress` / `done` / `error` 이벤트 외에 관제데크용 `stage` / `unit_started` / `unit_done` 이벤트를 함께 스트리밍하며, 요청 본문에 선택적 `parallelism`(1~8)을 수용한다.

### Slice 3 — `pipeline_deck.js` 공용화 & 주간 트래커 관제데크 UI (`studio/web/pipeline_deck.js`, `studio/web/tracker.js`, `studio/web/index.html`, `studio/web/styles.css`)

1. **`pipeline_deck.js` 프로필 일반화**
   - `createPipelineDeck(host, options)`가 `stages`, `columns`, `columnOf`, `applySteps`, `labels` 등을 옵션으로 주입받도록 일반화한다. (옵션 생략 시 기존 `ingest` 기본값 100% 동일.)
   - 주간 트래커용 6단계 DAG(`scan_and_batch`, `extract_batch`, `verify_and_store`, `embed_and_cluster`, `tie_break_links`, `project_radar`) + 워커 레인(`워커 1..N`) + 4컬럼 칸반(`대기 · 스킵` / `병렬 추출 중` / `근거검증 · 연결` / `원장 반영 · 격리`) + 토큰/캐시 히트율 요약 바를 제공한다.
2. **주간 트래커 탭 통합 (`index.html`, `tracker.js`, `styles.css`)**
   - `#tab-tracker` 상단 동기화 영역에 `#tracker-pipeline-deck` 마운트(동기화 실행 중·완료 후 표시, 접기/펼치기 가능) + 동기화 옵션에 병렬 워커 수(`2 / 4 / 6`) 선택 추가.
   - 기존 `#tracker-progress` / `#tracker-cancel` ID와 접근성 속성은 유지해 기존 UI 테스트 호환성 보장.

### Slice 4 — 검증 및 저장소 문서 동기화

- `tests/test_studio_v2_weekly_tracker.py`: 비추론 `reasoning_effort=""`/`max_tokens=4096` 검증, 0-LLM 빈 보고서 스킵, 멀티-메일 마이크로배치 추출 및 파싱 실패 단건 폴백, `tracker_title_vectors` SQLite 캐시 적중 검증, `TrackerSyncGraph` 6단계 DAG·병렬 `Send`·취소 보존·SSE 이벤트 시퀀스 테스트 추가.
- `tests/studio_tracker_frontend.mjs` 및 기존 파이프라인 데크 테스트: `pipeline_deck.js` 인제스트 기본 모드 무회귀 + 트래커 프로필 6단계 DAG/4컬럼 칸반 렌더링 + 엄격 CSP 검증.
- 전체 테스트(`pytest tests/test_studio_v2_*.py`, `node --check`, `node tests/studio_tracker_frontend.mjs`) 및 Repo Docs 최종 게이트 0 오류/경고 통과 확인.
