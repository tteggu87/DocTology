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

    def test_korean_technical_concepts_match_whole_english_terms(self):
        self.write("a.md", "# Notes\nworkflowsuffix merger")
        self.write("z.md", "# Notes\nworkflow merge")
        engine = UnifiedRetrieval(self.root, profile="ko_technical")

        result = engine.search("워크플로 병합", lexical_only=True)

        self.assertEqual([candidate.path for candidate in result.candidates], ["wiki/z.md"])

    def test_full_scan_favors_compact_documents_with_equal_concept_hits(self):
        self.write("a.md", "# Notes\nworkflow merge\n" + "general notes\n" * 1400)
        self.write("z.md", "# Notes\nworkflow merge")

        for profile in ("ko_technical", "ko_precision"):
            with self.subTest(profile=profile):
                engine = UnifiedRetrieval(self.root, profile=profile)
                result = engine.search("워크플로 병합", lexical_only=True)
                self.assertEqual([candidate.path for candidate in result.candidates], ["wiki/z.md", "wiki/a.md"])

    def test_full_scan_calibrates_close_semantic_scores_in_lexical_blend(self):
        self.write("a.md", "# Notes\nworkflow workflow")
        self.write("b.md", "# Notes\nunrelated details")
        self.write("c.md", "# Notes\nunrelated details")
        self.write("z.md", "# Notes\nworkflow examples")
        cosines = [("z", .90), ("b", .87), ("c", .86), ("a", .84)]

        def provider(_query, count):
            return [{"path": f"wiki/{name}.md", "semantic_score": score} for name, score in cosines[:count]]

        for profile in ("ko_technical", "ko_precision"):
            with self.subTest(profile=profile):
                engine = UnifiedRetrieval(self.root, profile=profile, semantic_search_fn=provider)
                result = engine.search("워크플로")
                self.assertEqual(result.metadata["fusionMode"], "lexical_blend")
                self.assertEqual(result.candidates[0].path, "wiki/z.md")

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

    def test_compound_and_qualifiers_prefer_matching_api_title(self):
        self.write("a.md", "# 해외결제 실시간 확인\n해외결제 확인 API")
        self.write("b.md", "# 해외결제 시간외 실시간 확인\n해외결제 확인 API")
        self.write("c.md", "Index")
        result = self.engine.search("해외결제 실시간 확인 API", limit=1, max_scan_files=2)
        self.assertEqual(result.candidates[0].path, "wiki/a.md")
        self.assertIn("선물옵션", {g.variants[0] for g in groups_for("선물옵션 분봉")})

    def test_filename_discovery_and_source_hints_require_body_support(self):
        for i in range(8):
            self.write(f"doc{i}.md", "plain")
        self.write("zeta-export.md", "# Data\nexport details zeta")
        self.write("zeta-empty.md", "no relevant words")
        result = self.engine.search("zeta export", limit=3, max_scan_files=5)
        self.assertTrue(result.metadata["fieldScoring"])
        self.assertEqual([c.path for c in result.candidates], ["wiki/zeta-export.md"])
        fields = FieldScores("orion 5월 12일 export")
        for path in ("wiki/orion/2026-05-12-a.md", "wiki/other/2026-06-12-a.md"):
            fields.observe(path, "", "", "export", ())
        scores = dict(fields.scores())
        self.assertGreater(scores["wiki/orion/2026-05-12-a.md"], scores["wiki/other/2026-06-12-a.md"])

    def test_wide_vector_lane_and_post_ranking_observer(self):
        for i in range(45):
            self.write(f"x{i}.md", "independent content")
        observed = []
        calls = []

        def provider(query, count):
            calls.append(count)
            return [{"path": f"wiki/x{i}.md", "semantic_score": .9 - i * .003} for i in range(count)]

        engine = UnifiedRetrieval(self.root, profile="ko_precision", semantic_search_fn=provider,
                                  candidate_observer=lambda q, **data: observed.append(data))
        hit = engine.search("obscure phrase", limit=5, max_scan_files=41)
        self.assertEqual(calls, [40])
        self.assertEqual(len(observed[0]["semantic"]), 40)
        self.assertEqual(len(observed[0]["scanned"]), 41)
        self.assertNotIn("scanned", hit.metadata)
        self.assertEqual(hit.candidates[0].path, "wiki/x0.md")
        self.assertFalse(hit.metadata["rerank"])

    def test_local_excerpt_uses_original_offsets_and_keeps_explicit_offsets(self):
        body = "시작\n" + "따로 기록. " * 300 + "Server permissions and folder settings." + " end" * 900
        self.write("policy.md", body)
        receipt = self.engine.read_document("wiki/policy.md", limit=700, focus_query="서버 권한 폴더 설정")
        self.assertIn("Server permissions and folder settings.", receipt.excerpt)
        self.assertEqual(receipt.excerpt, body[receipt.offset:receipt.offset + receipt.length])
        self.assertTrue(self.engine.verify_receipt(receipt)[0])
        manual = self.engine.read_document("wiki/policy.md", offset=10, limit=700, focus_query="서버 권한 폴더 설정")
        self.assertEqual(manual.offset, 10)
