"""Keep the real source labels grounded and exercise exact evidence recall."""
import json
from pathlib import Path
import tempfile
import unittest

from scripts.bench_studio_v2 import _evaluate, _questions, _table_match
from scripts.studio_scale_corpus import stage_corpus
from scripts.tune_studio_search import validate_splits, _key
from studio.core.citations import CitationIndex
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph

LABELS = Path(__file__).resolve().parents[1] / "benchmarks/studio_real"


class RealLabels(unittest.TestCase):
    def test_grounding_and_split(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        stage_corpus(tmp, 0)
        ret = UnifiedRetrieval(tmp)
        inv = ret.inventory()
        train, held = [_questions(LABELS / name) for name in ("train.jsonl", "holdout.jsonl")]
        validate_splits(train, held, inv)
        self.assertGreaterEqual(len(train) + len(held), 100)
        for q in train + held:
            for item in q["expected_evidence"]:
                text = inv[item["path"]].read_text(encoding="utf-8")
                self.assertIn(item["text"], text, q["id"])
            for item in q.get("expected_table_rows", []):
                self.assertTrue(_table_match(inv[item["path"]].read_text(), item["cells"]), q["id"])
            for key in ("expected_pages", "invalid_citations"):
                for link in q[key]:
                    path, anchor = link.split("#")
                    receipt = ret.read_document(path, limit=50000)
                    index = CitationIndex(receipt.excerpt, receipt)
                    _, reason = index.resolve(anchor, [], q["query"])
                    self.assertEqual(reason == "verified", key == "expected_pages", q["id"])
        absent = [json.loads(line) for name in ("unanswerable.jsonl", "negative_audit.jsonl")
                  for line in (LABELS / name).read_text().splitlines()]
        rows = train + held + absent
        self.assertEqual(len(rows), len({_key(q["query"]) for q in rows}))
        self.assertEqual(len(rows), len({q["id"] for q in rows}))
        for q in absent:
            if q.get("related_path"):
                self.assertIn(q["related_path"], inv)
            self.assertTrue(q["reason"])

    def test_retrieving_file_alone_does_not_count_as_finding_quote(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "wiki").mkdir()
        (root / "wiki/a.md").write_text("# Unique\n" + "padding\n" * 2600 + "late fact")
        graph = WikiChatGraph(UnifiedRetrieval(root, semantic_search_fn=lambda *_: []),
                              CallableLLMClient(lambda _: self.fail("Unexpected LLM call")))
        row = {"query": "unique", "expected_paths": ["wiki/a.md"],
               "expected_evidence": [{"path": "wiki/a.md", "text": "late fact"}]}
        measurements = _evaluate(graph, [row], 5)
        self.assertEqual(measurements["readCoverage"], 1)
        self.assertEqual(measurements["evidenceRecall"], 0)
        self.assertEqual(measurements["allEvidenceRecall"], 0)
        row["query"] = "late fact"
        self.assertEqual(_evaluate(graph, [row], 5)["evidenceRecall"], 1)
