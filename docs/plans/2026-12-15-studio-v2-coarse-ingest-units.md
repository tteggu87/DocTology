---
status: completed
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Studio v2 위키화 통문서 우선 분할 및 다중 구간 통합 개선 계획

## 구현 및 검증 결과

- 2026-12-15 구현 완료. 65,536바이트 경계까지는 통문서로 처리하고, 초과 시 인접 섹션을 순서대로 묶는다. 단일 초대형 섹션의 분할 구간은 영향 비교에서 하나의 섹션으로 묶는다.
- 워커는 재개·충돌 재작성 때도 전체 계획 기준 위치를 사용한다. 목차는 원문 해시를 확인한 뒤 실행 중 메모리에서만 공유한다. 같은 원문에서 한 페이지로 모인 초안도 순서대로 통합하며, 서로 다른 원문이 합류할 때만 충돌 검토가 발생한다.
- [경계·목차·표](../../tests/test_studio_v2_structure.py), [초안과 통합](../../tests/test_studio_v2_ingest_graph.py), [취소·재개](../../tests/test_studio_v2_ingest_cancel.py), [선택 재사용](../../tests/test_studio_v2_incremental.py), [영향 비교](../../tests/test_studio_v2_source_impact.py) 회귀 검증을 추가·보강했다. 병합은 모의 모델로 호출 순서, 결과 적용, 오류 시 대체 동작을 검증했다.
- Studio 테스트 450건 중 449건 통과, Windows 전용 1건 건너뜀. Outlook 13건 통과. 전체 단위 테스트 1,018건 중 1,015건 통과, 3건 건너뜀. 임의로 생성한 UTF-8 문서 500건에서 구간 한도·연속성·무손실 복원을 확인했다.
- 스킬 구성 검사와 Studio·Outlook 범위의 Ruff 검사, `git diff --check` 통과. 변경 파일 전체를 명시한 Repo Docs 게이트에서 오류 0건, 경고 0건을 확인했다.
- 전체 `ruff check studio/ tests/`는 변경하지 않은 `tests/test_wiki_dashboard_*.py` 7개 파일에서 112건을 보고했다. 변경 전 커밋에서도 동일한 112건이 재현됐다.

## 배경 및 문제 정의

커밋 `d791a97` (`revert: restore 64 KiB whole-page chunking`)에서 `llm-wiki-bootstrap` / `llm-wiki-loop` 계층은 작은 문서까지 헤딩·8 KiB 단위로 잘게 쪼개던 PageIndex식 미세 분할을 버리고 **64 KiB 통문서 기준**으로 복구했다.

변경 전 Studio v2의 `WikiIngestGraph` ([`studio/core/units.py`](../../studio/core/units.py), [`studio/graphs/ingest_graph.py`](../../studio/graphs/ingest_graph.py))는 다음 4가지 구조로 인해 과도한 파편화가 발생하고 있었다.

1. **무조건 헤딩별 분할 + 16 KiB 절단**: 문서 전체가 5~6 KiB인 짧은 메일·PPT 추출본도 모든 `#`~`######` 헤딩마다 별도 `SourceUnit`으로 쪼개고, 16 KiB 초과 섹션은 `(part 1/3)`, `(part 2/3)`로 기계 절단했다.
2. **문맥 없는 격리 초안 작성**: 병렬 워커(`_draft_single_unit`)가 전체 목차나 앞뒤 구간 정보 없이 잘린 조각 하나만 받기 때문에, 약한/소형 모델이 "문서가 잘려 불완전하다"고 오판·`omit`하거나 조각마다 제각각 `target_path`·중복 서론을 생성했다.
3. **단일 소스 다중 조각의 기계적 이어붙이기**: `_merge_drafts()`가 `bool(existing_text.strip()) or len(distinct_sources) > 1`일 때만 시맨틱 병합을 실행해, 신규 단일 소스에서 쪼개진 `part 1/2/3`은 LLM 정리 없이 H1→H2 강등 문자열 결합만 수행했다.
4. **RPM/TPM 낭비**: 1회 호출로 끝날 짧은 문서가 소제목 수만큼 다중 호출되어 사내 50 RPM / 500k TPM 환경에서 429 지연과 속도 저하를 유발했다.

## 설계 원칙 및 경계

- **64 KiB 통문서 기준 일치**: `max_unit_bytes` 기본값을 `llm-wiki-bootstrap`/`llm-wiki-loop`과 동일한 `65536` (64 KiB)으로 맞춘다.
- **기존 안전 경계 100% 보존**: 병렬 워커 슬롯, SQLite 체크포인트 재개, `source_hashes` 기반 증분 스킵, `reusable_units` 선택 재사용, `cross_source_conflict` 인터럽트, 순수 Python 게이트, 포인터 전용 상태(원문 본문 미저장), 대형 표/개요 선행 컨텍스트(`_context_ranges`)를 그대로 유지한다.
- **스킬 분리 유지**: `.agents/skills/*`는 수정하지 않는다.

## 구현 계획

### 1. 통문서 우선 + 굵은 섹션 패킹 (`studio/core/units.py`)
- `split_source_units(..., max_unit_bytes: int = 65536)` 기본값을 `65536`으로 상향.
- **통문서 우선**: 비어 있지 않은 문서 전체 크기가 `max_unit_bytes` 이하이면 헤딩 개수와 무관하게 **단 1개의 `SourceUnit`**으로 반환한다 (`start_byte=0, end_byte=len(data)`, `heading_path`는 펜스 밖 첫 헤딩 제목 또는 `"(root)"`).
- **굵은 섹션 패킹(Greedy Packing)**: `max_unit_bytes`를 초과하는 대형 문서만 펜스 인식 ATX 헤딩 섹션으로 스캔한 뒤, 인접 섹션들을 `max_unit_bytes` 예산 안에 최대한 묶어 최소 개수의 굵은 구간으로 분할한다.
  - 단일 섹션 자체가 `max_unit_bytes`를 초과할 때만 `_split_utf8_safe`로 문단/줄/UTF-8 경계 분할하고, `_context_ranges`로 표 머리글·한국어 개요(`1. → 가. → 1)`) 선행 컨텍스트를 그대로 유지한다.
  - 모든 구간은 연속·비중복이며 `"".join(read_unit_text(...)) == 원본`과 결정론적 동일성을 유지한다.

### 2. 워커 문맥 보강 및 단일 소스 다중 구간 시맨틱 병합 (`studio/graphs/ingest_graph.py`)
- `WikiIngestGraph.__init__`의 `max_unit_bytes` 기본값을 `65536`으로 맞춘다.
- `_draft_single_unit`에 같은 소스의 구간 위치(`chunk_index / total_source_units`)와 경량 문서 목차(펜스 밖 헤딩 목록, 최대 30개·1,500자)를 전달한다(원문 본문 중복 금지, 포인터 상태 불변).
- 다중 구간(`total_source_units > 1`) 프롬프트에 명시적 규칙 추가:
  - 현재 입력이 대형 문서의 일부 구간임을 알리고, 앞뒤 내용 부재를 이유로 "잘림/불완전" 평가나 실질 내용 `omit`을 금지.
  - 임의의 `*-part1.md`, `*-part2.md` 파일 분리 생성을 금지하고 `Default Target` 또는 기존 주제 페이지로 일관되게 수렴하도록 안내.
  - 위키 제목에 `(part k/n)` 같은 기계 라벨을 넣지 않도록 지시.
- `_merge_drafts`에서 `needs_semantic_merge = bool(existing_text.strip()) or len(distinct_sources) > 1 or len(draft_texts) > 1`로 확장해, 같은 소스에서 2개 이상 구간이 한 타깃으로 모였을 때도 1회 시맨틱 통합 병합으로 중복 서론·단절을 제거한다.
- 단, `conflicts` 판정은 기존대로 `len(distinct_sources) > 1` (교차 소스 충돌)에만 적용해 단일 소스 다중 구간이 불필요한 충돌 인터럽트를 유발하지 않게 유지한다.
- 결정론적 `fallback_text`에서도 `(part k/n)` 계열 기계 접미사가 보조 제목에 남지 않도록 정제한다.

### 3. 변경 영향 미리보기 정합성 (`studio/core/impact.py`)
- `source_impact(root, store, relative, *, max_unit_bytes: int = 65536)`에 선택적 `max_unit_bytes` 인자를 추가해 기본값은 `65536`으로 `split_source_units` / `WikiIngestGraph`와 일치시키고, 소형 픽스처 테스트에서도 멀티구간 영향 비교를 검증할 수 있게 한다.

### 4. 테스트 및 문서 동기화
- 기존 테스트에서 50바이트 소형 문서가 헤딩마다 쪼개진다는 구 전제에 의존하는 멀티유닛 테스트(`test_studio_v2_ingest_graph.py`, `test_studio_v2_structure.py`, `test_studio_v2_incremental.py`, `test_studio_v2_source_impact.py`, `test_studio_v2_ingest_cancel.py` 등)를 명시적 `max_unit_bytes` 또는 대형 픽스처로 정비해 기존 안전 계약(선택 재사용, 영향 비교, 취소, 표 선행 컨텍스트, 체크포인트 재개)을 100% 유지한다.
- 신규 회귀 테스트 추가:
  1. 64 KiB 이하 다중 헤딩 문서/이메일/PPT 추출본 → 1 Unit 통째 처리(파편화 0).
  2. 64 KiB 초과 다중 섹션 대형 문서 → Greedy Packing으로 최소 구간 수 생성, UTF-8 무손실 재조립, 표/개요 선행 컨텍스트 보존.
  3. 다중 구간 워커 프롬프트에 전체 목차·구간 위치(`k/N`)·불완전 오판 방지 지침 포함 검증.
  4. 단일 소스 다중 구간 합본 시 시맨틱 병합 호출 + `cross_source_conflict` 미발생 검증.
- [`docs/CURRENT_STATE.md`](../CURRENT_STATE.md), [`docs/repo-map/MODULES.md`](../repo-map/MODULES.md), [`wiki/_meta/log.md`](../../wiki/_meta/log.md) 동기화.

## 완료 기준

- `.venv/bin/python -m unittest discover -s tests -p "test_studio*.py"` 전체 통과
- `.venv/bin/python -m unittest tests/test_outlook_to_markdown.py` 통과
- `ruff check studio/ tests/` 통과
- `python3 scripts/manage_skills.py check` 통과
- Repo Docs `gate --changed-files` 오류 0 / 경고 0 및 `git diff --check` 통과
