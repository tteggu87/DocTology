"""Offline tuning must not promote a policy on training-only gains or fabricated vectors."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from scripts.tune_studio_search import _check, tune, validate_splits
from studio.core.retrieval import UnifiedRetrieval
from studio.core.search_profiles import load_profile


class SearchTuningTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pages = self.root / "wiki" / "concepts"
        pages.mkdir(parents=True)
        self.splits = []
        for tag, prefix in (("train", "DB"), ("held", "AP")):
            rows = []
            for i in range(10, 20):
                name = f"wiki/concepts/{tag}{i}.md"
                (self.root / name).write_text(f"# 개요\n## Section 1\n{prefix}_{i} 안내\n")
                rows.append({"id": f"{tag}-{i}", "family": tag + str(i // 5), "bucket": "code",
                             "query": f"{prefix}-{i}에", "expected_paths": [name],
                             "expected_pages": [name + "#section-1"],
                             "invalid_citations": [name + "#section-9"],
                             "semantic_scores": {"wiki/concepts/never.md": 1.0}})
            self.splits.append(rows)
        self.profile = self.root / "state/studio_search_profile.json"

    def evaluate(self, *, apply=False):
        files = [self.root / "training.jsonl", self.root / "held.jsonl"]
        for file, rows in zip(files, self.splits):
            file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return tune(self.root, *files, apply=apply)

    def test_freeze_single_challenger_then_apply_with_no_model_calls(self):
        with patch("scripts.tune_studio_search.prepare_semantic", side_effect=AssertionError), \
                patch("studio.core.sleek_ranking._rerank_passages", side_effect=AssertionError):
            report = self.evaluate()
            self.assertFalse(self.profile.exists())
            self.assertEqual(report["selectedOnTrain"], "ko_lexical")
            self.assertEqual(set(report["holdout"]["profiles"]), {"baseline", "ko_lexical"})
            self.assertEqual(report["holdout"]["profiles"]["ko_lexical"]["negativeChecks"], 10)
            self.assertFalse(report["rerank"])
            self.assertTrue(self.evaluate(apply=True)["applied"])
        self.assertNotIn("AP-10", self.profile.read_text())
        search = UnifiedRetrieval(self.root)
        self.assertEqual(search.search_profile()["source"], "validated")
        self.assertEqual(search.search("AP-10에").candidates[0].path, "wiki/concepts/held10.md")
        self.assertEqual(search.search("AP-10에").metadata["searchProfile"], "ko_lexical")
        self.assertEqual(UnifiedRetrieval(self.root, mode="project").search_profile()["id"], "baseline")
        (self.root / "state/wiki_index.sqlite").touch()
        self.assertEqual(search.search_profile()["source"], "fallback")

    def test_labels_must_be_disjoint(self):
        train, held = self.splits
        inv = UnifiedRetrieval(self.root).inventory()
        for field in ("family", "query", "expected_paths", "id"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_splits(train, [{**held[0], field: train[0][field]}], inv)

    def test_no_gain_on_unseen_questions_keeps_baseline(self):
        for i, row in enumerate(self.splits[1], start=10):
            row["query"] = f"AP_{i}"
        report = self.evaluate(apply=True)
        self.assertIn("no_quality_gain", report["reasons"])
        self.assertFalse(self.profile.exists())
        self.assertEqual(report["recommendedProfile"], "baseline")

    def test_unread_negatives_and_small_samples_cannot_promote(self):
        self.splits[1].pop()
        self.assertFalse(self.evaluate(apply=True)["applied"])
        self.assertFalse(self.profile.exists())
        for row in self.splits[1]:
            row.pop("invalid_citations")
        self.assertIn("insufficient_holdout_for_apply", self.evaluate(apply=True)["reasons"])

    def test_quality_and_false_approval_guards_are_independent(self):
        baseline = self.evaluate()["holdout"]["profiles"]["ko_lexical"]
        for key, value, reason in (("falseVerifications", 1, "false_verification"),
                                   ("recallAtK", .95, "recallAtK_regression"),
                                   ("negativeChecks", 1, "insufficient_negative_checks")):
            self.assertIn(reason, _check(baseline, {**baseline, key: value}, self.splits[1], False))

    def test_corrupt_settings_or_corpus_drift_do_not_publish(self):
        with patch("scripts.tune_studio_search._snapshot", side_effect=["first", "second"]):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.evaluate(apply=True)
        self.assertFalse(self.profile.exists())
        self.profile.parent.mkdir(exist_ok=True)
        self.profile.write_text("bad")
        self.assertEqual(load_profile(self.root)["source"], "fallback")

    def test_code_boundary_beats_prefix_confusable_in_a_long_document(self):
        (self.root / "wiki/no.md").write_text("# DOC-123\nDOC-123\n")
        (self.root / "wiki/yes.md").write_text("# 자료\n" + "DOC-123. " * 2000 + "\nDOC_12에 대한 설명")
        retrieval = UnifiedRetrieval(self.root, profile="ko_balanced")
        first = retrieval.search("DOC-12는", limit=1).candidates[0]
        self.assertEqual(first.path, "wiki/yes.md")
        excerpt = retrieval.read_document(first.path, limit=1000, focus_query="DOC-12는")
        self.assertIn("DOC_12", excerpt.excerpt)
