"""Tests for Studio v2 Phase 3 Web UI static assets and file explorer/inspector endpoints."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


class TestStudioV2WebUi(unittest.TestCase):
    def test_static_ui_assets_csp_and_no_xss_sinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            llm = CallableLLMClient(lambda _req: "ok")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                for path, expected_ctype in (
                    ("/", "text/html"),
                    ("/styles.css", "text/css"),
                    ("/app.js", "application/javascript"),
                ):
                    with urlopen(f"{base}{path}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ctype, resp.headers.get("Content-Type", ""))
                        csp = resp.headers.get("Content-Security-Policy", "")
                        self.assertIn("script-src 'self'", csp)
                        self.assertIn("style-src 'self'", csp)
                        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                        body = resp.read().decode("utf-8")
                        if path == "/":
                            self.assertIn("DocTology Studio", body)
                            self.assertIn('src="/app.js"', body)
                            self.assertNotIn("onclick=", body)
                        elif path == "/app.js":
                            self.assertNotIn("innerHTML", body)
                            self.assertNotIn("outerHTML", body)
                            self.assertIn("/api/v2/chat/stream", body)
                            self.assertIn("/api/v2/ingest/start", body)
                            self.assertIn("/api/v2/ingest/resume", body)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_files_list_and_read_inspector_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki" / "concepts").mkdir(parents=True)
            (root / "raw").mkdir()
            (root / "state").mkdir()
            (root / "wiki" / "concepts" / "guide.md").write_text("# 가이드\n\n본문입니다.\n", encoding="utf-8")
            (root / "raw" / "source.md").write_text("# 원본\n\n원문 내용\n", encoding="utf-8")
            (root / "state" / "internal.md").write_text("# 내부\n", encoding="utf-8")

            llm = CallableLLMClient(lambda _req: "ok")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(f"{base}/api/v2/files") as resp:
                    self.assertEqual(resp.status, 200)
                    files = json.loads(resp.read().decode("utf-8"))["files"]
                paths = {f["path"]: f["group"] for f in files}
                self.assertEqual(paths.get("wiki/concepts/guide.md"), "wiki")
                self.assertEqual(paths.get("raw/source.md"), "raw")
                self.assertNotIn("state/internal.md", paths)

                # Read valid file
                with urlopen(f"{base}/api/v2/files/read?path={quote('wiki/concepts/guide.md')}") as resp:
                    self.assertEqual(resp.status, 200)
                    doc = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(doc["path"], "wiki/concepts/guide.md")
                self.assertIn("본문입니다.", doc["content"])
                self.assertTrue(doc["sha256"])

                # Path traversal must be rejected (400)
                try:
                    with urlopen(f"{base}/api/v2/files/read?path={quote('../etc/passwd')}"):
                        self.fail("Expected HTTPError for traversal path")
                except HTTPError as err:
                    try:
                        self.assertEqual(err.code, 400)
                    finally:
                        err.close()
            finally:
                server.shutdown()
                server.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
