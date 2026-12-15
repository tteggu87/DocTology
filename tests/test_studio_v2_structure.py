"""Tests for the boundaries between source coverage, draft context and local reranking."""
import json
from pathlib import Path
import tempfile
import unittest

from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, extract_document_outline, read_unit_text, read_unit_with_context, split_source_units
from studio.graphs.ingest_graph import WikiIngestGraph


class TestDocumentStructure(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.rel = "raw/통계.md"
        self.doc = self.root / self.rel

    def test_whole_document_includes_preamble_and_ignores_fenced_headings(self):
        prefix = "metadata\r\n~~~~md\r\n# Example\r\n~~~\r\n## Still code\r\n~~~~\r\n"
        for text, heading in ((prefix, "(root)"), (prefix + "# 제목 ###\r\n## 부록\r\n", "제목")):
            with self.subTest(heading=heading):
                data = text.encode().ljust(65536, b"x")
                self.doc.write_bytes(data)
                unit, = split_source_units(self.root, self.rel)
                self.assertEqual((unit.heading_path, unit.start_byte, unit.end_byte), (heading, 0, 65536))
                self.assertEqual(read_unit_text(self.root, unit), data.decode())
                self.assertEqual(unit.content_sha256, unit.source_sha256)

    def test_greedy_packing_keeps_adjacent_sections_and_utf8_boundaries(self):
        sections = [f"# 항목 {i}\r\n" + "한" * 7000 + "\r\n" for i in range(7)]
        self.doc.write_bytes("".join(sections).encode())
        units = split_source_units(self.root, self.rel)
        self.assertEqual(units, split_source_units(self.root, self.rel))
        self.assertEqual([u.heading_path for u in units], ["항목 0", "항목 3", "항목 6"])
        pieces = [read_unit_text(self.root, u) for u in units]
        self.assertEqual(pieces, ["".join(sections[i:i + 3]) for i in range(0, 7, 3)])
        self.assertEqual([u.start_byte for u in units], [0] + [u.end_byte for u in units[:-1]])
        self.assertTrue(all(u.end_byte - u.start_byte <= 65536 for u in units))
        self.assertEqual("".join(pieces), "".join(sections))

    def test_outline_bounds_and_fences(self):
        titles = [f"항목 {n}" for n in range(40)]
        self.doc.write_bytes(("```md\n# Sample\n```\n" + "".join(f"## {h}\n" for h in titles)).encode())
        self.assertEqual(extract_document_outline(self.root, self.rel), titles[:30])
        self.assertEqual(extract_document_outline(self.root, self.rel, max_headings=2), titles[:2])
        self.assertEqual(extract_document_outline(self.root, self.rel, max_chars=7), ["항목 0", "항목"])
        self.doc.write_bytes(("# " + "가" * 1600 + "\n# More").encode())
        self.assertEqual(extract_document_outline(self.root, self.rel), ["가" * 1500])
        unit, = split_source_units(self.root, self.rel)
        self.doc.write_bytes(b"   # C#\n")
        self.assertEqual(extract_document_outline(self.root, self.rel), ["C#"])
        with self.assertRaisesRegex(ValueError, "Stale source"):
            extract_document_outline(self.root, self.rel, expected_sha256=unit.source_sha256)

    def test_long_table_carries_units_headers_outline_without_copying_source(self):
        text = ("# 통계\r\n1. 사업 계획\r\n가. 연구 개발\r\n1) 총 예산\r\n(단위: 만원)\r\n"
                "| 지자체 | 금액 |\r\n|---|---|\r\n"
                + "".join(f"| 지역번호 {n} | {n} |\r\n" for n in range(1500)))
        self.doc.write_bytes(text.encode())
        units = split_source_units(self.root, self.rel, max_unit_bytes=16384)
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
