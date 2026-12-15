---
status: completed
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Repo Docs 계층형 CLI · 초슬림 AGENTS · pstack 자율 검증 계층 통합 설계

Repo Docs는 루트 `AGENTS.md`에서 문서 읽기 순서와 검증 절차를 안내한다. CLI는 작업 흐름별 도움말, 기능 지도, 기능별 검증, 반복 차단, 격리 리뷰 패킷을 제공한다. CLI 자체는 `python3 -S`로 실행되는 Python 표준 라이브러리 코드이며 macOS와 Windows의 CP949 환경을 지원하도록 설계했다. [CLI 사용 안내](../../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md#agent-cli), [변경 및 검증 범위](../IMPACT_SUMMARY.md).

## 1. 설계 원칙과 비목표

- CLI는 컨텍스트, 검증, 상태, 영수증 프로토콜을 소유한다. 외부 패키지나 LLM API 없이 실행하며 편집과 리뷰는 호출자가 담당한다.
- `docs/FEATURES.md`, `feature_checks`, `loop`, `review-packet`을 선택 기능으로 제공한다. 기존 저장소의 동작과 회귀 테스트 계약을 유지한다.
- `state/repo_docs_finalize.json`의 `version`, `status`, `finalized_at`, `state_fingerprint`, `changed_files`를 유지한다. 최종 게이트와 영수증 검사 모두 검증 증거와 루프 상태를 변경 목록에서 제외하고, 해당 경로와 영수증이 충돌하면 거절한다.
- 공식 배포 스킬은 `llm-wiki-bootstrap`, `llm-wiki-loop`, `repo-docs-intelligence-bootstrap` 세 개다. Repo Docs의 `SKILL.md`는 255줄, `assets/AGENTS.template.md`는 45줄 이하다.

## 2. 계층 1 — 초슬림 `AGENTS.template.md` 및 Progressive Disclosure

`assets/AGENTS.template.md`는 읽기 순서, 권위와 프로젝트 검증을 담고 상세 명령은 CLI `--help`와 `next_actions`로 안내한다. 템플릿과 기존 파일에 HTML 주석 마커를 넣지 않는다.

- **보존할 섹션과 계약:**
  - `# AGENTS.md`
  - `## Reading order` (1–3단계 읽기 순서, 2 hops / 12 pages 상한, `repo_docs_retrieval.py` non-blocking 안내, `CodeGraph`/LSP/`rg` 안내)
  - `## Invariants & authority order` (6단계 진실 서열, YAML/SQL/policy/code 분리, `wiki/` `source_of_truth: false` 및 `descriptive relative Markdown links`, `Do not add folder-specific \`AGENTS.md\` files under \`docs/\`, \`wiki/\`, or \`intelligence/\`.`)
  - `## Two-gear workflow` (`**Fast path**` / `**Full gate**` 구분 + `repo_docs.py` 3줄 트리거: `orient` → `impact` → `verify` / `gate --finalize` + `--help` 조회 원칙)
  - `## Verification harness (Done when)` (`<replace with project test, lint, and benchmark commands>`, `bundled skill validator`, `--finalize` / `--verify-finalized`)
- **기존 `AGENTS.md` 보존 시 안내:** `bootstrap_repo_docs.py`가 `AGENTS.md`를 `skipped_existing`으로 보존할 때, 결과 JSON의 `agents_workflow_snippet` 필드에 3줄 `## Workflow (Repo Docs CLI)` 트리거 텍스트를 함께 제공해 사용자가 원할 때만 수동 참고할 수 있게 한다.

## 3. 계층 2 — 3그룹 계층형 `--help`와 스코프별 `--help-json`

`repo_docs.py`의 명령 체계를 워크플로 기준 3그룹으로 구조화한다.

| 그룹 ID | 표시 제목 | 포함 명령 |
| --- | --- | --- |
| `core_loop` | `Core Loop (start here)` | `orient`, `impact`, `verify`, `gate` |
| `governance_loop` | `Governance & Autonomous Loop` | `features`, `drift`, `loop`, `review-packet` |
| `retrieval_setup` | `Retrieval & Setup` | `search`, `traverse`, `index`, `bootstrap`, `dogfood` |

- **루트 `--help` 출력:** 평면 서브커맨드 목록 대신 위 3개 그룹으로 묶인 짧은 목차, 안전 배지 범례(`[R]` / `[L]` / `[M]`), 종료 코드 표(`0 ok | 1 error | 2 usage_error | 3 drift_detected | 4 gate_blocked | 5 stale_receipt | 6 stuck_loop`), 그리고 `Run 'repo_docs.py <command> --help' (or '<command> --help-json')` 안내를 출력한다.
- **서브커맨드 `--help` 출력:** 각 커맨드의 `When to use:` 한 줄과 실전 예시(`Examples:`) 2개를 표시한다.
- **스코프별 `--help-json` (`repo-docs-cli-help/v1`):**
  - 공통 필드 유지(`schema_version`, `command`, `safety`, `safety_override`, `safety_legend`, `summary`, `recipe`, `params`, `exit_codes`, `envelope_schema`).
  - 추가 필드: `group`, `examples`, `command_groups`.
  - 루트 `repo_docs.py --help-json`은 전체 `commands` 맵과 `command_groups`를 포함한다.
  - 서브커맨드 `repo_docs.py <cmd> --help-json`은 해당 커맨드의 `params`, `examples`, `group`, `safety`에 집중하고 `commands`에는 해당 커맨드 항목만 포함해 토큰을 절감한다(하위 호환을 위해 `commands` 키 자체와 `params` 구조는 유지).

## 4. 계층 3 — `pstack` 자율 검증 계층 (4개 신규 명령 + 종료 코드 `6`)

### 4.1 신규 종료 코드 및 Envelope 계약

```text
0: ok
1: error
2: usage_error
3: drift_detected
4: gate_blocked
5: stale_receipt
6: stuck_loop   # 동일 블로커 연속 반복 또는 라운드/시간 예산 소진
```

### 4.2 `features` (`[R]`) 및 `docs/FEATURES.md` 1급 파싱

- **대상 파일:** `in_repo()`로 확인한 저장소 내부의 `docs/FEATURES.md`. 파일이 없으면 `status="ok"`, `data={"present": false, "features": []}`를 반환한다.
- **표 파싱 규칙:** Markdown 파이프 표의 헤더에서 한국어·영어 컬럼을 모두 인식한다.
  - 기능명(`기능` / `feature`) → `name`, 결정론적 slug `id` (예: ASCII slug 또는 안정적 `feature-01`..`feature-08` fallback; 명시적 `` `id` `` 백틱 토큰이 기능 셀에 있으면 우선 사용)
  - 진입 경로(`진입` / `entrypoint` / `access`) → `entrypoints`
  - 소유 모듈(`모듈` / `owner` / `module` / `code`) → `owners` (셀 안의 상대 Markdown 링크를 저장소 기준 POSIX 경로로 정규화)
  - 검증 명령(`검증` / `verify` / `command` / `test`) → `verify_commands` (백틱 코드 스팬 추출)
  - 불변식(`불변식` / `invariant` / `recovery` / `failure`) → `invariants`
- **CLI 옵션:** `repo_docs.py features [--path PATH ...] [--id ID]`
  - `--path` 지정 시 해당 경로와 `owners`가 일치하거나 동일 디렉터리 접두사에 속하는 기능만 필터링한다.
- **`impact` 연동:** `docs/FEATURES.md`가 존재하면 `impact`의 `data["impacted_features"]`에 영향받은 기능 목록(`id`, `name`, `owners`, `verify_commands`, `invariants`)을 포함하고, 영향 기능이 있을 때 `next_actions`에 `repo_docs.py verify --impacted`를 추가한다.
- **`drift` 연동:** `docs/FEATURES.md`가 존재하면 `verify_commands` 안에 등장하는 저장소 상대 경로(`tests/*.py`, `scripts/*.py`, `tests/**/*.cjs` 등)가 실제 파일로 존재하는지 검사해 누락 시 `data["dead_verification_commands"]`로 보고하고 `drift_detected`(exit `3`)를 반환한다.

### 4.3 `verify` (`[L]`, `--dry-run` 시 `[R]`) — 기능별 런타임 검증 & 증거 영수증

- **`harness.yaml` 확장:** `HARNESS_SECTIONS`에 선택적 섹션 `feature_checks`를 추가한다.
  - 각 항목은 기존 체크 필드(`name`, `cmd`, `timeout_seconds`, `required`, `cwd`) 외에 선택적 `feature`(비어 있지 않은 문자열)와 `paths`(비어 있지 않은 문자열 리스트)를 허용한다.
  - 기존 `gate --gear fast|full`은 여전히 `fast_checks`, `full_checks`, `benchmarks`만 실행해 기존 동작을 깨뜨리지 않는다(`feature_checks`는 `verify` 전용).
- **CLI 옵션:**
  - `repo_docs.py verify [--impacted | --feature NAME | --all] [--changed-files PATH] [--harness PATH] [--dry-run]`
  - 기본 모드는 `--impacted`이다.
- **체크 선택 규칙:**
  1. `--all`: `feature_checks` 전체 선택.
  2. `--feature NAME`: `feature` 또는 `name`이 대소문자 무시로 일치(또는 부분 일치)하는 `feature_checks` 선택. 매칭되는 `feature_checks`가 없으면 `docs/FEATURES.md`에서 일치하는 기능의 `verify_commands` 안내를 `diagnostics`에 포함.
  3. `--impacted`: 현재 변경 파일 목록(`changed_files`)과 `paths` 접두사가 일치하거나 `docs/FEATURES.md`의 `impacted_features`에 매핑되는 `feature_checks` 선택. 매칭 항목이 없으면 `status="ok"`, `data["selected_checks"]=[]`로 안전 종료(필요 시 `fast_checks` 안내를 `next_actions`에 제시).
- **실행 및 증거 저장:**
  - 기존 `run_harness_check()`(`{python}` 치환, 프로세스 트리 타임아웃 종료, `scrub_secrets`)를 재사용한다.
  - `--dry-run`이면 실행·쓰기 없이 선택된 체크 목록만 반환(`[R]`).
  - 체크를 실행한 경우 `state_path()`로 경계를 확인하고 Windows 잠금 재시도를 지원하는 `atomic_write()`로 `state/repo_docs_verification.json`을 기록한다. 필드는 `schema_version`, `recorded_at`, `mode`, `changed_files`, `status`, `checks`, `evidence_digest`다. 필수 체크 실패 시 `gate_blocked`(exit `4`)다. 체크를 하나도 선택하지 않으면 이전 기록이 유지된다.
  - `gate`는 마지막 실행 기록이 유효할 때 `data["verification_evidence"]`에 `status`, `recorded_at`, `evidence_digest`, `passed_count`, `failed_count`를 첨부한다. 증거 지문은 저장된 기록의 무결성을 확인한다. 현재 변경 파일과 내용의 일치는 별도의 완료 영수증이 확인한다.

### 4.4 `loop` (`[L]`, `status` 시 `[R]`) — 막힘 감지(Circuit Breaker) 자율 검증 상태기

- **상태 파일:** `state_path()`로 저장소 경계를 확인하고 `atomic_write()`로 `state/repo_docs_loop.json`을 저장한다. 기존 파일에 `synthetic_turns_since_human`과 `audit_log`가 없으면 각각 0과 빈 목록으로 읽는다.
- **서브액션:** `repo_docs.py loop <start|step|steer|status|reset>`
  - `loop start --goal TEXT [--max-rounds 5] [--max-repeated-blockers 2] [--time-budget-seconds 1800]`: 라운드와 `synthetic_turns_since_human`을 0으로 초기화하고 시작 시각과 예산을 저장한다. `history`는 비어 있고 `audit_log`에는 시작 이벤트를 기록한다.
  - `loop step [--gear auto|fast|full] [--verify-impacted] [--user-input-waiting] [--harness PATH] [--skip-harness] [--changed-files PATH]`:
    1. 활성 루프를 읽는다. 시작 기록이 없으면 `usage_error`(exit `2`)다. `--user-input-waiting`을 지정하면 체크를 시작하기 전에 `ok`(exit `0`)를 반환한다. 라운드와 합성 턴은 그대로 두고 `diagnostics.vetoed_by="user_input_waiting"`, `continuation`의 `action="stop"`, `allowed=false`, `reason="vetoed_user_input_waiting"` 및 감사 로그의 `vetoed`를 기록한다. 이미 막혔거나 라운드 또는 시간 예산을 썼으면 새 체크를 시작하지 않는다.
    2. `--verify-impacted`로 기능 체크를 실행한 뒤 일반 `gate`를 실행한다. `--skip-harness`는 일반 게이트의 하네스에 적용한다. 경과 시간은 라운드 전후에 확인하며 실행 중인 체크는 각 체크의 타임아웃을 따른다.
    3. 블로커의 `source`, `code`, `name`, 정규화된 메시지 첫 줄에서 경로와 타임스탬프 잡음을 제거한 뒤 정렬하여 `sha256:` 지문을 계산한다. 직전 라운드와 같은 지문이면 `consecutive_repeats`를 증가시킨다.
    4. 시간이 예산을 초과하거나, `consecutive_repeats >= max_repeated_blockers`에 도달하거나, 마지막 라운드가 실패하면 `stuck_loop`(exit `6`), `loop_state="stuck"`, `continuation.action="stop"`을 반환한다. 다음 작업으로 `review-packet`, `loop steer`, 수동 판단을 안내한다.
    5. 예산이 남은 실패는 `gate_blocked`(exit `4`), `loop_state="running"`이며 `continuation`에 `hook="turn.end"`, `action="session.continue"`, `allowed=true`, `origin="synthetic"`, `reason="retry_blockers"`와 비밀값을 마스킹한 `content`를 담는다. `retry_context`에는 블로커 코드, 실패 체크의 스트림별 300자 이내 발췌, 영향받은 기능의 불변식을 담는다. 하네스 출력은 스트림별 1,000자 이내로 저장한다. 두 제한 모두 긴 출력의 앞뒤를 보존하며 `[REDACTED]` 마커 중간에서 자르지 않는다.
    6. 예산 안에서 검증을 통과하면 마지막 라운드에서도 `ok`(exit `0`), `loop_state="ready_to_finalize"`, `continuation.action="stop"`이다. `review-packet`과 `gate --finalize`를 다음 작업으로 안내한다.
  - `loop steer --note TEXT [--add-rounds N] [--add-seconds N]` (`[L]`): 비밀값을 마스킹한 메모를 `last_steer`와 `audit_log`에 `origin="human"`으로 기록한다. `consecutive_repeats`와 `synthetic_turns_since_human`을 0으로, `blocker_fingerprint`를 `null`로 되돌린다. 라운드와 시간 예산이 남아 있으면 `running`으로 복귀한다. 예산이 여전히 소진 상태면 `stuck_loop`(exit `6`)와 `continuation.reason="budget_still_exhausted"`를 반환한다.
  - `loop status` (`[R]`): 현재 루프 상태, 남은 라운드/시간 예산, 최근 블로커 지문, 감사 이력 반환.
  - `loop reset` (`[L]`): `state/repo_docs_loop.json` 안전 삭제.

### 4.5 `review-packet` (`[R]`) — 격리 리뷰어용 검증 패킷

- **CLI 옵션:** `repo_docs.py review-packet [--changed-files PATH] [--max-diff-chars 12000]`
- **출력 구성 (`data`):**
  - `changed_files`: 정규화된 staged, unstaged, untracked 경로 목록. 명시적인 `--changed-files`는 이 목록과 영향 분석 범위에 적용한다.
  - `impact`: `recommended_gear`, `required_doc_surfaces`, `impacted_features`
  - `feature_invariants`: 영향받은 기능별 `invariants` 목록
  - `verification_evidence`: 마지막 기능 검증 실행의 저장된 기록 요약(유효한 경우)
  - `harness_summary`: `state/repo_docs_harness_last.json` 최신 요약(있으면)
  - `diff_scope="unstaged_tracked"`: `diff_stat`과 `diff_excerpt`는 `git --no-optional-locks diff`의 추적 중인 미스테이징 변경을 보여준다. `--changed-files`로 Git diff 범위는 바뀌지 않는다.
  - `diff_excerpt`는 `scrub_secrets()`가 인식한 패턴을 먼저 마스킹한 뒤 `max_diff_chars` 이하로 자른다. `diff_truncated`는 길이 제한이 적용되었는지 표시한다.
  - `packet_digest`: `changed_files` + `diff_stat` + `diff_excerpt` + `feature_invariants`의 결정론적 SHA-256
- 패킷 생성은 파일에 쓰지 않는다(`[R]`). Git 설치나 저장소를 찾지 못하면 `diagnostics`에 이유를 담아 반환한다.

## 5. DocTology 적용과 검증

1. `intelligence/policies/harness.yaml`에 `feature_checks` 섹션 추가:
   - `repo-docs-harness` (`paths: [".agents/skills/repo-docs-intelligence-bootstrap/", "scripts/manage_skills.py", "intelligence/policies/harness.yaml", "docs/FEATURES.md"]`)
   - `studio-v2-e2e` (`paths: ["studio/", "tests/test_studio_v2_e2e_smoke.py"]`)
2. `assets/intelligence/harness.template.yaml`에 선택적 `feature_checks` 예시 추가.
3. 회귀 테스트 확장 (`tests/test_repo_docs_cli.py`, `tests/test_repo_docs_bootstrap.py`, `tests/test_repo_docs_intelligence_validator.py`, `tests/test_distribution.py`):
   - 3그룹 계층형 `--help`, 서브커맨드 `--help` 예시, 스코프별 `--help-json`
   - 초슬림 `AGENTS.template.md` 45줄 이하 + 기존 계약 단언 통과 + `bootstrap` 기존 `AGENTS.md` 보존 시 스니펫 제공
   - `features` 파싱(한글/영문 헤더), `impact` 기능 매핑, `drift` 죽은 검증 명령 탐지(`exit 3`)
   - `verify` (`--dry-run`, `--impacted`, `--feature`, 증거 기록, 실패 시 `exit 4`)
   - `loop` (`steer`의 계층형 도움말, 재시도·입력 대기 `continuation`, 동일 블로커 2회 반복과 예산 소진 시 `exit 6`, 수동 재개와 예산 연장, 통과 시 `ready_to_finalize`, 이전 상태 파일 호환)
   - 1,000자·300자 출력 제한에서 시작·끝 마커 보존, 재절단, 마스킹 경계
   - `review-packet` (`[R]` 스냅샷 불변, 비밀 마스킹, `packet_digest` 결정성)
4. `paperthin:sip`로 변경 산출물을 감사하고 유효한 지적 사항을 반영한다. 전체 테스트, `gate --gear full --finalize`, `gate --verify-finalized`, `manage_skills.py install`로 검증한다.
