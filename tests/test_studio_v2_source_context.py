"""Disambiguation signals for the large-wiki lexical lane."""
from __future__ import annotations

import unittest

from studio.core.source_context import SourceContext


class SourceContextTests(unittest.TestCase):
    def test_historical_reports_use_compact_titles_and_regular_queries_stable_names(self):
        cases = (("캐시 복구 벤치마크를 처음 측정했을 때?", "wiki/results.md"),
                 ("캐시 복구 방법을 알려줘", "wiki/cache-recovery.md"))
        for query, expected in cases:
            with self.subTest(query=query):
                ctx = SourceContext(query)
                ctx.observe("wiki/results.md", "cache recovery", "", "cache recovery")
                ctx.observe("wiki/cache-recovery.md", "overview", "", "cache recovery")
                ctx.finalize({})
                other = "wiki/cache-recovery.md" if expected.endswith("results.md") else "wiki/results.md"
                self.assertGreater(ctx.factor(expected), ctx.factor(other))

    def test_folder_cues_match_complete_names_not_filename_prefixes_or_common_containers(self):
        for query, stronger in (("ACME에서 설정하기", True), ("acme.md를 열어줘", False),
                                ("acme-tools 설정", False), ("docs wiki sources", False)):
            with self.subTest(query=query):
                ctx = SourceContext(query)
                ctx.observe("wiki/docs/acme/start.md", "install", "", "same")
                ctx.observe("wiki/other/start.md", "install", "", "same")
                a, b = ctx.factor("wiki/docs/acme/start.md"), ctx.factor("wiki/other/start.md")
                self.assertEqual(a > b, stronger)

    def test_explicit_version_and_year_distinguish_siblings_but_not_measurements(self):
        def factors(query):
            ctx = SourceContext(query)
            for edition in ("v3.10", "v3.1", "v3.1.0", "2025", "2026", "v0.05"):
                ctx.observe(edition, "release " + edition, "", "")
            return ctx.factor

        edition = factors("v3.1에서 어떤 점이 변했어?")
        self.assertGreater(edition("v3.1"), edition("v3.10"))
        self.assertGreater(edition("v3.1"), edition("v3.1.0"))
        year = factors("2025년 설치 지침")
        self.assertGreater(year("2025"), year("2026"))
        count = factors("0.05초에 2026개를 처리했어?")
        self.assertEqual(count("2025"), count("2026"))
        self.assertEqual(count("v0.05"), count("v3.1"))

    def test_supersession_applies_only_to_explicit_current_intent_and_bounded_metadata(self):
        for query, penalize in (("현재 지원하는 설정은?", True), ("이전 설정 이력은?", False)):
            ctx = SourceContext(query)
            for metadata, retired in (("status: deprecated", True), ("superseded_by: newer", True),
                                      ("superseded_by: n/a", False), ("status: active", False)):
                ctx.observe("note", "", "", f"---\n{metadata}\n---\nstatus: obsolete")
                self.assertEqual(ctx.factor("note") < 1, penalize and retired)
            ctx.observe("note", "", "", "---\n" + "A" * 600 + "\nstatus: obsolete\n---")
            self.assertEqual(ctx.factor("note"), 1)

    def test_corroboration_is_one_hop_bounded_and_idempotent(self):
        ctx = SourceContext("cache recovery")
        for path in ("neighbor", "alternate", "seed", "two-hop"):
            ctx.observe(path, "cache recovery" if path in {"neighbor", "alternate"} else "", "", "")
        ctx.finalize({"seed": {"neighbor"}, "two-hop": {"seed"}})
        first = ctx.factor("seed")
        self.assertGreater(first, 1.0)
        self.assertEqual(ctx.factor("two-hop"), 1.0)
        self.assertEqual(ctx.factor("not-scanned"), 1.0)
        ctx.finalize({"seed": {"neighbor", "alternate", "unknown", "seed"}})
        self.assertEqual(ctx.factor("seed"), first)
        many = {str(i) for i in range(30)}
        ctx.finalize({"seed": {"neighbor"}, "neighbor": many})
        self.assertEqual(ctx.factor("seed"), 1.0)
        ctx.finalize({"seed": {"neighbor", *many}})
        self.assertEqual(ctx.factor("seed"), 1.0)

    def test_context_is_applied_only_to_existing_first_pass_hits(self):
        from pathlib import Path
        import tempfile
        from studio.core.retrieval import UnifiedRetrieval

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "wiki").mkdir()
            for n, release in enumerate(("v1.20", "v1.2", "v2.0")):
                (root / "wiki" / f"{n}.md").write_text(
                    f"# {release}\nShared service settings.", encoding="utf-8")
            engine = UnifiedRetrieval(root, profile="ko_precision", semantic_search_fn=lambda *_: [])
            hit = engine.search("service settings v1.2", max_scan_files=2, limit=1)
            self.assertTrue(hit.metadata["fieldScoring"])
            self.assertFalse(hit.metadata["rerank"])
            self.assertEqual(hit.candidates[0].path, "wiki/1.md")
            # A related directory name by itself is not a body match.
            (root / "wiki" / "2.md").rename(root / "wiki" / "zzz.md")
            (root / "wiki" / "orion").mkdir()
            (root / "wiki" / "orion" / "unrelated.md").write_text("Unrelated.", encoding="utf-8")
            self.assertFalse(engine.search("orion", max_scan_files=3).candidates)
