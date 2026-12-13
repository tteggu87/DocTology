# Studio desktop backend

Build on a clean Windows x64 checkout with Python 3.12, an official Node.js 24 distribution (including its license) and npm. Use an isolated build environment. The sidecar uses the existing Studio UI, LangGraph, SQLite, CPU ONNX Runtime and the locked kordoc parser. It ships its own Node executable. OCR tools and language packs remain optional.

```powershell
py -3.12 -m venv packaging\build\venv
.\packaging\build\venv\Scripts\python.exe -m pip install -r packaging/requirements.txt
.\packaging\build\venv\Scripts\python.exe packaging/build_backend.py
.\packaging\build\venv\Scripts\python.exe packaging/smoke_backend.py
```

The destination `desktop/backend` must be empty or absent. Set `--output` on both commands for a different staging directory. Use `--node` on the builder to select a standalone runtime. The build uses the target platform's Python and Node binaries. Do not copy a backend built on another OS into a Windows bundle.

The installer omits the optional kordoc document-authoring templates. The smoke test uses a temporary Korean-path wiki, strips external model settings and removes Python and Node from the child process's PATH. It generates a disposable HWPX document and a small external model for testing, then checks indexing and shutdown. No user settings, vault or embedding models are distributed.

Run [Studio Windows installers](../.github/workflows/studio-windows.yml) manually for the [Tauri host](../desktop/README.md). The workflow builds NSIS and MSI packages, exercises the installed NSIS backend and saves both installers as workflow artifacts. Signing, publishing and automatic updates are outside this build.

The frozen runtime includes the native DLL directories shipped by the Windows ONNX and ml_dtypes wheels. On Windows the main thread loads the bundled native libraries before starting HTTP workers. This does not open model weights. The smoke test imports these modules with an isolated PATH before starting the server, then requires actual CPU inference with a temporary external model.
