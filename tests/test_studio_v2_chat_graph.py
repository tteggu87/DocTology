from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph


def _build_fixture_wiki(root: Path) -> None:
    (root / "wiki" / "_meta").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (root / "wiki" / "_meta" / "index.md").write_text(
        "# Index\nSee [Alpha](wiki/alpha.md).\n",
        encoding="utf-8",
    )
    (root / "wiki" / "alpha.md").write_text(
        "# Alpha\nAlpha explains [Beta](wiki/beta.md) and [[gamma]].\n",
        encoding="utf-8",
    )
    (root / "wiki" / "beta.md").write_text("# Beta\nBeta core fact.\n", encoding="utf-8")


class StudioV2ChatGraphTests(unittest.TestCase):
    def test_chat_graph_filters_unread_citations_and_detects_stale_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_fixture_wiki(root)
            retrieval = UnifiedRetrieval(root, mode="wiki")

            def stub_llm(_req):
                return (
                    "답변입니다 [Alpha](wiki/alpha.md) "
                    "그리고 없는 근거 [Hallucinated](wiki/ghost.md)."
                )

            graph = WikiChatGraph(retrieval, CallableLLMClient(stub_llm))
            events = list(graph.run_stream(query="Alpha 설명해줘", conversation_id="conv_test"))
            final_state = events[-1][1]
            self.assertEqual(final_state.status, "completed")
            self.assertEqual([c["path"] for c in final_state.verified_citations], ["wiki/alpha.md"])
            self.assertEqual(final_state.invalidated_citations[0]["path"], "wiki/ghost.md")
            self.assertTrue(any("ghost.md" in w for w in final_state.warnings))

            # Verify stale-hash detection if file changes between read and verify.
            state_obj = graph.classify_query(
                type(final_state)(
                    run_id="r2",
                    workspace_root=str(root),
                    mode="wiki",
                    conversation_id="conv_test",
                    query="Alpha",
                )
            )
            state_obj.candidate_paths = ["wiki/alpha.md"]
            state_obj, excerpts, _ = graph.read_and_expand(state_obj)
            (root / "wiki" / "alpha.md").write_text("# Alpha\nMutated after read.\n", encoding="utf-8")
            state_obj.draft_answer = "Updated [Alpha](wiki/alpha.md)"
            graph.verify_citations(state_obj, excerpts)
            self.assertEqual(state_obj.verified_citations, [])
            self.assertEqual(state_obj.invalidated_citations[0]["status"], "content_changed")

    def test_http_sse_stream_security_and_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _build_fixture_wiki(root)
            llm = CallableLLMClient(lambda _req: "요약 결과: [Index](wiki/_meta/index.md)")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                # Missing token rejected on POST.
                bad_req = Request(
                    f"{base}/api/v2/chat/stream",
                    data=json.dumps({"query": "위키 요약해줘"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                # Bad Origin rejected on POST even with token.
                bad_origin = Request(
                    f"{base}/api/v2/chat/stream",
                    data=json.dumps({"query": "위키 요약해줘"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Studio-Token": app.token,
                        "Origin": "http://evil.example:9999",
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx2:
                    urlopen(bad_origin, timeout=5)
                self.assertEqual(ctx2.exception.code, 403)
                ctx2.exception.close()

                # Valid SSE stream request.
                good_req = Request(
                    f"{base}/api/v2/chat/stream",
                    data=json.dumps(
                        {
                            "query": "위키 전체 요약해줘",
                            "conversationId": "conv_sse_1",
                            "expectedRoot": str(root.resolve()),
                        }
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Studio-Token": app.token,
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                    method="POST",
                )
                seen_events: list[tuple[str, dict]] = []
                with urlopen(good_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    current_event = ""
                    for raw_line in resp:
                        line = raw_line.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event: "):
                            current_event = line[7:]
                        elif line.startswith("data: "):
                            seen_events.append((current_event, json.loads(line[6:])))

                event_names = [name for name, _ in seen_events]
                self.assertIn("node_start", event_names)
                self.assertIn("tool_call", event_names)
                self.assertIn("token", event_names)
                self.assertIn("citations", event_names)
                self.assertEqual(event_names[-1], "done")

                # Verify atomic persistence via GET.
                with urlopen(f"{base}/api/v2/conversations/conv_sse_1", timeout=5) as conv_resp:
                    conv = json.loads(conv_resp.read().decode("utf-8"))
                self.assertEqual(len(conv["messages"]), 2)
                self.assertEqual(conv["messages"][1]["receipts"][0]["path"], "wiki/_meta/index.md")
            finally:
                server.shutdown()
                server.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
