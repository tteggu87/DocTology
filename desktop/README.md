# DocTology Studio 데스크톱

Windows x64용 Tauri 2 호스트입니다. 인수 없이 실행하면 마지막으로 선택한 작업 폴더를 우선 열고, 저장된 기록이 없으면 실행 파일이 있는 폴더에 `wiki/`와 `raw/`를 자동 생성해 바로 위키 모드로 시작합니다. `Program Files`, `AppData\Local\Programs`, `AppData\Local\DocTology*` 등 설치 전용 경로에서는 안전하게 `문서\DocTology Studio`(없으면 홈 폴더의 `DocTology Studio`)에 `wiki/`와 `raw/`를 자동 생성합니다. 실행 중 상단 **작업실** 메뉴에서 **작업 폴더 변경…**, **기본 위키 폴더로 돌아가기**, **현재 작업 폴더 열기**를 바로 사용할 수 있습니다. 바로가기 인수에 `--root "D:\작업 폴더"`를 지정하면 자동 선택을 생략하고 지정 폴더를 엽니다(`wiki/`가 있으면 위키 모드, 없으면 읽기 전용 프로젝트 모드).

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

저장소 루트의 [Build-Studio-Windows.bat](../Build-Studio-Windows.bat)를 더블클릭하세요. [Studio-v2.bat](../Studio-v2.bat)는 개발용 실행기입니다. 두 파일의 용도가 다릅니다.

### 처음 한 번 준비할 도구

- Windows x64에서 64비트 Python 3.12를 설치합니다. 명령 프롬프트에서 `python` 또는 `py -3.12`로 실행할 수 있어야 합니다.
- 공식 Node.js 24 x64 배포판과 npm, npx를 설치합니다. 배포판의 LICENSE 파일도 필요합니다.
- Visual Studio 2022 Build Tools의 **C++를 사용한 데스크톱 개발**과 Windows SDK, 안정판 Rust의 `x86_64-pc-windows-msvc` 도구 체인, WebView2를 준비합니다.
- 패키지를 내려받을 수 있는 인터넷 연결과 넉넉한 디스크 공간이 필요합니다. 경로 길이 오류가 나면 `C:\src\DocTology`처럼 짧은 폴더에서 실행하세요.

### 실행과 결과

명령 프롬프트에서도 실행할 수 있습니다.

```bat
Build-Studio-Windows.bat
```

성공하면 창에 표시된 `desktop\target\release\bundle\nsis\*-setup.exe`를 전달하세요. 설치 패키지는 현재 사용자용이며 한국어와 영어를 선택할 수 있습니다. 설치 대상 PC에는 개발 도구가 필요하지 않습니다. 임베딩 모델과 토크나이저는 설치 후 **ONNX 설정**에서 직접 연결하세요.

[빌드 스크립트](../packaging/build_windows.py)는 `packaging\build\venv`에 전용 환경을 준비하고 핵심 검색 모듈을 컴파일합니다. 이어서 PyInstaller onedir 백엔드를 검증한 뒤 Rust 호스트 테스트와 Tauri NSIS 빌드를 실행합니다. 이전 설치 파일은 이번 빌드의 성공으로 처리하지 않습니다. 문제가 생기면 창의 첫 오류를 확인하세요.

- `desktop\backend`는 자동으로 잠시 사용합니다. 이미 파일이 있다면 덮어쓰지 않고 중단합니다. 필요하면 내용을 확인한 뒤 다른 폴더로 옮기세요.
- `Build-Studio-Windows.bat --ci`는 창을 일시 정지하지 않고 NSIS와 MSI를 모두 만듭니다. [Windows 워크플로](../.github/workflows/studio-windows.yml)는 그 뒤 NSIS를 직접 설치하고 설치된 백엔드를 다시 검사합니다.
- [배포 범위와 검증 절차](../packaging/README.md)를 참고하세요. 현재 설치본에는 코드 서명이 없습니다. 외부 공개 전 배포자 서명, 기존 버전에서의 업데이트, 제거 절차를 확인하세요.
