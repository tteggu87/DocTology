"""CLI launcher for DocTology Studio v2 (`python3 -m studio`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import webbrowser

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import OpenAICompatibleClient
from studio.graphs.lint_graph import WikiLintGraph


def resolve_mode(root: Path, requested: str) -> str:
    if requested != "auto":
        return requested
    return "wiki" if (root.resolve() / "wiki").is_dir() else "project"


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
    parser.add_argument(
        "--base-url",
        default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        help="OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("STUDIO_MODEL", "gpt-4o-mini"),
        help="Default model name",
    )
    parser.add_argument("--open", action="store_true", help="Open Studio v2 in the default web browser")
    parser.add_argument("--lint", action="store_true", help="Run WikiLintGraph once in headless mode and exit")
    parser.add_argument("--json", action="store_true", help="Output JSON when running with --lint")
    args = parser.parse_args(argv)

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

    api_key = os.environ.get("OPENAI_API_KEY", "")
    llm = OpenAICompatibleClient(base_url=args.base_url, api_key=api_key, default_model=args.model)
    app = StudioServerApp(workspace_root=workspace_root, mode=resolved_mode, llm=llm)
    server = create_server(app, port=args.port)
    actual_port = server.server_port
    url = f"http://127.0.0.1:{actual_port}"
    active_graphs = ", ".join(g["id"] for g in app.registry.list_specs(mode=resolved_mode))
    print(f"DocTology Studio v2 ({resolved_mode}) listening on {url}")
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
