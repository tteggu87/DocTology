---
status: completed
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Studio v2 문서 대화 적응형 재검색 및 심층 탐색(Bounded ReAct) 설계 계획

## 배경 및 목표

변경 전 Studio v2의 문서 대화 파이프라인([`WikiChatGraph`](../../studio/graphs/chat_graph.py))은 5개 노드가 직선으로만 연결된 고정 DAG(`classify_query → hybrid_retrieve → read_and_expand → synthesize_answer → verify_citations`)였다. LangGraph의 `add_conditional_edges`를 통한 재검색·확장 분기가 없어 다음 실사용 한계가 있었다.

1. **근거 부족 시 즉시 보류**: 1차 검색 후 `assess_evidence()`가 `insufficient` 또는 `uncertain`을 판정해도 쿼리 재작성·확장 없이 바로 보류한다.
2. **복합·다중 홉 질문 취약**: 두 주제를 비교하거나 시점이 다른 이메일과 위키를 교차 확인하는 질문을 단일 쿼리 1회로만 검색한다.
3. **어휘 불일치(특히 ONNX OFF 시)**: 질문 용어와 문서 용어가 다를 때(한글↔영문, 약어↔정식명, 별칭) LLM이 확장 키워드로 2차 검색을 수행하지 못한다.
4. **긴 문서 내 다른 구간 재열기 불가**: 1차 발췌문에 다른 섹션·표·연결 문서가 언급되어도 LLM이 포커스 키워드를 바꿔 추가 읽기할 수 없다.

본 설계는 **사내 게이트웨이 제약(50 RPM / 500k TPM, Function Calling 미지원 모델 포함)과 진실 계약(실제 읽은 원본 발췌문만 인용 검증)**을 지키면서, `WikiChatGraph`를 **적응형 재검색 + 선택형 심층 탐색(Bounded ReAct) LangGraph 루프**로 업그레이드한다.

## 설계 원칙 및 불변 조건

1. **Fast Path 무지연 및 5-노드 계약 보존**:
   - `fast` 모드 또는 `auto` 모드에서 1차 근거가 충분한 경우, `plan_followup` 노드에 진입하지 않아 추가 LLM 호출이 **0회**이고 SSE 노드 시퀀스가 기존 5노드(`classify_query → hybrid_retrieve → read_and_expand → synthesize_answer → verify_citations`)와 동일하다.
   - `WikiChatGraph.run_stream()`의 Python 기본 인자는 `search_mode="fast"`로 두어 기존 단일 패스 단위 테스트·decoy 모델 미호출 테스트·복구 테스트 계약을 100% 유지한다.
   - Studio 웹 UI 및 `POST /api/v2/chat/stream`은 기본값 `searchMode="auto"`(적응형 재검색)를 사용하며, UI에서 `자동 (auto)` / `빠른 (fast)` / `심층 (deep)`을 언제든 전환할 수 있다.
2. **다중 구간 원본 `ReadReceipt` 진실 계약**:
   - **합성 `ReadReceipt`를 만들지 않는다.** 경로별로 원본 `ReadReceipt` 리스트(`excerpts_by_path: dict[str, list[ReadReceipt]]`)를 보관하고, `state.read_receipts`에는 구간별 `receipt.to_pointer_dict()`를 기록한다.
   - 라운드 사이에 같은 파일의 `sha256`가 변경되면 이전 해시의 `ReadReceipt`를 제거하고 최신 해시 구간만 유지한다.
   - `CitationIndex` 및 `verify_citations`는 문서별 `[S1]` 최초 등장 순서를 유지하면서, 해당 경로의 모든 유효한 원본 `ReadReceipt` 중 매칭되는 구간 안에서 앵커·헤딩·줄 범위·표·인용문을 검증하고 매칭된 원본 구간의 `offset`/`length`/`excerpt_sha256`을 기록한다.
   - `state.to_record()`는 여전히 본문 전문을 저장하지 않는 포인터 중심 계약을 유지한다(`read_receipts`는 포인터, `verified_citations`는 기존과 동일한 짧은 검증 인용문).
3. **스코프 격리 및 프롬프트 인젝션 방어**:
   - 턴당 하나의 `scoped_inv`를 유지(`ctx.pop("inventory")` 제거)하며, 모든 검색·위키링크·`readTargets` 경로는 읽기 직전까지 `path in scoped_inv`로 엄격히 검증한다.
   - `plan_followup` 프롬프트에는 **원본 메일/문서 본문 자유 텍스트를 넣지 않고**, 구조화된 안전 메타데이터(원 질문, 이미 시도한 검색어, `evidenceCheck` 상태/사유/`missingIdentifiers`, 읽은 문서의 `path`/`title`/`truncated`/헤딩 목록/스코프 내 미열람 `[[위키링크]]`, 스코프 내 미열람 후보 경로·제목 최대 10개)만 전달한다.
4. **어휘 불일치 재검색과 엄격한 근거 판정의 공존**:
   - `assess_evidence(query, excerpts, ..., expanded_queries=None)`에서 원 질문의 `missingIdentifiers`(명시적 코드·버전·플래그)는 **확장 쿼리로 절대 우회하지 않는다.**
   - 오직 `no_overlap` 판정일 때만, 2라운드 이상에서 실제 채택된 `expanded_queries`의 용어가 **2라운드 이후 새로 확보한 발췌문(`expanded_excerpts`)**에 겹치는지 확인해 겹치면 `insufficient (no_overlap)` 대신 **`uncertain (expanded_match)`**로 승격해 주의 문구·인용 강제와 함께 답변 생성을 허용한다. (1라운드 미끼 발췌문에만 있는 용어나 신규 발췌문 0건 상태로는 승격하지 않는다.)
   - 직접 인용문(`"..."`/`“...”`/`「...」`)이 포함된 답변 주장은 지정된 앵커·발췌 구간 본문에 실제로 존재해야 검증되며, 부재 시 `quote_not_found`로 인용에서 제외한다.
5. **사내 게이트웨이 호환성, 취소 및 장애 격리**:
   - Function Calling(`tools`) 대신 순수 JSON 구조화 출력으로 후속 계획을 생성한다.
   - 계획 호출은 `temperature=0.0`, `max_tokens=1024`, 지원 시 경량/끈 추론 레벨(`_light_reasoning`)을 적용하고(400/422 추론 파라미터 거부 시 `reasoning_effort=""`로 1회 재시도), 계획 중 대기 이벤트는 `phase: "planning_followup"`으로 구분해 답변 `ttftMs`에 섞이지 않게 한다.
   - 계획 호출 실패(HTTP/429/JSON 파싱 오류) 시 전체 답변을 실패시키지 않고 이미 확보한 발췌문으로 `synthesize_answer`에 안전 폴백한다. 사용자 취소(`cancel_event`)는 계획 호출 전후와 속도 제한 대기·재시도 루프에서 즉시 검사하며(`CancelledError`/`LLMCancelledError`), 진행 중인 단일 동기 HTTP 응답은 완료 직후 또는 연결 종료 시 중단된다.
6. **Strict CSP & 스킬 경계**:
   - `studio/web/*`은 Strict CSP(`innerHTML`/`outerHTML`/`.style.`/`setAttribute("style", ...)` 금지)를 준수한다.
   - `.agents/skills/*`는 수정하지 않는다.

## 상세 아키텍처 설계

### 1. 탐색 모드 (`searchMode`) 및 라운드·예산 정책

| `searchMode` | 역할 | 최대 추가 계획 라운드 | 예산 (`max_calls` / `max_docs` / `max_chars`) | 분기 조건 |
|---|---|---|---|---|
| `fast` | 기존 1-pass 직선 검색 (`WikiChatGraph` Python 기본값) | 0 (총 1라운드) | `16 / 8 / 48,000` | 분기 없음 (즉시 `synthesize_answer`) |
| `auto` | 적응형 재검색 (Adaptive CRAG, 웹/API 기본값) | 최대 1 (총 2라운드) | `20 / 10 / 56,000` | 1차 후 근거가 `insufficient`/`uncertain`이거나 비교 질문(`_COMPARE_QUERY`)에서 고유 읽은 문서가 2건 미만이거나 `missingEntities`가 있고, 미열람 문서 또는 잘린 문서가 남아 있을 때만 `plan_followup` 진입 |
| `deep` | 심층 탐색 (Bounded ReAct) | 최대 2 (총 3라운드) | `26 / 12 / 64,000` | 1차 후 예산과 미열람/잘린 문서가 남아 있으면 `plan_followup`에서 LLM이 `search` vs `answer` 능동 결정 |

### 2. LangGraph 상태 및 조건부 엣지 토폴로지 (`studio/graphs/chat_graph.py`)

```text
START
  → classify_query
  → hybrid_retrieve (round = 1..max_rounds)
  → read_and_expand (round = 1..max_rounds)
      ├─ [route_after_read == "synthesize_answer"] ────────────────→ synthesize_answer → verify_citations → END
      └─ [route_after_read == "plan_followup"] → plan_followup
            ├─ [route_after_plan == "hybrid_retrieve"] ────────────→ hybrid_retrieve (round += 1)
            └─ [route_after_plan == "synthesize_answer"] ──────────→ synthesize_answer → verify_citations → END
```

#### 노드 및 라우터 세부 계약
1. **`classify_query`**:
   - 의도 분류(`overview` / `source_check` / `lookup`) + `search_mode` 검증(`fast` | `auto` | `deep`) + 모드별 `ChatBudget` 설정.
   - `ctx`에 `round=1`, `max_rounds` (`1`/`2`/`3`), `active_queries=[state.query]`, `tried_queries={norm(state.query)}`, `expanded_queries=[]`, `excerpts_by_path={}`, `read_focus_by_path={}`, `pending_read_targets=[]`, `seen_paths=set()` 초기화.
2. **`hybrid_retrieve`**:
   - 턴 최초 1회만 `full_inv` / `scoped_inv`를 생성해 `ctx["inventory"]`에 유지(2라운드+에서는 재사용, `inventory_ms` 중복 계상 안 함).
   - 라운드 1: 기존과 동일하게 `state.query`로 검색(개요 시드·이전 인용 힌트 포함).
   - 라운드 2+: `ctx["active_queries"]` (최대 3개) 각각에 대해 `self.retrieval.search(q, limit=6, scope=ret_scope, inventory=inv)` 실행. 각 호출마다 `state.budget.used_calls += 1`(단, 후속 읽기를 위해 최소 2회 호출 여유가 남았을 때만 추가 쿼리 실행). 발견된 신규 후보에 해당 검색어 `q`를 `ctx["read_focus_by_path"][path] = q`로 연결!
   - `ctx["pending_read_targets"]`로 LLM이 직접 지정한 `{path, focus}`도 `path in inv` 검증 후 이번 라운드 읽기 큐에 포함(포커스 기록).
   - `timings.nodes["hybrid_retrieve"]`는 라운드 합산(`+= ms`), `channels`도 `durationMs`/`hits` 누적. `node_start`/`node_end`/`tool_call` 이벤트에 `round`와 `queries` 포함.
3. **`read_and_expand`**:
   - 이번 라운드의 신규 후보 + 직접 지정 `pending_read_targets`를 읽는다.
   - 예산 관리:
     - `used_docs`: 고유 문서 수(`len(ctx["excerpts_by_path"])`). 이미 읽은 문서의 다른 구간 재열기는 `used_docs`를 늘리지 않고 `used_calls`와 `used_chars`만 소비!
     - `used_calls >= max_calls` 또는 `used_chars >= max_chars` 시 중단.
     - 신규 문서는 `used_docs >= max_docs`이면 건너뛰되, 이미 열린 잘린 문서의 명시적 재열기(`focus` 지정)는 남은 문자/호출 예산 안에서 허용.
   - `focus_query`는 `ctx["read_focus_by_path"].get(rel) or state.query`를 전달해 재검색/섹션 지정 의도에 맞는 윈도를 실제로 연다.
   - 반환된 `ReadReceipt` 처리:
     - `rel`의 기존 리스트에서 `r.sha256 != receipt.sha256`인 구 해시 항목은 제거(파일 변경 시 정합성 유지).
     - 동일 `excerpt_sha256`가 이미 있으면 중복 추가 생략.
     - 새 구간이면 `ctx["excerpts_by_path"].setdefault(rel, []).append(receipt)` 및 `state.read_receipts.append(receipt.to_pointer_dict())`.
   - `timings.nodes["read_and_expand"]`는 라운드 합산(`+= ms`), `read_document` 이벤트에 `round`, `reRead: bool`, `focus`(선택) 포함.
4. **조건부 라우터 `_route_after_read`**:
   - 최신 `excerpts_by_path`로 `assess_evidence(state.query, excerpts_by_path, history=history, intent=state.intent, expanded_queries=ctx["expanded_queries"])` 실행 후 `ctx["latest_evidence_check"]`와 `state.retrieval_usage["evidenceCheck"]`에 저장(이 결과를 `synthesize_answer`가 그대로 재사용).
   - 중단 조건(`"synthesize_answer"`):
     - `search_mode == "fast"` 또는 `scoped_empty` 또는 `round >= max_rounds`
     - 예산 여유 부족(`used_calls >= max_calls - 1` 또는 `used_chars >= max_chars - 1200`)
     - 읽지 않은 `inv` 문서가 0개이고 재열기 가능한 잘린(`truncated`) 문서도 0개
   - 진입 조건(`"plan_followup"`):
     - `search_mode == "deep"`: 위 중단 조건에 걸리지 않으면 진입(LLM이 `answer` vs `search` 능동 결정).
     - `search_mode == "auto"`: `check["status"] in ("insufficient", "uncertain")`, 또는 `_COMPARE_QUERY.search(state.query)`이면서 고유 읽은 문서 < 2, 또는 이번 라운드의 `missingEntities`가 비어 있지 않을 때 진입. 그 외(`supported`)는 즉시 `"synthesize_answer"`(Fast Path!).
5. **`plan_followup`**:
   - 입력 메타데이터(본문 자유 텍스트 제외):
     - 원 질문 + (있을 경우) 직전 1턴 사용자 질문
     - `tried_queries`, `evidenceCheck` (`status`, `reason`, `missingIdentifiers`)
     - 이미 읽은 문서별 `{path, title, truncated, headings[:8], unreadLinks[:5]}` (`unreadLinks`는 `inv` 내부 미열람 경로만)
     - 미열람 후보/관련 `inv` 문서 목록 최대 10개(`path`, `title`만)
   - 요청 JSON 스키마:
     ```json
     {
       "action": "search" | "answer",
       "queries": ["확장 검색어 1", "확장 검색어 2"],
       "readTargets": [{"path": "wiki/foo.md", "focus": "열해석 표"}]
     }
     ```
   - 경량 호출: `temperature=0.0`, `max_tokens=1024`, `reasoning_effort=_light_planner_effort(...)`, `status_callback`에 `phase="planning_followup"` 태깅, 호출 전후 `self._check_cancel(cancel_event)`.
   - 방어적 검증:
     - `queries`: 최대 3개, 각 120자 이내, 정규화 기준 `tried_queries` 중복 제거.
     - `readTargets`: 최대 3개, 반드시 `path in inv` 검증, 이미 전문을 다 읽은(`not truncated`) 문서는 제외.
     - 유효한 `queries`·`readTargets`가 없거나 `action == "answer"`이면 `"synthesize_answer"`로 분기.
     - 예외(취소 제외) 또는 JSON 파싱 실패 시 경고만 남기고 `"synthesize_answer"`로 안전 폴백.
   - 성공적으로 `"hybrid_retrieve"`로 분기할 때 `ctx["round"] += 1`, `ctx["active_queries"] = valid_queries`, `ctx["expanded_queries"].extend(valid_queries)`, `ctx["pending_read_targets"] = valid_targets`, `state.retrieval_usage["searchRounds"] = ctx["round"]`, `state.retrieval_usage["followupQueries"] = list(ctx["expanded_queries"])[:12]`.
6. **`synthesize_answer` & `verify_citations`**:
   - `synthesize_answer`는 `ctx["latest_evidence_check"]`를 재사용한다(`expanded_match`로 승격된 `uncertain` 상태에는 기존 주의 문구 + "확장 검색어로 찾은 발췌문입니다. 원문과 질문의 일치 여부를 확인해 주세요." 안내 추가).
   - `_build_messages`는 `excerpts_by_path`의 각 경로에 고유 `[S1]`, `[S2]` 라벨을 최초 등장 순으로 부여하고, 동일 경로에 2개 이상 구간이 있으면 각 구간을 `\n--- (추가 발췌) ---\n`으로 구분해 전달한다.
   - `verify_citations`는 `CitationIndex`가 경로별 `list[ReadReceipt]` 전체를 검증하도록 확장해, 어느 한 유효 구간에서 매칭되면 해당 원본 `ReadReceipt`의 정확한 `offset`/`length`/`excerpt_sha256`으로 검증 인용을 생성한다.

### 3. API 및 SQLite 저장소 계약 (`studio/api/routes_graphs.py`, `studio/core/store.py`, `studio/graphs/state.py`)

- `POST /api/v2/chat/stream`:
  - 선택적 `searchMode`: `"auto"`(기본값) | `"fast"` | `"deep"` 검증(불일치 시 HTTP 400).
  - `graph.run_stream(..., search_mode=search_mode)` 전달.
- `studio/graphs/state.py`:
  - `ChatState`에 `search_mode: str = "fast"` 필드 추가 및 `to_record()` 포함.
- `studio/core/store.py` (`_usage_summary`):
  - `searchMode` (`"auto" | "fast" | "deep"`), `searchRounds` (`1..5` 저장소 상위 호환 상한; 런타임 상한은 3라운드), `followupQueries` (최대 12개, 각 120자 이내 문자열; 자유 형식 `reason`은 영구 저장 제외).
  - `timings.nodes` 허용 키에 `"plan_followup"` 추가.

### 4. 프론트엔드 UI 및 진행 카드 (`studio/web/index.html`, `studio/web/styles.css`, `studio/web/chat.js`, `studio/web/app.js`)

- **탐색 모드 선택기 (`#chat-search-mode-select`)**:
  - 프로젝트 모드에서 숨겨지는 `#chat-scope-bar` 바깥(`.model-control` 내부 `추론` 옆)에 배치: `자동`(기본) / `빠른` / `심층`, `localStorage` 키 `doctology.v2.chat.search-mode`.
- **`.chat-dag-trace` 다중 라운드 시각화 (`studio/web/chat.js`)**:
  - Fast Path에서는 기존 5단계 카드 그대로 유지.
  - `plan_followup` 이벤트 또는 `round > 1`이 발생하면:
    - 단계 목록에 `재검색 계획`(`plan_followup`) 노드와 라운드 배지(`2라운드` / `3라운드`)를 동적 표시.
    - 확장된 검색어 칩(`.chat-dag-followup-queries`)을 표시하고, `planning_followup` 대기 상태는 답변 `ttftMs`와 분리해 표시.
    - 대화 재열기 시 저장된 `searchMode`·`searchRounds`·`followupQueries`·`timings`를 동일 포맷으로 복원.
- **Strict CSP 준수**: `innerHTML`/`outerHTML`/`.style.`/`setAttribute("style", ...)` 전면 금지.

### 5. 검증 계획

- **신규 테스트 (`tests/test_studio_v2_adaptive_react_chat.py`)**:
  1. `fast` 모드 및 `auto` Fast Path(1차 근거 충분 시 LLM 호출 1회, 정확히 5노드 이벤트).
  2. 다중 문서 decoy(`AB-12 schedule`, `volcanic eruption`) + `fast` 모드 모델 미호출 보존 및 `auto` 모드에서도 누락 식별자(`AB-12`)는 확장 검색으로 우회 불가(`insufficient` 유지) 확인.
  3. 어휘 불일치 재검색 성공: 원 질문 `"패키징 휨"` → 문서 본문 `"요약: PKG Warpage 이슈 정리"`(한영 혼합) → 1차 `no_overlap` → `plan_followup`이 `["PKG Warpage"]` 제안 → 2차 읽기 성공 → `uncertain / expanded_match` 승격 + 답변 생성 + 검증된 인용 확인.
  4. 다중 구간 원본 `ReadReceipt` 검증: 긴 문서의 앞부분(1라운드)과 뒷부분(2라운드 `readTargets` 포커스 재열기)을 모두 읽었을 때 두 구간의 앵커·인용이 각각 원본 `offset`/`length`/`excerpt_sha256`으로 검증되고, 라운드 사이 파일 수정 시 구 해시 구간이 무효화됨을 확인.
  5. `deep` 모드 3라운드 상한·조기 `action: "answer"` 종료·`sourceScope` 밖 `readTargets` 차단(레거시 Outlook 포함)·깨진 JSON/HTTP 오류 안전 폴백·`cancel_event` 즉시 취소 확인.
  6. HTTP `POST /api/v2/chat/stream` `searchMode` 유효성(400/200) + SQLite 대화 재열기(`searchMode`, `searchRounds`, `followupQueries`, `timings.nodes.plan_followup`) 복원 확인.
  7. 프론트엔드 Node 테스트 + 실제 Chromium(1440×900 & 390×844)에서 모드 전환, 다중 라운드 `.chat-dag-trace` 표시, 가로 넘침 0px, CSP 위반 0건 확인.
- **전체 게이트**:
  - `.venv/bin/python -m unittest tests/test_studio_v2_adaptive_react_chat.py`
  - `.venv/bin/python -m unittest discover -s tests -p "test_studio*.py"`
  - `.venv/bin/python -m unittest tests/test_outlook_to_markdown.py`
  - `for f in studio/web/*.js; do node --check "$f" || exit 1; done`, `ruff check`, `python3 scripts/manage_skills.py check`, `git diff --check`
  - `.venv/bin/python -S .agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py gate --changed-files <list>` (오류 0 / 경고 0)

## 구현 및 검증 결과

- **핵심 구현 및 리뷰 보강**:
  - `WikiChatGraph` 조건부 재검색 루프(`plan_followup`, `fast`/`auto`/`deep`, 턴당 단일 `scoped_inv`, `tried_focus_by_path` 누적, 다중 라운드 `retrieval_usage` 메타 누적, 400/422 추론 파라미터 거부 시 `reasoning_effort=""` 1회 재시도), 다중 구간 `ReadReceipt` 및 직접 인용문 검증(`quote_not_found`), 2라운드+ 신규 발췌(`expanded_excerpts`) 기반 `expanded_match` 제한, 프론트엔드 `.chat-dag-mode` 배지 및 `재열람` 표시를 반영했다.
- **실행 검증**:
  - `tests/test_studio_v2_adaptive_react_chat.py`·`test_studio_v2_chat_dag_trace.py`·`test_studio_v2_evidence_check.py`·`test_studio_v2_citations.py` 61건 통과.
  - 실제 헤드리스 Chromium(`1440×900` 및 `390×844`)에서 `#chat-search-mode-select` 전환(`auto`→`deep`→`fast`), 2라운드 `plan_followup` + `재열람` + 검증 인용 2건, 사이드바 대화 재열기 시 저장된 모드(`심층`/`빠른`)·라운드·확장 검색어 복원, 가로 넘침 `0px`, 콘솔 오류 `0건`, CSP 위반 `0건`을 확인했다.
- **미검증 범위**: 실제 사내 LLM 게이트웨이 엔드포인트에서의 JSON 계획 응답 지연·비용과 실제 Windows Classic Outlook 연동은 현장 확인이 남아 있다.
