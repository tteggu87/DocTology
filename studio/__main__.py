"""CLI launcher for DocTology Studio v2 (`python3 -m studio`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import threading
import webbrowser

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import OpenAICompatibleClient, load_llm_config
from studio.core.search_profiles import PROFILES
from studio.graphs.lint_graph import WikiLintGraph


def resolve_mode(root: Path, requested: str) -> str:
    if requested != "auto":
        return requested
    return "wiki" if (root.resolve() / "wiki").is_dir() else "project"


def _wait_for_host() -> None:
    """Watch the parent pipe without holding the Windows CRT stdin lock."""
    if os.name != "nt":
        while os.read(sys.stdin.fileno(), 1024):
            pass
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes

    read = ctypes.WinDLL("kernel32", use_last_error=True).ReadFile
    read.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)
    read.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    data = ctypes.create_string_buffer(256)
    size = wintypes.DWORD()
    while read(handle, data, len(data), ctypes.byref(size), None) and size.value:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch DocTology Studio v2 local workbench.")
    parser.add_argument("--root", default=".", help="Workspace root directory (default: current directory)")
    parser.add_argument(
        "--mode",
        choices=("auto", "wiki", "project"),
        default="auto",
        help="Workspace mode: auto detects wiki/ directory (default: auto)",
    )
    parser.add_argument("--port", type=int, default=8765, help="Localhost port (default: 8765)")
    parser.add_argument("--search-profile", choices=tuple(PROFILES),
                        help="Try one local retrieval policy for this server only, with reranking off")
    parser.add_argument(
        "--base-url",
        help="OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--model",
        help="Default model name",
    )
    parser.add_argument("--reasoning-effort", help="Default reasoning effort for model requests")
    parser.add_argument("--desktop", action="store_true", help="Exit when the desktop host closes its input pipe")
    parser.add_argument("--open", action="store_true", help="Open Studio v2 in the default web browser")
    parser.add_argument("--lint", action="store_true", help="Run WikiLintGraph once in headless mode and exit")
    parser.add_argument("--json", action="store_true", help="Output JSON when running with --lint")
    args = parser.parse_args(argv)

    if args.desktop:
        # The host owns the lifetime, endpoint, and window. Never launch a
        # second browser or inherit another process's model overrides.
        if not Path(args.root).is_dir():
            parser.error("Select an existing workspace folder")
        args.open = False
        args.port = 0
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key in ("WIKI_TOKENIZER", "STUDIO_RERANK"):
                os.environ.pop(key, None)
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
    workspace_root = Path(args.root).resolve()
    resolved_mode = resolve_mode(workspace_root, args.mode)

    if args.lint:
        report = WikiLintGraph(workspace_root, store=None, mode=resolved_mode).run()
        record = report.to_record()
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            counts = record["counts"]
            print(
                f"DocTology Studio v2 Lint ({resolved_mode}) — "
                f"건강 점수 {record['healthScore']}/100 | "
                f"문서 {record['checkedPages']}개 | "
                f"오류 {counts['error']} · 경고 {counts['warning']} · 참고 {counts['info']}"
            )
            for issue in record["issues"]:
                print(f"  [{issue['severity'].upper()}] {issue['path']}: {issue['detail']}")
        return 1 if record["counts"]["error"] > 0 else 0

    saved = load_llm_config(workspace_root) or {}
    base_url = saved.get("baseUrl", os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    model = saved.get("defaultModel", os.environ.get("STUDIO_MODEL", "gpt-4o-mini"))
    effort = saved.get("defaultReasoningEffort", os.environ.get("STUDIO_REASONING_EFFORT", ""))
    reasoning_format = saved.get("reasoningFormat", "auto")
    if ((args.base_url is not None and args.base_url != base_url) or
            (args.model is not None and args.model != model)):
        if reasoning_format != "auto" or ":" in effort:
            reasoning_format, effort = "auto", ""
    llm = OpenAICompatibleClient(
        base_url=base_url if args.base_url is None else args.base_url,
        api_key=saved.get("apiKey", os.environ.get("OPENAI_API_KEY", "")),
        default_model=model if args.model is None else args.model,
        reasoning_format=reasoning_format,
        ocr_mode=saved.get("ocrMode", "off"),
        ocr_base_url=saved.get("ocrBaseUrl", ""),
        ocr_model=saved.get("ocrModel", ""),
        ocr_api_key=saved.get("ocrApiKey", "") if saved.get("ocrBaseUrl") or args.base_url in (None, base_url) else "",
        ocr_reuse_main_key=saved.get("ocrReuseMainKey") == "1",
        default_reasoning_effort=effort if args.reasoning_effort is None else args.reasoning_effort,
    )
    overridden = any(value is not None for value in (args.base_url, args.model, args.reasoning_effort))
    app = StudioServerApp(workspace_root=workspace_root, mode=resolved_mode, llm=llm, search_profile=args.search_profile,
                          llm_source="saved" if saved and not overridden else "runtime")
    server = create_server(app, port=args.port)
    actual_port = server.server_port
    url = f"http://127.0.0.1:{actual_port}"
    active_graphs = ", ".join(g["id"] for g in app.registry.list_specs(mode=resolved_mode))
    print(f"DocTology Studio v2 ({resolved_mode}) listening on {url}", flush=True)
    if args.desktop:
        def monitor_parent():
            try:
                _wait_for_host()
            finally:
                server.shutdown()
        threading.Thread(target=monitor_parent, name="studio-desktop-parent", daemon=True).start()
    print(f"Workspace root: {app.workspace_root}")
    print(f"Active graphs: {active_graphs}")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down DocTology Studio v2...")
    finally:
        server.shutdown()
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
