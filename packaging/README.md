# Studio desktop backend

For a Windows x64 installer run [Build-Studio-Windows.bat](../Build-Studio-Windows.bat) from the repository root. See the [Windows setup guide](../desktop/README.md) for prerequisites and output location. The default is NSIS. The Windows workflow uses the same launcher with `--ci` to include MSI.

## Native search core

[The builder](build_backend.py) enumerates nine modules in `NATIVE_MODULES`. [Cython compilation](compile_core.py) runs in a temporary directory using relative source paths. The Windows build requires MSVC C++ build tools. It compiles the retrieval coordinator, vector search, ranking, search profiles, Korean query terms, technical terms, field scoring, source context and evidence checks. Development and reusable skills still use the original Python files.

PyInstaller uses `--onedir` with the matching native binaries in `_internal/studio/core`. Each native module is excluded from Python module collection. The build and smoke check require the native binaries, reject unexpected files in that directory and inspect the executable's embedded Python archive for duplicate implementations. A failed compile or verification stops packaging. When changing imports in a native module, review the hidden dependencies in `native_options` and exercise the affected feature in the frozen build.

This limits direct recovery of Python source and bytecode for these modules. Native code and embedded strings remain inspectable. Other Python modules, file-loaded skill scripts and web assets remain readable or recoverable. Published repository source stays public. Keep secrets and private knowledge outside the release.

## Standalone backend build

Build on a clean Windows x64 checkout with Python 3.12, an official Node.js 24 distribution (including its license) and npm. Use an isolated build environment. The sidecar uses the existing Studio UI, LangGraph, SQLite, CPU ONNX Runtime and the locked kordoc parser. It ships its own Node executable. OCR tools and language packs remain optional.

```powershell
py -3.12 -m venv packaging\build\venv
.\packaging\build\venv\Scripts\python.exe -m pip install -r packaging/requirements.txt
.\packaging\build\venv\Scripts\python.exe packaging/build_backend.py
.\packaging\build\venv\Scripts\python.exe packaging/smoke_backend.py
```

The destination `desktop/backend` must be empty or absent. Set `--output` on both commands for a different staging directory. Use `--node` on the builder to select a standalone runtime. The build uses the target platform's Python and Node binaries. Do not copy a backend built on another OS into a Windows bundle.

The installer omits the optional kordoc document-authoring templates. The smoke test uses a temporary Korean-path wiki, strips external model settings and removes Python and Node from the child process's PATH. It generates a disposable HWPX document and a small external model for testing, then checks first and repeat indexing, ONNX retrieval, evidence checks, a verified citation against a loopback model and shutdown. No user settings, vault or embedding models are distributed.

Run [Studio Windows installers](../.github/workflows/studio-windows.yml) manually for the [Tauri host](../desktop/README.md). The workflow builds NSIS and MSI packages, exercises the installed NSIS backend and saves both installers as workflow artifacts. Signing, publishing and automatic updates are outside this build.

The frozen runtime includes the native DLL directories shipped by the Windows ONNX and ml_dtypes wheels, `html2text` for email HTML conversion, and `pywin32` (`pythoncom`, `pywintypes`, `win32com.client`) on Windows for Classic Outlook MAPI COM import. On Windows the main thread loads the bundled native libraries (including `pywin32` COM shims) before starting HTTP workers. This does not open model weights or connect to Outlook. The smoke test imports these modules with an isolated PATH before starting the server, verifies `/api/v2/outlook/status` reports bundled `html2text` (and `pywin32` on Windows), and then requires actual CPU inference with a temporary external model.
