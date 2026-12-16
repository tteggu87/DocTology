"""Raw-only Studio turns should locate sources without treating a read as a citation."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

from studio.api.server import StudioServerApp, create_server
from studio.core.extractors import extract_to_markdown
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatState


class RawCitationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.path = "raw/사내 예산 (변경).md"
        (self.root / self.path).write_bytes("# 예산\r\n## Page 2\r\n예산 합계 2억원\r\n승인 완료\r\n".encode())
        self.engine = UnifiedRetrieval(self.root)
        self.graph = WikiChatGraph(self.engine, CallableLLMClient(lambda _: "예산 합계 2억원 [S1]"))

    def verify(self, answer, receipt=None):
        receipt = receipt or self.engine.read_document(self.path)
        state = ChatState("test", str(self.root), "wiki", "conversation", "예산 합계", draft_answer=answer)
        return self.graph.verify_citations(state, {receipt.path: receipt})

    def test_read_source_id_preserves_hash_and_survives_stream_and_reopen(self):
        calls = []

        def answer(request):
            calls.append(request)
            return "예산 합계 2억원 [S1]"

        app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(answer))
        self.addCleanup(app.close)
        server = create_server(app)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=12)) as conn:
            conn.request("POST", "/api/v2/chat/stream", json.dumps({"query": "예산 합계"}),
                         {"X-Studio-Token": app.token})
            response = conn.getresponse()
            events = [json.loads(s[6:]) for s in response if s.startswith(b"data: ")]
        done = events[-1]
        self.assertEqual(done["status"], "completed", done)
        self.assertIn("[S1]", calls[0].messages[-1].content)
        self.assertEqual(len(calls), 1)
        hit, = done["verifiedCitations"]
        self.assertEqual((hit["path"], hit["line"]), (self.path, 3))
        self.assertTrue(self.engine.verify_receipt(hit)[0])
        final = next(event for event in events if "invalidated" in event)
        self.assertIn(quote(self.path), final["answer"])
        saved = app.store.get_conversation(done["conversationId"])["messages"][-1]
        self.assertEqual(saved["content"], final["answer"])
        self.assertEqual(saved["receipts"], [hit])
        self.assertEqual(saved["readPaths"], [self.path])

    def test_explicit_location_variants_and_full_read_lines_only(self):
        for anchor in ("p2", "2페이지", "페이지-02", "2쪽", "L3", "L3-L4", "page=2"):
            with self.subTest(anchor=anchor):
                hit, = self.verify(f"예산 합계 [근거]({self.path}#{anchor})").verified_citations
                self.assertEqual((hit["line"], hit["excerpt"]), (3, "예산 합계 2억원"))
                self.assertTrue(self.engine.verify_receipt(hit)[0])
        partial = self.engine.read_document(self.path, limit=20)
        for anchor in ("L3", "L3-L4", "L3-L5", "p500", "slide2", "chunk-2"):
            self.assertFalse(self.verify(f"[근거](<{self.path}#{anchor}>)", partial).verified_citations, anchor)

    def test_short_ids_never_override_explicit_or_unread_locations(self):
        for text in ("예산 합계 2억원", "[1]", "문서 [S2]", "`[S1]`", "~~~\n[S1]\n~~~",
                     "![S1](raw/image.png)", r"\[S1]", "[S1](raw/unread.md)", f"[S1](<{self.path}#p999>)"):
            with self.subTest(text=text):
                self.assertFalse(self.verify(text).verified_citations)
        original = self.engine.read_document(self.path)
        (self.root / self.path).write_bytes(b"# changed\nnew")
        self.assertEqual(self.verify("[S1]", original).invalidated_citations[0]["status"], "content_changed")

    def test_original_link_requires_a_matching_live_companion_and_correct_heading(self):
        original = "raw/계획 (개정).pdf"
        source = self.root / original
        source.write_bytes(b"local snapshot")
        with patch("studio.core.extractors._pdf_body", return_value={
            "body": "## Page 1\n예산 합계 2억원\n", "pageMode": "layout", "pageCount": 1,
            "engine": "fixture", "warnings": [],
        }):
            text = extract_to_markdown(source, original)["markdown"]
        path = original + ".extracted.md"
        (self.root / path).write_bytes(text.encode())
        receipt = self.engine.read_document(path)
        hit, = self.verify(f"[예산]({original}#1쪽)", receipt).verified_citations
        self.assertEqual((hit["path"], hit["pageNumber"], hit["originalVerified"]), (path, 1, True))
        self.assertFalse(self.verify(f"[예산](<{original}#p2>)", receipt).verified_citations)
        source.write_bytes(b"changed original")
        self.assertFalse(self.verify(f"[예산](<{original}#p1>)", receipt).verified_citations)
        self.assertFalse(self.verify("[S1]", receipt).verified_citations)

    def test_direct_scan_limit_is_separate_from_semantic_candidates_and_read_budget(self):
        for i in range(401):
            (self.root / f"raw/{i:03d}.md").write_text("# Other\nnoise", encoding="utf-8")
        engine = UnifiedRetrieval(self.root, semantic_search_fn=lambda q, n: [
            {"path": self.path, "semantic_score": 1.0, "title": "예산"}])
        chat = WikiChatGraph(engine, CallableLLMClient(lambda _: "예산 합계 2억원 [S1]"))
        state = list(chat.run_stream(query="예산 합계", conversation_id="scan"))[-1][1]
        usage = state.retrieval_usage
        self.assertTrue(usage["scanLimited"])
        self.assertTrue(usage["onnxUsed"])
        self.assertTrue(usage["semanticCoverageIncomplete"])
        self.assertEqual((usage["scanCount"], usage["scanTotal"], usage["scanLimit"]), (400, 402, 400))
        self.assertLessEqual(usage["readCalls"], 8)
        self.assertEqual(state.verified_citations[0]["path"], self.path)
        self.assertTrue(any("본문 검색 범위" in msg for msg in state.warnings))
