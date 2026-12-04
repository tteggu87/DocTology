---
title: ONNX 후속 수정 독립 리뷰
type: review
review_id: REVIEW-2026-12-04-ONNX-REMEDIATION
status: resolved
date: 2026-12-04
reviewed_target: e97f04a0e0e88c823dd6057e92b2ba9ee5c6f243
target_fingerprint: git-commit:e97f04a0e0e88c823dd6057e92b2ba9ee5c6f243
related_decisions: []
evidence_refs:
  - ../evidence/2026-12-04-onnx-review-remediation.md
---

# ONNX 후속 수정 독립 리뷰

## Scope

`e97f04a`와 부모 커밋 `2b02652`가 생성하는 vault CLI를 대조했다. 검증 기준은 문서 임베딩 보존, SQLite 전환 중 설정과 사용자 기록 보존, 의미 검색 준비 상태의 정확성이다. 재현은 macOS arm64의 임시 vault에서 수행했다. Windows 실행은 이번 확인 범위 밖이다.

## Findings

| 우선순위 | 재현과 영향 | 후속 수정의 판정 기준 |
| --- | --- | --- |
| P2 · 공백 청크로 의미 색인 전체 중단 | 내용이 있는 페이지와 공백만 있는 초안을 함께 색인했다. 패딩 토큰을 가진 WordLevel 토크나이저와 가변 길이 ONNX 모델에서 이전 버전은 벡터 2개를 저장했다. 현재 버전은 한 행이 토큰 0개이면 갱신을 중단해 벡터 0개를 저장한다. 긴 페이지에서 공백 청크가 만들어져도 동일했다. [청크 인코딩](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L384) | 토큰 0개인 청크의 처리 규칙을 명시하고, 다른 문서의 벡터 생성·검색을 CLI에서 확인한다. |
| P2 · SQLite off 이후에도 설정 쓰기 성공 | 두 프로세스가 현재 버전을 사용했다. 끄기 명령이 기존 잠금 DB를 정리한 직후 동일한 내용의 `AGENTS.md`가 원자적으로 교체되자, `configure`가 새 파일에 잠금을 얻었다. 두 명령 모두 성공했고, SQLite가 꺼진 뒤 설정 JSON이 바뀌고 잠금 DB가 다시 생겼다. [잠금 파일 선택](../../.agents/skills/llm-wiki-bootstrap/scripts/vault_config_lock.py#L15) · [끄기 작업](../../.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py#L1271) | 편집 가능한 Markdown과 독립된 잠금에 설정 쓰기와 전환을 연결한다. 파일 교체를 포함한 동시 실행에서 늦은 쓰기가 거부되는지 검사한다. |
| P2 · 강제 전환이 위키 기록 초기화 | 일반 `ingest`와 `log`로 기록을 만든 뒤 `--force --sqlite off`를 실행했다. 원문과 소스 페이지, 설정 JSON은 남았지만 `wiki/_meta/index.md`의 소스 링크와 `log.md`의 작업 기록이 덮어써졌고 다시 켜도 복구되지 않았다. 이전 버전에도 있었던 동작이며, 이번에 문서화된 전환이 이 경로를 사용한다. [스캐폴드 파일 쓰기](../../.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py#L1335) · [README의 보존 설명](../../README.md#L109) | 기존 Markdown을 보존하는 전환을 검증한다. 기존 강제 초기화 명령은 덮어쓰는 파일을 안내한다. |
| P3 · 재사용 시 잘못된 `ready` | 고정 입력 `[2,5]` 모델의 벡터를 만든 후 `--batch-size 1`을 저장했다. `refresh`와 `embed`는 벡터 2개를 재사용하며 `ready`를 반환했다. 바로 뒤 검색은 고정 배치 제한에 걸렸고, 같은 설정으로 새로 색인해도 `unavailable`이었다. [배치 크기 검사](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L299) · [재사용 경로](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L1265) | 재사용 전에도 현재 설정의 모델 입력 제약을 확인한다. 저장된 벡터 검증만 수행한 결과는 실제 검색 준비 상태와 구분한다. |
| P3 · 가중치 링크의 교체·복원 경합 | 외부 가중치 링크가 세션 로딩 동안에만 다른 파일을 가리키도록 실행 순서를 제어했다. 실제 ONNX Runtime이 교체된 파일로 추론했다. 검증 때 링크를 원래 대상으로 복원하자, 새 벡터가 이전 파일의 식별자로 저장돼 다음 갱신에서 재사용됐고 1위 문서가 바뀌었다. [아티팩트 재검사](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L188) · [세션 생성](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L289) | 계산에 사용한 파일과 해시 대상이 같은지 확인한다. 모델 교체 후 되돌리는 경우도 검증한다. |
| P3 · 학습 전용 파일이 추론을 차단 | 유효한 ONNX 모델의 학습 초기화 그래프가 참조하는 `training.bin`만 제거했다. ONNX Runtime CPU에서는 추론 결과가 같았지만 새 CLI는 파일 누락으로 의미 검색을 비활성화했다. [외부 파일 열거](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py#L215) · [ONNX IR 학습 확장 명세](https://onnx.ai/onnx/repo-docs/IR.html#training-related-information) | 추론 그래프의 외부 텐서를 해시하되 학습 전용 그래프는 제외한다. 추론용 희소 텐서와 서브그래프는 계속 확인한다. |

파생 잠금 DB에 유효하지 않은 SQLite 바이트가 있으면 끄기 명령이 `DatabaseError`로 종료되고 SQLite가 활성 상태로 남는다. 또 설정 쓰기와 별개로, 이미 시작한 재색인 작업은 전환이 끝난 뒤 wiki DB를 다시 만들 수 있었다. 재색인 경합은 이전 버전부터 있었고, 현재 전환 테스트는 설정 쓰기를 대상으로 한다. [잠금 DB 열기](../../.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py#L1273) · [색인 게시](../../.agents/skills/llm-wiki-bootstrap/scripts/reindex_sqlite_operational.py#L1035)

## Disposition

리뷰 대상 `e97f04a`의 판정은 **수정 필요**였다. 아래 수정안을 적용하고 CLI에서 다시 확인했다.

- SQLite 도우미의 기준 목록은 부트스트랩의 설치 코드다. 배포 체크리스트와 스캐폴드 명세에는 필수 파일인 `vault_config_lock.py`가 빠졌다. 임시 vault에서 이 파일을 제외하면 `--help`도 실패했다. 두 문서의 목록을 맞추고 이미 배포된 vault를 위한 네 파일 교체 절차를 유지하는 방안을 제안한다. [설치 코드](../../.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py#L1314) · [체크리스트](../../.agents/skills/llm-wiki-bootstrap/SKILL.md#L47) · [스캐폴드 명세](../../.agents/skills/llm-wiki-bootstrap/references/scaffold-spec.md#L47)
- 처음 생성한 vault에서 raw 인덱스만 만든 뒤 wiki 검색을 실행하면 wiki 인덱스가 없어서 실패한다. 기본 설치 절차에 wiki `rebuild` 또는 `refresh`를 추가하고, 기존 의미 검색 사용자가 갱신 전에 같은 Python 환경에 `onnx`를 설치하도록 연결한다. 명령 예시는 그대로 실행할 수 있게 유지하며, Windows 등 환경별 Python 실행 파일 선택을 한 줄로 안내한다. [통합 가이드](../SKILLS_INTEGRATION.md#generated-vault-search)
- 검증 기록의 실제 모델 순위는 동일한 공개 입력으로 재현했다. 합성 모델의 지문과 수동 실험은 현재 내용만으로 동일한 가중치 교체 파일까지 재현하기 어렵다. 커밋에 포함된 생성형 회귀 테스트를 링크하고, 수동 실험을 재현할 때 쓰는 전체 CLI 명령과 교체 가중치를 결과 옆에 둔다. [기존 검증 기록](../evidence/2026-12-04-onnx-review-remediation.md#independent-vector-comparison) · [합성 모델 테스트](../../tests/test_wiki_sqlite_semantic.py#L1346)

## Verification

- ONNX 패키지를 설치한 커밋 복사본에서 전체 테스트 484개 중 483개가 통과했고 선택 모델 테스트 1개가 생략됐다. 실제 E5를 지정해 의미 검색 테스트만 별도로 실행하니 42개가 모두 통과했다.
- 기존 검증 기록의 코드·테스트 8개 파일 지문을 커밋에서 다시 계산해 일치함을 확인했다. 생성 CLI에서 `auto`와 `both`가 키워드 후보 100개와 추가 의미 후보 1개를 반환했다. 키워드 레인에서 이미 선택된 페이지의 벡터를 손상시키면 의미 검색이 오류를 보고했다.
- 실제 E5와 MiniLM으로 `feline` 질의의 고양이 1위, 은하 2위와 raw fallback 전환을 독립적으로 재현했다. 문서 하나만 편집한 두 모델의 384차원 벡터는 새 색인과 바이트 단위로 일치했다.
- E5 스모크 테스트는 차원이 양수인지, 예상 두 페이지가 의미 검색 후보로 반환되는지를 검사한다. 실험용 복사본에서 정렬을 뒤집어도 이 테스트는 통과했고, 별도의 코사인 순서 테스트는 실패했다. 순위 보증은 독립 질의와 순서 검사에 둔다. [E5 스모크](../../tests/test_wiki_sqlite_semantic.py#L1578) · [코사인 순서 테스트](../../tests/test_wiki_sqlite_semantic.py#L640)
- 기본 CI 설치 단계에는 ONNX 의존성이 없어 새 실제 모델 회귀 테스트의 실행을 보장하지 않는다. 또 E5 환경변수를 전체 스위트에 설정하면 의미 검색 미설정을 전제하는 게이트 테스트 한 건이 실패한다. 의미 검색 ON/OFF 검증에서 환경변수를 각각 제어하고, 모델 다운로드 없이 합성 ONNX 픽스처를 돌리는 CI 검증 단위를 추가할 수 있다. [CI 의존성](../../.github/workflows/ci.yml#L12) · [게이트 테스트](../../tests/test_wiki_workflow_gate.py#L718)

## Patch verification

- 공백 초안과 정상 문서가 있는 vault에서 키워드 청크 두 개와 의미 벡터 한 개를 확인했다. 기존 vault에서는 공백 벡터를 정리한 뒤 의미 있는 벡터를 바이트 단위로 재사용했다. 의미 있는 청크의 벡터를 삭제하고 메타데이터의 기대 개수를 줄여도 검색이 불완전한 색인을 거부했다.
- 고정 입력 `[2,5]` 모델에 배치 크기 1을 저장하면 기존 벡터가 있어도 `refresh`와 `embed`가 의미 검색 사용 불가를 보고한다. 키워드 검색과 raw fallback은 계속 동작했다. 올바른 설정에서는 추론 세션을 열지 않고 기존 벡터를 재사용했다.
- ONNX Runtime이 세션을 만드는 동안 원본 가중치 링크를 교체해도 검증된 복사본을 사용했다. 외부 가중치 모델의 기존 벡터는 처음 한 번 새 식별자로 갱신됐다. 학습 전용 외부 파일을 제거해도 추론과 재사용은 성공했다.
- 실제 수집 기록과 설정이 있는 vault를 껐다 켜도 Markdown과 JSON이 바이트 단위로 일치했다. 전환 중 `AGENTS.md`를 원자적으로 교체한 뒤 실행한 쓰기 CLI 여섯 개는 전환 뒤 모두 거부됐다. 손상된 레거시 잠금 DB는 제거됐고, 스키마가 없는 독립 raw 수집 폴더는 별도 색인을 만들 수 있었다.
- 격리된 macOS 복사본에서 기본 Python 테스트 489개 중 480개가 통과했고 선택 테스트 9개가 생략됐다. Python 3.12에서 모델 다운로드 없이 합성 시맨틱 테스트 45개가 통과했다. 로컬 E5를 지정한 Python 3.12 전체 테스트는 489개 모두 통과했다. Repo Docs 최종 검증은 오류·경고 0건이다.

실제 추론에는 모델과 추론용 외부 가중치의 임시 복사본을 둘 디스크 공간이 필요하다. 공백이 아닌 문서를 토크나이저가 토큰 0개로 바꾸면 의미 갱신은 오류를 보고하고 키워드 검색은 계속 제공한다. Windows 잠금 경합과 GitHub Actions의 원격 실행은 미검증이다.

## CLS pooling follow-up

실제 ONNX 토큰 출력으로 `e97f04a`에서 좌측 패딩된 문서의 `cls` 벡터가 `[0,1]`로 저장되는 것을 확인했다. 이 vault의 도우미를 갱신하자 첫 `refresh`에서 올바른 `[1,0]` 벡터로 교체했고, 두 번째 `refresh`는 이를 재사용했다. 조회 점수는 1.0이었고 `doctor`는 통과했다. 회귀 테스트는 우측 패딩과 모든 토큰이 마스킹된 경우도 확인한다. 로컬 E5를 포함한 전체 테스트 491개가 통과했다. [CLS 회귀 테스트](../../tests/test_wiki_sqlite_semantic.py)
