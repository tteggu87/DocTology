---
title: DocTology maintenance log
type: meta
status: active
updated: 2026-12-23
---

# Maintenance log

- 2026-12-23 — Studio v2 이메일·주간 트래커·관제데크·관리/상세 모달 UI를 Gallery-Light 디자인 토큰(`--white`/`--paper`/`--gallery`/`--ink`/`--blue`/`--pine`/`--rust`/`--amber`)에 맞춰 전면 통일·개선했다. OS 이모지(`🔴`/`🟠`/`🟡`/`🔵`/`🟣`/`⏰`)를 시맨틱 CSS 인디케이터로 교체하고, 이메일 카드·배지·체크리스트·비고정 하단 액션 바, 트래커 툴바/팝오버/KPI/액션 레이더/타임라인/칸반, 모달 드로어(`.tracker-drawer`) 다크 헤더와 인셋 이력 카드를 정리했으며, 헤드리스 Chromium(`1440×900`/`390×844`) 스크린샷 실측으로 오버플로 0건 및 이메일 하단 바 겹침·상세 버튼 세로 늘어남·타임라인 줄바꿈을 수정했다.

- 2026-12-23 — Studio v2 Classic Outlook 이메일 가져오기와 주간 트래커의 6개 슬라이스 종합 패치를 완료했다([구현 계획](../../docs/plans/2026-12-23-studio-v2-outlook-and-tracker-hardening-plan.md)). Outlook은 `ExchangeUser.Department`·`PR_DEPARTMENT_NAME` 캐시(`sender_department` frontmatter 기록, 단일 `GetExchangeUser()` 호출), 선택형 문서 첨부 저장(`attachments/`)·`extractors.py` 추출본 생성(25MB 상한·symlink 차단), `.bmp` 지원, 미리보기 X.500 DN 정제, 직접 기간 지정(`since`/`until`)을 추가했다. 주간 트래커는 `받은_편지함` 등 일반 메일함 폴더명 오인식 및 커버리지 유령 부서 중복 등록 제거, 제목/GAL/표시명/서브폴더 우선순위 개편, 전달(`FW:`) 메일 언래핑(`line_start` 보존), 기한 초과(`overdue`)와 완전 침묵(`silent_drop`) 분리(Alibi 오발동 제거), 관제데크 엣지 `data-state` CSS·라벨·스테이지 필터·`tracker_graph.py` 중복 제거, 추적 규칙 설정 UI(제목 키워드·부서 별칭·침묵/정체 주차), 마이크로배치 동적 `max_tokens`·대형 보고서(4,000자+) 단독 배치 분리·ONNX 제목 벡터 캐시 키 강화·클러스터링 상한 확대를 반영했다. [사용 안내](../../studio/README.md) · [기능 검증 지도](../../docs/FEATURES.md).

- 2026-12-17 — 주간 트래커의 레이더에 정체 과제를 포함하고 월간 타임라인의 최신 보고 기준선을 실제 보고 날짜에 맞췄다. 경계 점수의 의미 연결은 명시적 승인을 받아 저장하며 후속 메일은 원시 유사도와 수신 시각을 확인한다. [사용 안내](../../studio/README.md#주간-트래커) · [회귀 테스트](../../tests/test_studio_v2_weekly_tracker.py).

- 2026-12-17 — Studio v2 주간 트래커를 기본 **액션 레이더**와 부서별 **주간 타임라인**으로 확장했다. 보고서별 병렬 추출에서 원본 근거 줄과 격리 경고를 기록하고, 로컬 투영에서 부서 이관과 수동 편집 이력을 보존한다. 지연 화면에서 보고 누락, 반복 문구, 기한 연기와 일반 메일·위키의 후속 활동을 확인할 수 있다. [사용 안내](../../studio/README.md#주간-트래커) · [데이터 흐름](../../docs/repo-map/DATA_FLOW.md).

- 2026-12-17 — Studio v2 위키 모드에서 답변 하나 또는 여러 문답을 선택해 원문을 저장하거나 위키 초안을 만들 수 있게 했다. 최근 주제 사전 선택은 이미 저장된 열람 경로와 후속 질문 문맥을 사용한다. 대화 전체 저장 API를 유지하고 선택한 메시지 묶음마다 별도 원문 경로를 사용한다. [사용 안내](../../studio/README.md#대화에서-위키-만들기) · [데이터 흐름](../../docs/repo-map/DATA_FLOW.md).

- 2026-12-17 — Studio v2 채팅에 질문별 답변 구조와 검증 인용 상첨자를 적용했다. Outlook은 미리보기를 200통씩 펼치고 500통 단위로 저장하며, 저장 중 100통마다 중복 인덱스를 기록한다. 대량 저장 후 키워드 색인을 먼저 갱신하고 ONNX 벡터는 백그라운드에서 갱신한다. [Studio v2 사용 안내](../../studio/README.md).

- 2026-12-17 — Tauri Windows 데스크톱 번들에서 Classic Outlook 이메일 가져오기가 실패하는 원인을 수정했다. [requirements-studio.txt](../../requirements-studio.txt)에 `html2text`와 Windows 전용 `pywin32`를 추가하고, [build_backend.py](../../packaging/build_backend.py)·[studio_sidecar.py](../../packaging/studio_sidecar.py)·[smoke_backend.py](../../packaging/smoke_backend.py)에 `pywin32`/`html2text` PyInstaller hidden-import·메인 스레드 사전 로드·`/api/v2/outlook/status` 스모크 검증을 연결했으며, [outlook_mail.py](../../studio/core/outlook_mail.py)에 DLL import 오류 진단·`win32com.client.dynamic.Dispatch` 폴백·OneDrive 클라우드 폴더(`IO_REPARSE_TAG_CLOUD*`) 허용(심볼릭 링크·정션만 거부) 방어를 추가했다. [패키징 테스트](../../tests/test_studio_desktop_packaging.py) · [Outlook 테스트](../../tests/test_outlook_to_markdown.py).

- 2026-12-17 — Studio v2 멀티턴 후속 질문과 Sleek SCR-Lite 연동을 보강하고 Codex(`gpt-6.2-sol`, `high`) 리뷰 지적 8건(타 제품 오판 차단, 연속 후속 질문·주제 전환 판별, 스코프 경계 차단 및 `chat_context` `readPaths` 포함, Lane 3 참조형 집계 주제 승계, 경계 인식 `missingEntities` 누적·필터링, `<conversation_context>` 이력 격리 및 체크포인트 재개 보존)을 반영·검증했다. [현재 상태](../../docs/CURRENT_STATE.md#studio-v2-experiment) · [회귀 테스트](../../tests/test_studio_v2_agentic_lanes.py).

- 2026-12-17 — Studio v2 LangGraph 채팅의 감사·독립 리뷰 15건을 반영했다. 재개 선점 및 재시작 복구, 삭제 후 실행 무효화, 일괄 분석의 주제 우선순위, HTTP 취소, 체크포인트 이전, 증거 파일 검증과 작업 한도, Outlook 분류, 인용 및 브라우저 재시도·열람 목록을 회귀 테스트로 확인했다. [현재 상태](../../docs/CURRENT_STATE.md#studio-v2-experiment) · [채팅 경로 테스트](../../tests/test_studio_v2_agentic_lanes.py) · [API 및 UI 테스트](../../tests/test_studio_v2_agentic_ui_and_api.py).

- 2026-12-17 — Studio v2 채팅에 자동·빠른·심층 탐색(Bounded ReAct)을 추가하고 `paperthin:sip` 감사 및 독립 리뷰 후속 패치를 마쳤다. 재검색은 선택한 근거 범위·라운드 예산·시도 포커스 이력을 따르며, `expanded_match`는 2라운드 이후 신규 발췌문에만 허용하고 원 질문 식별자와 지정 구간의 직접 인용문(`quote_not_found`)을 검증한다. 플래너 400/422 추론 파라미터 거부 자동 재시도, 긴 문서 구간별 원본 `ReadReceipt` 인용, 실시간·재열기 탐색 모드(`자동`/`빠른`/`심층`) 및 `재열람` 표시를 단위 테스트와 실제 헤드리스 Chromium(`1440×900`/`390×844`, 넘침·오류 0건)으로 확인했다. [구현 계획](../../docs/plans/2026-12-17-studio-v2-adaptive-react-chat.md) · [현재 상태](../../docs/CURRENT_STATE.md#studio-v2-experiment) · [데이터 흐름](../../docs/repo-map/DATA_FLOW.md) · [회귀 테스트](../../tests/test_studio_v2_adaptive_react_chat.py).

- 2026-12-17 — Studio v2 이메일 탭에 Outlook 폴더 검색·정렬·빈 폴더 숨김·체크박스 다중 선택과 메일 필터를 추가하고, UTC MAPI 테이블(`0x0E060040`, `GetNextRow()`) 미리보기·`EntryID`/`StoreID` 직접 조회(미지원 시 폴더 스캔 폴백)·지문 기반 내보내기 인덱스·기존 부모 폴더 저장본 호환을 구현해 `paperthin:sip` 감사 및 독립 리뷰 후속 패치까지 마쳤다. [구현 계획과 검증 결과](../../docs/plans/2026-12-17-studio-v2-outlook-multifolder-and-optimization.md), [사용 안내](../../studio/README.md#outlook-이메일-가져오기), [데이터 흐름](../../docs/repo-map/DATA_FLOW.md).

- 2026-12-16 — Studio v2 스탠드어론 Tauri 데스크톱 호스트([main.rs](../../desktop/src/main.rs), [desktop/README.md](../../desktop/README.md))가 실행 시 폴더 선택 창 대신 마지막 작업 폴더 또는 실행 폴더(설치 전용 경로는 `Documents\DocTology Studio`)에 `wiki/`·`raw/`를 자동 생성해 위키 모드로 바로 시작하도록 개선하고, 상단 **작업실** 메뉴(`작업 폴더 변경…`, `기본 위키 폴더로 돌아가기`, `현재 작업 폴더 열기`)를 추가했다. 랜딩·상단 바·초기 화면([index.html](../../studio/web/index.html))에 제작자 표기(`만든 사람 · 황성환`)를 배치했고, ONNX OFF 키워드 전용 원문(`raw/`) 검색을 점검해 한글·영숫자 결합어(`삼성HBM4`, `PKG_DDR5`) FTS 부분일치([retrieval.py](../../studio/core/retrieval.py)), `precise` 모드 실파일 검증 FTS 보존, ONNX 해제 시 원문 FTS 자동 갱신 및 `POST /api/v2/retrieval/refresh-fts`(**키워드 색인 갱신** 버튼, [onnx_config.py](../../studio/core/onnx_config.py), [routes_settings.py](../../studio/api/routes_settings.py))를 추가하고 [회귀 테스트](../../tests/test_studio_v2_raw_keyword_search.py)로 검증했다.

- 2026-12-16 — Studio v2 대량 위키화의 공통 프롬프트를 고정하고 초안을 폴더·문서·청크 순으로 디스패치한다. 캐시 키를 거부한 엔드포인트에는 키 없이 재시도하고, 보고된 캐시 토큰은 실행 기록과 완료 요약에 반영한다. [현재 동작](../../docs/CURRENT_STATE.md#studio-v2-experiment).

- 2026-12-16 — Studio v2에서 위키화 전 Outlook 원문을 검색할 수 있도록 저장 직후 [원문 FTS를 증분 갱신](../../studio/core/retrieval_refresh.py)하고, 벡터 색인 복구 실패를 저장 결과에 표시한다. 한국어 조사·접두사·복합어 검색과 원문 벡터 범위에 따른 어휘 순위 보정을 추가했다. 본문 검색 한도를 넘긴 원문이 두 색인에 모두 빠지면 채팅에 범위 제한을 표시한다. [Studio v2 검색 안내](../../studio/README.md).

- 2026-12-16 — Studio v2에서 위키화하지 않은 `raw/outlook/` 원문 이메일이 검색되지 않는 현상의 코드 원인 5가지(`raw_index.sqlite` 미생성 및 400개 스캔 절단, `_refresh_after_intake`의 `extra_index` 스킵·무음 실패, 이메일 헤더 보일러플레이트 IDF 희석과 `vector_backbone` `0.01` 강등, 한국어 조사·접두사 FTS 미매칭, 첫 토큰 윈도우 절단)와 4점 근본 패치 설계를 로컬 분석 문서(`wiki/analyses/2026-12-16-studio-v2-raw-email-search-root-cause-and-fix.md`, [검색 코어](../../studio/core/retrieval.py))로 위키화하고 [메모리 인덱스](index.md)와 [분석 목록](../analyses/README.md)에 연결했다. 기준선은 `test_studio_v2_*.py` 453건 통과, `bench_studio_v2.py` `recallAtK=0.93333`.

- 2026-12-15 — [Repo Docs CLI](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)의 명령을 작업 흐름별로 묶고 [기능 검증 지도](../../docs/FEATURES.md)를 변경 영향과 드리프트에 연결했다. 기능별 검증 증거와 읽기 전용 리뷰 패킷을 추가했다. 루프의 `turn.end` 결정, 입력 대기 시 라운드·합성 턴 보존, 마스킹 후 출력 앞뒤 보존, 사람의 `loop steer` 기록과 예산 연장, 기존 상태 파일 로드를 회귀 테스트에 포함했다. 부트스트랩은 기존 `AGENTS.md`를 보존하면 워크플로 스니펫을 결과에 담는다. 작업 전 읽기 경로는 `AGENTS.md` → [문서 포털](../../docs/README.md) → [현재 상태](../../docs/CURRENT_STATE.md) → [메모리 인덱스](index.md) → [저장소 맵](../../docs/repo-map/README.md)이었다. [변경과 검증 범위](../../docs/IMPACT_SUMMARY.md).

- 2026-12-15 — Studio v2 검색 Step 3에서 [한영 기술 용어](../../studio/core/technical_terms.py), 전체 스캔의 문서 길이 보정, [E5 코사인 보정](../../studio/core/retrieval.py)을 채택했다. train 61문항의 종합 점수는 0.63741에서 0.77727로 올랐다. 근접도와 어휘 가중치 변경은 롤백했다. holdout 48문항을 한 번 평가해 두 프로파일 모두 0.77829, 오검증 0건을 기록했다. [현재 상태](../../docs/CURRENT_STATE.md), [모듈 맵](../../docs/repo-map/MODULES.md), [변경 요약 및 검증 범위](../../docs/IMPACT_SUMMARY.md).

- 2026-12-15 — [Repo Docs CLI](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)에 실행 환경의 인터프리터를 쓰는 `{python}` 토큰을 추가하고 [DocTology 하네스](../../intelligence/policies/harness.yaml)를 활성화했다. [기능 검증 지도](../../docs/FEATURES.md)는 사용자 진입점과 검증 명령을 연결한다. [Studio 스모크 테스트](../../tests/test_studio_v2_e2e_smoke.py)는 격리 위키에서 승인·반영, 메타 갱신, 검색·인용, 재시작을 확인한다. 검증 범위는 [현재 상태](../../docs/CURRENT_STATE.md)와 [변경 요약](../../docs/IMPACT_SUMMARY.md)에 기록했다.

- 2026-12-15 — Studio v2의 [이미지 OCR 설정](../../studio/README.md#이미지-ocr-설정)에 멀티모달 LLM과 로컬 Tesseract를 추가했다. [OCR 모듈](../../studio/core/vision_ocr.py)은 위키에만 전사 결과를 캐시한다. [통합 테스트](../../tests/test_studio_v2_vision_ocr.py)에서 별도 주소의 키 격리, 문서 재추출, 메일 내보내기를 확인했다. [구현 계획과 검증 범위](../../docs/plans/2026-12-15-studio-v2-vision-llm-ocr.md).

- 2026-12-15 — Studio v2에서 64 KiB 이하 문서를 통째로 처리하고, 큰 문서는 인접 섹션을 묶도록 [분할기](../../studio/core/units.py)와 [변경 영향 미리보기](../../studio/core/impact.py)를 맞췄다. [초안 워커](../../studio/graphs/ingest_graph.py)는 재개·재작성 시에도 원문 내 위치와 제한된 목차를 받는다. 같은 원문의 여러 초안도 한 페이지로 통합하며 서로 다른 원문이 같은 대상을 선택할 때만 충돌로 처리한다. [계획과 검증 결과](../../docs/plans/2026-12-15-studio-v2-coarse-ingest-units.md).

- 2026-12-15 — Made the right-sidebar **전체 지식 그래프** section collapsible (`#graph-collapse-btn` + `#graph-title-copy`, persisted in `doctology.v2.layout.graph-collapsed`) across [index.html](../../studio/web/index.html), [styles.css](../../studio/web/styles.css), and [app.js](../../studio/web/app.js) so collapsing frees vertical space for **검증된 인용** (verified in real Chromium desktop 1440×900: `refsH` 410→747px, and mobile 390×844 with 0px overflow) and skips hidden SVG redraws until re-expanded.

- 2026-12-15 — Added live collapsible 5-node LangGraph execution and per-channel timing visualization for Studio v2 chat: instrumented `SearchResult.channel_timings` (`onnx`, `fts`, `scan`, `fusion` with `compare=False`) in [retrieval.py](../../studio/core/retrieval.py), optional `LLMRequest.status_callback` for 429/pacing/retry notices in [llm.py](../../studio/core/llm.py), per-node `durationMs`, `inventory` channel timing, real-time `read_document` streaming, `llm_status`, and TTFT in [chat_graph.py](../../studio/graphs/chat_graph.py), sanitized numeric `timings` persistence in [store.py](../../studio/core/store.py), and a CSP-safe collapsible `.chat-dag-trace` card that auto-collapses on first answer token (while respecting manual toggle and restoring saved timings on reopen) in [chat.js](../../studio/web/chat.js)/[styles.css](../../studio/web/styles.css). Verified with [test_studio_v2_chat_dag_trace.py](../../tests/test_studio_v2_chat_dag_trace.py).

- 2026-12-15 — Integrated three parallel Codex (`gpt-6.2-sol`, `high`) hardening passes: pre-cutoff `allowed_paths` filtering across FTS/ONNX/`extra_index`/`passage_windows` ([retrieval.py](../../studio/core/retrieval.py), [vector_search.py](../../studio/core/vector_search.py), [extra_index.py](../../studio/core/extra_index.py)), legacy Outlook `wiki/sources/*` target scoping via [source_status.py](../../studio/core/source_status.py) plus explicit off/low reasoning recovery and failed-empty persistence guard in [chat_graph.py](../../studio/graphs/chat_graph.py)/[server.py](../../studio/api/server.py), and real Chromium desktop/mobile verification + explorer collapse persistence & initial `#chat-scope-bar` hidden state in [app.js](../../studio/web/app.js)/[index.html](../../studio/web/index.html).

- 2026-12-15 — Fixed empty chat responses (`LLMRequest.max_tokens=16384`, thinking-block exclusion, snapshot dedupe, `text/plain` JSON fallback, `complete()` fallback TPM settlement, 1-shot recovery in [llm.py](../../studio/core/llm.py)/[chat_graph.py](../../studio/graphs/chat_graph.py)), added 2×2 chat `sourceScope` isolation (`일반 자료`/`이메일` × `위키`/`원문` with SQLite persistence, history/meta filtering, Windows case-insensitive `outlook/` classification, NFC/collision-safe `wiki/outlook/` routing and legacy incremental migration across [retrieval.py](../../studio/core/retrieval.py)/[store.py](../../studio/core/store.py)/[ingest_graph.py](../../studio/graphs/ingest_graph.py)/[incremental.py](../../studio/core/incremental.py)), and fixed 3 UI issues (`.reference-card` column-2 pinning, responsive chat width up to `1440px` on collapsed sidebars, and wiki-mode hierarchical `wiki/`+`raw/`-only file tree in [documents.py](../../studio/api/documents.py)/[app.js](../../studio/web/app.js)/[styles.css](../../studio/web/styles.css)).

- 2026-12-15 — Hardened `repo-docs-intelligence-bootstrap` and [manage_skills.py](../../scripts/manage_skills.py) for Windows (CP949-safe output, `cmd.exe` next actions, atomic-replace lock retries, LF normalization for shell wrappers, PowerShell UTF-8 hex SQLite stdin binding) and added the `windows-repo-docs` (`PYTHONUTF8=0/1`, `cp949`/`utf-8`, `core.autocrlf=true`) matrix job to [CI](../../.github/workflows/ci.yml).

- 2026-12-15 — Repo Docs Option C에서 [통합 Agent CLI](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)를 추가했다. `orient`로 작업 맥락을 모으고 `impact`로 검증 범위를 정한 뒤 `drift`와 `gate`로 문서와 변경분을 확인한다. [선택형 하네스](../../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml)는 프로젝트 검사 결과를 로컬 상태에 저장하며 완료 영수증은 기존 validator가 관리한다. [현재 상태](../../docs/CURRENT_STATE.md), [변경 목록과 검증 범위](../../docs/IMPACT_SUMMARY.md).

- 2026-12-15 — Added corporate rate-limit protection (tuned for 50 RPM / 500k TPM) in [llm.py](../../studio/core/llm.py): remote endpoints default to 45 RPM / 450k TPM smooth sliding-window pacing (overridable via `STUDIO_LLM_MAX_RPM` / `STUDIO_LLM_MAX_TPM`; loopback stays unthrottled), HTTP 429/502/503/504 auto-retry honors `Retry-After` / `x-ratelimit-reset-*` with shared cross-worker cooldown, adaptive interval tightening, and immediate `cancel_check` abort; wired cancellation checks through [ingest_graph.py](../../studio/graphs/ingest_graph.py) and set default ingest parallelism to 3 (`1/2/3/4/6`) in [index.html](../../studio/web/index.html).

- 2026-12-15 — Resolved review findings across Studio v2 modularization and performance paths: fixed `bootstrap()` bare `setIntakeBusy(false)` crash in [app.js](../../studio/web/app.js) (`intakeController.setIntakeBusy(false)`), moved raw-board cache invalidation after successful conversation promotion in [routes_graphs.py](../../studio/api/routes_graphs.py), guarded Windows Python 3.12+ restored-mtime same-size edits via content-digest verification in [retrieval.py](../../studio/core/retrieval.py) and stat-only bypass in [documents.py](../../studio/api/documents.py), preserved `docs/`/`AGENTS.md` in `search(scope="wiki")`, added baseline filename/stem anchoring ahead of `max_scan_files`, added bounded cache caps + companion/original extraction detail caching on POSIX, and added regression tests in [test_studio_v2_web_ui.py](../../tests/test_studio_v2_web_ui.py) and [test_studio_v2_read_performance.py](../../tests/test_studio_v2_read_performance.py).

- 2026-12-15 — Modularized [Studio v2 server](../../studio/api/server.py) (1,956 → ~603 lines) into five domain modules (`intake.py`, `documents.py`, `routes_graphs.py`, `routes_outlook.py`, `routes_settings.py`) and split [Studio v2 frontend](../../studio/web/app.js) (4,783 → ~2,671 lines) into six zero-build ES modules (`chat.js`, `ingest.js`, `intake.js`, `outlook.js`, `reader.js`, `layout_resize.js`), synchronized `_STATIC_ASSETS` and [build_backend.py](../../packaging/build_backend.py), and verified CSP compliance plus all Studio/Outlook tests.

- 2026-12-15 — Optimized [Studio v2 document reading and retrieval hot paths](../../studio/api/server.py): `/api/v2/files/read?relations=0` now reads only the selected Markdown file (skipping full inventory walks and 200-file graph rebuilds) while `/api/v2/files/relations` loads relation chips asynchronously in [app.js](../../studio/web/app.js); [UnifiedRetrieval](../../studio/core/retrieval.py) added stat-keyed per-file graph link parsing cache, scoped `inventory(scope=...)`, and per-request Windows digest/health deduplication across [extra_index.py](../../studio/core/extra_index.py); [WikiIngestGraph](../../studio/graphs/ingest_graph.py) shares one wiki-only snapshot per run with bounded lexical candidate scans (`max_scan_files=48`); and `_build_raw_source_board` performs single-pass hashing with stat caching. Verified with [test_studio_v2_read_performance.py](../../tests/test_studio_v2_read_performance.py).

- 2026-12-14 — [Studio v2 ingest](../../studio/graphs/ingest_graph.py) now sends pending units straight to parallel drafts and uses lexical wiki candidates only. This supersedes the [Phase 1–2.5 preflight design](../../docs/reviews/2026-12-14-ingest-onnx-retrieval.md). Chat, manual reindex progress and post-apply vector refresh remain available. See [current state](../../docs/CURRENT_STATE.md) and the [module map](../../docs/repo-map/MODULES.md).

- 2026-12-14 — [Studio v2 이메일 tab](../../studio/README.md) moved the Classic Outlook exporter into `studio/core/outlook_mail.py` (with `scripts/outlook_to_markdown.py` as CLI shim), added `/api/v2/outlook/{status,folders,messages,export}` routes, and added the **이메일** tab next to **위키 파일 추가** with folder/period browsing, per-mail selection, `assets/` image + optional OCR export, and one-click handoff to ingest.

- 2026-12-14 — [Classic Outlook export](../../studio/README.md) added standalone per-message Markdown output, linked images, store-specific deduplication and error reporting. Studio now checks raw image references, orders ingest controls for keyboard navigation and guards the API settings dialog while saving.

- 2026-12-14 — [Phase 2.5 ingest preflight](../../docs/reviews/2026-12-14-ingest-onnx-retrieval.md) rejects wiki junctions, checks ONNX loadability and writer ownership before publication, repairs stale passages independently and preserves corrupt retained snapshots for full reindexing. Drafts discard changed candidates and avoid retries after a failed or empty batch.

- 2026-12-14 — [Phase 2 ingest preflight](../../docs/reviews/2026-12-14-ingest-onnx-retrieval.md) now repairs wiki vectors before pending drafts, preserves compatible raw rows and reports contention, cancellation and search profile fallback. [Studio usage](../../studio/README.md) covers the read-only option.

- 2026-12-14 — [Studio v2 ingest](../../docs/reviews/2026-12-14-ingest-onnx-retrieval.md) separated lexical and semantic queries, batched pending drafts in one ONNX session and added a read-only wiki coverage check with warnings before drafting.

- 2026-12-14 — [Studio v2](../../studio/README.md) added generic manual reasoning levels, explicit source IDs, raw citation location checks and per-answer read history with direct scan counts.

- 2026-12-14 — [Windows retrieval](../../docs/SKILLS_INTEGRATION.md) now compares ONNX file identities consistently across path and handle checks and verifies document digests when file size and modification time are unchanged.

- 2026-12-14 — [Studio v2 browser startup](../../studio/README.md) now isolates the Windows launcher port and optional health actions, with a visible retry path for failed script loads or session timeouts.

- 2026-12-14 — [Windows desktop packaging](../../desktop/README.md) added a root NSIS build launcher, nine Cython search modules and checks for duplicate bytecode, local retrieval and verified citations in the frozen backend.

- 2026-12-14 — [Studio v2](../../studio/README.md) added gateway reasoning settings, first-use SQLite setup for external embedding models, resumable draft cancellation and actionable health findings under 위키 파일 추가.

- 2026-12-13 — [Studio desktop](../../desktop/README.md) added a Tauri 2 host and a Windows packaging workflow. External ONNX profiles can be saved, compared in isolated copies and applied per wiki. Users can disable Studio embeddings independently of the answer model. No model files or workspace state are included in the installer.

- 2026-12-13 — [Studio v2 live wiki coverage](../../docs/evidence/2026-12-13-studio-live-coverage.md) added source-aware search, local vectors for additional Markdown, intake refresh and document-level coverage diagnostics. The local wiki now covers 103 eligible documents. Metadata and operating instructions remain outside semantic indexing.

- 2026-12-13 — [Long-document search](../../docs/evidence/2026-12-13-studio-passages.md) added Studio-only overflow vectors and byte-range verification, contextual ranking and Korean warning checks. Tested with 292 answerable questions and 88 negative probes. The optional index remains local to a workspace. The bootstrap embedding provider also reduces CPU pooling overhead without changing the saved format.

- 2026-12-13 — [First-result diagnostics](../../docs/evidence/2026-12-13-studio-first-hit.md) tracked 107 misses and nine unsupported clear decisions. Repaired standalone CLI model detection, improved large-wiki field scoring and local evidence checks, then compared vector contribution on the same 2,431 documents with a separate 48-question audit.

- 2026-12-13 — [Studio v2 work-document evaluation](../../docs/evidence/2026-12-13-studio-work-search.md) added optional first-pass field scoring, revised evidence warnings and a local benchmark for pinned Git documents. Compared 196 answerable questions and 88 unsupported probes across 2,431 actual documents. Only aggregates and public fixtures are tracked.

- 2026-12-13 — [Studio v2 search at 10,000 documents](../../docs/evidence/2026-12-13-studio-real-search.md) measured reranker-free retrieval and evidence checks on 109 answerable and 64 unsupported questions. Added an optional Korean–English technical policy, blockwise vector scoring, and explicit abstention. Existing workspace search settings remain unchanged.

- 2026-12-13 — [Studio v2 retrieval evaluation](../../docs/evidence/2026-12-13-studio-search-tuning.md) connected a local DragonKue E5 bundle, tested four reranker-free policies on separate question families and applied the validated graph profile in this workspace. Model settings, local labels and indexes stay in local state.

- 2026-12-13 — [Studio v2 document intake and evaluation](../../studio/README.md) added Korean documents and spreadsheets via optional kordoc, offline OCR, checks for incomplete conversions, page-specific evidence, table context, selective draft reuse and an offline ranking comparison. Studio retains its own LangGraph runtime. No AutoRAG runtime or external reranking provider was installed.

- 2026-12-13 — [Studio v2](../../studio/README.md) now restores failed writes and marks quarantined sources for retry. Chat uses bounded prior turns and targeted excerpts. Added canonical FTS and ONNX identity checks, paged browsing and session-only project settings. The installer distributes the three public skills and leaves the repository-local query tool in place.

- 2026-12-11: Completed Studio v2 workbench evolution across `studio/` and `dashboard/`: kinetic wireframe intro & gallery-light redesign, persistent Knowledge Map & 880px reader modal, LLM API settings (`state/studio_llm_config.json`) with model discovery and `reasoning_effort`, Living Knowledge Loom, bulk multi-file/folder intake & local folder snapshot import, multi-format document extraction (`.pdf`/`.pptx`/`.docx`/`.doc`/`.rtf`/`.csv`/`.html`) with `raw/` original preservation, inline `#page=N` PDF viewer & citation excerpt highlighting, n8n-style Fan-Out/Fan-In parallel ingest Command Deck + synchronized Kanban, wide live-streaming Markdown chat with collapsible panels & answer/code copy, and 4-stage SSE Health Check pipeline (`103/103` Studio v2 tests, `163/163` dashboard tests, `manage_skills.py check` OK).

- 2026-12-11: Recorded [Studio v2 WikiIngestGraph v2 업그레이드 설계안](../../studio/graphs/ingest_graph.py) and began Phase 1 implementation (safe merge with `base_target_hashes` optimistic locking and deterministic `wiki/_meta/` index/log/receipt sync).

- 2026-12-11: Added [LangGraph 오케스트레이션과 Wiki Query 아키텍처](../../docs/repo-map/MODULES.md) to `wiki/concepts/` and indexed it in `wiki/_meta/index.md`. Documented the 3-layer separation between the shared Wiki Query core (`UnifiedRetrieval` + `rank_sleek_v3`), Studio v2's native LangGraph workflows (`WikiChatGraph`, `WikiIngestGraph`, `WikiLintGraph`), and the agent-facing `llm-wiki-query` skill, along with truth-contract citations and current single-turn boundaries.

- 2026-12-04: Reviewed large-source coverage, resumability, Studio limits and vector search cost. The [readiness review](../../docs/reviews/2026-12-04-large-markdown-corpus.md) records synthetic CLI measurements and the proposed pilot.

- 2026-12-04: Excluded blank chunks from semantic ranking, tied ONNX inference to verified model files, corrected left-padded CLS pooling, and preserved Markdown across SQLite mode switches. See the [ONNX follow-up review and patch verification](../../docs/reviews/2026-12-04-onnx-remediation-followup.md).

- 2026-12-04: Bound wiki vector reuse to the padding policy and all referenced model weights. Verified incremental and fresh results against independent vectors, corrected search limits, and synchronized SQLite configuration transitions. See the [remediation verification](../../docs/evidence/2026-12-04-onnx-review-remediation.md).

- 2026-12-04: Added optional saved ONNX settings and automatic wiki search to generated vaults. Reduced the bootstrap to its active wiki-only profile and split detailed Repo Docs instructions into references. See the [implementation and verification](../../docs/evidence/2026-12-04-skills-onnx-hardening.md).

- 2026-11-28: Saved DRAM hybrid bonding research as a non-canonical external source note at the user's request. Prior chat references and uncertainty retained; no independent source re-verification or corpus certification. Reading route: AGENTS → docs portal → current state → wiki index/log → source note. No runtime, skill, or intelligence changes.

- 2026-09-26: Clarified nearby evidence links and claim scope in the three skills, the generated wiki AGENTS guidance, and the Repo Docs AGENTS template. Existing semantic review owns meaning checks; no runtime gate, schema, or mandatory page section was added.

- 2026-09-07: Simplified Pi onboarding after user feedback: Pi is assumed to
  be manually installed, authenticated, and callable. Removed the unpublished
  setup adapter, model discovery/configuration APIs, preference persistence, and
  native login launcher. Kept static preparation help and precise missing-wiki
  versus missing-Pi messages. Full-HD typography remains in place.

- 2026-09-07: Increased Studio typography for Full HD desktop viewports
  (1440px+): 14–16px controls, 18px prose, 12–13px metadata. Added a shared
  desktop text scale and coordinated sidebar/reading widths while preserving
  narrow-layout fallback sizes. No runtime or gate behavior changed.

- 2026-09-07: Fixed Windows cross-drive folder selection. The OS dialog starts
  at This PC; in-app navigation exposes all assigned drive roots without probing
  unavailable media. Added drive-mask, fallback, and C-to-D Unicode UI regressions.
  Actual Windows desktop validation remains pending on a Windows host.

- 2026-09-05: Interpreted the reported blocked new chat as a request to separate read-only chat from wiki writes, not to remove writer serialization. Removed cross-lane exclusion, preserved root/writer boundaries, and verified separate stops plus concurrent document mutation. A real Pi read completed alongside a held fixture writer. Multiple semantic source-card builders remain a separate, unimplemented expansion requested for consideration. See [evidence](../../docs/evidence/2026-09-05-wiki-dashboard.md).

- 2026-09-05: Fixed reader scrolling so its title and close button remain visible while only the body scrolls. Added non-overlapping chat top/bottom controls with overflow and endpoint states, reduced-motion support, and independent reader reset. Scoped review, regression tests, and actual end-to-end scrolling passed; see [evidence](../../docs/evidence/2026-09-05-wiki-dashboard.md).

- 2026-09-05: Implemented read-only agentic Pi chat with an authenticated
  loopback handshake, ambient model selection, four scoped exploration tools,
  actual-read citations, and visible budgets/activity. Independent review repaired
  cancellation, post-stop validation, stale citations, and lost polling handles;
  browser QA repaired disclosure state and compressed reference cards. Actual Pi
  answered a linked-document fixture and the user wiki's generic summary query
  without target writes. General shell/write/web tools remain absent, and
  watch/save opt-ins plus existing loop gates are unchanged. Final checks and
  limits are in [evidence](../../docs/evidence/2026-09-05-wiki-dashboard.md).

- 2026-09-05: Documented Wiki Studio’s opt-in Markdown watcher, sequential queue,
  and explicit conversation-to-unverified-raw save path. Watching and `autoRun`
  stay separate; external files are snapshotted without source mutation, while
  all compilation and completion still use the existing full-coverage gates.
  Regression coverage includes disabled dispatch, stale/restored completion,
  cross-dashboard contention, surviving runners, explicit retry, preview recovery,
  and bounded queue pages. Live integration and its limits are recorded in
  [evidence](../../docs/evidence/2026-09-05-wiki-dashboard.md); see
  [usage](../../dashboard/README.md) for operation.

- 2026-09-05: Reoriented Wiki Studio around conversation, with workspace/history
  on the left and answer-cited graph/reference navigation on the right. Added
  bounded no-tools Pi chat, current-turn citation mapping, root-bound document
  reads and verified raw-source navigation. Browser history is not wiki truth.
  Existing ingest gates and kanban remain separate. GPT chat and reference
  opening were exercised against a real local wiki; raw navigation was checked
  in an isolated fixture. See [verification](../../docs/evidence/2026-09-05-wiki-dashboard.md).

- 2026-09-05: Preserved the complete Wiki Studio handoff in
  [decision memory](../decisions/local-wiki-studio.md), covering the user intent,
  why Pi RPC and existing gates were chosen, the project/ingest mode distinction,
  implementation surfaces, verified versus unverified behavior, and next checks.
  Recorded four resolved findings in the [review](../../docs/reviews/2026-09-05-wiki-dashboard.md).
  Bounded reading route: AGENTS → docs portal → current state → wiki index/log
  → ADR-0002 → dashboard verification. No runtime, model call, or global install
  changed in this documentation-only pass.

- 2026-09-05: Connected the real DocTology project wiki through a read-only
  dashboard mode that includes wiki meta pages, docs, and skill references.
  Added inbound/outbound document links, full document inventory, relative-link
  navigation, and tests proving project mode cannot create ingest state.

- 2026-09-05: Added the optional loop-owned local Wiki Studio with a light
  kanban, Markdown link graph, source coverage, verification details, and Pi RPC
  start/steer/abort controls. Existing gates remain the completion authority.
  Added focused integration and rendering tests; independent review corrected
  settlement/cancellation protocol and historical-batch/failed-validation display.
  See [verification](../../docs/evidence/2026-09-05-wiki-dashboard.md).

- 2026-09-01: Hardened batch discovery so malformed source metadata or
  timestamps invalidate one manifest without interrupting the remaining list.
- 2026-09-01: Added lightweight read-only batch discovery. `batch list` supports
  bounded and active-only listings, summarizes source progress, surfaces invalid
  manifests, and marks freshness unchecked so agents run exact status before
  acting instead of repeating corpus hashes across every recorded batch.
- 2026-09-01: Improved batch workflow discovery without adding orchestration.
  Public help now shows the complete multi-source sequence and explains each
  subcommand; read-only batch status returns a deterministic advisory
  `next_action` for normal progress, handoff, interruption, stale state, and
  completion.
- 2026-09-01: Closed the multi-source direct-certification bypass. More than
  one non-deferred source now requires a current seal event covering the exact
  linked run set, while single-source direct certification remains compatible;
  a completed two-source no-seal regression guards the boundary.
- 2026-09-01: Added a multi-source batch snapshot seal to eliminate cascading
  source-run staleness. Linked runs now stop at the pre-mutation boundary while
  drafts remain under `state/`; one writer applies the merged wiki update, then
  a state-only review binds every source run to the unchanged batch corpus
  fingerprint, shares one retrieval refresh, and certifies immediately. Seal
  fails closed on post-apply mutation or incomplete source/question evidence;
  prepared run payloads make interrupted state commits resumable and stale
  attempts restore the original run records.
- 2026-09-01: Added `raw_retrieval.py rebuild --exact` so checksum-stale raw
  Markdown structure can recover even when content changes preserve file size
  and mtime. Ordinary rebuild remains stat-incremental.
- 2026-09-01: Added deterministic raw Markdown heading-tree navigation to the
  disposable SQLite index and documented its boundary across bootstrap and loop
  skills. Generated vaults expose `tree`, `ancestors`, and `subtree` only as
  checksum-checked planning aids; canonical Markdown reopening and the existing
  coverage receipt remain authoritative, with direct reading as the off,
  unavailable, or stale fallback.
- 2026-08-27: Moved the LLM Wiki procedure, batch, and structural gate runtime
  into `llm-wiki-loop`. Fresh bootstrap vaults retain the base wiki and optional
  SQLite only; certified ingest runs the skill-local runtime through
  `--repo-root` and writes only bounded state, receipts, and wiki changes. The
  invocation contract now anchors `wiki_loop.py` to the loaded skill directory,
  preventing project or global installs from resolving it inside the target
  repository by mistake. Exact `--repo-root` validation and nested `--root`
  rejection also prevent a child runtime from redirecting work to another
  repository after preflight. The public entrypoint now forwards lane and
  nested-command help to the skill-local parsers, so agents can discover CLI
  arguments without reading runtime code or requiring a valid target. Help
  retains the public `wiki_loop.py <lane>` name and hides the internal root
  transport option.
- 2026-08-26: Restored the original cropped DocTology logo and rewrote the root
  README around the human-facing Obsidian LLM Wiki, agent-facing Repo Docs,
  deterministic gates, optional SQLite, and copyable skill-first workflows.
  The removed workbench remains archived in Git history.
- 2026-08-26: Added explicit wiki-first raw fallback. Default wiki search is
  unchanged; `--raw-fallback` queries the separate raw lane only after a wiki
  lexical miss and remains non-fatal when raw derived state is unavailable.
- 2026-08-26: Added an independent raw Markdown lexical index to generated
  SQLite-enabled vaults. Incremental rebuilds update added/changed/removed files;
  search reopens canonical byte ranges, while stat status and exact doctor stay
  separate. Raw vectors and blended ranking remain intentionally absent.
- 2026-08-26: Made coverage-preserving ingest the default generated contract.
  Short ingest requests now compile to `full` heading/bounded-chunk accounting;
  `summary` requires explicit intent. Full final review must reference one
  applied source-hash receipt with balanced counts and zero deferred units.
- 2026-08-26: Made generated `wiki_workflow.py` process locks portable. Unix
  keeps `fcntl.flock`; Windows now uses the standard-library `msvcrt.locking`
  backend, locks byte zero directly without a first-use write race, and closes
  the acquired descriptor if claim persistence fails. Workflow startup and
  refresh serialization require no extra package.
- 2026-08-26: Applied the proven SQLite lifecycle split to the generated LLM
  Wiki implementation without importing Repo Docs-specific wrappers or trigram
  policy. Lexical/link discovery now opens one structural connection and marks
  candidates `freshness: unchecked`; `status` stays stat-based and `doctor`
  stays exact. Rebuilds stream page bodies and prior vector BLOBs, correct peer
  heading paths, preserve compatible ONNX vectors in bounded batches, and check
  an exact streamed fingerprint immediately before publication.
- 2026-08-26: Absorbed DuckCrab's derived Repo Docs SQLite fast-path into the
  canonical skill. Kept stat status, exact doctor, unchecked search/traversal,
  one-connection batch search, native shared-SQL adapters, and optional trigram
  discovery. Corrected long-document result starvation, raw FTS operator input,
  native failure exits, and rebuild publication-time drift detection; added
  `--no-trigram` as the only large-corpus storage switch. Independent review then
  corrected inclusive line ranges, normalized native error exits, removed
  quadratic line scans, and changed rebuild to document-streamed insertion plus
  a streamed final fingerprint. Focused 23/23 and full 135/135 tests passed;
  Windows PowerShell runtime dogfood remains unverified.
- 2026-08-25: Corrected generated wiki lint orphan detection. `_meta` navigation and self-links no longer count as inbound semantic links; `--strict-orphans` optionally turns orphan findings into a failing exit status.
- 2026-08-25: Reduced DocTology to three public skills. Moved the prior local workspace to a checksum-verified sibling legacy vault; removed active ontology, workbench, duplicated runtimes, and tracked archive surfaces; added one distribution manager and focused verification. Independent review also aligned the bootstrap command with `~/.codex/skills`, made clean-checkout validation warning-free, and hardened replacement of file and symlink destinations.

- 2026-09-06: Completed Wiki Studio parallel preparation within the existing batch procedure. The clean fixture proved concurrent first-attempt preparation, then correctly stopped at a missing-index-link gate. Its original batch remains blocked and unsealed; a new existing-runtime batch repaired only the two required index links and certified through the ordinary seal. No LangGraph, new completion authority, or multiple canonical writer was added. See the [implemented ADR](../../docs/adr/ADR-0003-wiki-parallel-preparation.md), [completed plan](../../docs/plans/2026-09-05-wiki-parallel-preparation.md), [verification](../../docs/evidence/2026-09-06-wiki-parallel-preparation.md), and [accepted review](../../docs/reviews/2026-09-06-wiki-parallel-preparation.md).

- 2026-09-06: Interpreted local-wiki connection feedback as choosing an existing folder without typing, not uploading a directory or creating a wiki. Added native selection plus a bounded in-app fallback for restricted desktop environments. Verified click-only connection with existing guards and unchanged user files; see [folder selection evidence](../../docs/evidence/2026-09-06-wiki-folder-picker.md). No administrator or security-policy changes were made.

- 2026-09-06: Added Wiki Studio retrieval observability without changing retrieval routing. Workspace status separates SQLite configuration/stat freshness, ONNX environment/artifact presence, and stored vector rows. Per-answer percentages count successful discovery calls, not evidence contribution; old missing telemetry remains unknown. A real-index fixture and actual tool-bridge calls verified the UI and persistence without user-vault test data. See [verification](../../docs/evidence/2026-09-06-wiki-retrieval-observability.md).

- 2026-09-06: Refactored Wiki Studio behind its existing behavior: injected document catalog, folder helpers, and HTTP transport; explicit-input frontend factories and one external bootstrap. HTML owns script order and asset admission. Module-only rendering tests caught hidden app globals before release. Existing retry tests now wait for actual cleanup eligibility rather than terminal labels alone. No writer or completion gate was changed. See [maintenance boundaries](../../dashboard/README.md#유지보수와-확장-경계).

- 2026-09-06: 사용자 요청에 따라 Wiki Studio 전체 작업을 하나의 [최신 인수인계](../decisions/local-wiki-studio.md)로 정리했다. 무엇을·어떻게·왜 했는지, 보류한 대안, 구현 경계, 리뷰에서 잡은 오류, 단계별 검증과 한계를 정본 근거에 연결했다. 초기 관측 수치와 최신 상태를 분리하고 커밋 전 소스·테스트·문서 전체를 검증하는 배포 범위를 명시했다. 사용자 코퍼스·브라우저 대화·실행 state는 Git 대상에서 제외한다.

- 2026-09-06: 더블클릭용 루트 `Wiki-Studio.command` / `Wiki-Studio.bat`와 스킬 소유 실행기를 추가했다. Python 3.11 확인 후 기존 서버를 예시 모드로 열고, 브라우저·포트 자동 선택은 명시적 CLI 옵션으로 재사용한다. 현재 작업 디렉터리와 무관하게 실행하며 기존 서비스·사용자 파일·설정은 변경하지 않는다. macOS 셸의 실제 HTTP 시작과 Ctrl+C 종료, Windows 정적 계약을 구분해 검증했다. 위치와 실행법은 [실행 안내](../../dashboard/README.md#더블클릭으로-실행)에 정리했다.

- 2026-09-06: Recorded the user-approved Studio ownership migration in [ADR-0004](../../docs/adr/ADR-0004-studio-runtime-separation.md). Current documentation now assigns the application backend and launchers to `runtime/`, UI to `dashboard/`, and Studio JavaScript evaluations to `tests/dashboard/`; `llm-wiki-loop` retains only reusable gates through `runtime/wiki_loop_adapter.py`. This record is documentation-only and **not verified yet**. Earlier test counts, fingerprints, commands, and skill-relative paths remain historical observations of the previous layout; verification belongs in the new migration evidence record.

- 2026-09-06: Recorded the user-approved Studio ownership migration in [ADR-0004](../../docs/adr/ADR-0004-studio-runtime-separation.md). Current documentation assigns the application backend and launchers to `runtime/`, UI to `dashboard/`, and Studio JavaScript evaluations to `tests/dashboard/`; `llm-wiki-loop` retains only reusable gates through `runtime/wiki_loop_adapter.py`. This record is documentation-only and **not verified yet**. Earlier test counts, fingerprints, commands, and skill-relative paths remain historical observations of the previous layout; verification belongs in the new migration evidence record.

- 2026-09-06: [ADR-0004](../../docs/adr/ADR-0004-studio-runtime-separation.md)의 소유권 분리를 구현·검증했다. 앱은 `runtime/`·`dashboard/`, JS 검사는 `tests/dashboard/`, 게이트는 독립 루프 스킬에 남는다. Python 402·JavaScript 134 검사와 임시 설치본의 독립 loop CLI, 실제 루트 실행기·브라우저를 확인했다. 게이트 구현 4개·사용자 위키 24개 파일과 대화 2개를 보존했다. 핵심 교훈은 “게이트 호출”과 “앱 소유권”을 혼동하지 않는 것이다. 세부 범위는 [검증 기록](../../docs/evidence/2026-09-06-studio-runtime-separation.md)을 따른다.

- 2026-09-07: 위키 연결과 읽기 전용 질문에 실제 단계·파일·건수·최근 활동을 표시했다. 연결은 취소 가능한 백그라운드 준비 후 전환하며, 취소된 요청의 지연 재전송을 차단한다. 화면 계산과 대기열 검증을 앱 잠금 밖으로 옮기고 리포트 색인·공유 해시·변경 감지 캐시로 반복 읽기를 줄였다. 완료 판정은 기존 게이트를 따른다. [사용 안내](../../dashboard/README.md#연결과-응답-진행-확인).

- 2026-09-07: 현재 워크스페이스의 [설정 초기화](../../dashboard/README.md#설정-초기화)를 추가했다. 범위 확인 후 감시·자동 실행·경로와 화면 선택만 기본값으로 되돌린다. 기존 설정 저장·잠금 경계를 재사용하며 위키·대화·작업·Pi 인증은 유지한다. 잘못된 대상과 인증 없는 요청의 거절, 대기열 보존·재로드, 실패 시 화면 선택 유지에 대한 회귀 검사를 추가했다.

- 2026-09-07: `wiki_read`의 반복 전체 조회·무관한 raw 해시 재계산과 15초 클라이언트 단독 중단을 수정했다. 서버 30초 제한·연결 종료 감지·늦은 읽기 롤백과 문서 HTTP 잠금 분리를 추가했다. 위키 연결에서 Studio 전용 SQLite FTS를 준비하고 검색 변경분을 갱신한다. 기존 위키 인덱스·인증 게이트는 유지한다. [운영 안내](../../dashboard/README.md#sqlite-채팅-검색과-읽기-오류).

- 2026-09-07: 네 가지 스냅샷 최적화 제안을 코드와 대조했다. 기존 stat 재사용·잠금 밖 계산/원자 교체·coverage 색인에 더해, run JSON 및 의존성 전체를 포함하는 상태 메모이제이션·그래프 재사용·배치 소속 색인을 추가했다. run stat 단독 캐시는 위키 변경을 놓치므로 사용하지 않는다. warehouse 파일과 동일 inode 사이의 내부 symlink 전환도 무효화하며, 정확한 독립 게이트와 coverage 검증은 유지한다.

- 2026-09-07: re0/re0-loop 분석으로 [성능 검토](../../docs/evidence/2026-09-07-snapshot-memoization.md)를 현재 비용·반례·다음 판정 기준 중심으로 재작성했다. 실제 HTTP에서 지문 정렬/직렬화 실험은 연결 중앙값 5.3466→1.1972초와 결과 동등성을 보였으나 운영 코드에는 적용하지 않았다. 목록의 전체 본문 읽기, JSON/상태 공유 캐시의 용량 경계, 검색 전 갱신 비용과 전체 state 전송을 분리했다. 다음은 기존 모듈 내 지문 계산 최적화이며, 검색 누락을 만들 수 있는 무검증 장기 캐시는 채택하지 않는다.

- 2026-09-07: Windows의 반복 갱신 안내를 조사해 warehouse가 없는 볼트에서도 마지막 glob 패턴을 표시하며 실제 재계산 없이 이전 결과 배너가 뜨는 경로를 재현했다. 파일 확인/실제 재계산 단계를 분리하고, 정상 확인 중 화면 여백 변화와 배너를 없앴다. 실제 stat 파일·건수를 표시하며 실패·정체·중단은 구분한다. 느린 파일 확인을 주입한 실제 브라우저에서 확인했고 Windows 디스크 성능 자체는 원격 검증하지 않았다.

- 2026-09-07: `--native-pi` 선택형 지속 세션을 추가했다. Pi가 도구·문맥·세션을 소유하고 Studio는 표시와 요청 연결을 맡는다. 턴 완료와 프로세스 종료를 분리하며 살아 있는 세션은 기존 쓰기 잠금을 유지한다. 실제 로컬 세 턴에서 읽기·문맥 회상·파일 쓰기를 확인했다. 이전 턴 정리와 취소된 시작의 실패 경로를 회귀 검사로 남겼다. [운영·저장 안내](../../dashboard/README.md#pi-기본-세션-사용하기--실험). Windows 동등성 및 기본 전환은 미검증이다.

- 2026-09-07: 초보자가 실행 옵션을 알아야 했던 Pi 모드 진입을 대화 화면의 **대화 방식 설정**으로 옮겼다. 일반 더블클릭 실행에서도 위키 읽기/Pi 기본 대화를 선택하며 새 대화와 브라우저 기록에 선택을 유지한다. 선택만으로 모델을 실행하지 않고, 읽기 방식으로 돌아가면 열린 Pi 세션을 닫는다. 기존 쓰기·세션·인증 경계는 유지한다. [사용 안내](../../dashboard/README.md#pi-기본-세션-사용하기--실험).

- 2026-09-07: Pi 기본 대화의 읽기 기록과 명시적 출처 링크를 기존 참고문헌·그래프에 연결했다. 현재 Pi 가지의 성공한 read 발췌를 현재 파일과 대조하며 이전 턴·재개 기록도 활용한다. 전체 버전·의미 검증과 구분한다. 읽은 문서는 옅게, 인용 문서·이름은 맨 앞에 표시한다. 채팅 행 배치와 비활성 저장 영역 겹침을 수정하고, 마크다운 표와 SQLite·ONNX 준비 상태 색을 보강했다. [인용 안내](../../dashboard/README.md#pi-대화의-참고문헌과-그래프).

- 2026-09-07: 각 답변에 복사를 추가했다. 마크다운 표·링크를 유지하고 번호 출처의 경로를 보완하며 도구·상태 UI는 제외한다. 클립보드 접근이 거부되면 원문 선택 창을 제공한다. [사용 안내](../../dashboard/README.md).

- 2026-09-07: 사용자 요청으로 Pi 사용 가능한 작업용 위키의 새 대화 기본값을 Pi 기본 대화로 바꿨다. 기존 대화와 명시적 위키 읽기 선택은 유지하며 프로젝트 문서는 읽기 모드를 사용한다. Windows 동등성 검증 여부와 기본값 선택은 별개로 기록한다.

- 2026-12-15: Repo Docs Batch A에서 기존 파일을 보존하는 스캐폴드, AST 기반 구현 심볼 검사, Node·Rust 등록 엔트리포인트 검사, Python 리터럴 검색과 네이티브 검색의 동작 일치, 표준 ADR 집계와 빌드 디렉터리 제외를 추가했다. Batch B에서 스킬 경로 표기를 `<SKILL_DIR>`로 통일하고 문서 권위·완료 게이트·부트스트랩 및 검색 평가 3종과 설치 검사를 추가했다. 변경 목록과 완료 검증 범위는 [영향 요약](../../docs/IMPACT_SUMMARY.md)에 기록했다. [현재 상태](../../docs/CURRENT_STATE.md), [스킬 통합](../../docs/SKILLS_INTEGRATION.md), [모듈 맵](../../docs/repo-map/MODULES.md).

- 2026-12-15 — Repo Docs Batch C에서 [AGENTS 템플릿](../../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md)을 줄이고 프로젝트 테스트·린트·벤치마크를 문서 검증과 함께 배치했다. 백분율 상한 버그를 Fast path로 검증하는 Eval 13과 코드·테스트를 기준으로 오래된 설정값을 정정하는 Eval 14를 추가했다. 표준 ADR은 `docs/adr/` 디렉터리가 있을 때 집계한다. [평가 목록](../../.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json), [현재 상태](../../docs/CURRENT_STATE.md), [영향 요약](../../docs/IMPACT_SUMMARY.md).

- 2026-12-15 — Repo Docs 영수증 검증을 읽기 전용으로 전환하고, 하네스 설정·타임아웃·출력 마스킹과 파일 경계를 강화했다. 진입점 및 Markdown 링크 드리프트, ADR 상태 필터, SQLite 조회, 설치 롤백의 회귀 검사를 보강했다. 작업 전 읽기 경로는 `AGENTS.md` → [문서 포털](../../docs/README.md) → [현재 상태](../../docs/CURRENT_STATE.md) → [저장소 맵](../../docs/repo-map/README.md) → [메모리 인덱스](index.md)였다. [변경 및 검증 범위](../../docs/IMPACT_SUMMARY.md).

- 2026-12-16 — macOS 위키 실행기가 PATH에서 지원 버전을 찾지 못하면 Homebrew보다 먼저 `~/.local/bin/python3`를 확인하도록 했다. [실행 안내](../../dashboard/README.md#더블클릭으로-실행).
