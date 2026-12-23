---
status: completed
source_of_truth: false
last_updated: 2026-12-23
superseded_by: N/A
---

# Studio v2 Outlook 이메일 · 주간 트래커 종합 버그 수정 및 실무 고도화 구현 계획

- 작성일: 2026-12-23
- 대상 범위:
  - **이메일 기능 (Classic Outlook 가져오기)**: `studio/core/outlook_mail.py`, `studio/api/routes_outlook.py`, `studio/api/server.py`, `studio/web/outlook.js`, `studio/web/index.html`
  - **주간 트래커 (과제 추출·리스크 레이더·타임라인·관제데크)**: `studio/core/weekly_tracker.py`, `studio/core/tracker_projection.py`, `studio/core/tracker_risks.py`, `studio/graphs/tracker_graph.py`, `studio/core/store.py`, `studio/api/routes_tracker.py`, `studio/web/tracker.js`, `studio/web/pipeline_deck.js`, `studio/web/styles.css`

---

## 1. 배경 및 진단 요약

Studio v2의 **이메일 가져오기**와 **주간 트래커**는 최근 Tier 1 고속화 및 LangGraph 6단계 DAG 업그레이드를 거치며 아키텍처 기반이 단단해졌으나, 코드 정밀 감사와 실제 Outlook 운용 검증에서 다음과 같은 구조적 결함과 실무 갭이 확인되었다.

### 이슈 매트릭스

| ID | 우선순위 | 영역 | 확인된 문제 / 결함 | 핵심 근거 위치 |
| --- | --- | --- | --- | --- |
| **B1** | **P0** | Outlook + 트래커 | **부서명 오인식 (`받은_편지함` 고정)**: `outlook_mail.py`가 Exchange GAL `Department`를 수집하지 않고, `tracker_department_hint()`가 제목 맨 앞 `[...]` 실패 즉시 폴더명(`받은_편지함`)을 부서로 확정. LLM 프롬프트도 부서 추출을 억제하며, `get_tracker_state()`가 추출 성공 보고서에도 `source["department"]`를 유령 부서로 커버리지에 중복 등록함 | `outlook_mail.py:655-666`, `tracker_projection.py:39-52`, `weekly_tracker.py:80-97,830-835` |
| **B2** | **P0** | 트래커 | **전달(`FW:`) 주간보고 본문 절단**: `_preprocess_report()`가 `원본 메시지`/`보낸 사람:`/`From: ... Sent:` 이후를 일괄 절단해, 짧은 인사말("공유드립니다")만 붙여 전달된 부서 주간보고가 통째로 삭제되고 0-LLM 빈 보고서로 스킵됨 | `weekly_tracker.py:381-409` |
| **B3** | **P0** | 트래커 | **기한 초과(Overdue)가 “🔴 완전 침묵”으로 오분류**: `_item_status()`가 `missing or (due and today > due)`를 하나로 묶어 이번 주 정상 보고된 기한 초과 과제도 `silent_drop`에 배치하고 불필요한 Alibi 검색을 유발함. 미수신 부서의 기한 초과는 반대로 누락됨 | `weekly_tracker.py:771-774` |
| **B4** | **P0** | 트래커 UI | **관제데크 CSS·라벨·필터 불일치**: ① `pipeline_deck.js`가 엣지에 `data-state`를 설정하나 `styles.css`에 해당 규칙이 없어 엣지가 항상 회색선 고정 ② 보고서(unit) 단위 이벤트를 `"배치 완료"`/`"처리 배치"`로 오표기(`reportCount` dead code) ③ 스테이지 노드 클릭 시 필터 칩은 뜨지만 실제 칸반 필터는 `worker-*`만 동작 ④ `tracker_graph.py` 내 미사용 변수(`shared_cache`, `shared_events`), 미등록 `plan_batches` 이벤트, 파일 중복 읽기 및 커버리지 계산 중복 | `pipeline_deck.js:765,928-983`, `styles.css:661-668`, `tracker_graph.py:131-132,340-348`, `weekly_tracker.py:801-840,997-1035` |
| **F1** | **P1** | 트래커 UI | **핵심 설정 UI 부재 및 Dead Config**: `departmentAliases`, `subjectKeywords`, `stalledWeeks`, `dropWeeks`가 백엔드/DB에는 구현돼 있으나 화면에 편집 UI가 없음. `autoSyncOnIngest`는 백엔드에서도 미연동 상태 | `store.py:332-343`, `weekly_tracker.py:39-42`, `index.html:867-891` |
| **F2** | **P1** | Outlook | **비이미지 첨부파일(PDF/XLSX/DOCX/HWP) 미저장 및 조회 제약**: 첨부파일명·크기만 텍스트 나열하고 파일 저장·`extractors.py` 변환을 지원하지 않음. `.bmp` 이미지 제외, 미리보기에서 Exchange X.500 DN 노출 가능, 직접 기간 지정(`from~to`) 부재 | `outlook_mail.py:87,1391,1766-1823`, `index.html:345-355` |
| **H1** | **P2** | 트래커 엔진 | **대규모·장기 운영 하드닝**: ① 4통 마이크로배치에 `max_tokens=4096` 고정으로 밀도 높은 한국어 보고서 JSON 잘림 위험 ② `tracker_title_vectors`의 `model_key`에 토크나이저/풀링/프리픽스 해시 누락 ③ 역색인 80건 캡 및 `_MAX_TIE_BREAK_PAIRS=60` 상한으로 장기 과제 단절 가능 | `weekly_tracker.py:55-58`, `tracker_projection.py:23,149,312-315` |

---

## 2. 불변 제약 (Hard Constraints)

1. **스킬 격리**: `.agents/skills/*` 및 `scripts/manage_skills.py`는 수정하지 않는다.
2. **원문 읽기 전용**: 주간 트래커는 `raw/`·`wiki/` 파일을 절대 수정·삭제하지 않는다.
3. **신규 외부 의존성 0개**: 기존 Python stdlib, `pywin32`(선택), `langgraph`, `extractors.py`/`kordoc`만 사용한다.
4. **엄격 CSP 준수**: `studio/web/*.js` 및 `studio/web/index.html`에서 `innerHTML`, `outerHTML`, `.style.`, `style=`, `setAttribute("style", ...)`를 사용하지 않는다.
5. **보안 가드 유지**: `/api/v2/outlook/*` 및 `/api/v2/tracker/*`의 `expectedRoot`, `X-Studio-Token`, `Origin`/`Host` 검사, 심볼릭 링크·NTFS 정션 차단, 읽기 전용/프로젝트 모드 403 차단을 그대로 유지한다.
6. **하위 호환성**:
   - 이미 `raw/outlook/`에 저장된 구버전 `.md` 파일(`sender_department` 없음)과 기존 `state/studio_v2.sqlite` 원장을 마이그레이션이나 재내보내기 없이 호환한다.
   - 기존 CLI(`scripts/outlook_to_markdown.py`)와 기존 API 요청/응답 키는 깨지지 않게 확장한다.

---

## 3. 상세 구현 슬라이스

### Slice 1 (P0 · 최우선): Classic Outlook GAL 부서 수집 및 트래커 부서 인식 체계 개편 (`B1`)

#### 1-A. Classic Outlook `sender_department` 수집 및 발신자 캐시 (`studio/core/outlook_mail.py`, `studio/api/server.py`)
1. **MAPI 상수 및 데이터 모델 확장**:
   - `PR_DEPARTMENT_NAME = "http://schemas.microsoft.com/mapi/proptag/0x3A18001F"` 추가.
   - `EmailMessage` dataclass에 `sender_department: str = ""` 필드 추가.
2. **고유 발신자당 1회 GAL/OAB 조회 + 캐시**:
   - `StudioServerApp`에 `_outlook_ex_dept_cache: dict[str, str] = {}` 추가(`_outlook_ex_smtp_cache`와 동일한 수명 주기 및 최대 10,000엔트리 상한).
   - `OutlookMailService.__init__(..., ex_dept_cache: dict[str, str] | None = None)` 추가.
   - `_resolve_sender_department(item, ex_dept_cache, *, sender_type, raw_addr, sender_email) -> str` 구현:
     - 캐시 키는 `raw_addr` (EX DN) 우선, 없으면 `sender_email.casefold()`.
     - 캐시 히트 시 즉시 반환(**빈 문자열 `""`도 캐시**해 외부 메일이나 AD 미기재 계정에 대해 반복 COM/GAL 왕복을 막음).
     - `sender_type == "EX"`인 경우에만 `item.Sender`를 열어 `ex_user = sender.GetExchangeUser()` → `_text_property(ex_user.Department)` 조회; 실패 시 `_safe_com_prop(sender.PropertyAccessor, PR_DEPARTMENT_NAME)` 폴백.
     - 예외는 삼키고 `""` 캐시(오프라인/OAB 미동기화 환경에서 내보내기 중단 금지).
   - `_extract_mail_item()`에서 `_resolve_sender_email()` 직후 `_resolve_sender_department()`를 호출해 `EmailMessage.sender_department`에 저장.
3. **Markdown frontmatter 기록**:
   - `_render_email_markdown()`에서 `msg.sender_department`가 비어 있지 않으면 YAML frontmatter에 `sender_department: {_yaml_quote(msg.sender_department)}`를 추가한다.
   - 기존 메타 표(`| 항목 | 내용 |`)는 기존 테스트 스냅샷 호환을 유지하기 위해 변경하지 않거나, `sender_department`가 있을 때만 선택적 행으로 검토한다(frontmatter 기록만으로 트래커·검색 모두 활용 가능).

#### 1-B. `tracker_department_hint()` 우선순위 전면 재설계 (`studio/core/tracker_projection.py`, `studio/core/weekly_tracker.py`, `studio/core/store.py`)
1. **일반 메일함·루트 폴더 블랙리스트 및 서브폴더 한정**:
   - 시스템/일반 폴더명 세트 `_GENERIC_FOLDER_NAMES`:
     - `{"inbox", "sent", "sentitems", "drafts", "deleteditems", "junkemail", "archive", "outlook", "weekly", "reports", "report", "mail", "받은편지함", "보낸편지함", "임시보관함", "지운편지함", "정크메일", "보관함", "주간보고", "주간보고서", "주간업무보고", "업무보고"}` (공백·`_`·`-` 제거 후 `casefold()` 비교).
   - `tracker_department_hint()`에 선택적 파라미터 `sender_department: str = ""`, `source_folders: Iterable[str] = ()` 추가(기존 호출자 시그니처 하위 호환 유지).
   - 경로에서 폴더 힌트를 뽑을 때:
     - `source_folders`가 주어지면 `path`가 속한 가장 구체적인 설정 루트 폴더를 먼저 제거하고, **그 아래에 실제로 존재하는 하위 폴더 세그먼트만** 후보로 사용(예: `source_folders=["raw/outlook/받은_편지함"]`이면 `raw/outlook/받은_편지함/파일.md`의 폴더 힌트는 `()` 빈 튜플, `raw/outlook/주간보고/품질팀/파일.md`는 `("품질팀",)`).
     - `source_folders`가 비어 있더라도 `_GENERIC_FOLDER_NAMES`에 해당하는 폴더명은 후보에서 제외.
2. **제목·발신자 표시명 부서 패턴 파싱**:
   - 문서 유형 태그 제외 세트 `_NON_DEPT_TAGS`: `{"주간보고", "주간업무보고", "주간보고서", "업무보고", "주간", "보고", "공유", "공지", "안내", "요청", "회신", "전달", "긴급", "참고", "필독", "정기", "weekly", "report", "update", "fyi", "re", "fw", "fwd"}`.
   - `_extract_subject_department(subject: str) -> str`:
     1. 제목 내 모든 `[...]` / `(...)` / `【...】` 토큰을 순서대로 검사해 `_NON_DEPT_TAGS`와 날짜/주차(`12월`, `W50`, `3주차`, `2026-...`)가 아닌 첫 번째 부서형 토큰(또는 공백 없는 짧은 조직명)을 채택.
     2. 괄호 토큰이 없으면 제목에서 한국어 조직 접미사 패턴(`([가-힣A-Za-z0-9]{1,16}(?:본부|사업부|센터|연구소|그룹|팀|실|부|파트|담당|TF))`)을 추출.
   - `_extract_sender_department_from_display(sender: str) -> str`:
     - 이메일 주소(`<...>`) 제거 후 표시명에서 한국 기업 표준 패턴 파싱:
       - 슬래시 구분: `홍길동/품질팀/과장` → `품질팀` (조직 접미사 포함 세그먼트 우선, 없으면 2번째 세그먼트)
       - 괄호/대괄호 구분: `홍길동 (생산기술팀)`, `홍길동[개발1팀]` → `생산기술팀`, `개발1팀`
       - 접두/접미 조직명: `품질팀 홍길동` → `품질팀`
3. **최종 부서 결정 우선순위**:
   - **파일 단위 기본 부서 (`source["department"]`)**:
     1. 명시적 `department` frontmatter (수동 문서·기존 테스트 호환)
     2. `department_aliases`에 정확히 매칭되는 힌트 (제목/GAL/발신자/하위폴더 순)
     3. 제목에서 추출한 부서명 (`_extract_subject_department`)
     4. Outlook GAL `sender_department` frontmatter
     5. `from:` 발신자 표시명에서 추출한 부서명 (`_extract_sender_department_from_display`)
     6. `source_folders` 하위 서브폴더명 (일반 메일함 제외)
     7. `"미분류"` (절대 `받은_편지함`이 되지 않음)
   - **과제(Observation) 단위 최종 부서**:
     - LLM이 본문 섹션·표·헤더에서 추출한 `raw_department`가 있으면 `normalize_tracker_department(raw_department, aliases)` 최우선 적용(취합 보고·부서 이관 대응), 비어 있을 때만 `source["department"]` 폴백.
   - `store.py`의 `save_tracker_config()`에서 `department_aliases` 변경 시 `tracker_processed_sources` 재계산에도 `source_folders`와 `sender_department`(또는 저장된 `raw_department`)를 전달해 일관성 유지.

#### 1-C. LLM 프롬프트 개선 및 커버리지 유령 부서 차단 (`studio/core/weekly_tracker.py`)
1. **프롬프트 보완** (`_EXTRACTION_PROMPT`, `_BATCH_EXTRACTION_PROMPT`):
   - 기존 `"Use department only when a section or table explicitly assigns the action to a department ... Leave it empty otherwise."` 문구를 다음 취지로 개선:
     - 섹션/표에 특정 부서가 명시돼 있으면 해당 부서를 우선 기입.
     - 단일 부서 보고서라도 메일 제목·발신자·본문 헤더/서명에 보고 주체 부서가 명시돼 있으면 그 부서를 기입.
     - 본문/제목/발신자 어디에도 부서 근거가 없을 때만 빈 문자열 `""` 유지(추측 금지).
2. **커버리지 중복 등록 버그 수정** (`get_tracker_state()` & `get_tracker_alibis()`):
   - 기존:
     ```python
     if source["department"] and (path not in covered_paths or source["department"] != "미분류"):
         record_coverage(source["department"], source["report_week"], source["report_date"])
     ```
   - 수정:
     ```python
     if path not in covered_paths and source["department"] and source["department"] != "미분류":
         record_coverage(source["department"], source["report_week"], source["report_date"])
     ```
   - 의도: 이미 항목별 부서가 1건 이상 추출된 보고서(`path in covered_paths`)는 항목의 실제 부서들로만 커버리지를 집계하고, 항목이 0건인 정상 빈 보고서(`path not in covered_paths` and `skipped_count == 0`)일 때만 파일 단위 `source["department"]`(단 `미분류` 제외)로 해당 부서의 금주 보고 제출을 인정한다.
3. **중복 로직 통합**: `get_tracker_state()`(801–840행)와 `get_tracker_alibis()`(997–1035행)의 공통 스냅샷·인벤토리·멘션·커버리지 집계 코드를 내부 헬퍼 `_collect_tracker_coverage(root, snapshot, source_inventory)`로 추출한다.

---

### Slice 2 (P0): 주간 트래커 도메인 로직 결함 수정 (`B2`, `B3`)

#### 2-A. 전달(`FW:`) 주간보고 본문 절단 방지 (`studio/core/weekly_tracker.py`)
- `_preprocess_report(report: str)` 동작 개선:
  - 답장/전달 경계(`_ORIGINAL_MESSAGE`, `_REPLY_FROM_KO`, `_REPLY_FROM`+`_REPLY_SENT`)를 만났을 때, 경계 **위쪽 텍스트**가 실질 내용이 없는 빈/인사/전달 문구인지 검사한다(`_is_forward_preamble()` — 기존 `_is_empty_report_body()` 확장: `"공유드립니다"`, `"전달드립니다"`, `"참고 바랍니다"`, `"검토 부탁드립니다"`, `"보고 전달합니다"`, `"FYI"` 등 짧은 전달 문구 포함).
  - **위쪽이 전달 문구뿐이고** (전달 메일 조건, 아직 1회도 언래핑하지 않은 경우):
    - 경계 라인과 연속된 메일 헤더 블록(`From:/보낸 사람:`, `Sent:/보낸 날짜:`, `To:/받는 사람:`, `Cc:/참조:`, `Subject:/제목:` 등 최대 8줄)만 건너뛰고 **그 아래 본문을 현재 보고서로 채택**한다.
    - 이후 두 번째 답장 경계가 나오면 기존과 동일하게 절단해 오래된 스레드 재추출을 방지한다.
  - **정확한 `line_start` 유지**: 언래핑으로 앞부분을 건너뛸 때 `first_line`을 건너뛴 실제 원문 1-based 행 번호로 정확히 보정해, UI에서 `원문 N행 ↗` 클릭 시 원문 파일의 정확한 위치로 이동하도록 보장한다.

#### 2-B. 기한 초과(`overdue`)와 완전 침묵(`silent_drop`) 상태 분리 (`studio/core/weekly_tracker.py`, `studio/web/tracker.js`, `studio/web/styles.css`)
- **백엔드 상태 판정 (`weekly_tracker.py`)**:
  - `_ALERTS = {"silent_drop", "overdue", "copy_paste_stalled", "due_date_slipped", "stalled", "not_analyzed"}`.
  - `_item_status()` 우선순위 재정렬:
    1. `archived` / `done` (수동 또는 분석 완료)
    2. `silent_drop`: 부서가 최신 주차 보고를 제출했고(`latest_week and latest_week == global_latest`) 해당 과제가 `drop_weeks` 이상 언급 누락된 경우(`(_monday(latest_week) - _monday(last_week)).days >= config["drop_weeks"] * 7`).
    3. `overdue`: 미완료 과제이고 기한이 경과한 경우(`due and today > due`) — **부서 금주 보고 여부와 무관하게** 이번 주에 정상 보고 중이거나 미수신 부서여도 기한 초과를 놓치지 않음.
    4. `copy_paste_stalled`
    5. `due_date_slipped`
    6. `not_analyzed`
    7. `stalled`
    8. `active`
  - `get_tracker_state()`의 `kpi` 카운터에 `"overdue"` 추가.
  - `tail` 점선 계산 및 `TrackerAlibiSearch`는 실제로 보고에서 사라진 `silent_drop`에만 실행(기한 초과이지만 정상 보고 중인 과제에 오해 소지가 있는 "일반 메일 활동 감지"를 붙이지 않음).
- **프론트엔드 반영 (`tracker.js`, `styles.css`)**:
  - `STATUS`: `overdue: "기한 초과"` 추가.
  - `RADAR_BUCKETS`: `["silent_drop", "🔴 완전 침묵"]` 바로 아래에 `["overdue", "⏰ 기한 초과"]` 추가(총 6개 레이더 버킷).
  - `styles.css`: `.tracker-tone-overdue` 및 `.tracker-risk-bucket[data-status="overdue"]` 스타일 토큰 추가(엄격 CSP 준수).

---

### Slice 3 (P0): 트래커 관제데크(`pipeline_deck.js` + `styles.css` + `tracker_graph.py`) 버그 및 위생 수정 (`B4`)

1. **DAG 엣지 애니메이션/색상 CSS 복구 (`studio/web/styles.css`, `studio/web/pipeline_deck.js`)**:
   - `createTrackerPipelineDeck`의 `drawDiagram()`이 설정하는 `data-state` 속성을 `styles.css`에 연결하거나, 기존 인제스트 데크와 동일하게 클래스 기반으로 통일한다:
     - `.dag-edge[data-state="active"]` → `stroke: var(--blue); stroke-width: 2; stroke-dasharray: 5 3; animation: dag-flow .8s linear infinite;`
     - `.dag-edge[data-state="done"]` → `stroke: var(--pine);`
     - `prefers-reduced-motion` 미디어 쿼리에서 애니메이션 비활성화 유지.
2. **라벨·dead code·필터 정합성 수정 (`studio/web/pipeline_deck.js`)**:
   - 워커 노드 상세: `lane.processed + "배치 완료"` → `lane.processed + "건 완료"`, 인스펙터 `"처리 배치"` → `"처리 보고서"`.
   - `createTrackerBoardCard()`에서 미사용 `card.reportCount` 분기 정리(배치 ID가 있으면 보조 배지로 표시).
   - `projection()`에서 스테이지 노드 클릭 시 실제 칸반 필터링 적용:
     - `worker-*`: 해당 `workerSlot` 카드만 표시(기존 유지)
     - `scan_and_batch`: `queued` / `skipped` 카드 우선 또는 전체 표시
     - `verify_and_store`: `verifying` / `done` / `failed` 카드 표시
     - `embed_and_cluster`, `tie_break_links`, `project_radar`: `verifying` / `done` 카드 표시
3. **`tracker_graph.py` 코드 위생 및 디스크 이중 읽기 제거**:
   - 미사용 변수 `shared_cache`, `shared_events` 제거([tracker_graph.py](../../studio/graphs/tracker_graph.py)).
   - `trackerStages`에 없는 0ms 더미 `plan_batches` 이벤트 제거([tracker_graph.py](../../studio/graphs/tracker_graph.py)) 또는 `tracker.js` `stageNames`와 일치 정리.
   - `scan_and_batch`에서 `_read_report()`로 읽은 `(raw_text, body, first_line, fields)`를 `runtime["prefetched"][path]`(크기 제한 적용)에 보관해 `extract_batch`의 중복 파일 읽기를 제거(커밋 직전 TOCTOU 해시 검증 읽기는 유지).
   - `extract_batch`의 캐시/중복 보고서 커밋 경로도 `with commit_lock:` 안에서 취소 여부를 확인한 뒤 `persist_source()`를 호출하도록 일관화.

---

### Slice 4 (P1): 주간 트래커 추적 규칙 설정 UI 노출 및 `autoSyncOnIngest` 정리 (`F1`)

1. **`폴더 · 보고서 관리` 다이얼로그 확장 (`studio/web/index.html`, `studio/web/tracker.js`)**:
   - 기존 폴더 선택 폼 아래에 **`추적 규칙 설정` 폼(`#tracker-rules-form`)** 추가:
     - **제목 키워드 필터** (`#tracker-subject-keywords`): 쉼표 또는 줄바꿈 구분 입력 (예: `주간보고, 주간업무`). 비우면 전체 메일 대상.
     - **부서 별칭 매핑** (`#tracker-department-aliases`): 한 줄에 `별칭 = 정규 부서명` 형식의 textarea(또는 행 추가/삭제 목록). 파싱 오류 시 인라인 검증 오류 표시. 저장 시 `POST /api/v2/tracker/config` 호출 → **모델 호출 0회 즉시 재투영**.
     - **경보 기준 주차**: `완전 침묵 기준(주)` (`#tracker-drop-weeks`, `min=1 max=12`), `정체·복붙 기준(주)` (`#tracker-stalled-weeks`, `min=2 max=12`).
   - 다이얼로그 열기(`openManagement()`) 시 현재 `data.config` 값으로 폼 필드를 채운다.
2. **미연동 `autoSyncOnIngest` 정리**:
   - 스키마·API 하위 호환성(`tracker_config.auto_sync_on_ingest`)은 깨지지 않게 유지하되, UI에 거짓 옵션을 노출하지 않는다.
   - 대신 Outlook 이메일 내보내기가 완료되었을 때(`outlook.js` → `app.js`), 현재 워크스페이스의 트래커 탭이 활성 상태이면 `trackerController.refresh()`를 백그라운드 호출해 **트래커 탭의 미동기화 배지 `(+N)`가 새로고침 없이 즉시 갱신**되도록 UX를 연결한다.

---

### Slice 5 (P1): Outlook 이메일 실무 완성도 보강 (`F2`)

#### 5-A. 비이미지 첨부파일 저장 및 `extractors.py` 연계 (선택형 옵션)
1. **옵션 계약**:
   - `POST /api/v2/outlook/export` 및 `/export/stream` 요청 본문에 선택적 불리언 `saveAttachments` (기본값 `false`, 기존 동작 100% 하위 호환) 및 `extractAttachments` (기본값 `true` when `saveAttachments=true`) 추가.
   - CLI `scripts/outlook_to_markdown.py export`에 `--save-attachments` 플래그 추가.
2. **저장 및 보안 검증 (`studio/core/outlook_mail.py`, `studio/api/routes_outlook.py`)**:
   - 대상 확장자: `ALL_INTAKE_EXTS` 중 이미지 제외 문서 형식(`.pdf`, `.docx`, `.doc`, `.pptx`, `.xlsx`, `.xls`, `.hwp`, `.hwpx`, `.hml`, `.hwpml`, `.rtf`, `.csv`, `.txt`, `.md`, `.html`, `.htm`).
   - 크기 상한: 파일당 `MAX_BINARY_FILE_BYTES` (25MB) 초과 시 저장 건너뛰고 사유를 첨부 목록에 표시(메일 전체 실패로 만들지 않음).
   - 저장 경로: `<dest_dir>/attachments/<short_hash>_<idx:02d>_<sanitized_filename>` (symlink/정션 `_check_output_path` 검증 + 스테이징 후 `os.replace()`).
   - `extractAttachments=True`이고 확장자가 `CONVERTIBLE_SOURCE_EXTS`이면 `studio/core/extractors.py`의 `extract_to_markdown()`을 호출해 `attachments/<name>.extracted.md`를 생성하고(실패 시 원본 첨부는 유지, 경고만 기록), 메일 Markdown의 `## 첨부 파일` 섹션에 상대 링크(`[report.xlsx](attachments/...)` 및 추출본 링크)를 기록한다.
   - 저장 후 기존 `_refresh_outlook_index()`가 원문 FTS/ONNX 색인을 갱신할 때 `attachments/*.extracted.md`도 자연스럽게 검색·인용 대상에 포함된다.
3. **UI (`studio/web/index.html`, `studio/web/outlook.js`)**:
   - 이메일 저장 옵션 영역에 체크박스 `문서 첨부파일 저장 및 텍스트 추출 (PDF·Office·HWP)` 추가(기본 해제 또는 사용자 선택 저장).

#### 5-B. 이미지 포맷·미리보기 발신자·기간 필터 보강
1. **`.bmp` 이미지 지원**: `outlook_mail.py`의 `IMAGE_EXTS`에 `".bmp"` 추가(Studio Vision OCR 지원 포맷과 일치).
2. **미리보기 Exchange DN 정제 (`outlook_mail.py:_table_previews`)**:
   - `senderEmail`이 `/O=` 또는 `/CN=`으로 시작하는 원시 X.500 DN인 경우, `_ex_smtp_cache`에 캐시된 SMTP가 있으면 치환하고, 없으면 미리보기 응답의 `senderEmail`을 빈 문자열로 정제해 UI가 깔끔하게 `senderName`을 표시하도록 한다.
3. **이메일 조회 직접 기간 지정 (`index.html`, `outlook.js`, `routes_outlook.py`)**:
   - `#email-days-select`에 `직접 지정(custom)` 옵션과 시작일/종료일(`input[type="date"]`) 입력 추가.
   - `routes_outlook.py`의 `_query_options()`에 선택적 `since`/`until`(ISO `YYYY-MM-DD`, 시작일 ≤ 종료일 검증) 지원 추가(`days`와 상호 배타 검증, 기존 `days` 호출 100% 유지).

---

### Slice 6 (P2): 트래커 추출 안정성 · 캐시 무결성 · 확장성 하드닝 (`H1`)

1. **마이크로배치 토큰 예산 및 대형 보고서 분리 (`studio/core/weekly_tracker.py`)**:
   - `_BATCH_SINGLE_THRESHOLD_CHARS = 4_000`: 전처리 본문이 4,000자 이상인 밀도 높은 보고서는 단독 배치로 분리.
   - `_extract_batch()`에서 다건 배치 호출 시 `max_tokens = min(8192, max(_EXTRACTION_MAX_TOKENS, 2048 * len(prepared)))`로 동적 조정해 JSON 출력 잘림 → 4건 단건 재호출 낭비를 방지.
2. **ONNX 제목 벡터 캐시 키 강화 (`studio/core/tracker_projection.py`)**:
   - `tracker_title_vectors()`의 `model_key`에 모델 파일명·크기뿐 아니라 토크나이저 파일명·크기 및 `pooling`, `document_prefix`/`passage_prefix`, `max_length`의 SHA-256 앞 12자를 포함해 전처리 옵션 변경 시 기존 벡터를 안전하게 무효화.
3. **장기 누적 클러스터링 상한 개선 (`studio/core/tracker_projection.py`)**:
   - 역색인 버킷 상한을 `80` → `240`으로 확대하고(메모리 트림 기준 `480 → 240`), 문서 빈도가 지나치게 높은 범용 한글 3-gram(예: 전체 관측치의 50% 이상 출현)이 비교 후보를 독점하지 않도록 최신순 + 토큰 일치 우선 정렬 적용.
   - `_MAX_TIE_BREAK_PAIRS`를 기본 `60`에서 `120`으로 상향하고, 상한 초과 시 **최신 주차에 가까운 경계 쌍부터 우선 선별**하도록 정렬.

---

## 4. 검증 및 테스트 계획

### 신규 추가 테스트

| 테스트 파일 | 추가할 검증 시나리오 |
| --- | --- |
| `tests/test_outlook_to_markdown.py` | ① `ExchangeUser.Department` 및 `PR_DEPARTMENT_NAME` 조회 → `sender_department` frontmatter 기록 ② `ex_dept_cache` 히트 시(빈 문자열 포함) COM 0회 재호출 ③ `_table_previews`에서 X.500 DN 정제 및 캐시 SMTP 치환 ④ `.bmp` 이미지 저장 ⑤ `save_attachments=True` 시 PDF/XLSX/TXT 저장·25MB 초과 스킵·symlink 거부 |
| `tests/test_studio_v2_outlook_tab.py` | ① `since`/`until` 직접 기간 조회 및 `days` 상호 배타 400 오류 ② `saveAttachments` + `extractAttachments` 연동 후 `attachments/*.extracted.md` 생성 및 FTS 검색 적중 |
| `tests/test_studio_v2_weekly_tracker.py` | ① **실제 Outlook 내보내기 포맷 회귀 테스트**: `department:` frontmatter 없는 `raw/outlook/받은_편지함/2026-12-18_xxx.md`에서 `받은_편지함`이 부서명으로 절대 잡히지 않고, 제목/GAL `sender_department`/`from:` 표시명/본문 순으로 정확히 분류 ② `[주간보고] 품질팀 12월 3주차`에서 `주간보고`가 아닌 `품질팀` 추출 ③ 항목별 부서가 추출된 보고서에서 `받은_편지함`이 `departments`·`missingCurrentWeek`에 유령 부서로 남지 않음 ④ `"공유드립니다.\n---원본 메시지---\n보낸 사람: ...\n실제 과제..."` 전달 메일 언래핑 및 `line_start` 원문 행 번호 일치 ⑤ 기한 초과(`today > due`) + 금주 보고 있음 → `overdue` 판정(Alibi 미실행), 누락 ≥ `drop_weeks` → `silent_drop` 판정 ⑥ 마이크로배치 동적 `max_tokens` 및 4,000자 대형 보고서 단독 배치 분리 ⑦ `tracker_title_vectors` `model_key`에 토크나이저/프리픽스 변경 시 캐시 미스 |
| `tests/studio_tracker_frontend.mjs` | ① `overdue` KPI/레이더 버킷 렌더링 ② `폴더 · 보고서 관리` 다이얼로그의 추적 규칙(`subjectKeywords`, `departmentAliases`, `dropWeeks`, `stalledWeeks`) 로드·검증·저장 ③ `createTrackerPipelineDeck` 워커 라벨(`건 완료`), 스테이지 클릭 시 칸반 필터링, `data-state` 속성 + CSS 규칙 존재 검증 ④ 엄격 CSP 검사 통과 |
| `tests/studio_outlook_frontend.mjs` | ① 직접 기간 지정(`custom`) UI 전환 및 `since`/`until` 페이로드 검증 ② `문서 첨부파일 저장` 체크박스 페이로드 전달 ③ 엄격 CSP 검사 통과 |

### 완료 기준 (Definition of Done)

```sh
# 1. Outlook · 트래커 집중 테스트
.venv/bin/python -m unittest tests/test_outlook_to_markdown.py tests/test_studio_v2_outlook_tab.py tests/test_studio_v2_weekly_tracker.py
node tests/studio_outlook_frontend.mjs
node tests/studio_tracker_frontend.mjs

# 2. 전체 저장소 회귀 및 스킬/문서 게이트
.venv/bin/python scripts/manage_skills.py check
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -S .agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py --repo-root . gate --gear full
```

---

## 5. 권장 실행 순서 및 롤아웃 전략

작업 범위와 리스크를 제어하기 위해 **3개 단계(PR/배치)**로 나누어 순차 적용하고 각 단계마다 전체 테스트를 통과시킨다.

1. **1단계 (P0 버그 일괄 패치 — Slice 1 + Slice 2 + Slice 3)**
   - 가장 체감이 큰 **부서 오인식(`받은_편지함`)**, **전달 메일 본문 잘림**, **기한 초과 오분류**, **관제데크 CSS/라벨/필터 불일치**를 한 번에 해결.
   - 적용 후 사용자는 기존 `raw/outlook/받은_편지함/` 폴더에서 **재동기화(또는 추적 규칙 변경)**만으로 정상 부서 분류를 즉시 체감할 수 있음.
2. **2단계 (P1 실무 기능 보강 — Slice 4 + Slice 5)**
   - **주간 트래커 설정 UI**(부서 별칭·제목 키워드·주차 임계치) 노출 + **Outlook 비이미지 첨부 저장/추출** + **직접 기간 지정** + **이메일 저장 후 트래커 배지 자동 갱신**.
3. **3단계 (P2 안정성·확장성 하드닝 — Slice 6)**
   - 배치 토큰 스케일링, ONNX 벡터 캐시 키 강화, 장기 클러스터링 상한 보강 및 관련 문서(`studio/README.md`, `docs/FEATURES.md`, `docs/CURRENT_STATE.md`, `wiki/_meta/log.md`) 동기화.
