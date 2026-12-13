# Studio 실제 문서 검색 평가

이 평가는 기준 커밋 `4597f50`의 저장소 문서 48개를 그대로 읽는다. 검색 기록이나 외부 고객 문서는 포함하지 않는다. 질문은 실제 문서로 답할 수 있는 내용을 바탕으로 새로 작성했다.

| 분할 | 용도 | 질문 | 정답 문서 | 원문 근거 |
|---|---|---:|---:|---:|
| [조정용](train.jsonl) | 8~9월 검증 기록 및 ADR | 61 | 17 | 67 |
| [최종 검증용](holdout.jsonl) | 구현 계획, 검토 및 12월 검증 기록 | 48 | 14 | 58 |
| [근거 부족](unanswerable.jsonl) | 범위 밖, 없는 식별자, 유사 주제, 빠진 세부 조건 | 40 | 0 | 0 |

- 서로 다른 분할에서 같은 질문이나 정답 문서를 재사용하지 않는다. 관련된 기술 주제는 여러 문서에 등장할 수 있다.
- `expected_paths`는 답변에 필요한 문서다. `expected_evidence`는 그 문서에서 확인해야 할 실제 문구다. 상위 5개에 문서가 있더라도 읽은 범위에 문구가 없으면 근거 회수에 실패한 것으로 센다.
- `expected_pages`와 `invalid_citations`는 마크다운 제목의 올바른 위치와 잘못된 위치를 가리킨다. 정답 문서 자체를 찾지 못하면 오답 위치 검사 횟수에 포함하지 않는다.
- 1천·1만 문서 시험은 같은 실제 문서 앞에 결정적으로 생성한 짧은 한국어 혼동 문서를 추가한다. [생성기](../../scripts/studio_scale_corpus.py)는 작업 폴더의 원본에 쓰지 않는다. 모든 대상은 실제 문서이고 추가 문서에는 정답을 지정하지 않는다.

[별도 근거 부족 점검](negative_audit.jsonl)은 최초 40문항으로 보류 규칙을 보완한 뒤 사용한 독립 24문항이다. 각 유형에 6개씩 넣었다. 기존 40문항의 수치는 규칙을 정하는 데 참고했으므로 일반화 성능과 구분한다.

## 재현

로컬 ONNX 설정이 있는 위키를 `--model-from`으로 지정한다. 기준 문서를 읽을 수 있도록 이 저장소의 `4597f50` 커밋이 필요하다. 전체 기록이 없는 얕은 복제본은 먼저 해당 커밋을 확보한다. 아래 명령은 DocTology 루트에 모델이 설정된 경우다.

```sh
.venv/bin/python scripts/bench_studio_scale.py --model-from . --size 0 --split train
.venv/bin/python scripts/bench_studio_scale.py --model-from . --size 1000 --split holdout --negative
.venv/bin/python scripts/bench_studio_scale.py --model-from . --size 10000 --split holdout --negative --live 12
```

기본 비교 대상은 `ko_graph`와 `ko_technical`이다. `--profile`은 여러 번 지정할 수 있다. 새 임시 폴더에 평가용 위키, SQLite, 임베딩을 만들고 종료할 때 정리한다. 이미 준비된 평가 위키를 지정하는 `--prepared`는 원본과 경로·내용의 지문이 일치해야 한다. 정답, 오답 위치와 원문 인용은 검색기 입력에 포함하지 않는다.

- `retrieval`은 상위 5개와 해당 파일에서 읽은 구간을 측정한다. `evidenceRecall`은 정답으로 지정한 문구 전체 중 실제 읽은 문구의 비율이다. `allEvidenceRecall`은 필요한 문구를 모두 읽은 질문의 비율이다.
- `chatAnswerable`, `chatUnanswerable`, `chatNegativeAudit`는 채팅과 같은 최대 8개 문서 예산에서 근거 검사를 수행한다. `supported`는 단어 일치, `uncertain`은 경고 후 진행, `insufficient`는 생성 보류다. 모델 답변의 정확도는 측정하지 않는다.
- `retrieval.p95Ms`는 공유 후보 준비를 제외한다. `live.p95Ms`는 매 질문의 파일 목록 확인, 실제 추론과 읽기를 포함한다. [실험 보고서](../../docs/evidence/2026-12-13-studio-real-search.md)

## 실제 업무 문서로 확장하기

[로컬 준비 도구](../../scripts/stage_studio_work.py)는 기준 문서 48개에 지정한 Git 커밋의 실제 마크다운을 추가한다. 저장소 밖의 빈 폴더에서 실행한다. 원본 작업 트리와 네트워크를 사용하지 않는다. 추출 후 문서 수와 지문을 확인한다. 테스트·예제 폴더, 심볼릭 링크, 바이너리, 180바이트 미만 또는 2,000,000바이트 초과 문서와 공백 정규화 후 중복 문서는 제외한다.

아래 예시의 `manifest.json`은 비공개 JSON 배열이다. `root`에는 실제 경로, `revision`에는 로컬에 보관된 전체 커밋 해시를 지정한다. 별칭은 영문·숫자·하이픈·밑줄로 구성한다. 각 문서는 `wiki/sources/collection/<별칭>/<저장소 내 경로>`에 놓인다.

```json
[{"alias":"project-a","root":"/absolute/path/to/repo","revision":"0123456789abcdef0123456789abcdef01234567","folders":["docs","wiki"]}]
```

```sh
WORK=$(mktemp -d)
WORK=$(cd "$WORK" && pwd -P)
LABELS=state/studio-evaluation/work-v2
python3 scripts/stage_studio_work.py --manifest "$LABELS/manifest.json" --target "$WORK"
.venv/bin/python scripts/prepare_studio_index.py --root "$WORK" --model "$MODEL" --tokenizer "$TOKENIZER" --e5
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --split holdout --negative --live 12
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --questions "$LABELS/questions.jsonl"
```

- `MODEL`과 `TOKENIZER`는 로컬 E5 모델과 토크나이저의 절대 경로다. 실행 후 임시 위키에는 원문과 색인이 남으므로 작업을 마치면 해당 임시 폴더를 정리한다. 비공개 매니페스트와 평가용 질문은 배포하지 않는다.
- `--work-root`는 기존 색인을 읽어 `ko_technical`과 `ko_precision`을 비교한다. 두 설정 모두 현재 코드의 경고 규칙을 사용한다. 규칙 변경 전과 비교하려면 이전 커밋의 코드로 같은 입력을 측정해야 한다. 비공개 결과에는 질문 ID, 질문별 분류와 문서 경로를 출력하지 않는다.
- `--questions`에는 `query`, `expected_paths`와 `expected_evidence`가 있는 JSONL을 준다. 인용문을 보관하지 않으려면 `expected_evidence` 대신 `evidence_ranges` 배열을 사용한다. 각 항목은 `path`, `start`, `end`, `sha256`을 가진다. UTF-8 텍스트를 읽고 줄바꿈을 LF로 통일한 뒤 파이썬 문자 기준으로 시작 포함, 끝 제외 범위의 SHA-256을 확인한다. 정답 문서마다 근거가 필요하다.
- `--negative`는 [추가 경고 점검 24문항](warning_audit.jsonl)을 포함한 88문항을 세 묶음으로 보고한다. 다른 문서가 추가되면 정답이 생길 수 있어 업무 위키에서 재사용할 때는 부정 질문의 전제를 다시 확인한다. `supportedWithAllQuotes`는 경고 없이 진행한 질문에서 지정한 근거 문구를 전부 읽은 횟수다.

## 첫 결과가 틀렸을 때

`top1Misses`는 질문당 한 번만 센다. 정답 중 하나라도 2~5위에 있으면 `rank2To5`, 검색 후보에 있지만 상위 5개에 없으면 `candidateOutsideTop5`, 본문을 검사했지만 후보에 들지 못했으면 `scannedNotCandidate`, 본문 검사 밖이면 `outsideScan`이다. `vectorHits`는 단독 의미 검색에서 정답이 1위, 상위 5개, 전체 의미 후보 안에 들어온 질문 수다. 실제 설정마다 후보 개수가 다를 수 있다.

`chatAnswerable`에서 `supportedMissingDocument`는 경고 없이 진행했지만 정답 문서를 하나 이상 열지 않은 질문 수다. `supportedMissingExcerpt`는 모든 정답 문서를 열었지만 필요한 구간을 놓친 질문 수다. 이 둘과 `supportedWithAllQuotes`의 합은 `supportedQuoteChecks`와 같다. 질문과 정답은 검색 순위 결정 후 집계에만 쓴다.

비공개 평가를 재실행하려면 위에서 준비한 `WORK` 및 `LABELS`를 이용한다. 같은 위키에 대해 기존 48문항, 로컬 148문항과 새 독립 48문항을 따로 실행한다. 아래의 비공개 파일은 Git에 포함되지 않는다.

```sh
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --profile ko_precision --split holdout --negative
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --profile ko_precision --questions "$LABELS/questions.jsonl"
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --profile ko_precision --questions "$LABELS/independent-48.jsonl"
```

## 토큰 입력 범위 확인

`--token-coverage`를 추가하면 `tokenCoverage.primary`는 기본 모델 입력 한 구간에 정답 인용문 전체가 들어간 횟수를, `combined`는 추가 구간까지 포함한 횟수를 보고한다. 문서 검색 순위와 실제로 읽어 온 근거 회수는 별도 지표다. 줄바꿈을 통일한 뒤 원문 범위를 비교한다.

```sh
.venv/bin/python scripts/prepare_studio_index.py --root "$WORK" --passages
.venv/bin/python scripts/bench_studio_scale.py --work-root "$WORK" --profile ko_precision --token-coverage --questions "$LABELS/token-audit-48.jsonl"
```

기존 244문항의 정답 문서와 겹치지 않는 비공개 질문 48개는 문서 앞부분과 긴 문서의 뒷부분을 나눠 평가한다. 비공개 질문과 원문의 위치 정보는 저장소에서 배포하지 않는다.

### 원문·위키 혼합 평가

기본 위키 밖의 자료는 `--work-root`와 `--profile ko_mixed`로 확인할 수 있다. `--token-coverage`의 기본 입력에는 추가 문서의 첫 구간도 포함한다. `scripts/tune_studio_search.py`는 `evidence_ranges`의 원문 위치와 SHA-256을 다시 확인해 실제 인용문 회수를 비교한다. 조정용과 검증용 정답 문서와 주제를 분리한다.
