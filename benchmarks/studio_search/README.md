# Studio v2 한국어 검색 평가셋

가상의 쇼핑몰, 사내 운영팀, 교육 플랫폼을 배경으로 작성한 [Markdown 문서 30개](corpus/wiki/)와 질문 65개다. 실제 사용자의 문서나 검색 기록을 쓰지 않았다. 두 분할 모두 같은 문서 전체를 검색한다. 질문 주제와 정답 문서는 분할 간에 겹치지 않는다.

| 분할 | 질문 | 주제 | 정답 문서 | 두 문서 비교 | 표 행 | 정답 위치 | 오답 위치 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [train](train.jsonl) | 40 | 8 | 16 | 8 | 8 | 48 | 48 |
| [holdout](holdout.jsonl) | 25 | 5 | 10 | 5 | 5 | 30 | 30 |

나머지 네 문서는 검색 과정에서 비슷한 자료를 구별하는지 살피기 위해 넣었다. 예를 들어 [빠른 정산 시범 사업 회고](corpus/wiki/concepts/payout-draft.md)의 반품률 기준은 폐기됐고, [빠른 정산 지급 조건](corpus/wiki/concepts/payout-express.md)에 현재 기준이 있다.

## 실행 순서

[Studio 실행 환경](../../studio/README.md)을 준비한 뒤 저장소 루트에서 [평가 도구](../../scripts/bench_studio_v2.py)를 실행한다. 설정을 조정하고 실패 사례를 분석할 때는 train만 사용한다.

```sh
python3 scripts/bench_studio_v2.py --root benchmarks/studio_search/corpus --queries benchmarks/studio_search/train.jsonl --limit 5 --json
```

설정과 후보 개수를 고정한 뒤 holdout으로 새 주제에 대한 성능을 확인한다. 이 결과를 보고 다시 조정했다면 다음 검증에는 새로운 주제가 필요하다.

```sh
python3 scripts/bench_studio_v2.py --root benchmarks/studio_search/corpus --queries benchmarks/studio_search/holdout.jsonl --limit 5 --json
```

## 정답 읽는 법

- `id`는 전체에서 고유하다. `family`는 같은 업무의 질문을 묶고 `bucket`은 주된 검색 난점을 표시한다. `query`가 실제 검색 입력이다. 사전 계산한 점수는 없다.
- `identifier`는 오류 코드, `particles`는 조사 결합, `phrase`는 인용 구문, `synonym`은 일상어로 바꾼 표현, `confusable`은 유사 문서 구별, `table`은 표 조회, `multi_target`은 두 문서 비교를 다룬다.
- `expected_paths`는 검색해야 할 경로다. 비교 질문의 `required_all`에는 두 경로가 모두 들어간다. 한 문서만 찾아도 첫 순위 점수는 높을 수 있어 전체 문서 적중 여부를 함께 확인한다.
- `expected_pages`는 답의 근거가 있는 Markdown 제목을 가리킨다. `Page`, `Sheet`, `Section`은 각각 쪽, 시트, 구획을 모사한다. `expected_table_rows`는 해당 경로에서 왼쪽부터 순서대로 일치해야 하는 행 전체다.
- `invalid_citations`는 같은 번호의 다른 제목 유형이나 문서에 두 번 등장하는 제목을 가리킨다. 읽지 못한 경로의 오답 위치는 검증 기회가 없으므로 실제 검사 건수도 함께 본다.

모든 질문에는 답이 있다. 짧은 합성 문서에서 검색과 인용 위치 검증을 비교하는 용도이며 대규모 자료의 지연 시간, 원본 파일 추출 품질, 답변의 사실성이나 답할 수 없는 질문에 대한 대응은 측정하지 않는다.

## 자동 비교

[최적화 도구](../../scripts/tune_studio_search.py)의 `--demo`는 이 문서들을 임시 위키로 복사한다. `--root`로 지정한 폴더의 로컬 모델을 사용하되 원래 폴더의 설정과 데이터는 변경하지 않는다. 리랭커 없이 네 설정을 비교하며 조정용에서 선택한 후보만 기존 설정과 최종 비교한다.

```sh
.venv/bin/python scripts/tune_studio_search.py --root . --demo --require-onnx --json
```

[검증 결과](../../docs/evidence/2026-12-13-studio-search-tuning.md)
