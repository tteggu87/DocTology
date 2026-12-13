"""Adaptive evidence quotas, provenance and failure accounting for Studio chat."""
from pathlib import Path
import tempfile
import unittest

from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatBudget, ChatState


class ReadBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.paths = [f"wiki/report-{i}.md" for i in range(8)]
        for i, path in enumerate(self.paths):
            (self.root / path).write_text(f"# Report {i}\n근거 {i}\n" + "가" * 11_000, encoding="utf-8")
        self.graph = WikiChatGraph(UnifiedRetrieval(self.root), CallableLLMClient(lambda _: "ok"))

    def ask(self, query):
        return list(self.graph.run_stream(query=query, conversation_id="example"))[-1][1]

    def test_comparison_covers_eight_long_documents(self):
        state = self.ask("근거 비교")
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.retrieval_usage["readPolicy"], "balanced")
        self.assertEqual(state.retrieval_usage["readChars"], dict.fromkeys(self.paths, 6000))
        self.assertEqual(state.budget.used_chars, 48000)
        self.assertEqual(state.budget.used_calls, 9)

    def test_lookup_gives_first_document_priority_without_starving_rest(self):
        state = self.ask("근거")
        self.assertEqual(state.retrieval_usage["readPolicy"], "focused")
        self.assertEqual(state.read_receipts[0]["length"], 10000)
        self.assertEqual(state.budget.used_docs, 8)
        self.assertEqual(state.budget.used_chars, 48000)
        self.assertEqual(self.ask("report-3.md").read_receipts[0]["length"], 10000)

    def test_short_last_document_returns_unused_budget_to_earlier_hits(self):
        (self.root / self.paths[-1]).write_text("# Report 7\n근거 7", encoding="utf-8")
        state = self.ask("근거 비교")
        shares = list(state.retrieval_usage["readChars"].values())
        self.assertEqual(len(shares), 8)
        self.assertEqual(sum(shares), 48000)
        self.assertGreater(min(shares[:-1]), 6000)
        self.assertLessEqual(max(shares[:-1]) - min(shares[:-1]), 1)

    def test_same_path_across_lanes_read_once_and_provenance_preserved(self):
        duplicate = self.root / self.paths[1]
        duplicate.write_bytes((self.root / self.paths[0]).read_bytes())
        retrieval = UnifiedRetrieval(self.root, semantic_search_fn=lambda *_: [
            {"path": self.paths[0], "score": 1.0}, {"path": self.paths[0], "score": 0.9},
        ])
        self.graph = WikiChatGraph(retrieval, CallableLLMClient(lambda _: "ok"))
        state = self.ask("근거 비교")
        sources = state.retrieval_usage["candidateSources"]
        self.assertIn("onnx_semantic", sources[self.paths[0]])
        self.assertIn("lexical_scan", sources[self.paths[0]])
        self.assertCountEqual([r["path"] for r in state.read_receipts], self.paths)

    def test_duplicate_or_missing_paths_respect_tight_budgets(self):
        state = ChatState("run", str(self.root), "wiki", "c", "비교",
                          budget=ChatBudget(max_calls=3, max_docs=3, max_chars=11),
                          candidate_paths=["wiki/missing.md", self.paths[0], *self.paths])
        state, excerpts, events = self.graph.read_and_expand(state)
        self.assertEqual(list(excerpts), self.paths[:2])
        self.assertEqual(state.budget.used_calls, 3)
        self.assertEqual([e.data["allowance"] for e in events], [6, 5])
        self.assertEqual(state.budget.used_chars, 11)
