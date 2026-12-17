---
status: completed
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Studio v2 LangGraph 1.x 통합 에이전틱 리서치 엔진 마스터 플랜

## 1. 비전 및 배경

Studio v2는 `d2fdba7`에서 `WikiChatGraph`에 1차 적응형 재검색(`auto`/`deep`, `plan_followup`)을 도입했으나, 현재 설치된 LangGraph 1.x의 핵심 프리미티브(`Send`, `Command`, `interrupt()`, `BaseCheckpointSaver`/`StateSnapshot`, `CachePolicy`)와 최신 로컬 GraphRAG/Agentic RAG 알고리즘(HippoRAG 2, LightRAG, open_deep_research, STORM, Self-RAG)의 일부만 활용하고 있다.

본 마스터 플랜은 사내 LLM 게이트웨이 제약(**50 RPM / 500k TPM, Function Calling 미지원 모델 포함**)과 Studio v2의 **원본 `ReadReceipt` 인용 진실 계약·Strict CSP·로컬 우선 원칙**을 100% 유지하면서, 다음 4가지 능력을 **단일 4-Lane LangGraph 1.x 아키텍처**로 통합한다.

1. **LLM 호출 0회 Multi-Hop 그래프 검색 (HippoRAG 2 이분 그래프 PPR + LightRAG Dual-Level)**: 문서↔식별자/이메일 스레드 이분 그래프 Personalized PageRank로 LLM 호출 없이 다중 홉 연관 문서를 1라운드부터 포착한다(상위 3건 산출, 최대 2건 브리지 채택).
2. **로컬 정밀 수사 도구함 (Micro-Toolbelt 5종 + 인젝션-세이프 `EvidenceNotebook`)**: `filter_meta`(날짜·발신자·폴더·도메인), `grep_literal`(v1 리터럴 전용·ReDoS 원천 차단), `peek_outline`, `read_lines`(단일 스냅샷 원본 `ReadReceipt`), `traverse_links`를 순수 JSON 프로토콜로 실행하고, 서버 발급 문서 ID·검증된 식별자·날짜·수치·고정 슬롯 상태만 플래너에 전달한다.
3. **대량 이메일·문서 병렬 집계 및 종합 브리핑 (LangGraph `Send` API Map-Reduce + STORM)**: *"이번 달 위클리 메일 전체 요약"*, *"종합 브리핑 작성"* 같은 집계·브리핑 의도 질문을 LangGraph `Send` 동적 팬아웃 워커(최대 40문서, 동시성 3 상한, 기존 공유 페이서·프롬프트 캐시 재사용)로 병렬 추출해 시계열 타임라인·비교표로 통합한다.
4. **네이티브 HITL 범위 확인 및 원클릭 이어 파기 (LangGraph `interrupt()` + `Command(resume=...)` + Stateful Drill-Down)**: 모호한 대량 집계(>15건) 전 범위 확인 카드를 제공하고, 서버가 저장한 `optionId`로만 `POST /api/v2/chat/resume` 재개한다. 답변 완료 후에는 서버가 저장한 `drillDownId`와 `continueFromRunId`로 기존 `ReadReceipt`(`sha256`·`excerptSha256` 재검증)를 승계해 즉시 다음 홉을 이어 판다.

## 2. 핵심 설계 원칙 및 불변 조건

1. **Fast Path 무지연 보존**: `search_mode="fast"`(Python 기본값) 및 1차 근거가 충분한 단순 `auto` 질문은 기존 5노드(`classify_query → hybrid_retrieve → read_and_expand → synthesize_answer → verify_citations`)와 LLM 1회 호출 계약을 100% 유지한다.
2. **원본 `ReadReceipt` 진실 계약 불변**: `read_lines`, `map_worker`, `drill_down`을 포함한 모든 경로에서 합성 `ReadReceipt`를 금지한다. 모든 인용은 이번 턴(또는 `sha256` 재검증된 승계 스냅샷)에서 실제 열린 원본 `ReadReceipt`와 `CitationIndex`(`quote_not_found` 포함)를 통과해야 한다.
3. **스코프 격리 및 프롬프트 인젝션 방어**:
   - 모든 Lane은 공통 진입점(`_prepare_scoped_turn`)에서 레거시 Outlook 대상 분류와 이력 필터를 적용한 `scoped_inv`를 생성하고, 모든 도구·PPR 앵커/엣지·배치·재개·Drill-Down은 `read_document` 호출 전 정규 경로의 `scoped_inv` 멤버십을 강제한다.
   - `plan_followup`과 `EvidenceNotebook`에는 문서 본문 자유 텍스트를 넣지 않고 서버 발급 문서 ID(`doc_1`..), 고정 enum 슬롯, 검증된 식별자·날짜·수치만 전달한다.
   - `grep_literal`은 v1에서 리터럴 부분 문자열 전용으로 고정하고 파일 수(≤400)·파일당 바이트·총 스캔 바이트(≤16 MiB) 상한을 적용해 ReDoS를 원천 차단한다.
4. **사내 API 50 RPM / 500k TPM 친화성**:
   - LATS(MCTS), 무제한 ReAct, 외부 GraphDB(Neo4j 등)는 배제한다.
   - `Send` 병렬 워커는 최대 10배치(배치당 4문서, 총 40문서 상한)·동시 실행 3워커 상한으로 [llm.py](../../studio/core/llm.py)의 공유 45 RPM / 450k TPM 페이서와 워크스페이스 프롬프트 캐시 키를 그대로 공유한다.
   - `interrupt()`는 브라우저 명시 요청(`allowInterrupt=True`)에서만 활성화해 기존 동기/자동화 호출이 멈추지 않도록 한다.
5. **Strict CSP & 스킬 경계**:
   - `studio/web/*`에서 `innerHTML`/`outerHTML`/`.style.`/`setAttribute("style", ...)`를 전면 금지한다(진행 바는 네이티브 `<progress>` 사용).
   - `.agents/skills/*`는 수정하지 않는다.

## 3. 통합 4-Lane LangGraph 1.x 토폴로지

```text
START (run_stream / resume_stream 진입 라우팅)
  ├─ [Lane 1: fast]
  │    classify_query → hybrid_retrieve → read_and_expand → synthesize_answer → verify_citations → END
  │
  ├─ [Lane 2: investigate (auto/deep)]
  │    classify_query → hybrid_retrieve (+ Bipartite PPR + filter_meta 힌트)
  │      → read_and_expand (+ EvidenceNotebook 단서·충돌·체크리스트 갱신)
  │      → [route_after_read]
  │          ├─ plan_followup (JSON: queries + readTargets + tools[5종], docId 전용 경계)
  │          │    → execute_tools (Command 분기, 로컬 도구 실행 + read_lines ReadReceipt 적재)
  │          │    → hybrid_retrieve / read_and_expand (round += 1, max 3)
  │          └─ synthesize_answer (+ 시점/수치 충돌 안내) → verify_citations → END
  │
  ├─ [Lane 3: map_reduce (aggregate / briefing, LangGraph Send 서브그래프)]
  │    prepare_batches (적격성·주제 검색 우선 선별, 최대 40문서)
  │      → clarify_scope (조건부 interrupt(): 모호한 대량 >15건 & allowInterrupt=True)
  │          (UI 선택 → POST /api/v2/chat/resume → Command(resume={interrupt_id: option}))
  │      → fan_out_map (LangGraph Send("map_worker", batch) 동적 팬아웃, max 10배치, 동시성 3)
  │      → reduce_synthesize (시계열 타임라인·비교표·STORM 섹션 통합)
  │      → verify_citations → END
  │
  └─ [Lane 4: drill_down (Stateful Continuation)]
       restore_drill_down_context (continueFromRunId + 서버 저장 drillDownId, ReadReceipt sha256/excerptSha256 재검증)
         → hybrid_retrieve / read_and_expand → synthesize_answer → verify_citations → END
```

## 4. 병렬 구현 워크스트림 분할 (Zero-Conflict Ownership)

상세 계약은 [상세 구현 설계 문서](2026-12-17-studio-v2-langgraph-agentic-engine-design.md)에 정의하며, 3개 독립 워크스트림으로 병렬 구현한 뒤 통합·검증한다.

| 워크스트림 | 소유 파일 (Exclusive Ownership) | 핵심 산출물 |
|---|---|---|
| **W1: 로컬 수사 엔진 & 이분 그래프 PPR** | `studio/core/chat_tools.py` (신규), `studio/core/sleek_ranking.py`, `tests/test_studio_v2_chat_tools_and_ppr.py` (신규) | Frontmatter 메타 캐시, Micro-Toolbelt 5종(`filter_meta`/`grep_literal` 리터럴 전용/`peek_outline`/단일 스냅샷 `read_lines`/`traverse_links`), HippoRAG-2 이분 그래프 PPR, 인젝션-세이프 `EvidenceNotebook` 추출·충돌·체크리스트·Drill-Down 생성 |
| **W2: LangGraph 1.x 4-Lane 그래프 엔진 & SQLite 체크포인터 수정** | `studio/core/checkpoint.py`, `studio/graphs/chat_agent_lanes.py` (신규), `studio/graphs/chat_graph.py`, `studio/graphs/state.py`, `tests/test_studio_v2_agentic_lanes.py` (신규) | `StudioSqliteSaver` pending write(`WRITES_IDX_MAP`) 수정, 공통 `_prepare_scoped_turn`, `Command` 라우팅(중복 정적 엣지 제거), Lane 2 도구 실행·노트북 루프, Lane 3 LangGraph `Send` Map-Reduce 서브그래프 및 `interrupt()` 게이트(JSON 직렬화 전용 체크포인트 + `updates`/`custom` 스트림), Lane 4 `continueFromRunId` + `drillDownId` 스냅샷 승계, `resume_stream()` |
| **W3: HTTP API, SQLite 저장소, Strict-CSP UI** | `studio/api/routes_graphs.py`, `studio/api/server.py`, `studio/core/store.py`, `studio/web/chat.js`, `studio/web/styles.css`, `studio/web/app.js`, `tests/test_studio_v2_agentic_ui_and_api.py` (신규) | 락 하 `interrupted → resuming` 상태 전이 + `POST /api/v2/chat/resume`(`optionId` 전용) + `allowInterrupt`/`continueFromRunId`/`drillDownId` 계약, `_usage_summary` 새 필드 정제, 도구 타임라인·노트북 체크리스트·`<progress>` 병렬 진행 바·인라인 `interrupt()` 확인 카드(정상 EOF 처리)·원클릭 Drill-Down 칩 UI |

## 5. 통합 검증 및 완료 기준 (Definition of Done)

1. **설계 리뷰**: Codex(`gpt-6.2-sol`, `high`)로 마스터 플랜·상세 설계 사전 검토 후 보완.
2. **병렬 구현 및 통합**: W1 → (W2, W3 병렬 또는 W1/W2/W3 계약 기반 병렬) 구현 후 메인 브랜치 통합.
3. **이중 리뷰**: `paperthin:sip` 읽기 전용 감사 + Antigravity 독립 종합 코드 리뷰 후 High/Medium 전량 패치.
4. **자동·실브라우저 검증**:
   - 신규 테스트 3종 + `test_studio*.py` 전체 + `test_outlook_to_markdown.py` 통과
   - 실제 헤드리스 Chromium(`1440×900` & `390×844`)에서 Lane 2(도구·노트북 체크리스트), Lane 3(`interrupt()` 카드 → 클릭 재개 → `Send` Map-Reduce 진행 바), Lane 4(Drill-Down 칩 클릭 → 이어 파기), 대화 재열기, 가로 넘침 `0px`, 콘솔/CSP 오류 `0건` 확인
   - `studio/web/*.js` 파일별 `node --check`, `ruff check`, `python3 scripts/manage_skills.py check`, `git diff --check`, Repo Docs 전체 게이트(`errors: 0, warnings: 0`) 통과
5. **문서 동기화 및 배포**: 계획 문서 `completed` 갱신, `docs/CURRENT_STATE.md`·`docs/FEATURES.md`·`docs/IMPACT_SUMMARY.md`·`docs/repo-map/*`·`studio/README.md`·`wiki/_meta/log.md` 동기화 후 커밋·푸시.

## 6. 구현 및 검증 결과 (2026-12-17 완료)

- **병렬 구현 및 감사**: W1(`chat_tools.py`·`sleek_ranking.py`)·W3(`store.py`·`chat.js`·`styles.css`)·W2(`checkpoint.py`·`chat_agent_lanes.py`·`chat_graph.py`·`state.py`·`routes_graphs.py`·`server.py`) 구현 후 `paperthin:sip` 읽기 전용 감사 및 독립 코드 리뷰의 High 4건·Medium 8건·Low 3건을 모두 패치했다.
- **자동 테스트**: 집중 테스트 120건 통과, Studio 전체 588건 중 587건 통과(Windows 전용 1건 건너뜀), 저장소 전체 1,210건 중 1,207건 통과(3건 건너뜀), `studio/web/*.js` 13개 구문 검사·Ruff·스킬 검증·`git diff --check`·Repo Docs 최종 게이트(오류 0·경고 0) 통과.
- **실제 헤드리스 Chromium(`1440×900` 및 `390×844`)**: Lane 2(도구 칩·체크리스트·시점/수치 충돌 배지), Lane 4(Drill-Down 칩 클릭 이어 파기·실시간 읽은 문서 3건), Lane 3(18건 위클리 `interrupt()` 확인 카드 → 클릭 재개 → `Send` `<progress>` 병렬 집계·실시간 읽은 문서 9건), 가로 넘침 `0px`, 콘솔 오류 `0건`, CSP 위반 `0건` 확인.
- **미검증 범위**: 실제 사내 LLM 게이트웨이 엔드포인트에서의 병렬 배치 응답 지연·비용과 실제 Windows Classic Outlook 환경은 현장 확인이 남아 있다.
