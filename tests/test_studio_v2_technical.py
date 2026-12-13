"""Regression cases for bilingual discovery without a second model or document reranker."""
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.technical_terms import concepts, concept_score
from studio.graphs.chat_graph import WikiChatGraph
from studio.core.llm import CallableLLMClient


class TechnicalSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "wiki/concepts"
        self.folder.mkdir(parents=True)
        self.retrieval = UnifiedRetrieval(self.root, profile="ko_technical", semantic_search_fn=lambda *_: [])

    def test_late_english_source_from_korean_query_and_large_focused_slice(self):
        prefix = "# Notes\n" + ("General background.\n" * 90000)
        marker = "## Constraints\nParallel workers may not edit documents. Each worker must release its lock."
        target = self.folder / "z.md"
        target.write_text(prefix + marker)
        self.assertGreater(target.stat().st_size, 1_800_000)
        for i in range(405):
            (self.folder / f"note{i}.md").write_text("# Summary\nBackground only.")
        mod = WikiBootstrapBinding._load_module(self.root)
        schema = self.root / "templates/llm-wiki-three-layer/sqlite_operational.schema.sql"
        schema.parent.mkdir(parents=True)
        script = Path(mod.__file__).with_name("bootstrap_llm_wiki.py")
        schema.write_text(runpy.run_path(str(script))["sqlite_operational_schema_sql"]())
        mod.indexer.rebuild(self.root, 65536)
        query = "병렬 작업자가 잠금을 언제 풀어야 하나요?"
        with patch("studio.core.sleek_ranking._rerank_passages", side_effect=AssertionError):
            hit = self.retrieval.search(query, limit=1)
            self.assertTrue(hit.metadata["scanLimited"])
            self.assertFalse(hit.metadata["rerank"])
            self.assertEqual(hit.candidates[0].path, "wiki/concepts/z.md")
            self.assertEqual(hit.candidates[0].source, "vault_wiki_fts")
            excerpt = self.retrieval.read_document(hit.candidates[0].path, focus_query=query, limit=1500)
            self.assertIn("worker must release its lock", excerpt.excerpt)
            self.assertTrue(self.retrieval.verify_receipt(excerpt)[0])

    def test_session_profile_does_not_change_the_saved_policy(self):
        with patch.dict("os.environ", {"STUDIO_RERANK": "1"}):
            app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: ""),
                                  search_profile="ko_technical")
        self.addCleanup(app.close)
        selected = app.retrieval.search_profile()
        self.assertEqual((selected["id"], selected["source"], selected["rerank"]),
                         ("ko_technical", "session", False))
        self.assertEqual(UnifiedRetrieval(self.root).search_profile()["id"], "baseline")

    def test_filename_can_reach_tail_without_index(self):
        (self.folder / "a.md").write_text("# Introduction")
        (self.folder / "zebra.md").write_text("# Guide")
        result = self.retrieval.search("zebra.md", max_scan_files=1)
        self.assertEqual(result.candidates[0].path, "wiki/concepts/zebra.md")
        self.assertTrue(result.metadata["scanLimited"])

    def test_query_expansion_is_bounded_and_is_not_evidence(self):
        self.assertEqual(concepts("일반적인 질문"), ())
        self.assertLessEqual(len(concepts("검색 문서 원문 채팅 검증 색인 스튜디오 환경변수 설정 스냅샷 권한 동기화")), 10)
        self.assertEqual(concept_score(concepts("폴더"), "", "", "folderish"), 0)
        (self.folder / "guide.md").write_text("# Folder\nThe folder picker lists directories.")
        requests = []
        graph = WikiChatGraph(self.retrieval, CallableLLMClient(lambda r: requests.append(r) or "See [guide](wiki/concepts/guide.md)"))
        result = list(graph.run_stream(query="폴더 선택", conversation_id="test"))[-1][1]
        self.assertTrue(requests)
        self.assertEqual(result.retrieval_usage["searchProfile"], "ko_technical")
        self.assertIn("folder picker", result.verified_citations[0]["excerpt"])
        self.assertNotIn("폴더", result.verified_citations[0]["excerpt"])
