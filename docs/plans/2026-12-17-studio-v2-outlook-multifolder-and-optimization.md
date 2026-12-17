---
status: completed
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Studio v2 Outlook 다중 폴더 선택 및 불러오기·저장 성능 최적화 계획

## 구현 및 검증 결과

- 2026-12-17 구현 완료 및 `paperthin:sip` 감사 지적 사항(High 4건·Medium 6건) 반영.
- [Classic Outlook 코어](../../studio/core/outlook_mail.py):
  - `list_folders()`: 비메일 폴더(`DefaultItemType != 0`) 제외(루트 스토어 하위 탐색 유지), `PropertyAccessor.GetProperties([0x36020003, 0x36030003])` 배치 카운트 조회 및 `Items.Count` 폴백, `FolderInfo.depth` 추가.
  - `_resolve_sender_email()`: 실제 발신자 전용 속성(`PR_SENDER_SMTP_ADDRESS`, `0x5D01001F`) 우선 조회(대리 발송 속성 `0x5D02001F` 미혼용) + EX DN 인메모리 캐시(`_ex_smtp_cache`)로 `GetExchangeUser()` 중복 RPC 제거.
  - `list_multi_folder_previews()`: 무필터 `Folder.GetTable()` + UTC `PR_MESSAGE_DELIVERY_TIME` (`0x0E060040`) 컬럼 + `Table.Sort`(`0x0E060040` → `ReceivedTime` → `[ReceivedTime]`) + `GetNextRow()` / `Row.GetValues()` 우선 읽기(열 우선 2D `GetArray()` 전치 폴백 및 `Items` 폴백)로 Windows 로캘·시차·배열 전치 오류를 방지하고, 다중 폴더 병합·중복 제거·최신순 정렬을 수행한다. 하위 폴더 미리보기에서는 기존 단일 폴더 저장본(부모 폴더 인덱스)도 읽기 전용으로 함께 대조한다.
  - `iter_messages_by_refs()`: 폴더 전체 스캔 없이 `EntryID`/`StoreID`로 직접 조회(`GetItemFromID`)하고, `NotImplementedError`는 상위로 재전파해 라우트가 미처리 참조만 폴더 스캔으로 폴백하도록 보장한다. `skip_dedup_keys` 사전 스킵, `0 < att.Size < min_image_bytes` 조기 스킵, 배치당 임시 디렉터리 1개 재사용, 가시 HTML 본문 존재 시 불필요한 `Body` COM 접근 생략을 적용했다.
  - `_load_export_index()` / `_save_export_index()`: 파일 크기·수정시각 지문(`stamps`)이 일치하는 기등록 `.md`만 재오픈을 생략하고, 지문이 없거나 외부에서 교체된 `.md`는 헤더를 다시 읽어 키를 복구한다.
- [Outlook HTTP/SSE 라우트](../../studio/api/routes_outlook.py): `folders`/`items` 다중 폴더 요청과 기존 단일 `folder` 요청을 모두 지원하며, 다중 대상 폴더 저장 시 누적 SSE 진행률과 완료 후(신규 저장이 있을 때) 1회 검색 색인 갱신을 수행한다.
- [이메일 탭 UI](../../studio/web/outlook.js), [마크업](../../studio/web/index.html), [스타일](../../studio/web/styles.css): Strict CSP를 유지하며 폴더 검색·정렬·빈 폴더 숨김·체크박스 다중 선택·선택 폴더 총 메일 수 요약, 메일 목록 필터·조회 소요 시간·출처 폴더 배지를 추가했다.
- 검증:
  - `.venv/bin/python -m unittest tests/test_outlook_to_markdown.py tests/test_studio_v2_outlook_tab.py`: 27건 통과(독립 리터럴 COM 픽스처, 열 우선 1·9·11행 `GetArray()` 전치, `NotImplementedError` 부분 폴백, 기존 부모 저장본 호환, 교체 `.md` 지문 재스캔 포함).
  - `node tests/studio_outlook_frontend.mjs`: 통과(Strict CSP 정적 검사 포함).
  - 실제 `StudioServerApp` + headless Chromium(1440×900 및 390×844): 빈 폴더 숨김·정렬·다중 선택·병합 조회·메일 필터·다중 폴더 SSE 저장 확인, 가로 넘침 0px, 콘솔 오류 0건, CSP 위반 0건.
  - 전체 Studio v2 테스트, `node --check studio/web/*.js`, `ruff check`, `scripts/manage_skills.py check`, `git diff --check`, Repo Docs 게이트 검증 완료.
- 남은 실환경 검증: macOS 개발 환경에서는 실제 Windows Classic Outlook MAPI COM(`GetTable`, `Row.GetValues`, `0x0E060040`, `GetProperties`, `GetItemFromID`, 사내 Exchange GAL)을 직접 실행할 수 없으므로 Windows 호스트에서 현장 확인이 필요하다.

## 배경 및 목표

기존 Studio v2 **이메일** 탭은 단일 드롭다운으로 1개 폴더만 선택할 수 있었고, Classic Outlook COM 호출 과정에서 (1) `MailItem` 개별 오픈·`GetExchangeUser()` 중복 RPC·`Attachments` 전체 순회, (2) 선택 메일 저장 시 폴더 전체 재스캔, (3) `list_folders()`의 비메일 폴더 및 `Items.Count` 반복 호출, (4) `_load_export_index()`의 기존 `.md` 전량 재오픈, (5) 초소형 이미지 임시 저장 및 불필요한 `Body` 조회가 병목이었다.

본 작업은 **폴더 검색·정렬·체크박스 다중 선택 UX**를 도입하고, **Classic Outlook COM·디스크 전 구간의 병목을 하위 호환과 안전 경계를 유지하면서 최적화**하는 것을 목표로 한다.

## 설계 원칙 및 경계

1. **하위 호환성**: 기존 단일 `folder: str` API 요청과 [독립 CLI](../../scripts/outlook_to_markdown.py) 계약을 유지한다. 고속 COM API(`GetTable`, `GetProperties`, `GetItemFromID`)가 없거나 거부되는 환경에서는 기존 `Items` 경로로 자동 폴백한다.
2. **보안 및 파일시스템 경계**: 모든 저장 경로는 `_outlook_destination()`과 `_check_output_dir()` / `_check_output_path()`를 거쳐 `raw/outlook/<subdir>` 내부 일반 파일·디렉터리만 허용한다. UI는 Strict CSP(`innerHTML`/`outerHTML`/`.style.`/`setAttribute("style", ...)` 금지)를 준수한다.
3. **스킬 분리 유지**: `.agents/skills/*`는 수정하지 않는다.

## 구현 계약 요약

- **조회 (`POST /api/v2/outlook/messages`)**: `folders: list[str]`(권장)와 `folder: str`(하위 호환)를 수용한다. `subfolders=true`에서 부모·자식을 동시 선택하면 부모 경로 1회만 순회한다. 다중 폴더 결과는 `receivedAt` 최신순 병합 후 `limit`을 적용하며 각 메일에 `outputRelDir`, `hasAttachments`, `attachmentDetailsAvailable`과 조회 `timings`를 반환한다.
- **저장 (`POST /api/v2/outlook/export`, `/export/stream`)**: 브라우저가 선택한 메일이 2,000통 이하이면 `items`(`entryId`, `storeId`, `folderPath`, `dedupKey`)로 폴더 전체 스캔 없이 ID 기반 직접 조회를 우선 사용하고, 2,000통 초과 또는 `GetItemFromID` 미지원 시 미처리 항목만 폴더 스캔으로 폴백한다. 각 메일은 원본 폴더에 대응하는 `raw/outlook/<subdir>/`에 저장되며 신규 저장이 1건 이상일 때만 완료 직전 1회 검색 색인을 갱신한다.
- **사용자 안내 및 문서**: 상세 사용법과 선택·필터 규칙은 [Studio v2 안내](../../studio/README.md#outlook-이메일-가져오기)에, 현황과 분기 책임은 [현재 상태](../CURRENT_STATE.md)와 [데이터 흐름](../repo-map/DATA_FLOW.md)에 유지한다.
