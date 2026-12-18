---
status: completed
source_of_truth: false
last_updated: 2026-12-18
superseded_by: N/A
---

# Studio v2 Outlook 이메일 → `raw/` 저장 1단계 고속화 구현 계획

## 배경 및 목표

Classic Outlook 이메일을 `raw/outlook/` Markdown으로 내보낼 때 발생하는 6대 병목(파일별 `os.fsync()` 및 상위 경로 전수 `lstat`, 100건마다 전체 인덱스 `lstat` 및 500건 청크마다 워크스페이스 인덱스 재로드, 이미지 임시 저장 후 재쓰기 이중 I/O, 단일 스레드 직렬 처리, EX SMTP 캐시 미저장·청크별 휘발, `iter_messages()`의 `folder.Items` 전수 오픈)을 **외부 의존성 0개·기존 보안/테스트 계약 100% 보존** 조건으로 해소한다.

2단계(`.ost` 직접 파싱 / Microsoft Graph API)는 실행 중 Outlook의 배타적 파일 잠금 및 사내 M365 관리자 동의(Admin Consent) 장벽으로 보류하고, Classic Outlook COM 제약(4~32KB `PT_BINARY`/`GetProperties` 상한, 한국어 Windows 로캘 `Table.Restrict` 오류, `GetArray()` SAFEARRAY 전치)을 피해 가는 1단계 하드닝 패치를 구현한다.

## 기대 성능 개선

- 신규 대량 메일(이미지 포함): 약 **4~10배** 가속 (Defender/OneDrive 환경에서 체감 폭 최대)
- 기저장 메일이 많은 증분/재동기화: 약 **15~40배** 가속

## 구현 축 (5개 영역)

### 1. 디스크 I/O 및 인덱스 $O(1)$ 증분 최적화
- `studio/core/outlook_mail.py`:
  - `atomic_write_bytes(target, data, *, fsync=True, validate_dir=True)` 확장.
  - `export_messages_to_raw()`는 배치 시작 시 `target_dir`/`assets_dir` 상위 체인을 1회만 검증하고, 개별 `.md`·이미지는 `fsync=False, validate_dir=False`로 단일 `_check_output_path()` + `tmp + os.replace()` 원자적 쓰기만 수행한다. `.outlook_export_index.json` 커밋 시점에만 `fsync=True`를 유지한다.
  - `_load_export_index_with_stamps()`와 `_save_export_index(..., stamps=...)`를 도입해 누적 전체 파일 `lstat` 재계산($O(N^2)$)을 제거하고, 신규 커밋 파일의 `[size, mtime_ns]`만 증분 갱신한다.
- `studio/api/server.py`, `studio/api/routes_outlook.py`:
  - `StudioServerApp`에 `batchId` 단위 워크스페이스 인덱스 캐시(`by_dir` + `workspace_skip_keys`)를 도입해 500건 청크 재로드와 청크 내 `load_workspace_outlook_index()` ↔ `load_destination_index()` ↔ `legacy_parent_keys()` 중복 스캔을 제거한다.
  - 배치 완료(`skip_refresh=False`) 또는 취소 시 캐시를 즉시 해제한다.

### 2. 이미지 단일 쓰기 직행 (`assets/.outlook-att-*.tmp` → `os.replace`)
- `PR_ATTACH_DATA_BIN`은 Classic Outlook에서 4~32KB 초과 시 `MAPI_E_NOT_ENOUGH_MEMORY` 예외를 유발하므로 사용하지 않는다.
- `AttachmentData.staged_path`를 추가하고, `iter_messages()` / `iter_messages_by_refs()` / `_extract_mail_item()`에 `asset_staging_dir` 옵션을 지원한다.
- `asset_staging_dir`가 주어지면 `att.SaveAsFile()`을 최종 `assets/` 내부 임시 파일로 1회 직행하고, 워커가 크기 필터(`min_image_bytes`) · OCR(임시 디렉터리 재복사 제거) · `os.replace()` 승격을 수행한다. 취소·오류·스킵 시 미승격 `.tmp` 파일은 `finally`에서 반드시 삭제한다.
- `asset_staging_dir=None`일 때는 기존 `content_bytes` 경로를 유지해 CLI/테스트 하위 호환을 보장한다.

### 3. 스칼라 메타데이터·첨부 속성 `PropertyAccessor.GetProperties()` 배치 RPC
- `HTMLBody`는 32KB 초과 잘림/코드페이지 이슈를 피하기 위해 기존 `item.HTMLBody`를 유지한다.
- 메일 스칼라 메타데이터(`Subject`, `SenderName`, `SenderEmailType`, `SenderEmailAddress`, `PR_SENDER_SMTP_ADDRESS`, `To`, `CC`, `ConversationTopic`, `PR_INTERNET_MESSAGE_ID`)와 첨부 속성 3종(`PR_ATTACH_CONTENT_ID`, `PR_ATTACH_CONTENT_LOCATION`, `PR_ATTACH_FLAGS`)을 `GetProperties([...])` 1회 호출로 묶되, 비문자열/음수 HRESULT 에러 코드 반환 시 개별 `getattr()`/`_safe_com_prop()`로 안전 폴백한다.

### 4. Producer-Consumer 병렬 파이프라인
- `export_messages_to_raw(..., workers=4)`:
  - 호출 스레드(COM STA 스레드)가 Producer로 `messages`를 순회하며 중복 키 선점(`in_flight_keys`) 후 유계 큐(`queue.Queue(maxsize=32)`)에 투입한다.
  - 백그라운드 워커 스레드(기본 4개)가 `cid:` 치환, `html2text`, 이미지 승격/OCR, `.md` 쓰기를 병렬 수행한다.
  - 공유 상태(`existing`, `stamps`, `exported`/`skipped`/`failed`, 100건 주기 `_flush_index()`, SSE `on_progress`)는 Lock으로 직렬화하며, `routes_outlook.py`의 `progress()`/`skip()` 역시 Lock으로 보호한다.

### 5. EX SMTP 캐시 선조회·저장 수정 및 `iter_messages()` MAPI Table 선필터
- `_resolve_sender_email()`에서 `ex_cache` 조회를 `PR_SENDER_SMTP_ADDRESS` COM 호출 앞으로 옮기고, `PR_SENDER_SMTP_ADDRESS` 결과도 `ex_cache[raw_addr]`에 저장한다.
- `StudioServerApp`에 앱 전역 `_outlook_ex_smtp_cache`를 보관해 `create_outlook_service()`가 모든 요청/청크에 공유한다.
- `iter_messages()`는 `Table.Restrict()`/`GetArray()` 대신 이미 검증된 `_preview_table()` + `_sort_received(table, table=True)` + `_table_rows(table)` + 내림차순 조기 `break`로 스킵·기간 외 메일을 사전 차단하고, 통과한 건만 `GetItemFromID()`로 연다(미지원 시 `folder.Items` 자동 폴백).

## 검증 계획
- 기존 `tests/test_outlook_to_markdown.py`, `tests/test_studio_v2_outlook_tab.py`, `tests/studio_outlook_frontend.mjs` 통과.
- 신규 단위 테스트: `GetProperties` 배치 + 부분 오류/대용량 `To` 폴백, `stamps` 증분 갱신(기등록 파일 재-`lstat` 0회), `batchId` 청크 간 인덱스 캐시 재사용, `SaveAsFile` 직행 및 실패/취소 시 `.tmp` 정리, Producer-Consumer 병렬 중복·취소 정합성, `_resolve_sender_email` 캐시 히트 시 COM 0회 호출, `iter_messages()` MAPI Table 사전 스킵.
- `ruff check`, 전체 Studio v2 테스트, `git diff --check`, 독립 코드 리뷰(Codex critique) 완료 후 커밋 및 푸시.
