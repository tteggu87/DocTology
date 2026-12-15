---
status: completed
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Studio v2 전용 멀티모달 LLM OCR 연동 계획

## 구현 및 검증 결과

- 2026-12-15 구현 완료. [사용 방법](../../studio/README.md#이미지-ocr-설정)과 [모듈별 책임](../repo-map/MODULES.md)을 갱신했다. OCR 주소 변경 시 기존 전용 키와 재사용 동의를 해제한다. 쿼터는 주소와 키가 모두 같을 때 공유한다.
- [OCR 테스트](../../tests/test_studio_v2_vision_ocr.py)에서 로컬 HTTP 모의 서버로 인증 헤더와 멀티모달 본문을 확인했다. 실제 Poppler 렌더링, Pillow 변환, 캐시와 심볼릭 링크 차단, 재추출, 모의 Outlook 일반·스트리밍 내보내기를 검증했다.
- Chromium에서 별도 주소의 모델 조회, 저장 후 다시 열기, 키 마스킹, Tesseract 전환을 확인했다. 1440px 및 390px 화면에서 설정창 가로 넘침은 0px였다. 실제 사내 모델의 정확도와 비용, Windows Classic Outlook COM, 선택적 PDFium 렌더러는 실환경에서 검증하지 않았다.
- macOS 및 Python 3.12에서 신규 OCR 테스트 16건 통과. Studio 테스트 466건 중 465건 통과, Windows 전용 1건 건너뜀. Outlook 13건 통과. 저장소 전체 단위 테스트 1,034건 중 1,031건 통과, 3건 건너뜀.
- 웹 JavaScript 13개 파일 구문 검사, Studio와 변경한 테스트의 Ruff 검사, 스킬 구성 검사, `git diff --check` 통과. 전체 변경 파일을 포함한 Repo Docs 게이트 오류 0건, 경고 0건.

## 배경 및 목표

이 계획을 작성할 당시 Studio v2의 OCR은 로컬 Tesseract 바이너리 + `kor.traineddata` 언어팩 + `pdftoppm`(Poppler)에 의존한다([`studio/core/local_ocr.py`](../../studio/core/local_ocr.py), [`studio/core/outlook_mail.py`](../../studio/core/outlook_mail.py)). Windows 사내 환경에서는 바이너리 설치가 번거롭고, 이메일 스크린샷·엑셀 표 캡처·PPT 도표·한영 혼용 이미지에서 Tesseract 품질이 떨어진다.

본 계획은 **기존 OpenAI 호환 LLM 설정·모델 인식·속도 제한(RPM/TPM)·키 마스킹 로직을 재사용**하여, OCR 전용 경량 멀티모달 LLM을 유연하게 연결할 수 있는 구조를 도입한다.

- 기본 LLM과 **같은 사내 엔드포인트/키를 상속해 OCR 모델 ID만 별도 지정**할 수 있고,
- 향후 경량 Vision 모델이 **별도 URL 또는 별도 API 키**로 제공되더라도 즉시 분리 입력할 수 있어야 한다.
- 기존 로컬 Tesseract 경로와 `STUDIO_OCR=1` 환경 변수 호환성은 유지한다.

## 설계 원칙 및 경계

1. **보안 및 키 격리**:
   - `ocrBaseUrl`이 비어 있거나 기본 `baseUrl`과 동일할 때만 `ocrApiKey` 미입력 시 기본 `apiKey`를 상속한다.
   - `ocrBaseUrl`이 기본 `baseUrl`과 다를 때는 기본 `apiKey`를 암묵적으로 타 엔드포인트로 전송하지 않는다(명시적 `ocrApiKey` 입력 또는 명시적 재사용 체크 시에만 사용).
   - `public_config()` 및 오류 메시지에서는 `ocrApiKey`를 절대 평문 노출하지 않고 `apiKey`와 동일하게 마스킹(`[redacted]`, `ocrApiKeyPreview`)한다.
2. **속도 제한 및 비용 보호**:
   - OCR 유효 `(baseUrl, apiKey)`가 기본 LLM과 동일하면 **기본 `OpenAICompatibleClient` 인스턴스(및 그 RPM/TPM `_RateLimiter`)를 공유**해 50 RPM / 500k TPM 한도를 안전하게 준수한다.
   - URL 또는 키가 다르면 별도 `OpenAICompatibleClient` 인스턴스(독립 `_RateLimiter`)를 사용한다.
   - `_estimate_prompt_tokens()`는 멀티모달 `image_url` 파트의 base64 길이가 아닌 고정 이미지 추정치(`1024` 토큰/장)로 계산해 TPM 오차단을 방지한다.
   - 이미지 SHA-256 디스크 캐시(`state/ocr_cache/`, 위키 모드 전용)와 리사이즈(긴 변 ≤ `1600px`), `NO_TEXT` 응답 필터링으로 메일 서명 로고·중복 이미지의 API 낭비를 차단한다.
3. **환각 방지 및 결정론적 지문**:
   - OCR 요청은 `temperature=0.0`, `reasoning_effort="off"`(또는 프로파일 최저/끄기)로 호출해 추론 토큰 낭비와 지연을 막는다.
   - `ocr_identity()`에 `vision-llm-<hash>`를 반영해 추출 무결성/신선도 검사([`studio/core/extractors.py`](../../studio/core/extractors.py))와 자연스럽게 호환시킨다.
4. **Strict CSP & 스킬 경계**:
   - UI는 외부 라이브러리 없이 Strict CSP(`innerHTML`/`outerHTML`/`.style.` 금지)를 준수한다.
   - `.agents/skills/*`는 수정하지 않는다.

## 구현 계획

### 1. 멀티모달 메시지 및 OCR 연결 설정 (`studio/core/llm.py`, `studio/__main__.py`)
- `LLMMessage.content`가 `str | list[dict[str, Any]]`를 수용하도록 확장하고, `_estimate_prompt_tokens()`가 텍스트 파트와 `image_url` 파트(이미지당 1,024토큰)를 안전하게 합산하도록 수정.
- `OpenAICompatibleClient`에 문자열 기반 OCR 설정 필드 추가(`studio_llm_config.json`의 `dict[str, str]` 계약 유지):
  - `ocr_mode`: `"off" | "llm" | "tesseract"` (기본 `"off"`)
  - `ocr_base_url`: 선택(비우면 기본 `base_url` 상속)
  - `ocr_api_key`: 선택(같은 엔드포인트일 때 비우면 기본 `api_key` 상속)
  - `ocr_model`: 선택(비우면 기본 `default_model` 상속)
  - `ocr_reuse_main_key`: `"1"` 또는 `""` (다른 엔드포인트에서 명시적으로 기본 키 재사용 선택 시)
- `public_config()`에 `ocrMode`, `ocrBaseUrl`, `ocrModel`, `ocrEffectiveBaseUrl`, `ocrEffectiveModel`, `ocrHasApiKey`, `ocrApiKeyPreview`, `ocrUsingMainKey`, `ocrConfigured` 노출.
- `OpenAICompatibleClient.resolve_ocr_client()` (또는 `StudioServerApp` 헬퍼)로 동일 연결이면 기본 클라이언트 공유, 별도 연결이면 캐시된 전용 클라이언트 반환(설정 변경 시 안전하게 교체).
- `studio/__main__.py` 시작 시 저장된 OCR 설정을 `OpenAICompatibleClient`에 복원.

### 2. Vision LLM OCR 코어 (`studio/core/vision_ocr.py`)
- 이미지 검증(일반 파일, 심볼릭 링크 거부, 25MB 제한, 지원 포맷 `PNG/JPEG/WEBP/GIF/BMP`), Pillow 가능 시 긴 변 ≤ `1600px` 리사이즈 및 컴팩트 인코딩(미설치 시 PNG/JPEG/WEBP 원본 바이트 4MB 상한 폴백).
- 위키 모드에서 `<workspace_root>/state/ocr_cache/<engine_id>/<image_sha256>.json` 원자적 캐시 읽기/쓰기(심볼릭 링크 거부, 읽기 전용 프로젝트 모드에서는 캐시 미기록).
- 엄격한 전사 전용 시스템 프롬프트(`temperature=0.0`, `max_tokens=4096`, 추론 끄기, `NO_TEXT` 빈 문자열 정규화, 코드펜스 래핑 제거).
- `vision_ocr_image(path, client, ...)` 및 `vision_ocr_pdf_pages(path, pages, client, ...)` (`pypdfium2` 또는 `pdftoppm` 가용 시 최대 12쪽 렌더링 후 OCR, 렌더러 없으면 `NEEDS_OCR` 반환).
- `vision_ocr_identity(base_url, model)` -> `"vision-llm-" + sha256[:16]`.

### 3. OCR 프로바이더 통합 (`studio/core/extractors.py`, `studio/core/local_ocr.py`, `studio/api/server.py`, `studio/api/intake.py`, `studio/api/routes_settings.py`, `studio/api/routes_outlook.py`)
- `extract_to_markdown(..., ocr_provider=None)`, `extraction_identity(ext, ocr_id=None)`, `extraction_issues(..., ocr_id=None)`에 선택적 OCR 프로바이더/식별자를 연결해 기존 호출부·테스트와 100% 하위 호환 유지.
- `StudioServerApp.active_ocr_provider()` 구현:
  - `ocrMode == "llm"` → Vision LLM 프로바이더
  - `ocrMode == "tesseract"` → 로컬 Tesseract 프로바이더(`STUDIO_OCR=1` 없이도 명시적 활성화)
  - `ocrMode == "off"` → `STUDIO_OCR=1` 환경 변수가 있으면 기존 로컬 Tesseract 폴백, 아니면 비활성(`"off"`)
- `/api/v2/health`의 `extraction.ocr`, `intake.py`의 파일 업로드/폴더 임포트 추출, `routes_outlook.py`의 이메일 `enableOcr=True` 내보내기(`ocr_fn` 주입) 모두 `app.active_ocr_provider()`를 사용하도록 연결.
- `/api/v2/llm/config` POST와 `/api/v2/llm/models` POST(`target="ocr"` 지원)에서 기존 `validate_base_url`, 키 검증, `discover_models()` 로직을 그대로 재활용.

### 4. API 설정 및 이메일 탭 UI (`studio/web/index.html`, `studio/web/app.js`, `studio/web/outlook.js`, `studio/web/styles.css`)
- `#llm-settings-dialog` 안에 **이미지 OCR 설정** 섹션 추가:
  - `#llm-ocr-mode` (`사용 안 함`, `멀티모달 LLM (권장)`, `로컬 Tesseract`)
  - `#llm-ocr-llm-fields` (`ocrMode === "llm"`일 때 표시):
    - `#llm-ocr-base-url` (비우면 기본 엔드포인트 사용)
    - `#llm-ocr-api-key`, `#llm-ocr-key-status`, `#llm-ocr-clear-key`, `#llm-ocr-reuse-key` (다른 URL 입력 시 명시적 재사용 옵션)
    - `#llm-ocr-fetch-models-btn` + `#llm-ocr-models-status` (기존 모델 인식 로직으로 OCR 엔드포인트 모델 목록 불러오기)
    - `#llm-ocr-model-select` + `#llm-ocr-model-input` (드롭다운 + 직접 입력)
- 이메일 탭의 OCR 체크박스 라벨/안내에 현재 활성 OCR 엔진·모델 상태 표시(미설정 시 API 설정 안내).

### 5. 테스트 및 문서 동기화
- 신규 테스트 `tests/test_studio_v2_vision_ocr.py`:
  - 멀티모달 `LLMMessage` 직렬화 및 이미지 토큰 추정(TPM 오차단 방지)
  - `OpenAICompatibleClient` OCR 설정 저장/복원/마스킹, 동일 URL 키 상속 vs 다른 URL 키 미유출, 동일 연결 리미터 공유 vs 별도 연결 독립 클라이언트
  - `vision_ocr_image` 정상 전사, 코드펜스 정리, `NO_TEXT` 빈 문자열 처리, SHA-256 캐시 히트(2회차 API 호출 0회), 심볼릭 링크/크기 제한 거부
  - `/api/v2/llm/config` OCR 저장·조회, `/api/v2/llm/models` (`target="ocr"`) 모델 인식
  - `intake` 이미지 추출 및 `routes_outlook` `enableOcr=True` 경로에서 Vision LLM OCR 연동 확인
- 기존 테스트(`test_studio_v2_web_ui.py`, `test_studio_v2_llm_settings.py`, `test_studio_v2_multiformat.py`, `test_outlook_to_markdown.py` 등) 전체 통과 확인.
- `docs/CURRENT_STATE.md`, `docs/repo-map/MODULES.md`, `studio/README.md`, `wiki/_meta/log.md` 동기화.

## 완료 기준

- `.venv/bin/python -m unittest discover -s tests -p "test_studio*.py"` 및 `tests/test_outlook_to_markdown.py` 전체 통과
- `node --check studio/web/*.js` 통과
- `ruff check studio/ tests/test_studio_v2_vision_ocr.py` 통과
- `python3 scripts/manage_skills.py check` 통과
- Repo Docs `gate --changed-files` 오류 0 / 경고 0 및 `git diff --check` 통과
