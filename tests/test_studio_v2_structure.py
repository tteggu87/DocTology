"""Tests for the boundaries between source coverage, draft context and local reranking."""
import json
from pathlib import Path
import tempfile
import unittest

from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, read_unit_with_context, split_source_units
from studio.graphs.ingest_graph import WikiIngestGraph


class TestDocumentStructure(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.rel = "raw/통계.md"
        self.doc = self.root / self.rel

    def test_long_table_carries_units_headers_outline_without_copying_source(self):
        text = ("# 통계\r\n1. 사업 계획\r\n가. 연구 개발\r\n1) 총 예산\r\n(단위: 만원)\r\n"
                "| 지자체 | 금액 |\r\n|---|---|\r\n"
                + "".join(f"| 지역번호 {n} | {n} |\r\n" for n in range(1500)))
        self.doc.write_bytes(text.encode())
        units = split_source_units(self.root, self.rel)
        self.assertGreaterEqual(len(units), 3)
        pieces = []
        for i, unit in enumerate(units):
            self.assertNotIn("금액", json.dumps(unit.to_dict(), ensure_ascii=False))
            piece, context = read_unit_with_context(self.root, SourceUnit.from_dict(unit.to_dict()))
            pieces.append(piece)
            if i:
                self.assertEqual(context.splitlines(), [
                    "1. 사업 계획", "가. 연구 개발", "1) 총 예산", "(단위: 만원)", "| 지자체 | 금액 |"])
                self.assertTrue(piece.startswith("| 지역번호 "))
            else:
                self.assertEqual(context, "")
        self.assertEqual("".join(pieces), text)

        def reply(request):
            prompt = request.messages[-1].content
            self.assertIn("단위: 만원", prompt)
            self.assertIn("| 지자체 | 금액 |", prompt)
            self.assertEqual(prompt.count("지역번호 1499"), 1)
            return json.dumps({"action": "omit", "reason": "fixture"})

        store = StudioStore(None, workspace_root=self.root)
        self.addCleanup(store.close)
        graph = WikiIngestGraph(self.root, CallableLLMClient(reply), store)
        self.addCleanup(graph.close)
        graph._draft_single_unit("ing_fixture", "", units[-1])

    def test_fences_dates_and_heading_reset(self):
        self.doc.write_text("1. 상위\n가. 소제목\n~~~\n2. 가짜\n~~~\n2. 12. 일정\n" +
                            "항목\n"*60 + "# 별도\n" + "다음\n"*40, encoding="utf-8")
        units = split_source_units(self.root, self.rel, max_unit_bytes=90)
        contexts = [read_unit_with_context(self.root, unit)[1] for unit in units]
        self.assertIn("1. 상위\n가. 소제목", contexts)
        self.assertFalse(any("일정" in c or "가짜" in c for c in contexts))
        self.assertEqual(contexts[-1], "")

    def test_optional_reranking_rewards_phrase_before_final_cut(self):
        for name, content in [("a", "예산 및 사업"), ("b", "사업 예산")]:
            (self.root / f"wiki/{name}.md").write_text("# 계획\n" + content, encoding="utf-8")
        def hit(enabled):
            r = UnifiedRetrieval(self.root, rerank=enabled)
            return r.search("사업 예산", limit=1).candidates[0].path
        self.assertEqual(hit(False), "wiki/a.md")
        self.assertEqual(hit(True), "wiki/b.md")
