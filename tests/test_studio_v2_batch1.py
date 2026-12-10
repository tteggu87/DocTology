"""Tests for Studio v2 Batch 1 migration: Knowledge Graph, Retrieval Status/Usage, Safe Markdown/Graph JS."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


class TestStudioV2Batch1(unittest.TestCase):
    def test_retrieval_status_and_knowledge_graph_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki" / "concepts").mkdir(parents=True)
            (root / "state").mkdir()

            (root / "wiki" / "concepts" / "alpha.md").write_text(
                "# 알파 개념\n\n관련 문서: [베타](beta.md) 및 [[gamma]]\n",
                encoding="utf-8",
            )
            (root / "wiki" / "concepts" / "beta.md").write_text(
                "# 베타 개념\n\n상세 설명입니다.\n",
                encoding="utf-8",
            )
            (root / "wiki" / "concepts" / "gamma.md").write_text(
                "# 감마\n\n세부 참고 내용입니다.\n",
                encoding="utf-8",
            )

            # Create a minimal read-only SQLite FTS index to verify status probing
            db_path = root / "state" / "studio_search.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE VIRTUAL TABLE documents_fts USING fts5(path, content)")
            conn.execute("CREATE TABLE documents (path TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO documents(path) VALUES ('wiki/concepts/alpha.md')")
            conn.commit()
            conn.close()

            llm = CallableLLMClient(lambda _req: "응답 [알파](wiki/concepts/alpha.md)")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                # 1. Retrieval status
                with urlopen(f"{base}/api/v2/retrieval/status") as resp:
                    self.assertEqual(resp.status, 200)
                    status = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(status["inventoryDocs"], 3)
                self.assertEqual(status["sqlite"]["state"], "current")
                self.assertTrue(status["sqlite"]["fts"])

                # 2. Knowledge graph
                with urlopen(f"{base}/api/v2/graph") as resp:
                    self.assertEqual(resp.status, 200)
                    graph = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(graph["nodeCount"], 3)
                self.assertEqual(graph["edgeCount"], 2)
                edge_pairs = {tuple(sorted((e["source"], e["target"]))) for e in graph["edges"]}
                self.assertIn(("wiki/concepts/alpha.md", "wiki/concepts/beta.md"), edge_pairs)
                self.assertIn(("wiki/concepts/alpha.md", "wiki/concepts/gamma.md"), edge_pairs)

                # 3. Chat SSE done event carries retrievalUsage
                with urlopen(f"{base}/api/v2/session") as resp:
                    token = json.loads(resp.read().decode("utf-8"))["token"]
                req = Request(
                    f"{base}/api/v2/chat/stream",
                    data=json.dumps(
                        {"query": "알파 개념 알려줘", "expectedRoot": str(root.resolve())}
                    ).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Studio-Token": token},
                )
                with urlopen(req) as resp:
                    raw_sse = resp.read().decode("utf-8")
                done_payload = None
                for block in raw_sse.split("\n\n"):
                    if "event: done" in block:
                        for line in block.splitlines():
                            if line.startswith("data:"):
                                done_payload = json.loads(line[5:].strip())
                self.assertIsNotNone(done_payload)
                assert done_payload is not None
                usage = done_payload.get("retrievalUsage")
                self.assertIsInstance(usage, dict)
                self.assertGreaterEqual(usage["readCalls"], 1)
                self.assertGreaterEqual(usage["lanes"]["wikilink"], 1)

                # 4. Static JS modules served cleanly with zero innerHTML
                for js_path in ("/markdown.js", "/graph.js"):
                    with urlopen(f"{base}{js_path}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("application/javascript", resp.headers.get("Content-Type", ""))
                        body = resp.read().decode("utf-8")
                        self.assertNotIn("innerHTML", body)
                        self.assertNotIn("outerHTML", body)
            finally:
                server.shutdown()
                server.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
