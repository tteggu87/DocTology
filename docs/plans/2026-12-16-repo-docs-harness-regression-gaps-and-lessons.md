---
title: Repo Docs CLI 회귀 대조(regressed_checks)·누락 검토(completeness_gaps)·검증 교훈(verified_lessons / lessons.yaml) 확장 계획
type: implementation-plan
plan_id: PLAN-2026-12-16-REPO-DOCS-HARNESS
status: active
last_updated: 2026-12-16
decision_refs: []
evidence_refs: []
---

# PLAN-2026-12-16-REPO-DOCS-HARNESS: Repo Docs CLI 회귀 대조·누락 검토·검증 교훈 확장

## Outcome

`repo_docs.py`의 표준 라이브러리·런타임 중립·비-LLM 원칙과 45줄 이하 `AGENTS.template.md` 계약을 유지하면서, 다음 세 가지 결정론적 하네스 센서를 추가한다.

1. **`verify` 직전 기준선 대비 회귀 대조 (`regressed_checks`)**: `state/repo_docs_verification.json` 덮어쓰기 직전에 직전 실행 기록과 대조하여, 직전 `passed`에서 이번 `failed`/`timed_out`으로 새로 깨진 체크를 즉시 식별한다.
2. **`review-packet` 기계적 누락 검토 (`completeness_gaps`)**: 추가 LLM 호출 없이 `impact`, `impacted_features`, `verification_evidence`, `verify_commands`를 교차 대조해 누락된 문서·미검증 기능·미수정 테스트 신호를 읽기 전용(`[R]`)으로 보고한다.
3. **`loop` 해결 증거 교훈 추출 (`verified_lessons`) 및 선택적 휴면 교훈 정책 (`intelligence/policies/lessons.yaml`)**: `loop`에서 실제로 막혔다가 해소된 블로커와 사람 `steer` 후 통과한 이력을 `invariant`/`domain`으로 분류해 추출하고, 영구 승격된 교훈은 선택적 YAML(`intelligence/policies/lessons.yaml`)에 두어 `orient --paths`·`impact`·`review-packet`이 해당 `paths`를 건드릴 때만 휴면 해제(surface)한다.

## Scope

### 1. `verify()` — `regressed_checks` (JSON 기준선 대조)
- 대상: `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `verify()`가 `state/repo_docs_verification.json`을 기록하기 직전, 기존 파일이 유효한 `verification_evidence` 스키마·다이제스트를 가지면 이전 체크 상태 맵(`{name: status}`)을 읽는다.
- 이번 실행 결과(`data["checks"]`) 중 이전 상태가 `"passed"`였는데 이번에 `"passed"`가 아닌(`"failed"` 또는 `"timed_out"`) 체크를 `data["regressed_checks"]` 리스트로 반환한다.
  - 각 항목: `{"name": str, "previous_status": "passed", "current_status": str, "code": str | None}`
- 이전 검증 파일이 없거나 손상/다이제스트 불일치이면 `regressed_checks: []`로 안전하게 처리하며 기존 동작을 깨뜨리지 않는다.
- `--dry-run` 또는 선택된 체크가 0건일 때도 `regressed_checks: []`를 유지한다.

### 2. `review-packet` — `completeness_gaps` (읽기 전용 누락 검토자)
- 대상: `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `review_packet()` 반환 `data`에 `completeness_gaps` 객체를 추가한다(파일 쓰기 없음, `[R]` 불변 유지).
- 구성 필드:
  - `missing_doc_surfaces`: `impact["required_doc_surfaces"]` 중 `changed_files`에 포함되지 않은 경로(단, 디렉터리 접두사 예: `"intelligence/"`는 해당 접두사 하위 파일이 `changed_files`에 하나라도 있으면 충족으로 판정).
  - `unverified_features`: `impacted_features` 중 최신 유효 `state/repo_docs_verification.json`에서 통과 기록이 없거나(매칭되는 `feature_checks` 결과 없음 또는 실패), 기록의 `changed_files`가 현재 변경 파일의 해당 기능 소유 경로를 덮지 못하는 기능 목록(`[{"id": ..., "name": ..., "reason": "no_verification_record" | "check_not_passed" | "stale_for_changed_files"}]`).
  - `untouched_test_signals`: `impacted_features` 중 기능 `owners` 파일이 `changed_files`에 포함되어 있으나, 해당 기능 `verify_commands`에서 `verification_command_paths()`로 추출한 테스트 경로(또는 일반 테스트 경로)가 `changed_files`에 0건인 항목(`[{"id": ..., "name": ..., "expected_test_paths": [...]}]`).
- `packet_digest`는 기존 결정론적 계약(`changed_files`, `diff_stat`, `diff_excerpt`, `feature_invariants`)을 유지해 하위 호환을 깨뜨리지 않는다.

### 3. `loop` — `verified_lessons` 추출 및 선택적 `intelligence/policies/lessons.yaml` 휴면 매칭
- **3A. `loop` 해결 증거 교훈 추출 (`verified_lessons`)**
  - `loop_step()`이 `history` 항목을 기록할 때, 실패 라운드의 경우 짧은 `blockers` 요약(최대 3개, 각 `{"source", "code", "name", "message"}` — `output_tail(..., 160)` 및 `scrub_secrets` 적용)과 `impacted_features` ID 목록(최대 5개)을 함께 보존한다. (이전 상태 파일과의 하위 호환 유지: 없는 필드는 빈 리스트로 읽는다.)
  - `loop_result()`는 `history`와 `audit_log`를 순회해 **해결 증거가 확인된 교훈(`verified_lessons`)**만 계산해 반환한다.
    - 추출 조건: (a) 라운드 `i`에서 `blocker_fingerprint`가 기록된 뒤 이후 라운드 `j > i`에서 해당 지문이 사라졌거나(`status == "ok"` 또는 지문 변경), (b) `steer` 이벤트(사람 메모) 이후 라운드에서 `status == "ok"`에 도달한 경우.
    - 분류 규칙(`scope`):
      - `"invariant"`: 블로커 `source`가 `"harness"`, `"validator"`, `"verify"`이면서 공통 인프라/검증 실패이거나 `impacted_features`가 비어 있는 경우 → 승격 제안 대상(`suggested_target: "intelligence/policies/harness.yaml"`).
      - `"domain"`: 특정 `impacted_features`에 국한된 블로커이거나 사람 `steer` 메모가 도메인 수정과 연결된 경우 → 승격 제안 대상(`suggested_target: "intelligence/policies/lessons.yaml"`).
    - 각 항목 필드: `{"scope": "invariant" | "domain", "blocker_fingerprint": str | None, "resolved_at_round": int, "summary": str, "steer_note": str | None, "feature_ids": [...], "suggested_target": str}`.
    - CLI는 어떤 규범 파일(`AGENTS.md`, `harness.yaml`, `lessons.yaml`)도 자동 수정하지 않는다.
- **3B. 선택적 휴면 교훈 정책 (`intelligence/policies/lessons.yaml`)**
  - 기본 경로: `DEFAULT_LESSONS = "intelligence/policies/lessons.yaml"` (파일이 없으면 조용히 무시, 오류 없음).
  - `repo_docs_yaml.py`의 `parse_simple_yaml()`로 파싱하며 스키마를 검증한다.
    - 최상위 허용 키: `metadata`, `lessons`
    - 각 `lessons` 항목 허용 키: `id`(필수 비어 있지 않은 문자열), `scope`(`"invariant"` | `"domain"`, 기본 `"domain"`), `paths`(필수 비어 있지 않은 문자열 리스트), `rule`(필수 비어 있지 않은 문자열), `verified_by`(선택 문자열), `source_note`(선택 문자열), `status`(`"active"` | `"retired"`, 기본 `"active"`).
  - **휴면 매칭 규칙(Zero-Pollution Pull):**
    - `status == "active"`인 항목만 대상으로 하며, `paths` 중 하나라도 대상 경로(`path_prefix_matches` 또는 `"."`)와 일치할 때만 반환한다.
    - 연결 지점:
      - `orient --paths ...`: 지정된 경로와 매칭되는 `active_lessons`가 있을 때만 `data["matched_lessons"]`에 포함(없거나 `--paths` 미지정 시 빈 리스트 또는 생략 없이 일관된 키 제공, `trim_orient` 예산 초과 시 트리밍 지원).
      - `impact`: `changed_files`와 매칭되는 `matched_lessons`를 `data["matched_lessons"]`에 포함(파일이 없을 때는 키 생략 또는 빈 리스트 — 기존 회귀 테스트와 호환되게 `lessons.yaml`이 존재할 때만 키 포함).
      - `review-packet`: `changed_files`와 매칭되는 `matched_lessons`를 `data["matched_lessons"]`에 포함(`lessons.yaml` 존재 시).
    - `lessons.yaml`이 존재하지만 문법·스키마 오류가 있으면 `diagnostics["lessons_warning"]`에 기록하고 읽기 전용 명령(`orient`, `impact`, `review-packet`)을 깨뜨리지 않는다.
- **3C. 템플릿 및 문서 동기화**
  - `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/lessons.template.yaml` 추가.
  - `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md` 및 `references/retrieval-and-templates.md`에 `regressed_checks`, `completeness_gaps`, `verified_lessons`, 선택적 `lessons.yaml` 계약 문서화.
  - `SKILL.md`는 255줄 이하, `assets/AGENTS.template.md`는 45줄 이하 제약을 엄격히 유지한다(필요 시 `SKILL.md`는 변경 없이 `references/`로 안내 유지).
  - 기존 회귀 테스트 및 `tests/test_repo_docs_cli.py`, `tests/test_distribution.py` 확장.

## Non-Goals

- CLI 내부에서 LLM API 호출, 멀티 에이전트 오케스트레이션, 자동 파일 개편(`/harness:evolve` 식 `AGENTS.md`·`harness.yaml` 자동 수정) 금지.
- `docs/FEATURES.md`를 YAML로 대체하지 않는다(사람용 기능 지도·불변식은 Markdown 정본 유지).
- 외부 패키지 추가 금지(`python3 -S` 표준 라이브러리 전용 유지).
- 기존 워크스페이스에 남아 있는 무관한 수정 파일(`dashboard/README.md`, `runtime/start_dashboard.command`, `tests/test_wiki_dashboard_launchers.py`, `wiki/_meta/log.md` 등)을 건드리지 않는다.

## Stages

1. **문서화 (완료 예정)**: 본 구현 계획 작성 및 `docs/plans/README.md` 등록.
2. **CLI 및 템플릿 구현 (Codex 워커)**: `repo_docs.py`에 `regressed_checks`, `completeness_gaps`, `verified_lessons`, 선택적 `lessons.yaml` 휴면 매칭 구현 및 `assets/intelligence/lessons.template.yaml`, `references/` 문서 갱신.
3. **회귀 테스트 및 검증**: `tests/test_repo_docs_cli.py`, `tests/test_distribution.py` 확장 후 `manage_skills.py check`, `unittest` 전체 스위트, Repo Docs 검증 통과 확인.

## Current Next Action

Codex 워커(`run_codex_task`)에 본 계획의 Stage 2~3 구현 및 테스트를 위임하고 결과를 검토한다.

## Verification

- `python3 scripts/manage_skills.py check`
- `python3 -m unittest tests/test_repo_docs_cli.py tests/test_repo_docs_bootstrap.py tests/test_repo_docs_intelligence_validator.py tests/test_repo_docs_retrieval.py tests/test_repo_docs_dogfood.py tests/test_distribution.py`
- `SKILL.md <= 255` lines, `assets/AGENTS.template.md <= 45` lines
