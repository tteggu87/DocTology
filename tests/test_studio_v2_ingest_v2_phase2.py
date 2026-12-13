"""Tests for WikiIngestGraph v2 Phase 2: autonomous quality-convergence loop, partial quarantine, incremental skip, and audit reports."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from studio.core.llm import LLMClient, LLMRequest, LLMResponse
from studio.core.store import StudioStore
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph


class _FnLLM(LLMClient):
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        return LLMResponse(content=self._handler(request), model=request.model or "mock-model")


class TestWikiIngestGraphV2Phase2(unittest.TestCase):
    def _make_vault(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "raw").mkdir(parents=True)
        (root / "wiki" / "concepts").mkdir(parents=True)
        (root / "wiki" / "_meta").mkdir(parents=True)
        (root / "wiki" / "_meta" / "index.md").write_text(
            "---\ntitle: Wiki Index\ntype: meta\nstatus: active\nupdated: 2026-12-10\n---\n\n# Wiki Index\n",
            encoding="utf-8",
        )
        (root / "wiki" / "_meta" / "log.md").write_text(
            "---\ntitle: Maintenance Log\ntype: meta\nstatus: active\nupdated: 2026-12-10\n---\n\n# Maintenance Log\n",
            encoding="utf-8",
        )
        return root

    def test_autonomous_mode_auto_merges_cross_source_conflict_without_interrupt(self) -> None:
        root = self._make_vault()
        (root / "raw" / "a.md").write_text("# Source A\n\nFact Alpha: latency is 12ms.\n", encoding="utf-8")
        (root / "raw" / "b.md").write_text("# Source B\n\nFact Beta: throughput is 800 RPS.\n", encoding="utf-8")

        def handler(req: LLMRequest) -> str:
            sys_txt = req.messages[0].content
            user_txt = req.messages[-1].content
            if "semantic merge worker" in sys_txt:
                return json.dumps(
                    {
                        "merged_markdown": (
                            "# Performance Metrics\n\n"
                            "- Fact Alpha: latency is 12ms.\n"
                            "- Fact Beta: throughput is 800 RPS.\n"
                        )
                    },
                    ensure_ascii=False,
                )
            if "raw/a.md" in user_txt:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/perf.md",
                        "markdown": "# Performance\n\nFact Alpha: latency is 12ms.\n",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/perf.md",
                    "markdown": "# Performance\n\nFact Beta: throughput is 800 RPS.\n",
                },
                ensure_ascii=False,
            )

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, _FnLLM(handler), store, mode="wiki")
        self.addCleanup(graph.close)

        state = graph.start(["raw/a.md", "raw/b.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertTrue(state.autonomous)
        self.assertIsNone(state.interrupt)
        self.assertEqual(len(state.conflicts), 1)
        merged = (root / "wiki" / "concepts" / "perf.md").read_text(encoding="utf-8")
        self.assertIn("Fact Alpha", merged)
        self.assertIn("Fact Beta", merged)

        report = (root / "wiki" / "_meta" / "ingest_reports" / f"{state.run_id}.md").read_text(encoding="utf-8")
        self.assertIn("Execution Mode: `autonomous`", report)
        self.assertIn("Auto-Merged Conflicts: `1`", report)

    def test_autonomous_partial_quarantine_preserves_healthy_targets_and_rolls_back_bad_target(self) -> None:
        root = self._make_vault()
        (root / "raw" / "good.md").write_text("# Good\n\nHealthy fact.\n", encoding="utf-8")
        (root / "raw" / "bad.md").write_text("# Bad\n\nBroken fact.\n", encoding="utf-8")
        original_bad = "# Existing Stable Page\n\nDo not corrupt this page.\n"
        (root / "wiki" / "concepts" / "bad.md").write_text(original_bad, encoding="utf-8")

        def handler(req: LLMRequest) -> str:
            sys_txt = req.messages[0].content
            user_txt = req.messages[-1].content
            if "repair worker" in sys_txt:
                # Refuse to fix the broken target so quarantine triggers after max_retries
                return json.dumps({"files": {}}, ensure_ascii=False)
            if "semantic merge worker" in sys_txt:
                # Produce broken content missing H1 heading
                return json.dumps({"merged_markdown": "still broken"}, ensure_ascii=False)
            if "raw/good.md" in user_txt:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/good.md",
                        "markdown": "# Good Concept\n\nHealthy fact preserved.\n",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/bad.md",
                    "markdown": "no heading and [broken](./missing-target.md)\n",
                },
                ensure_ascii=False,
            )

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, _FnLLM(handler), store, mode="wiki", max_retries=1)
        self.addCleanup(graph.close)

        state = graph.start(["raw/good.md", "raw/bad.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.written_targets, ["wiki/concepts/good.md"])
        self.assertEqual(len(state.quarantined_targets), 1)
        self.assertEqual(state.quarantined_targets[0]["targetPath"], "wiki/concepts/bad.md")
        # Bad target was rolled back to its exact pre-run content
        self.assertEqual((root / "wiki" / "concepts" / "bad.md").read_text(encoding="utf-8"), original_bad)
        # Healthy target was written and indexed
        self.assertTrue((root / "wiki" / "concepts" / "good.md").is_file())
        report = (root / "wiki" / "_meta" / "ingest_reports" / f"{state.run_id}.md").read_text(encoding="utf-8")
        self.assertIn("## Quarantined Targets", report)
        self.assertIn("status: partial", report)
        self.assertIn("verification_scope: studio_v2", report)
        self.assertIn("wiki/concepts/bad.md", report)

    def test_incremental_mode_skips_already_certified_unchanged_sources(self) -> None:
        root = self._make_vault()
        (root / "raw" / "doc1.md").write_text("# Doc 1\n\nAlpha content.\n", encoding="utf-8")
        (root / "raw" / "doc2.md").write_text("# Doc 2\n\nBeta content.\n", encoding="utf-8")

        def handler(req: LLMRequest) -> str:
            user_txt = req.messages[-1].content
            if "raw/doc1.md" in user_txt:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/doc1.md",
                        "markdown": "# Doc 1\n\nAlpha content.\n",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/doc2.md",
                    "markdown": "# Doc 2\n\nBeta content.\n",
                },
                ensure_ascii=False,
            )

        llm = _FnLLM(handler)
        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, llm, store, mode="wiki")
        self.addCleanup(graph.close)

        first = graph.start(["raw/doc1.md"], autonomous=True, incremental=True)
        self.assertEqual(first.status, "certified")
        self.assertEqual(first.skipped_sources, [])
        calls_after_first = len(llm.calls)
        self.assertGreaterEqual(calls_after_first, 1)

        # Re-running unchanged doc1 with incremental=True makes 0 LLM calls
        second = graph.start(["raw/doc1.md"], autonomous=True, incremental=True)
        self.assertEqual(second.status, "certified")
        self.assertEqual(second.skipped_sources, ["raw/doc1.md"])
        self.assertEqual(len(llm.calls), calls_after_first)

        # Mixed batch skips doc1 and processes only doc2
        third = graph.start(["raw/doc1.md", "raw/doc2.md"], autonomous=True, incremental=True)
        self.assertEqual(third.status, "certified")
        self.assertEqual(third.skipped_sources, ["raw/doc1.md"])
        self.assertEqual(third.written_targets, ["wiki/concepts/doc2.md"])
        report = (root / "wiki" / "_meta" / "ingest_reports" / f"{third.run_id}.md").read_text(encoding="utf-8")
        self.assertIn("## Skipped Unchanged Sources (Incremental)", report)
        self.assertIn("`raw/doc1.md`", report)

    def test_structured_repair_fixes_unclosed_frontmatter_and_broken_link_with_valid_wiki_hints(self) -> None:
        root = self._make_vault()
        (root / "wiki" / "concepts" / "anchor.md").write_text("# Anchor\n\nValid target.\n", encoding="utf-8")
        (root / "raw" / "note.md").write_text("# Note\n\nLinks to anchor.\n", encoding="utf-8")

        repair_prompts: list[str] = []

        def handler(req: LLMRequest) -> str:
            sys_txt = req.messages[0].content
            user_txt = req.messages[-1].content
            if "repair worker" in sys_txt:
                repair_prompts.append(user_txt)
                return json.dumps(
                    {
                        "files": {
                            "wiki/concepts/note.md": (
                                "---\ntitle: Note\n---\n\n# Note\n\nSee [Anchor](./anchor.md).\n"
                            )
                        }
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/note.md",
                    "markdown": "---\ntitle: Note\n# Note\n\nSee [Broken](./nonexistent.md).\n",
                },
                ensure_ascii=False,
            )

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, _FnLLM(handler), store, mode="wiki", max_retries=2)
        self.addCleanup(graph.close)

        state = graph.start(["raw/note.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.repair_attempts, 1)
        self.assertEqual(len(repair_prompts), 1)
        self.assertIn("unclosed_frontmatter", repair_prompts[0])
        self.assertIn("broken_markdown_link", repair_prompts[0])
        self.assertIn("wiki/concepts/anchor.md", repair_prompts[0])

        lint = WikiLintGraph(root).run()
        note_issues = [i for i in lint.issues if i.path == "wiki/concepts/note.md"]
        self.assertEqual(note_issues, [])

    def test_post_run_audit_report_includes_diff_summary(self) -> None:
        root = self._make_vault()
        (root / "wiki" / "concepts" / "guide.md").write_text(
            "# Guide\n\nLine 1.\n",
            encoding="utf-8",
        )
        (root / "raw" / "guide_update.md").write_text("# Update\n\nLine 2.\n", encoding="utf-8")

        def handler(req: LLMRequest) -> str:
            sys_txt = req.messages[0].content
            if "semantic merge worker" in sys_txt:
                return json.dumps(
                    {"merged_markdown": "# Guide\n\nLine 1.\n\nLine 2.\n"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/guide.md",
                    "markdown": "# Guide\n\nLine 2.\n",
                },
                ensure_ascii=False,
            )

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, _FnLLM(handler), store, mode="wiki")
        self.addCleanup(graph.close)

        state = graph.start(["raw/guide_update.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(len(state.diff_summary), 1)
        self.assertEqual(state.diff_summary[0]["action"], "updated")
        self.assertGreater(state.diff_summary[0]["addedLines"], 0)
        report = (root / "wiki" / "_meta" / "ingest_reports" / f"{state.run_id}.md").read_text(encoding="utf-8")
        self.assertIn("updated, `+", report)


if __name__ == "__main__":
    unittest.main()
