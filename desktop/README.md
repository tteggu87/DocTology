# DocTology Studio 데스크톱

Windows x64용 Tauri 2 호스트입니다. 앱을 열면 작업 폴더를 선택합니다. `wiki/`가 있으면 위키 모드, 그 외에는 읽기 전용 프로젝트 모드로 열립니다. 바로가기 인수에 `--root "D:\작업 폴더"`를 지정하면 선택 창을 생략합니다.

## 모델과 작업 데이터

- 기본 설치에는 ONNX Runtime이 포함됩니다. 모델 가중치와 토크나이저는 포함하지 않습니다. [Studio 설정 안내](../studio/README.md)에 따라 위키마다 호환되는 로컬 모델을 선택하고 재색인하세요. 모델이 없어도 키워드와 위키 링크를 이용할 수 있습니다.
- 프로그램 설치 경로와 작업 폴더를 분리하세요. 대화, 모델 설정, 색인은 위키의 로컬 `state/`에 둡니다. 모델 파일을 옮기면 다시 지정해야 합니다.
- 호스트는 별도 백엔드를 시작하고 자식 프로세스가 알려 준 임시 루프백 포트만 엽니다. 브라우저에서 이미 실행 중인 서버를 종료하지 않습니다. 창을 닫기 전 편집과 작업 완료 여부를 확인하세요. 앱 종료 시 백엔드 입력을 닫고 5초 후에도 남아 있는 프로세스는 중단합니다. Windows에서는 전용 파이프로 종료를 감지하고 Job Object로 프로세스 트리를 관리합니다.
- 웹뷰의 다른 출처 탐색과 새 창을 차단합니다. 원격 페이지에 Tauri 명령을 허용하지 않습니다. 별도로 설정한 LLM 서버의 데이터 처리 범위는 [Studio 안내](../studio/README.md)를 따릅니다.

## 소스에서 실행

저장소의 `.venv`에 Studio 의존성을 설치한 뒤 Rust와 운영체제 웹뷰 개발 환경을 준비합니다. Windows에는 MSVC C++ 빌드 도구와 WebView2가 필요합니다.

```sh
cd desktop
cargo run --locked -- --root ..
cargo test --locked
cargo test --locked -- --include-ignored
```

마지막 명령은 한글과 공백이 있는 임시 폴더에서 실제 백엔드의 시작, 위키·프로젝트 상태, 종료를 검사합니다. `desktop/backend/`에 실행 파일이 있으면 해당 빌드를 사용합니다. 디버그 빌드만 소스 저장소의 Python 실행기로 대체할 수 있습니다.

## Windows x64 설치 파일 만들기

Windows에서 64비트 Python 3.12, Node.js 24, 안정판 Rust MSVC 도구 체인과 Tauri CLI 2를 사용합니다. 저장소 루트에서 PowerShell로 실행하세요. 빌드 전용 `desktop/backend/`는 비어 있거나 없어야 합니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r packaging\requirements.txt
.\.venv\Scripts\python.exe packaging\build_backend.py
Set-Location desktop
cargo test --locked -- --include-ignored
npx --yes @tauri-apps/cli@2.13.1 build --config tauri.release.conf.json --bundles nsis,msi
```

[백엔드 빌드 도구](../packaging/build_backend.py)가 만든 `backend/doctology-studio.exe`와 `backend/_internal/`을 함께 묶습니다. 배포 설정에는 이 폴더 전체가 들어가므로 모델, 사용자 파일, API 키를 이곳에 두지 마세요. 설치 파일은 `desktop/target/release/bundle/` 아래에 생성됩니다. 공개 배포 전 실제 Windows PC에서 설치·업데이트·제거와 코드 서명을 별도로 확인하세요.
