---
status: completed
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Studio v2 LangGraph 1.x 통합 에이전틱 리서치 엔진 상세 구현 설계

상위 문서: [마스터 플랜](2026-12-17-studio-v2-langgraph-agentic-engine-master-plan.md)

---

## 1. W1 상세 설계 — 로컬 수사 엔진 & HippoRAG-2 이분 그래프 PPR

### 1.1 신규 모듈: `studio/core/chat_tools.py`

모든 함수는 `UnifiedRetrieval` 및 턴 전용 `scoped_inv: DocumentInventory`를 인자로 받으며, `path in scoped_inv` 검사를 통과한 문서만 읽는다(읽기 전용, 디스크 쓰기 0).

#### A. Frontmatter 메타데이터 인덱스 (`DocumentMeta`, `extract_document_meta`)
```python
@dataclass(frozen=True, slots=True)
class DocumentMeta:
    path: str
    title: str
    date: str          # YYYY-MM-DD (없으면 "")
    timestamp: str     # ISO-8601 원본 (없으면 "")
    sender: str        # 발신자 이름/이메일 소문자 정규화
    folder: str        # Outlook 폴더 경로 또는 상위 디렉터리
    domain: str        # "email" | "general"
    layer: str         # "wiki" | "raw"
    thread_key: str    # Re:/Fwd:/FW:/[외부] 제거한 정규화 제목 키
    tags: tuple[str, ...]
    identifiers: tuple[str, ...]  # 문서 내 고유 식별자/코드 최대 24개
```
- 파싱 대상: YAML frontmatter(`--- ... ---`)의 `date`, `received`, `received_at`, `created`, `updated`, `from`, `sender`, `sender_email`, `subject`, `title`, `folder`, `outlook_folder`, `tags` + Outlook 본문 상단 헤더(`From:`, `Date:`, `Subject:`).
- 캐시: POSIX에서는 `(mtime_ns, ctime_ns, size)`, Windows에서는 `sha256` 검증 기반 유한 LRU 캐시(최대 2,048항목)를 사용해 1,000개 문서 메타 스캔을 <15ms로 유지한다.

#### B. Micro-Toolbelt 5종
1. **`tool_filter_meta(retrieval, inv, *, after="", before="", sender="", folder="", domain="", layer="", limit=20) -> dict`**
   - 날짜(`YYYY-MM-DD` 문자열 비교, 잘못된 형식은 무시), 발신자 부분 일치(casefold), 폴더 경로 부분 일치, 도메인(`email`/`general`), 층위(`wiki`/`raw`)로 필터링.
   - `date` 내림차순(최신 우선), 동률 시 `path` 오름차순 정렬.
   - 반환: `{"tool": "filter_meta", "hits": int, "totalScanned": int, "items": [{"path", "title", "date", "sender", "folder"}]}`.
2. **`tool_grep_literal(retrieval, inv, pattern, *, case_sensitive=False, limit=25, max_files=400, max_total_bytes=16_000_000) -> dict`**
   - v1 계약은 **리터럴 부분 문자열 전용**(정규식 미지원 → ReDoS 원천 차단). `pattern`은 공백 제거 후 1~120자.
   - `inv` 내 문서만 최대 400개, 총 스캔 바이트 16 MiB 상한 안에서 검사.
   - 각 일치마다 `{"path", "line", "text": line[:200], "before": prev[:120], "after": next[:120]}` 반환.
3. **`tool_peek_outline(retrieval, inv, path) -> dict`**
   - `path not in inv` 시 빈 결과 반환.
   - 마크다운 파일의 펜스 코드 블록을 제외하고 H1~H4 헤딩 목록(`level`, `title[:120]`, `line`, `offset`), GFM 표 위치(`line`, `header[:160]`, `rows`), `totalLines`, `totalChars` 반환(최대 헤딩 40개, 표 12개).
4. **`tool_read_lines(retrieval, inv, path, start_line, end_line, *, max_chars=10000) -> ReadReceipt | None`**
   - `path not in inv` 또는 안전 파일 검증 실패 시 `None` 반환.
   - **단일 파일 읽기 스냅샷**으로 `raw = resolved.read_bytes()`를 한 번만 읽고 `sha256`·줄 경계·문자 `offset`/`length`·`excerpt_sha256`·링크를 동일 스냅샷에서 계산해 `ReadReceipt`를 생성한다(TOCTOU 이중 읽기 방지).
   - 반환값은 100% 원본 `ReadReceipt`이므로 `CitationIndex`·`verify_receipt`·`quote_not_found`와 완벽 호환된다.
5. **`tool_traverse_links(retrieval, inv, path, *, hops=2, limit=12) -> dict`**
   - `scoped_inv` 내부에서 1~2홉 탐색:
     - 아웃바운드 `[[wikilink]]` / 마크다운 상대 링크
     - 인바운드 백링크(다른 문서가 `path`를 링크)
     - 동일 `thread_key` 이메일 스레드 이웃(날짜순)
   - 반환: `{"tool": "traverse_links", "root": path, "neighbors": [{"path", "title", "relation": "outbound"|"backlink"|"thread", "hop": 1|2, "date"}]}`.

#### C. HippoRAG-2 이분 그래프 PPR (`run_bipartite_ppr` — `studio/core/sleek_ranking.py` & `chat_tools.py`)
- **그래프 구성**:
  - 문서 노드 `doc:<path>` ↔ 앵커 노드 `ent:<norm_identifier>`, `thr:<thread_key>`, `lnk:<target_path>`
  - 허브 노이즈 방지: 전체 문서의 35% 이상에 등장하는 범용 앵커(df > max(8, 0.35 * N))는 제외.
  - 문서당 앵커 최대 24개, `scoped_inv` 최대 1,500문서까지 인메모리 처리(초과 시 상위 후보 1,500개 제한).
- **알고리즘 (`run_bipartite_ppr` in `studio/core/sleek_ranking.py`)**:
  - 시드: 1라운드 검색 상위 K(≤8)개 문서 점수 정규화 + 질문에서 추출된 식별자/스레드 앵커.
  - 감쇠 계수 `d = 0.85`, 10회 반복 Power Iteration (`O(|E| * 10)`, 수 ms).
  - 시드에 없던 **신규 다중 홉 문서** 중 신뢰도 임계(`score / max_seed_score >= 0.12`)를 넘는 상위 3개 경로와 연결 이유(`viaAnchors: list[str]`)를 반환한다.

#### D. 인젝션-세이프 `EvidenceNotebook` (`build_evidence_notebook`)
읽은 `excerpts_by_path: dict[str, list[ReadReceipt]]`와 `query`, `inv`로부터 **로컬 결정적으로(0 LLM 호출)** 다음 구조화 상태를 생성한다.
```python
{
    "slots": [
        {"id": "slot_1", "label": "원인", "status": "covered" | "open", "paths": ["wiki/a.md"]},
        ...
    ],
    "discoveredIdentifiers": ["ECO-2041", "REV-B"],   # 본문에서 발견, 원 질문에 없던 신규 코드(최대 10개)
    "mentionedUnreadDocs": [{"path": "...", "title": "...", "reason": "identifier|wikilink|thread"}],
    "dates": [{"path": "...", "date": "2026-12-15"}],
    "conflicts": [
        {"topic": "수율", "older": {"path": "...", "date": "2026-12-01", "value": "91%"},
         "newer": {"path": "...", "date": "2026-12-15", "value": "95%"}}
    ],
    "drillDowns": [
        {"id": "dd_1", "kind": "identifier" | "unread_doc" | "truncated_section" | "expand_scope",
         "label": "+ ECO-2041 관련 문서 이어 파기", "query": "ECO-2041", "target": "..."}
    ],
}
```
- **하위 질문 슬롯 분해**: 복합 키워드(`원인`/`이유`, `일정`/`스케줄`, `담당`/`책임`, `해결`/`조치`/`대응`, `비교`/`차이`, `수치`/`수율`/`결과`, `리스크`/`이슈`) 및 비교 대상(`A vs B`, `A와 B`)을 결정적으로 추출해 최대 4개 슬롯 생성.
- **충돌 감지**: 같은 주제 키워드/식별자 주변(±80자)에서 서로 다른 두 문서(또는 날짜가 다른 두 이메일)에 상이한 핵심 수치(%, ms, GB, 건, 날짜)가 나타날 때 `conflicts`에 최대 3건 기록.
- **보안**: `EvidenceNotebook`의 플래너 전달 뷰(`planner_notebook_view`)는 서버 발급 문서 ID(`doc_1`, `doc_2`…), 고정 enum 슬롯 라벨, 검증된 식별자·날짜·수치만 포함하며 문서 본문 자유 문장이나 제어되지 않은 긴 문자열을 넣지 않는다. 표시용 제목·라벨은 UI/로그 계층에서만 사용한다.

#### E. 질문 메타데이터·의도 감지기 (`parse_query_directives`)
질문에서 다음을 결정적으로 파싱한다(`today` 기준 날짜 주입 가능 → 테스트 결정성 100%):
- `after`, `before`: `"이번 주"`, `"지난주"`, `"최근 7일"`, `"최근 30일"`, `"이번 달"`, `"지난달"`, `"YYYY-MM"`, `"YYYY-MM-DD"` 등.
- `sender`: `"김과장 보낸"`, `"from:alice@..."`, `"홍길동이 보낸 메일"` 등.
- `is_aggregate`: `"전체 요약"`, `"전부 모아"`, `"모두 정리"`, `"타임라인"`, `"이번 달 위클리"`, `"모든 메일"` 등 다건 집계 패턴.
- `is_briefing`: `"종합 브리핑"`, `"종합 보고서"`, `"다관점 정리"` 등 STORM 섹션 브리핑 패턴.

---

## 2. W2 상세 설계 — LangGraph 1.x 4-Lane 그래프 엔진

### 2.0 `StudioSqliteSaver` pending write 수정 (`studio/core/checkpoint.py`)
- LangGraph 1.1.6에서 같은 task에 일반 write와 `__interrupt__`/`__resume__` 특수 write가 순차 저장될 때 `StudioSqliteSaver.put_writes`가 `idx` 충돌로 앞선 write를 덮어쓰는 문제를 수정한다.
- LangGraph의 `WRITES_IDX_MAP`을 적용해 특수 채널(`__error__`, `__scheduled__`, `__interrupt__`, `__resume__`, `__no_writes__`)은 음수 고정 인덱스로 분리하고, 일반 write는 `INSERT OR IGNORE`로 최초 값을 보존(`InMemorySaver`와 동일 시맨틱)한다. 기존 `WikiIngestGraph` 중단/재개와 신규 `WikiChatGraph` 중단/재개 모두 회귀 테스트로 검증한다.

### 2.1 상태 및 데이터 계약 (`studio/graphs/state.py`)
- `ChatState`에 경량 포인터 필드 추가(기존 필드 및 `to_record()` 호환 유지):
  - `lane: str = "fast"` (`"fast" | "investigate" | "map_reduce" | "drill_down"`)
  - `interrupt: dict[str, Any] | None = None`
- `ChatBudget` 기존 모드 테이블(`fast`: 1/16/8/48k, `auto`: 2/20/10/56k, `deep`: 3/26/12/64k) 유지. Map-Reduce 전용 상수 추가: `BULK_MAX_DOCS = 40`, `BULK_BATCH_SIZE = 4`, `BULK_MAX_WORKERS = 10`, `BULK_WORKER_CONCURRENCY = 3`, `BULK_DOC_CHAR_LIMIT = 3000`, `BULK_MAP_NOTE_CHARS = 600`, `BULK_REDUCE_MAX_CHARS = 36_000`.
- **공통 스코프 진입점 (`_prepare_scoped_turn`)**: 모든 Lane 진입 전 단일 함수에서 `full_inv` → `legacy_email_targets` → `scoped_inv` → `_filter_history_for_scope`를 구성해 Lane 간 스코프 불일치를 원천 제거한다.

### 2.2 신규 모듈: `studio/graphs/chat_agent_lanes.py`
`WikiChatGraph`의 비대화를 막기 위해 신규 LangGraph 1.x 서브그래프·노드 도우미를 분리한다.

#### A. Lane 2 도구 실행기 (`execute_planner_tools`)
- `plan_followup` JSON 확장 스키마(기존 `action`, `queries`, `readTargets` 100% 하위 호환 + 선택적 `tools`; 경로는 서버 발급 `docId` 또는 `scoped_inv` 내 검증된 경로만 허용):
  ```json
  {
    "action": "search" | "answer",
    "queries": ["..."],
    "readTargets": [{"path": "...", "focus": "..."}],
    "tools": [
      {"name": "filter_meta", "after": "2026-12-01", "sender": "kim", "domain": "email"},
      {"name": "grep_literal", "pattern": "ECO-2041"},
      {"name": "peek_outline", "path": "wiki/report.md"},
      {"name": "read_lines", "path": "wiki/report.md", "startLine": 400, "endLine": 460},
      {"name": "traverse_links", "path": "wiki/a.md", "hops": 2}
    ]
  }
  ```
- 라운드당 최대 3개 도구 호출 허용, 각 도구는 `budget.used_calls`를 1 소비(읽기 예산 존중).
- `read_lines`는 `scoped_inv` 멤버십 + `.extracted.md` 추출 검증(`extraction_issues`)을 거친 뒤 단일 스냅샷 `tool_read_lines`로 원본 `ReadReceipt`를 획득해 `excerpts_by_path`, `state.read_receipts`, `followup_excerpts`에 동일 규칙(해시 변경 시 구 구간 제거, 중복 `excerpt_sha256` 비증복)으로 적재.
- `filter_meta`/`grep_literal`/`traverse_links`에서 발견된 상위 경로는 `scoped_inv` 검증 후 해당 라운드 읽기 후보 큐 및 `hints`에 주입.
- `peek_outline` 결과는 다음 라운드 `plan_followup`의 `readDocuments[i].outline`에 구조화된 줄 범위·헤딩 번호 목록으로 전달.
- 각 도구 실행 시 SSE `tool_call` 이벤트(`{"tool": name, "round": round_no, "summary": ..., "hits": ..., "durationMs": ...}`) 발행.

#### B. Lane 3 LangGraph `Send` API Map-Reduce & STORM 서브그래프 (`build_map_reduce_subgraph`)
- **직렬화 안전 체크포인트 상태 (비직렬화 객체 완전 배제)**:
  - `threading.Event`, `UnifiedRetrieval`, `LLMClient`, `emit` 콜백은 절대 LangGraph state에 넣지 않고 `run_id` 기반 런타임 컨텍스트(`_active_runs[run_id]`)로 매 호출·재개 시점에 새로 주입한다.
  - 체크포인트에 저장되는 `_MapReduceState`는 100% JSON 직렬화 가능한 필드(`schema_version`, `run_id`, `conversation_id`, `query`, `mode_kind`, `source_scope`, `candidate_metas`, `options`, `selected_paths`, `batches`, `map_notes: Annotated[list[dict], operator.add]`)만 담는다.
- 토폴로지:
  1. `prepare_batches`: `scoped_inv`에서 `filter_meta` + `hybrid_retrieve`로 대상 문서를 수집(`totalMatched`는 40건 상한 적용 전 전체 일치 건수, 날짜 최신순).
  2. **조건부 `interrupt()` 게이트 (`clarify_scope`)**:
     - 부작용 없는 순수 노드로 작성(`interrupt()` 재실행 시 멱등성 보장).
     - 조건: `allow_interrupt is True` AND `totalMatched > 15` AND 질문에 명시적 날짜/폴더 제약이 없음.
     - 실행: LangGraph 네이티브 `decision = interrupt({"kind": "scope_clarify", "runId": run_id, "conversationId": conversation_id, "totalMatched": total_matched, "options": server_options})` 호출.
     - 선택지(`server_options`, 서버에 저장):
       - `recent_7d`: 최근 7일 (실제 건수, 최대 40건)
       - `recent_30d`: 최근 30일 (실제 건수, 최대 40건)
       - `all_capped`: 전체 분석 (최대 40건)
       - `cancel`: 취소
     - 실행 스트림은 `stream_mode=["custom", "updates"]`를 구독해 `__interrupt__` 업데이트를 정확히 포착하고 SSE `interrupted` 이벤트를 1회만 발행한다.
     - 재개 시 체크포인트(`get_state(config)`)에서 활성 `interrupt_id`를 조회해 `Command(resume={interrupt_id: validated_decision})`으로 실행한다.
  3. `fan_out_map`: `[Send("map_worker", {"run_id": run_id, "batch_index": i, "paths": batch}) for i, batch in enumerate(batches)]` 반환(최대 10배치, 배치당 최대 4문서, 총 40문서).
  4. `map_worker`:
     - 모듈 공유 세마포어(`_BULK_SEMAPHORE = threading.Semaphore(3)`)를 취소 가능한 짧은 타임아웃 폴링(`acquire(timeout=0.1)` + `cancel_event` 검사, `finally` 해제)으로 획득해 동시 LLM 요청을 3개로 제한하고, 앱 공유 `LLMClient`(45 RPM / 450k TPM 페이서 + 프롬프트 캐시 키)를 호출한다.
     - 각 문서는 `scoped_inv` 검증 + `.extracted.md` 검증 후 `retrieval.read_document(path, limit=3000)`으로 원본 `ReadReceipt`를 열어 포인터를 반환한다.
     - 워커는 문서당 최대 600자 요약 노트를 반환하고 SSE `map_progress`(`{"runId", "completed", "total", "docsProcessed", "failedBatches"}`)를 발행한다.
  5. `reduce_synthesize`:
     - 단일 reduce 노드가 모든 워커의 `map_notes`와 `receipt_pointers`를 정렬·중복 제거·재검증(`excerpts_by_path` 적재)한다.
     - 모든 배치가 실패했거나 유효 `ReadReceipt`가 0건이면 환각 생성 대신 근거 부족으로 안전 보류한다.
     - reduce 총 입력은 36,000자 상한으로 정리해 날짜순 타임라인·비교표 또는 STORM 관점별(`현황`/`원인·배경`/`대응·일정`/`리스크·미해결`) 답변을 스트리밍하고 `verify_citations`로 전량 검증한다.

#### C. Lane 4 체크포인터 & Stateful Drill-Down (`restore_drill_down_context`)
- `WikiChatGraph.__init__`에 선택적 `checkpointer: BaseCheckpointSaver | None = None` 추가(미전달 시 `InMemorySaver()`). `StudioServerApp`은 `wiki` 모드에서 `StudioSqliteSaver(state/studio_checkpoints.sqlite)`를, `project` 모드에서 `InMemorySaver()`를 주입한다.
- 턴 완료 시 서버가 계산한 `drillDownOptions` 전체 스펙(`{id, kind, label, query, target}`)은 `graph_runs.state_json`에 보관하고, 클라이언트/UI(`retrievalUsage.drillDowns`)에는 표시용 `{id, kind, label}`만 전달한다.
- 사용자가 Drill-Down 칩 클릭(`continueFromRunId` + `drillDownId`, 모드는 명시적 `auto`) 시:
  1. `store.get_graph_run(continue_from_run_id)`에서 완료된(`status == "completed"`) 직전 턴을 조회하고 `workspace_root`·`conversation_id` 일치와 서버 저장 `drillDownId` 존재를 검증한다(불일치 시 `ValueError` → HTTP 409/400).
  2. 이전 `read_receipts` 중 현재 `scoped_inv`에 속하고 `.extracted.md` 검증을 통과한 포인터만 `retrieval.read_document(path, offset=offset, limit=length)`로 재열람해 **`sha256`과 `excerpt_sha256`이 모두 일치하는 구간만 승계**한다(수정된 파일은 폐기 + 경고).
  3. 승계된 `excerpts_by_path`와 서버 저장 `drillDown` 타겟을 초기 상태로 Lane 4(`drill_down`)로 진입해 1라운드 재검색 없이 지정된 단서만 즉시 확장 탐색 후 통합 답변을 생성한다.

### 2.3 `WikiChatGraph` 통합 규칙 (`studio/graphs/chat_graph.py`)
- `run_stream(...)` 시그니처 확장(모든 신규 인자 기본값으로 100% 하위 호환):
  ```python
  def run_stream(
      self,
      *,
      query: str,
      conversation_id: str,
      history: list[dict] | None = None,
      model: str = "",
      reasoning_effort: str | None = None,
      cancel_event: threading.Event | None = None,
      source_scope: dict[str, bool] | None = None,
      search_mode: str = "fast",
      allow_interrupt: bool = False,
      continue_from_run_id: str = "",
      drill_down_id: str = "",
  ) -> Iterator[tuple[GraphEvent, ChatState]]:
  ```
- `resume_stream(self, run_id: str, *, option_id: str, cancel_event: threading.Event | None = None) -> Iterator[tuple[GraphEvent, ChatState]]` 추가.
- `search_mode == "fast"`이면 체크포인터·`allow_interrupt`·`aggregate`·`bipartite_ppr` 분기를 타지 않고 **기존 5노드 직선 경로와 100% 동일하게 동작**. `Command(goto=...)`를 사용하는 분기점에는 중복 정적 엣지를 두지 않는다.
- `auto` 모드에서 1차 `hybrid_retrieve` → `read_and_expand` 뒤 근거가 `supported`이고 비교/누락 개체 예외가 없으면 기존 5노드 Fast Path를 그대로 유지한다. `deep` 모드 또는 `auto`에서 1차 근거가 부족/불확실하거나 메타 조건이 있을 때 HippoRAG-2 이분 그래프 PPR(상위 3건 산출, 최대 2건 브리지 채택, `channels["ppr"]`에 측정 ms·건수 기록)과 Micro-Toolbelt·`EvidenceNotebook`이 개입한다.

---

## 3. W3 상세 설계 — HTTP API, SQLite 저장소, Strict-CSP 프론트엔드

### 3.1 HTTP API (`studio/api/routes_graphs.py`, `studio/api/server.py`)
1. **`POST /api/v2/chat/stream` 확장**:
   - 선택 필드:
     - `allowInterrupt`: `bool` (기본 `False`; 웹 UI는 `True` 전송)
     - `continueFromRunId`: `str` (선택, 공백 제외 1~64자)
     - `drillDownId`: `str` (선택, `continueFromRunId`와 함께 사용; 1~32자; 서버 저장 옵션만 승인)
   - 대화 락(`conv_lock`) 획득 후 실행. 기존 대화에 방치된 `interrupted` 런이 있으면 새 턴 시작 시 `cancelled`로 전이해 대화가 영구 잠기지 않게 한다.
   - SSE `interrupted` 이벤트(`{"runId", "conversationId", "kind", "totalMatched", "options": [{"id", "label", "count"}]}`) 전송 전 `store.save_graph_run(..., status="interrupted")`를 커밋하고 스트림을 정상 종료해 `finally`에서 `conv_lock`을 해제한다.
2. **`POST /api/v2/chat/resume` 신규**:
   - 요청: `{"runId": str, "conversationId": str, "optionId": str, "expectedRoot"?: str}` (기존 `X-Studio-Token` 및 `expectedRoot` 검사 재사용; 클라이언트는 `optionId`만 전달).
   - **반드시 `conv_lock` 획득 후** 런의 `workspace_root`·`conversation_id`·`graph_id == "wiki_chat"`·`status == "interrupted"`·유효한 `optionId`를 재검증하고, `interrupted → resuming`으로 1회만 원자 전이한다(중복 재개·타 대화 접근 시 HTTP 409, 미존재 시 404).
   - `optionId == "cancel"`이면 런을 `cancelled`로 저장하고 즉시 완료 응답.
   - 그 외 옵션이면 SSE 스트림을 시작해 `graph.resume_stream(run_id, option_id=option_id, cancel_event=cancel_event)`를 실행하고, 완료 시 `store.append_turn_atomic(...)`로 사용자/어시스턴트 메시지 2건과 완료 런을 단일 트랜잭션으로 커밋한 뒤 `done` 이벤트를 전송한다. 재개 중 예외·취소 시 런 상태를 `failed` 또는 `cancelled`로 확정한다.

### 3.2 SQLite 저장소 정제 (`studio/core/store.py`)
`_usage_summary(usage)` 및 `graph_runs.state_json`에 아래 허용 필드만 화이트리스트 정제(문서 본문·자유 텍스트 저장 금지):
- `runId`: `str[:64]`
- `lane`: `"fast" | "investigate" | "map_reduce" | "drill_down"`
- `toolsUsed`: 최대 12건, 각 `{tool: str(허용 5종), summary: str[:100], hits: int>=0, durationMs: safe_int}`
- `notebook`: `{slots: [{label: str[:40], status: "covered"|"open"}][:4], cluesCount: int>=0, conflictsCount: int>=0}`
- `mapReduce`: `{totalMatched: int>=0, selectedDocs: int>=0, batches: int>=0, docsProcessed: int>=0, failedBatches: int>=0, mode: "aggregate"|"briefing"}`
- `drillDowns`: 최대 3건, 표시용 `{id: str[:32], kind: str(허용 4종), label: str[:80]}` (실행 타겟은 서버 `graph_runs`에만 보관)
- `timings.nodes` 허용 키 추가: `"execute_tools"`, `"clarify_scope"`, `"map_reduce"`.
- `timings.channels` 허용 키 추가: `"ppr"`.

### 3.3 Strict-CSP 프론트엔드 (`studio/web/chat.js`, `studio/web/styles.css`)
- **Zero inline styles / Zero `innerHTML`**: 모든 DOM은 `element()`, `textContent`, `dataset`, `classList`, 네이티브 `<progress value max>`로만 구성.
- **정상 중단(Interrupted) 상태 처리**:
  - `chat.js`는 SSE `interrupted` 이벤트를 오류 없는 정상 종료로 처리하고 `state.activeConversationId = payload.conversationId`를 즉시 반영한다(첫 턴에서도 대화 ID 손실 없음).
  - 동일 어시스턴트 말풍선 안에 `.chat-interrupt-card`를 렌더링하고, 사용자가 옵션을 클릭하면 모든 옵션 버튼을 즉시 비활성화한 뒤 기존 `X-Studio-Token` + `expectedRoot`로 `POST /api/v2/chat/resume`을 호출해 같은 말풍선과 진행 카드에서 스트리밍을 이어간다.
- **`.chat-dag-trace` 고도화**:
  1. **노드 동적 확장**: Fast Path 5노드 유지; 실제 실행된 경우에만 `재검색 계획`(`plan_followup`), `도구 실행`(`execute_tools`), `병렬 집계`(`map_reduce`) 카드 동적 삽입.
  2. **Micro-Toolbelt 스텝 스트립 (`.chat-dag-tools`)**: `filter_meta`→`메타 필터`, `grep_literal`→`정밀 검색`, `peek_outline`→`목차 스캔`, `read_lines`→`구간 열람`, `traverse_links`→`링크 추적` 배지 + 건수 + ms 표시.
  3. **Evidence Notebook 체크리스트 (`.chat-dag-notebook`)**: `☑ 원인`, `☐ 일정`, `단서 2건`, `⚠ 시점 충돌 1건` 칩을 실시간 갱신 및 대화 재열기 복원.
  4. **Map-Reduce 병렬 진행 바 (`.chat-dag-mapreduce`)**: 네이티브 `<progress class="chat-dag-progress" value="..." max="...">` + `병렬 분석 3/6 배치 · 18건`.
- **Stateful Drill-Down 칩 (`.chat-drilldown-row`)**:
  - 완료된 답변 하단에 최대 3개의 `.drilldown-chip` 버튼 표시(대화 재열기 시에도 `usage.runId` + `usage.drillDowns`가 있으면 표시).
  - 클릭 시 `sendChatMessage(chip.label, { searchMode: "auto", continueFromRunId: runId, drillDownId: chip.id })` 호출 → 기존 증거 승계 후 즉시 심층 이어 파기!

---

## 4. 파일별 검증 체크리스트

1. **W1 (`tests/test_studio_v2_chat_tools_and_ppr.py`)**:
   - `filter_meta` 날짜/발신자/폴더/도메인 필터 + 최신순 정렬 + `scoped_inv` 밖 차단
   - `grep_literal` 리터럴 부분 문자열 매칭 + 파일 수·바이트·일치 건수 상한 검증(v1 리터럴 전용)
   - `peek_outline` 헤딩/표 위치(코드블록 제외) + `read_lines` 원본 `ReadReceipt` 생성 및 `verify_receipt` 통과
   - `traverse_links` 2-hop 아웃바운드/백링크/이메일 스레드 이웃 + 스코프 격리
   - `run_bipartite_ppr` 위키링크 없는 A↔B(공유 식별자 `ECO-2041`) 2-hop 포착 + 범용 허브 필터링
   - `build_evidence_notebook` 슬롯 분해·신규 식별자 추출·날짜별 수치 충돌 감지·본문 자유 텍스트 미포함 확인
2. **W2 (`tests/test_studio_v2_agentic_lanes.py`)**:
   - `fast` 모드 및 단순 `auto` 5-노드 무변화 회귀
   - Lane 2: `plan_followup`이 `filter_meta` + `peek_outline` + `read_lines` 도구 조합 실행 → 원본 `ReadReceipt` 기반 `verify_citations` 검증 통과 + `quote_not_found` 유지
   - Lane 3: `aggregate` 질문에서 LangGraph `Send` API 병렬 워커 실행(40문서 상한, 3동시성, 배치 부분 실패 격리, 모든 인용 원본 검증)
   - Lane 3 `interrupt()`: >15건 모호 집계 시 `allow_interrupt=True`에서 일시정지 + 체크포인트 저장 → `resume_stream(run_id, decision)`으로 재개 완료 (`allow_interrupt=False`에서는 중단 없이 자동 상한 실행)
   - Lane 4 `drill_down`: `continueFromRunId`로 직전 `ReadReceipt` 승계(파일 수정 시 구 해시 폐기) 후 즉시 이어 파기
3. **W3 (`tests/test_studio_v2_agentic_ui_and_api.py`)**:
   - HTTP `POST /api/v2/chat/stream` (`allowInterrupt`/`continueFromRunId`/`drillDown` 유효성 400/409/200) + `POST /api/v2/chat/resume` 종단간 SSE + SQLite 재열기 검증
   - `_usage_summary` 새 필드 정제 및 본문 누출 차단
   - Node.js 프론트엔드 테스트: 도구 배지, 노트북 체크리스트, `<progress>` 병렬 진행 바, `interrupted` 카드 → `/api/v2/chat/resume` 재개, Drill-Down 칩 → `continueFromRunId` 전송, Strict CSP 정규식 검증
4. **실제 헤드리스 Chromium (`1440×900` & `390×844`)**:
   - Lane 2(도구 칩·근거 체크리스트·충돌 배지), Lane 3(네이티브 `interrupt()` 카드 → 클릭 재개 → `<progress>` 병렬 집계·실시간 `readPaths`), Lane 4(Drill-Down 칩 클릭 이어 파기) 전 구간 통과, 가로 넘침 `0px`, 콘솔/CSP 오류 `0건`.
