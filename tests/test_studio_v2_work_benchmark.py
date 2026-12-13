"""Private search evaluation must validate local sources without publishing them."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import bench_studio_scale as bench


class WorkBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = "wiki/private.md"
        (self.root / "wiki").mkdir()
        (self.root / self.target).write_text("# private\nprivate note", encoding="utf-8")
        self.file = self.root / "private.jsonl"
        self.row = {
            "id": "private-id", "query": "private query", "bucket": "private-topic",
            "expected_paths": [self.target],
            "expected_evidence": [{"path": self.target, "text": "private note"}],
        }
        self.file.write_text(json.dumps(self.row))

    def run_cli(self, *args):
        stream = io.StringIO()
        with patch("sys.argv", ["bench", *map(str, args)]), contextlib.redirect_stdout(stream):
            bench.main()
        return json.loads(stream.getvalue())

    def test_work_benchmark_never_stages_or_prints_private_labels(self):
        def evaluate(graph, rows, limit, *, inventory, details):
            details.append({"id": rows[0]["id"], "quotes": 1, "found": 0, "top1": 0, "recall": 0})
            return {"onnxUsedQueries": len(rows)}

        def triage(graph, rows, inventory):
            return {"questions": len(rows), "byBucket": {rows[0]["bucket"]: 1}}

        with patch.object(bench, "stage_corpus", side_effect=AssertionError), \
                patch.object(bench, "prepare_semantic", return_value={}), \
                patch.object(bench, "_evaluate", side_effect=evaluate), \
                patch.object(bench, "_triage", side_effect=triage):
            report = self.run_cli("--work-root", self.root, "--questions", self.file, "--negative")
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["corpus"]["total"], 1)
        self.assertEqual(set(report["profiles"]), {"ko_technical", "ko_precision"})
        self.assertFalse(report["rerank"])
        for profile in report["profiles"].values():
            self.assertEqual(profile["allQuoteMissCount"], 1)
            self.assertEqual(profile["chatWarningAudit"]["questions"], 24)
        self.assertFalse((self.root / "state").exists())

    def test_supported_without_the_full_quote_is_counted_separately(self):
        retrieval = bench.UnifiedRetrieval(self.root, profile="ko_precision", semantic_search_fn=lambda *_: [])
        graph = bench.WikiChatGraph(retrieval, bench.CallableLLMClient(bench.no_model))
        rows = [{**self.row, "query": "private note", "expected_evidence": [{"path": self.target, "text": text}]}
                for text in ("private note", "private note with absent detail")]
        rows.append({**rows[1], "expected_evidence": rows[1]["expected_evidence"] +
                     [{"path": "wiki/not-opened.md", "text": "missing"}]})
        report = bench._triage(graph, rows, retrieval.inventory())
        self.assertEqual((report["supportedQuoteChecks"], report["supportedWithAllQuotes"]), (3, 1))
        self.assertEqual((report["supportedMissingDocument"], report["supportedMissingExcerpt"]), (1, 1))

    def test_rank_diagnostics_partition_misses_and_use_first_expected_vector_rank(self):
        rows = [dict(query=str(i), expected_paths=[self.target, "wiki/other.md"]) for i in range(7)]
        audit = bench._RankDiagnostics(rows)
        other = "wiki/other.md"
        audit.observe("0", scanned=[], lexical=[], semantic=[other, self.target])
        audit.observe("1", scanned=[self.target], lexical=[], semantic=[])  # graph bridge
        audit.observe("2", scanned=[], lexical=[self.target], semantic=[])
        audit.observe("3", scanned=[], lexical=[], semantic=["a", "b", "c", "d", other, self.target])
        audit.observe("4", scanned=[], lexical=[], semantic=["a", "b", "c", "d", "e", self.target])
        audit.observe("5", scanned=[other], lexical=[], semantic=["a"])
        audit.observe("6", scanned=["a"], lexical=["a"], semantic=["a"])
        details = [dict(top1=i == 0, recall=.5 if i < 2 else 0) for i in range(len(rows))]
        report = audit.report(rows, details)
        audit.observe("1", scanned=[], lexical=[], semantic=[other])  # chat search must not be counted
        self.assertEqual(report["top1Misses"], {"rank2To5": 1, "candidateOutsideTop5": 3,
                                                "scannedNotCandidate": 1, "outsideScan": 1})
        self.assertEqual(report["vectorHits"], {"rank1": 1, "within5": 2, "anyCandidate": 3})
        self.assertNotIn("private", json.dumps(report))

    def test_cli_observes_only_primary_search_and_shares_large_precision_budget(self):
        for n in range(400):
            (self.root / "wiki" / f"{n}.md").write_text("unrelated")
        vectors = {"private query": [{"path": self.target, "semantic_score": .8}]}
        with patch.object(bench, "prepare_semantic", return_value=vectors) as prepare:
            output = self.run_cli("--work-root", self.root, "--questions", self.file)
        prepare.assert_called_once_with(self.root, ["private query"], 20)
        for report in output["profiles"].values():
            self.assertEqual(report["vectorHits"], {"rank1": 1, "within5": 1, "anyCandidate": 1})
            self.assertEqual(sum(report["top1Misses"].values()), 0)
        self.assertNotIn("private", json.dumps(output))

    def test_private_ranges_require_valid_offsets_current_text_and_an_expected_path(self):
        row = dict(self.row)
        del row["expected_evidence"]
        span = {"path": self.target, "start": 10, "end": 22,
                "sha256": hashlib.sha256(b"private note").hexdigest()}
        inventory = bench.UnifiedRetrieval(self.root).inventory()
        self.file.write_text(json.dumps({**row, "evidence_ranges": [span]}))
        restored = bench._work_questions(self.file, inventory)[0]
        self.assertEqual(restored["expected_evidence"], self.row["expected_evidence"])
        for bad in ({"start": -1}, {"end": 300}, {"path": "../secret"}, {"sha256": "old"}):
            self.file.write_text(json.dumps({**row, "evidence_ranges": [{**span, **bad}]}))
            with self.assertRaises(ValueError):
                bench._work_questions(self.file, inventory)

    def test_requires_support_in_current_inventory(self):
        inventory = bench.UnifiedRetrieval(self.root).inventory()
        for row in [
            {k: v for k, v in self.row.items() if k != "expected_evidence"},
            {**self.row, "expected_evidence": [{"path": self.target, "text": "private notes"}]},
            {**self.row, "expected_paths": ["../secret"],
             "expected_evidence": [{"path": "../secret", "text": "private note"}]},
        ]:
            self.file.write_text(json.dumps(row))
            with self.assertRaises(ValueError):
                bench._work_questions(self.file, inventory)

    def test_rejects_ambiguous_sources(self):
        for args in [("--questions", self.file), ("--work-root", self.root, "--size", 0),
                     ("--work-root", self.root, "--prepared", self.root),
                     ("--work-root", self.root, "--questions", self.file, "--split", "train")]:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_cli(*args)
