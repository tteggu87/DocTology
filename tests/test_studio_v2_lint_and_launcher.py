"""Tests for WikiLintGraph, /api/v2/lint/* endpoints, Inspector UI, and unified Studio v2 CLI launcher."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from urllib.request import Request, urlopen

from studio.__main__ import main as cli_main, resolve_mode
from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.graphs.lint_graph import WikiLintGraph


class TestStudioV2LintAndLauncher(unittest.TestCase):
    def test_assets_require_actual_sibling_markdown_links(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = root / "raw" / "mail"
        assets = folder / "assets"
        (assets / "nested").mkdir(parents=True)
        for name in ("inline.png", "space name.jpg", "nested/a.webp", "orphan.png", "example.png", "code.jpg"):
            (assets / name).touch()
        (folder / "mail.md").write_text(
            "---\ncomment: '![demo](assets/example.png)'\n---\n"
            "![inline](./assets/inline.png)\n[chart](assets/space%20name.jpg)\n"
            "![nested](<assets/nested/a.webp>)\n"
            "![external](https://example.org/assets/orphan.png)\n"
            "![other](other/assets/orphan.png)\n"
            "~~~markdown\n![example](assets/example.png)\n~~~\n"
            "`![example](assets/example.png)`\n"
            "```md\n![code](assets/code.jpg)\n```\n",
            encoding="utf-8",
        )
        graph = WikiLintGraph(workspace_root=root, mode="wiki")
        missing = {issue.path for issue in graph._raw_source_issues() if issue.code == "extraction_required"}
        self.assertEqual(missing, {"raw/mail/assets/" + name for name in ("orphan.png", "example.png", "code.jpg")})
        (folder / "mail.md").write_text("# Unrelated\n")
        self.assertEqual(sum(i.code == "extraction_required" for i in graph._raw_source_issues()), 6)

    def test_lint_graph_http_api_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki" / "concepts").mkdir(parents=True)
            (root / "raw").mkdir()

            (root / "wiki" / "index.md").write_text(
                "# Index\n\n- [Alpha](concepts/alpha.md)\n",
                encoding="utf-8",
            )
            (root / "wiki" / "concepts" / "alpha.md").write_text(
                "# Alpha\n\nSee [Broken](missing.md) and [[nonexistent]].\n",
                encoding="utf-8",
            )
            # Unindexed + missing H1 + orphan
            (root / "wiki" / "concepts" / "orphan.md").write_text(
                "제목 없는 고아 문서입니다.\n",
                encoding="utf-8",
            )
            (root / "raw" / "note.md").write_text("# Raw Note\n", encoding="utf-8")

            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _r: "ok"))
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                # 1. wiki_lint registered in /api/v2/graphs
                with urlopen(f"{base}/api/v2/graphs") as resp:
                    graph_ids = [g["id"] for g in json.loads(resp.read().decode("utf-8"))["graphs"]]
                self.assertIn("wiki_lint", graph_ids)

                # 2. Initially latest lint is None
                with urlopen(f"{base}/api/v2/lint/latest") as resp:
                    self.assertIsNone(json.loads(resp.read().decode("utf-8"))["report"])

                # 3. Trigger POST /api/v2/lint/run
                with urlopen(f"{base}/api/v2/session") as resp:
                    token = json.loads(resp.read().decode("utf-8"))["token"]
                req = Request(
                    f"{base}/api/v2/lint/run",
                    data=json.dumps({"expectedRoot": str(root.resolve())}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Studio-Token": token},
                )
                with urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)
                    report = json.loads(resp.read().decode("utf-8"))

                self.assertEqual(report["graph_id"], "wiki_lint")
                self.assertEqual(report["checkedPages"], 3)
                codes = {issue["code"] for issue in report["issues"]}
                self.assertIn("broken_link", codes)
                self.assertIn("broken_wikilink", codes)
                self.assertIn("missing_h1", codes)
                self.assertIn("unindexed_page", codes)
                self.assertIn("orphan_page", codes)
                self.assertIn("unprocessed_source", codes)
                self.assertLess(report["healthScore"], 100)

                # 4. Persisted latest lint is returned by GET /api/v2/lint/latest
                with urlopen(f"{base}/api/v2/lint/latest") as resp:
                    latest = json.loads(resp.read().decode("utf-8"))["report"]
                self.assertIsNotNone(latest)
                self.assertEqual(latest["run_id"], report["run_id"])

                # 5. UI contains lint tab & zero innerHTML in app.js
                with urlopen(f"{base}/") as resp:
                    html = resp.read().decode("utf-8")
                for marker in ("inspector-tab-lint", "inspector-lint-view", "run-lint-btn", "lint-issue-list"):
                    self.assertIn(marker, html)
                with urlopen(f"{base}/app.js") as resp:
                    app_js = resp.read().decode("utf-8")
                self.assertNotIn("innerHTML", app_js)
                self.assertNotIn("outerHTML", app_js)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_cli_mode_auto_detect_and_headless_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Without wiki/ -> project mode
            self.assertEqual(resolve_mode(root, "auto"), "project")
            self.assertEqual(resolve_mode(root, "wiki"), "wiki")

            # With clean wiki/ -> wiki mode & headless --lint exits 0
            (root / "wiki").mkdir()
            (root / "wiki" / "index.md").write_text("# Index\n\n- [A](a.md)\n", encoding="utf-8")
            (root / "wiki" / "a.md").write_text("# A\n\nClean page.\n", encoding="utf-8")
            self.assertEqual(resolve_mode(root, "auto"), "wiki")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--root", str(root), "--lint", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["healthScore"], 100)
            self.assertEqual(payload["counts"]["error"], 0)

            # Introduce broken link -> headless --lint exits 1
            (root / "wiki" / "a.md").write_text("# A\n\n[Dead](dead.md)\n", encoding="utf-8")
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["--root", str(root), "--lint", "--json"])
            self.assertEqual(rc2, 1)
            payload2 = json.loads(buf2.getvalue())
            self.assertEqual(payload2["counts"]["error"], 1)


if __name__ == "__main__":
    unittest.main()
