"""Offline end-to-end retrieval and location benchmark contracts."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.bench_studio_v2 import run_benchmark
from studio.graphs.chat_graph import WikiChatGraph


class StudioBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.startswith("WIKI_ONNX_") or name == "WIKI_TOKENIZER":
                del os.environ[name]
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = self.root / "wiki/보고서 A.md"
        path.parent.mkdir()
        path.write_text("# 예산\n## Page 1\n수입\n## Page 2\n| 지역 | 금액 |\n|---|---|\n| 서울 | 100 |\n| 강원 | 200 |\n",
                        encoding="utf-8")
        self.questions = self.root / "labels.jsonl"

    def measure(self, **changes):
        q = {
            "query": "예산", "expected_paths": ["wiki/보고서 A.md"],
            "expected_pages": ["wiki/보고서 A.md#page-1", "wiki/보고서 A.md#page-2"],
            "expected_table_rows": [{"path": "wiki/보고서 A.md", "cells": ["서울", "100"]},
                                    {"path": "wiki/보고서 A.md", "cells": ["서울", "200"]}],
            "invalid_citations": ["wiki/보고서 A.md#page-999"],
        }
        self.questions.write_text(json.dumps({**q, **changes}), encoding="utf-8")
        return run_benchmark(self.root, self.questions)

    def test_pages_table_and_false_verification_are_measured_separately(self):
        result = self.measure()
        self.assertFalse(result["onnxReady"])
        self.assertEqual(result["recommendedProfile"], "lexical")
        self.assertEqual(set(result["profiles"]), {"lexical", "lexical_rerank"})
        for metrics in result["profiles"].values():
            self.assertEqual((metrics["recallAtK"], metrics["mrr"], metrics["readCoverage"]), (1, 1, 1))
            self.assertEqual((metrics["pageChecks"], metrics["pageRecall"]), (2, 1))
            self.assertEqual((metrics["tableChecks"], metrics["tableRecall"]), (2, .5))
            self.assertEqual((metrics["negativeChecks"], metrics["falseVerificationRate"]), (1, 0))
            self.assertGreater(metrics["p95Ms"], 0)
            self.assertLessEqual(metrics["maxReadChars"], 48000)
        self.assertFalse((self.root / "state").exists())

    def test_declines_false_approval_and_rejects_bad_labels(self):
        def bad_verify(_graph, state, _receipts):
            state.verified_citations = [{"path": "wiki/보고서 A.md", "anchor": "page-999"}]

        with patch.object(WikiChatGraph, "verify_citations", bad_verify):
            result = self.measure()
        self.assertEqual(result["profiles"]["lexical"]["falseVerificationRate"], 1)
        self.assertIsNone(result["recommendedProfile"])
        for changes in [{"expected_paths": []}, {"invalid_citations": ["no-fragment.md"]},
                        {"expected_pages": ["wiki/보고서 A.md#page-999"]}, {"expected_table_rows": ["bad"]}]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.measure(**changes)

    def test_fake_scores_never_create_semantic_hits_or_coverage(self):
        result = self.measure(query="absentQuery", semantic_scores={"wiki/보고서 A.md": .99})
        self.assertIsNone(result["recommendedProfile"])
        for profile in result["profiles"].values():
            self.assertEqual((profile["recallAtK"], profile["pageRecall"], profile["tableRecall"]), (0, 0, 0))
            self.assertEqual(profile["negativeChecks"], 0)
            self.assertIsNone(profile["falseVerificationRate"])
        with self.assertRaisesRegex(ValueError, "ONNX"):
            run_benchmark(self.root, self.questions, require_onnx=True)
