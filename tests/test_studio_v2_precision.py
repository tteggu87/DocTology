"""First-pass ranking under competition, with no second scoring pass."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio.core.precision import FieldScores, groups_for
from studio.core.retrieval import UnifiedRetrieval


class PrecisionSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.engine = UnifiedRetrieval(self.root, profile="ko_precision", semantic_search_fn=lambda *_: [])

    def write(self, name, body):
        (self.root / "wiki" / name).write_text(body, encoding="utf-8")

    def test_compact_evidence_outranks_repetition_even_when_tail_is_index_only(self):
        self.write("a.md", "# Notes\n" + ("search dashboard update " * 900))
        self.write("b.md", "# Notes\nsearch")
        self.write("z.md", "# Dashboard search\nHow to update search settings.")
        with patch.object(self.engine, "_probe_sqlite_candidates",
                          return_value=({"wiki/z.md": "vault_wiki_fts"}, [])) as probe, \
                patch("studio.core.sleek_ranking._rerank_passages", side_effect=AssertionError):
            result = self.engine.search("대시보드 검색 설정 갱신", limit=1, max_scan_files=2)
        self.assertTrue(result.metadata["fieldScoring"])
        self.assertTrue(result.metadata["scanLimited"])
        self.assertFalse(result.metadata["rerank"])
        self.assertIn("dashboard", probe.call_args.args[0])
        self.assertEqual(result.candidates[0].path, "wiki/z.md")

    def test_full_scan_preserves_technical_policy_including_scope(self):
        self.write("a.md", "# Configuration\nSearch settings and local data.")
        self.write("b.md", "# 설정\n검색 설정은 여기에서 변경합니다.")
        other = UnifiedRetrieval(self.root, profile="ko_technical", semantic_search_fn=lambda *_: [])
        for query in ("검색 설정을 변경하려면?", "configuration", "AB-123 검색"):
            result = self.engine.search(query, scope="wiki", max_scan_files=2)
            self.assertFalse(result.metadata["fieldScoring"])
            self.assertEqual(result.candidates, other.search(query, scope="wiki").candidates)

    def test_locality_and_exact_identifiers(self):
        fields = FieldScores("api ab-12 검색")
        for path, body in {"a": "api ab_12 검색" + " " * 1100,
                           "b": "api " + " " * 1100 + "ab_12 검색",
                           "c": "capital ab-123"}.items():
            fields.observe(path, "", "", body, ())
        scores = dict(fields.scores())
        self.assertGreater(scores["a"], scores["b"])
        self.assertNotIn("c", scores)
        self.assertLessEqual(len(groups_for(" ".join(f"feature{i}" for i in range(1000)))), 22)

    def test_code_beats_prefix_in_live_first_pass(self):
        self.write("a.md", "# Search AB-123\nSearch dashboard.")
        self.write("b.md", "# Codes\nAB_12에서 검색")
        self.write("c.md", "# Other")
        result = self.engine.search("AB-12 검색", limit=1, max_scan_files=2)
        self.assertEqual(result.candidates[0].path, "wiki/b.md")
