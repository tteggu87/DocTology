# Studio v2

Studio v2는 로컬 위키에서 질문에 답하고, 원문을 위키에 반영하고, 링크와 문서 상태를 점검합니다. [기존 Wiki Studio](../dashboard/README.md)는 Pi를 사용합니다. v2는 LangGraph와 OpenAI 호환 API를 사용하며 실행 파일과 대화 기록이 별도입니다.

## 실행

저장소 루트에서 Python 3.12로 다음 명령을 실행합니다. Windows에서는 첫 줄에 `py -3.12`를 사용하고 아래 `.venv/bin/python`을 `.venv\Scripts\python.exe`로 바꾸세요.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-studio.txt
.venv/bin/python scripts/run_studio.py --root /path/to/workspace --open
```

[macOS 실행기](../Studio-v2.command)와 [Windows 실행기](../Studio-v2.bat)는 저장소의 `.venv`를 우선 사용하며 기본 작업 폴더는 이 저장소입니다. 다른 위키를 사용할 때는 위 명령에서 작업 폴더를 직접 지정하세요. 브라우저 없이 구조를 점검하려면 `--open` 대신 `--lint --json`을 사용합니다.

- `wiki/`가 있으면 기본적으로 위키 모드로 열립니다. **API 설정**에서 저장하면 API 키를 포함한 설정이 작업 폴더의 `state/studio_llm_config.json`에 기록됩니다. 이 파일을 공유하거나 버전 관리에 포함하지 마세요.
- `--mode project`에서는 대화와 API 변경이 현재 서버에만 유지됩니다. 원문 업로드, 위키 반영과 ONNX 설정 변경은 비활성화됩니다.
- 질문과 발췌, 초안 생성에 필요한 원문은 선택한 모델 서버에 전송됩니다. 요청 전 엔드포인트를 확인하세요.

## 위키 반영과 재시도

1. **반영 전 검토**를 켜면 작업 보드와 채팅의 위키 만들기 모두 승인 전에 멈춥니다. 기본값은 무인 자율과 증분 스킵이 켜져 있고 검토는 꺼져 있습니다.
2. 검증이나 저장이 실패하면 쓰기 잠금을 유지한 채 이번 작업이 변경한 문서와 메타데이터를 복구합니다. 외부 편집과 충돌하면 해당 파일을 보존하고 `rollback_failed`를 표시합니다. 복구용 사본은 메모리에 있으므로 강제 종료나 정전 뒤에는 별도 백업으로 확인해야 합니다.
3. 일부 문서가 격리되면 정상 문서만 유지합니다. 작업 보드에서 **확인 필요**를 선택해 다시 실행하세요. 원문의 일부만 격리된 경우도 재처리합니다. 사유를 기록한 의도적 생략은 허용됩니다.
4. API의 `certified`는 유지된 결과에 대한 Studio 구조 검증 상태입니다. 격리가 있는 보고서는 `partial`로 기록합니다. 정식 배치 인증은 [llm-wiki-loop](../.agents/skills/llm-wiki-loop/SKILL.md) 절차로 진행합니다.

## 검색과 대화

- 탐색기는 한 페이지에 최대 500개를 표시하고 전체 경로를 검색합니다. 채팅은 색인 후보를 우선한 뒤 최대 400개 파일의 본문을 검색합니다. 이 범위를 넘으면 경고합니다. 색인이 없거나 오래된 경우 검색 결과가 비어도 자료가 없다고 단정할 수 없습니다.
- 같은 대화의 최근 3왕복을 메시지당 최대 1,500자까지 문맥으로 사용합니다. 문서는 최대 8개, 합계 48,000자까지 읽습니다. 긴 문서는 검색어와 관련된 최대 10,000자 구간을 읽습니다. 인용 검증은 이번 질문에서 다시 읽은 파일과 발췌를 대조합니다. 답변의 의미적 정확성은 별도 검토가 필요합니다.
- 선택 기능인 ONNX 검색은 [SQLite가 활성화된 위키](../docs/SKILLS_INTEGRATION.md#generated-vault-search)에서 `.venv/bin/python -m pip install numpy onnx onnxruntime tokenizers`로 준비할 수 있습니다. 모델·토크나이저·전처리가 기존 벡터와 다르면 재색인하세요. 준비 상태 확인 시 모델 파일을 읽으므로 큰 모델은 시간이 걸릴 수 있습니다.

## 한국어 문서와 표 가져오기

Node.js 20 이상에서 저장소 루트의 다음 명령으로 선택형 문서 변환기를 설치합니다. Studio의 기본 실행과 기존 문서 형식에는 이 설치가 필요하지 않습니다.

```sh
npm ci --prefix studio --ignore-scripts --no-audit --no-fund
```

- `kordoc` 4.25.83으로 HWP, HWPX, HML, HWPML, XLS, XLSX를 변환합니다. 별도 설치본은 `STUDIO_KORDOC_DIR`에 패키지 폴더의 절대 경로를 지정합니다. `off`는 연동을 끕니다. 별도 Node 프로세스에 파일 바이트만 전달하며 문서별 제한 시간은 45초입니다. V8의 old space 제한은 384MiB이고 프로세스 전체 메모리 한도와는 다릅니다.
- PDF는 기본 추출기를 사용합니다. `STUDIO_KORDOC_PDF=1`은 기본 추출기가 예외를 낸 경우에만 kordoc을 시도합니다. `STUDIO_KORDOC_PDF=force`는 처음부터 kordoc을 사용하고 별도의 자동 OCR은 수행하지 않습니다.
- 스캔 PDF와 PNG·JPG·WebP는 Tesseract, 언어 데이터, Pillow가 필요합니다. PDF를 이미지로 그릴 때는 Poppler의 `pdftoppm`도 필요합니다. OCR은 기본적으로 꺼져 있습니다. 시스템의 언어 데이터나 `studio/.tessdata/`에 `kor.traineddata`와 `eng.traineddata`를 준비하세요. 경로를 직접 지정한 `TESSDATA_PREFIX`가 우선합니다.

```sh
.venv/bin/python -m pip install Pillow
STUDIO_OCR=1 STUDIO_OCR_LANG=kor+eng .venv/bin/python scripts/run_studio.py --root /path/to/wiki --open
```

OCR은 로컬에서 수행합니다. 텍스트가 비어 있는 PDF 쪽만 문서당 최대 12쪽까지 처리합니다. 한 문서당 45초와 개별 명령당 12초의 제한을 적용합니다. 시간 초과, 낮은 신뢰도, 누락된 쪽, 잘린 표 등은 작업 보드에서 반영을 보류합니다. 숫자와 단위는 원본을 대조하세요. 문자 인식이 성공해도 표 레이아웃까지 복원되지는 않습니다.

### 추출본 검토와 재처리

원본과 `*.extracted.md`를 함께 보관합니다. 원본 해시, 추출기 버전과 옵션, 추출본 본문 및 메타데이터를 확인합니다. 추출 경고가 있는 문서는 일괄 선택, 자동 반영, 채팅 근거에서 제외됩니다. 위치 근사나 OCR 수행 자체를 알리는 안내는 차단 사유가 아닙니다. 구형 PDF 미리보기 중 원본 해시가 없는 일부는 채팅에서 Markdown 내용만 확인할 수 있습니다.

1. 작업 보드에서 추출 보류 사유를 확인하고 필요한 변환기나 언어 데이터를 준비합니다.
2. 원본을 같은 경로로 다시 가져옵니다. 원본이 같아도 추출 설정이 바뀌었거나 기존 결과가 불완전하면 다시 처리합니다. 이전의 정상 추출본은 불완전한 결과로 교체하지 않습니다.
3. 사용자가 수정했거나 이전 형식이라 무결성을 확인할 수 없는 추출본은 보존하고 새 파일 쌍에 번호를 붙입니다. 원본 자체가 다른 동명 파일도 별도 파일로 보존합니다.
4. CSV는 500행을 넘겨도 계속 읽습니다. 생성된 Markdown의 1,800,000바이트 한도를 넘기면 완료를 보류합니다. 이때 원본을 작은 문서로 나누어 가져오세요.

### 변경 비교와 재사용

같은 원문 경로의 내용이 바뀌면 **변경 비교**에서 최근 검증 기록 대비 추가·변경·삭제된 절과 이전 반영 문서를 확인할 수 있습니다. 이전 본문을 복사해 두지 않으므로 비교 결과는 제목과 내용 해시를 기준으로 합니다. 중복 제목, 순서 변경, 큰 절의 분할 방식이 결과에 영향을 줄 수 있습니다.

증분 실행은 이전에 검증한 원문의 경로, 제목, 단위 내용, 표·목록 문맥과 실제 위키 파일의 해시가 일치하는 경우에만 기존 반영 결과를 재사용합니다. 변경된 부분이 같은 위키 문서를 공유하면 해당 문서를 다시 작성합니다. 삭제된 원문 절은 경고를 남기며 위키에서 자동 삭제하지 않습니다. 구버전 기록에 필요한 해시가 없으면 다시 처리합니다.

## 인용과 검색 평가

- 동일 문서의 서로 다른 위치는 개별 근거로 표시합니다. `#page-2`, `#section-2`, `#sheet-2`의 의미를 구분하며 실제로 읽은 구간에 있는 고유한 제목만 연결합니다. 숫자 불일치는 검토 안내입니다. 표의 행·열은 읽은 Markdown 표 안에서 열 제목과 값을 확인한 경우에만 표시합니다. 원본 스프레드시트의 절대 좌표와 다를 수 있습니다.
- 비교·개요 질문은 읽기 예산을 분배하고 짧은 문서가 쓰지 않은 분량은 다른 문서에 할당합니다. 선택형 `STUDIO_RERANK=1`은 후보 발췌문의 검색어 동시 출현과 연속 구문을 활용합니다. 외부 재정렬 서비스는 호출하지 않습니다.
- [평가 도구](../scripts/bench_studio_v2.py)는 실제 검색과 발췌를 측정하고 후보 설정을 추천합니다. 설정을 자동으로 덮어쓰지 않습니다. 기본 40문항은 경로 정답만 제공합니다. 쪽·표·오인용 평가는 다음 예와 같이 JSONL에 정답을 추가합니다.

```json
{"query":"사업 예산","expected_paths":["wiki/plan.md"],"expected_pages":["wiki/plan.md#page-2"],"expected_table_rows":[{"path":"wiki/plan.md","cells":["예산","300"]}],"invalid_citations":["wiki/plan.md#page-999"]}
```

```sh
python3 scripts/bench_studio_v2.py --json
python3 scripts/bench_studio_v2.py --root /path/to/wiki --queries /path/to/labels.jsonl --limit 5 --require-onnx --json
```

ONNX 사용이 확인된 경우에만 의미 검색을 비교합니다. 측정하지 않은 지표는 `null`입니다. 지연 시간은 검색과 문서 읽기까지이며 LLM 생성 시간과 인용 검증 시간은 포함하지 않습니다. 이 도구는 모델 답변의 사실 정확도를 평가하지 않습니다.

[문서 변환·검색·인용 검증 결과와 한계](../docs/evidence/2026-12-13-studio-v2-documents.md)

## 리랭커 없이 검색 최적화하기

상단의 **검색 및 모델 상태**를 열면 현재 위키의 모델, 저장 벡터 수, 검색 설정과 검증 결과를 볼 수 있습니다. 답변 아래의 ONNX 표시는 그 질문에서 의미 후보를 얻었는지 보여 줍니다. 설치 여부나 인용 개수만으로 검색 정확도를 판단할 수는 없습니다.

### 기존 위키에 로컬 E5 연결

Model과 tokenizer가 이미 설치되어 있다면 저장소 루트에서 아래와 같이 연결합니다. 모델 경로와 작업 폴더는 자신의 설치 위치를 사용하세요. macOS와 Windows 실행기는 저장소의 가상 환경을 우선 사용합니다.

```sh
.venv/bin/python -m pip install numpy onnx onnxruntime tokenizers
.venv/bin/python scripts/prepare_studio_index.py --root /path/to/wiki \
  --model /path/to/model_O4.onnx --tokenizer /path/to/tokenizer.json --e5 \
  --probe '위키 검색과 지식 그래프'
```

- [색인 준비 도구](../scripts/prepare_studio_index.py)는 `wiki/`가 있는 폴더에서 필요한 SQLite 스키마가 없을 때만 생성합니다. 문서와 기존 도우미 스크립트는 유지합니다. 기존 모델 설정 교체는 `--replace-config`로 명시합니다. 설정한 모델로 다시 색인하려면 `--root`만 지정하세요.
- `--e5`는 질의에 `query: `, 문서에 `passage: `를 붙입니다. 다른 모델에는 해당 모델에 맞는 옵션을 사용하세요. 실제 의미 후보가 반환되면 `--probe` 결과에 `onnxUsed`가 참으로 표시됩니다.
- 기본 위키 색인은 concepts, entities, people, projects, timelines, analyses, sources 아래의 Markdown을 대상으로 합니다. 문서 탐색기의 전체 파일 수와 벡터 수는 다를 수 있습니다. 위키 반영 후에는 호환되는 벡터를 재사용하고 변경된 청크의 임베딩을 갱신합니다.

### 긴 문서의 뒷부분도 의미 검색하기

위키 모드의 ONNX 설정에서 **긴 문서 뒷부분도 검색**을 선택하고 **벡터 재임베딩**을 누릅니다. 처음에는 꺼져 있습니다. 현재 위키에 저장된 모델과 토크나이저를 명령줄에서도 사용할 수 있습니다.

```sh
.venv/bin/python scripts/prepare_studio_index.py --root /path/to/wiki --passages
```

- 기본 색인은 유지합니다. 모델 입력 한도를 넘는 청크만 접두사와 특수 토큰을 포함해 나눕니다. 구간은 이전 구간의 최대 48토큰을 겹쳐 읽습니다. 같은 구간은 재사용합니다. 새로 만드는 시간과 저장 공간이 추가로 듭니다.
- Studio가 생성한 추가 구간은 위키의 `state/studio_passages.sqlite`에 저장합니다. 검색 결과에는 각 문서의 가장 관련 있는 구간을 사용합니다. 문서를 다시 열어 원문 바이트와 해시를 확인하며 구간 위치만으로 인용을 승인하지 않습니다. 별도 위키 CLI는 기본 색인을 계속 사용합니다.
- **갱신 필요**가 뜨면 모델 설정을 저장한 뒤 재임베딩합니다. 기본 색인이 유효하면 추가 구간에 문제가 있어도 기본 벡터로 검색합니다. 위키 반영 시 활성화한 추가 색인도 갱신합니다. 체크를 해제하고 재임베딩하거나 `--no-passages`를 사용하면 추가 색인만 제거합니다. 기존 검증 프로필은 색인 변경 시 다시 검증해야 합니다.

### 검색 설정을 자동으로 비교하고 적용

[최적화 도구](../scripts/tune_studio_search.py)는 기존 Sleek, 한국어·코드 일치, 한국어·의미 균형, 한국어·연결 탐색, 한영 기술 문서, 제목·본문 정밀 검색의 여섯 가지 설정을 비교합니다. 모두 사용 가능한 로컬 ONNX를 유지합니다. 이 도구는 리랭커와 외부 LLM을 호출하지 않습니다. Studio에서도 `STUDIO_RERANK`를 설정하지 않은 상태로 사용하세요.

```sh
.venv/bin/python scripts/tune_studio_search.py --root . --demo --require-onnx
.venv/bin/python scripts/tune_studio_search.py --root /path/to/wiki \
  --train /path/to/train.jsonl --holdout /path/to/holdout.jsonl --require-onnx --apply --json
```

첫 명령은 해당 위키의 모델 설정과 [공통 합성 평가셋](../benchmarks/studio_search/README.md)으로 임시 위키를 만들어 측정합니다. 이 결과는 실제 작업 폴더에 적용할 수 없습니다. 두 번째 명령은 평가 대상 위키의 정답 파일을 직접 사용합니다. `--apply`를 생략하면 보고서만 출력합니다. ONNX가 설정되지 않은 위키에서는 `--require-onnx`를 생략해 어휘 검색만 평가할 수 있습니다.

각 줄의 정답 형식은 아래와 같습니다. 조정용과 최종 검증용에 같은 질문, ID, 주제 또는 정답 문서가 들어가면 중단합니다. `family`는 서로 비슷한 질문을 묶는 주제이며 `bucket`은 식별자, 비교, 표 등 질문 유형입니다.

```json
{"id":"budget-01","family":"budget","bucket":"table","query":"지원금은 얼마인가요?","expected_paths":["wiki/projects/support.md"],"expected_pages":["wiki/projects/support.md#section-1"],"expected_table_rows":[{"path":"wiki/projects/support.md","cells":["지원금","300"]}],"invalid_citations":["wiki/projects/support.md#page-999"]}
```

- 조정용 질문에서 고른 후보 한 개만 기존 설정과 최종 비교합니다. 측정 가능한 품질 지표가 하나라도 낮아지거나 잘못된 인용을 승인하면 기존 설정을 유지합니다. 적용에는 각 분할 10문항 이상, 검증 주제 2개 이상, 실제 오답 위치 검사, 본문 검색 한도 내의 평가가 필요합니다.
- 적용 결과는 현재 위키의 `state/studio_search_profile.json`에 원자적으로 저장됩니다. 모델 경로와 질문 본문은 이 파일에 넣지 않습니다. 색인 교체나 설정 파일 변경이 감지되면 기본 검색으로 복귀합니다. 해당 파일을 다른 위치로 옮겨도 기본값으로 돌아갑니다.
- [측정 결과와 다음 검증 계획](../docs/evidence/2026-12-13-studio-search-tuning.md)에서 두 평가셋의 차이와 해석 범위를 확인할 수 있습니다.

## 실제 문서 검색과 근거 보류

[업무 문서 2,431개에서 첫 결과와 근거 누락을 재검증한 결과](../docs/evidence/2026-12-13-studio-first-hit.md)를 참고하세요. 대규모 위키의 한영 기술 질문에는 `--search-profile ko_precision`을 선택할 수 있습니다. 스캔 한도(기본 400개)를 넘는 경우 검색어의 희소성, 제목, 가까운 본문 구간의 일치에 가중치를 주고 긴 문서의 반복 효과를 줄입니다. 전체를 읽을 수 있는 작은 위키에서는 `ko_technical`과 같은 점수를 사용합니다. 대규모 위키에서는 ONNX 후보를 최대 40개까지 비교한 뒤 비슷한 코사인 점수의 차이를 보정합니다. 프로젝트 폴더, 날짜, 한글 복합어와 API 제목의 일치를 반영하고, 긴 문서에서 질의 단서가 한곳에 모인 원문 구간을 우선 읽습니다. 경로와 제목은 인용 근거로 사용하지 않습니다. 이 설정도 자동 평가 후보에 포함됩니다. 스캔 한도를 넘은 평가로는 설정을 영구 적용할 수 없습니다.

한국어로 영어 기술 문서를 함께 찾는 경우 저장소 루트에서 다음 명령으로 한영 기술 문서 설정을 시험할 수 있습니다.

```sh
.venv/bin/python scripts/run_studio.py --root /path/to/wiki --search-profile ko_technical --open
```

이 옵션은 해당 서버의 채팅 검색에만 적용하며 기존 위키 설정을 유지합니다. 후보 재정렬은 끕니다. 한영 기술 용어는 검색 후보와 읽을 위치를 찾는 데 사용합니다. 인용은 원문에서 다시 확인합니다. [실제 문서 48개와 1만 문서 비교 결과](../docs/evidence/2026-12-13-studio-real-search.md)에는 기본 설정을 바꾸지 않은 이유도 기록했습니다.

- 근거가 없거나 요청한 문서 코드, 버전, 명령 옵션을 확인할 수 없으면 모델 호출을 생략하고 보류 이유를 보여 줍니다. 검색 한도 때문에 놓쳤을 수 있으므로 파일명이나 원문 표기를 지정해 다시 확인하세요.
- 같은 발췌 구간에서 주요 개념과 필요한 수치·단위를 함께 찾으면 일치 경고를 줄입니다. 서로 다른 버전의 표 행, 개별 수치와 총계, 측정 범위의 제한 문구는 보수적으로 처리합니다. 특정 필드·날짜·동작 순서를 묻는 경우 같은 발췌 구간에서 조건과 대상을 함께 확인합니다. 단서가 분산되거나 다른 조건만 확인되면 경고를 남깁니다. 불확실한 경우 답변 범위를 제한하도록 모델에 요청합니다. 인용 누락, 무효 위치, 원문과 다른 수치에는 별도 경고를 표시합니다. 일치 경고는 의미 검증이 아니며, 충분한 근거가 있는 경우에도 나타날 수 있습니다.
- [재현용 질문과 실행 방법](../benchmarks/studio_real/README.md)에서 정답 문서뿐 아니라 답을 뒷받침하는 실제 문구까지 회수하는지 점검할 수 있습니다.
