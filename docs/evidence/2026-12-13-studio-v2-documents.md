---
title: Studio v2 Korean document intake and evidence checks
type: evidence
evidence_id: EVIDENCE-2026-12-13-STUDIO-V2-DOCUMENTS
date: 2026-12-13
subject: Intake completeness, source reuse, citations and retrieval evaluation
target_fingerprint: sha256:4217ad84663b34a20f22b70a0b8a54f8b2dcdc51bdd388768ffe35b4184e761a
---

# Studio v2 문서 처리 검증

macOS arm64에서 [실행 안내](../../studio/README.md)에 따라 임시 위키와 생성한 문서로 시험했다. 사용자 문서나 외부 LLM은 사용하지 않았다. 위 지문은 `studio/` 아래 Python, JS, MJS, CSS, HTML, JSON 파일을 경로순으로 정렬해 경로, NUL, 파일 SHA-256 바이트를 이어 해시한 값이다. 설치한 모듈, 언어 데이터와 캐시는 제외했다.

## 실행 결과

| 조건 | 결과 |
|---|---|
| Python 3.12, Node 24, kordoc 4.25.83, Tesseract 5.5.2, Poppler, Pillow, CPU ONNX | 전체 707개 통과, Studio v2 214개 포함 |
| Python 3.14 기본 환경 | 전체 707개 중 696개 통과, 선택 의존성 관련 11개 건너뜀. 일부 기존 테스트에서 리소스 정리 경고 발생 |
| Chromium과 로컬 HTTP 서버, 모의 답변 | 문서 업로드, 변경 영향 표시, 미추출 이미지 선택 방지, 두 쪽 개별 인용 및 999쪽 제외 확인 |
| 한국어 구문 6종을 PNG와 이미지 PDF로 생성 | 12건 모두 공백 제외 글자·숫자 일치, 4건에 띄어쓰기 차이 |
| HWP5, HWPX, XLS, XLSX 형식별 1건 | 검색 상위 5건에 대상 4/4, 위치 4/4, 표 행 4/4, 잘못된 쪽 승인 0/8 |
| 1,500행 표와 한국식 목록 | 분할 뒤 제목·단위 보존, 원문 바이트 재조립 일치 |
| 8개 장문 비교 | 48,000자 이내에 8개 모두 읽음 |
| 기존 40문항, 언어 모델·사전 입력 벡터 점수 제외 | 키워드와 선택형 재정렬 모두 Top-1 90%, Recall@5 93.33% |

동일한 내용을 두 형식씩 담은 4개 문서 시험의 Top-1은 2/4였다. 표 위치는 추출된 표 안에서 확인하며 원본 스프레드시트의 절대 좌표는 보증하지 않는다. HWP와 HWPX는 절, XLS와 XLSX는 시트를 기준으로 두었다. HWPML의 쪽 번호가 없을 때는 생성하지 않았다. 샘플은 실제 업무 문서의 정확도를 대표하지 않는다.

## 재검증 경로

- [변환기 테스트](../../tests/test_studio_v2_kordoc.py)에서 바이너리 HWP 생성에는 개발용 `@rhwp/core` 0.9.2를 추가한 임시 npm 설치본을 사용했다. 이 패키지는 HWP 읽기에 필요하지 않다.
- [OCR 테스트](../../tests/test_studio_v2_local_ocr.py)는 지원 폰트와 kor, eng 언어 데이터를 사용한다.
- [인용 회귀 테스트](../../tests/test_studio_v2_citations.py), [분할](../../tests/test_studio_v2_structure.py), [변경 비교](../../tests/test_studio_v2_source_impact.py), [증분 재사용](../../tests/test_studio_v2_incremental.py), [검증 실패 복구](../../tests/test_studio_v2_rollback.py)를 확인한다.
- [실제 ONNX 경로](../../tests/test_studio_v2_real_onnx.py)는 작은 합성 모델로 조회, 가중치 교체 및 재색인을 실행한다. 별도 선택 테스트에도 로컬 합성 모델과 토크나이저를 지정했다. 사전학습 모델의 한국어 검색 성능은 측정하지 않았다.
- [평가 도구](../../scripts/bench_studio_v2.py)는 별도 라벨이 없는 지표를 비워 둔다. 40문항의 결과는 문서 순위 측정이며, 표·쪽 판정은 별도 형식별 샘플을 사용했다.
