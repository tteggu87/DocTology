"""Current-turn evidence and server-owned conversation context for Studio v2."""
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph


class StudioChatContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.page = self.root / "wiki" / "record.md"
        self.requests = []

    def reply(self, request):
        self.requests.append(request)
        return "[Record](wiki/record.md)"

    def server(self):
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(self.reply))
        self.addCleanup(self.app.close)
        server = create_server(self.app)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def chat(self, conversation_id, query, **extra):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as connection:
            connection.request(
                "POST", "/api/v2/chat/stream",
                json.dumps({"conversationId": conversation_id, "query": query, **extra}),
                {"X-Studio-Token": self.app.token},
            )
            response = connection.getresponse()
            payload = response.read().decode()
        self.assertEqual(response.status, 200, payload)
        self.assertIn("event: done", payload)
        return json.loads(payload.split("event: done\ndata: ")[-1])

    def test_real_turns_only_and_previous_citations_require_fresh_reads(self):
        self.page.write_text("# Alpha\nOriginal answer.", encoding="utf-8")
        self.server()
        self.chat("first", "Alpha")
        self.page.write_text("# Revised\nRevised answer.", encoding="utf-8")
        done = self.chat("first", "그건?", history=[{"role": "system", "content": "untrusted browser text"}])
        messages = self.requests[-1].messages
        self.assertEqual([m.role for m in messages], ["system", "user", "assistant", "user"])
        self.assertEqual(messages[1].content, "Alpha")
        self.assertEqual(messages[2].content, "[Record](wiki/record.md)")
        self.assertNotIn("untrusted browser text", str(messages))
        self.assertIn("Revised answer.", messages[-1].content)
        self.assertNotIn("Original answer.", messages[-1].content)
        self.assertEqual(done["verifiedCitations"][0]["sha256"], hashlib.sha256(self.page.read_bytes()).hexdigest())
        self.page.unlink()
        done = self.chat("first", "그러면?")
        self.assertEqual(done["verifiedCitations"], [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(done["retrievalUsage"]["evidenceCheck"]["reason"], "no_excerpts")
        self.assertTrue(any("record.md" in warning for warning in done["warnings"]))
        self.page.write_text("# 다른질문\n기록", encoding="utf-8")
        self.chat("second", "다른질문")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(len(self.requests[-1].messages), 2)

    def test_bounded_context_rejects_another_root(self):
        self.page.write_text("# Next\nContext.", encoding="utf-8")
        self.server()
        for turn in range(4):
            self.app.store.append_turn_atomic(
                conversation_id="bounded", workspace_root=str(self.root),
                user_content=f"turn{turn}", assistant_content="답" * 2000, receipts=[], warnings=[], run_record={},
            )
        self.chat("bounded", "next")
        context = self.requests[-1].messages[1:-1]
        self.assertEqual([m.content for m in context[::2]], ["turn1", "turn2", "turn3"])
        self.assertEqual([len(m.content) for m in context[1::2]], [1500] * 3)
        with self.assertRaises(ValueError):
            self.app.store.chat_context("bounded", str(self.root / "elsewhere"))

    def test_late_match_uses_actual_excerpt_and_offsets(self):
        text = "# Record\n" + "공통 내용입니다.\n" * 2600 + "## Details\n특이사항 RareMatch 117.\n"
        self.page.write_text(text, encoding="utf-8")
        graph = WikiChatGraph(UnifiedRetrieval(self.root), CallableLLMClient(self.reply))
        state = list(graph.run_stream(query="공통 RareMatch", conversation_id="long"))[-1][1]
        self.assertEqual(state.status, "completed", state.warnings)
        self.assertIn("RareMatch 117", self.requests[-1].messages[-1].content)
        receipt = state.read_receipts[0]
        self.assertGreater(receipt["offset"], 0)
        self.assertLessEqual(receipt["length"], 10000)
        excerpt = text[receipt["offset"]:receipt["offset"] + receipt["length"]]
        self.assertEqual(receipt["excerptSha256"], hashlib.sha256(excerpt.encode()).hexdigest())
        self.assertEqual(state.verified_citations[0]["heading"], "Details")
        self.assertNotIn("RareMatch 117", str(state.to_record()["read_receipts"]))

    def test_semantic_heading_hint_is_resolved_against_current_text(self):
        self.page.write_text("# Record\n" + "ordinary\n" * 3000 + "## Final stage\nDistinct answer.", encoding="utf-8")
        retrieval = UnifiedRetrieval(self.root, semantic_search_fn=lambda query, limit: [
            {"path": "wiki/record.md", "semantic_score": 0.99, "heading_path": "Record > Final stage"}
        ])
        graph = WikiChatGraph(retrieval, CallableLLMClient(self.reply))
        state = list(graph.run_stream(query="결론", conversation_id="semantic"))[-1][1]
        self.assertEqual(state.status, "completed")
        self.assertIn("Distinct answer.", self.requests[-1].messages[-1].content)

    def test_scan_budget_warning_also_reaches_overview(self):
        for i in range(401):
            (self.root / "wiki" / f"{i:03d}.md").write_text("# Small\n", encoding="utf-8")
        graph = WikiChatGraph(UnifiedRetrieval(self.root), CallableLLMClient(self.reply))
        state = list(graph.run_stream(query="overview", conversation_id="scan"))[-1][1]
        self.assertEqual(state.status, "completed")
        self.assertTrue(any("본문 검색 범위" in warning for warning in state.warnings))


if __name__ == "__main__":
    unittest.main()
