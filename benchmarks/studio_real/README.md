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
