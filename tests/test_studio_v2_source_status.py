"""Per-source Studio results must agree across the board, lint and incremental runs."""
import json
from pathlib import Path
import tempfile
import unittest

from studio.api.server import StudioServerApp, _build_raw_source_board
from studio.core.llm import CallableLLMClient
from studio.graphs.lint_graph import WikiLintGraph


class SourceStatusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki/concepts").mkdir(parents=True)
        self.broken = False
        self.calls = []
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(self.respond))
        self.addCleanup(self.app.close)
        self.graph = self.app.create_ingest_graph()
        self.graph.max_retries = 0

    def respond(self, request):
        system = request.messages[0].content
        prompt = request.messages[-1].content
        if "repair worker" in system:
            return '{"files": {}}'
        if "semantic merge worker" in system:
            return '{}'
        self.calls.append(prompt)
        if "Heading Path: Omit" in prompt:
            return '{"action": "omit", "reason": "Duplicate of existing material."}'
        bad = "Heading Path: Bad" in prompt
        title = "bad" if bad else "good"
        body = "[broken](./missing-target.md)" if bad and self.broken else "A complete fact."
        return json.dumps({"action": "project", "target_path": f"wiki/concepts/{title}.md",
                           "markdown": f"# {title}\n\n{body}\n"})

    def raw(self, name, text):
        path = f"raw/{name}.md"
        (self.root / path).write_text(text, encoding="utf-8")
        return path

    def statuses(self):
        return {s["path"]: s["status"] for s in _build_raw_source_board(self.app)["sources"]}

    def raw_issues(self):
        return {i.path: i.code for i in WikiLintGraph(self.root, self.app.store)._raw_source_issues()}

    def test_quarantine_overrides_previous_success_only_for_affected_source(self):
        bad = self.raw("bad", "# Bad\nB\n")
        good = self.raw("good", "# Good\nA\n")
        self.assertEqual(self.graph.start([bad], autonomous=True).status, "certified")
        self.broken = True
        run = self.graph.start([bad, good], autonomous=True)
        self.assertEqual(len(run.quarantined_targets), 1)
        self.assertEqual(run.status, "certified")
        self.assertEqual(self.statuses(), {bad: "needs_review", good: "certified"})
        self.assertEqual(_build_raw_source_board(self.app)["summary"],
                         {"total": 2, "certified": 1, "needsAttention": 1, "progressPct": 50})
        self.assertEqual(self.raw_issues(), {bad: "source_needs_review"})
        self.broken = False
        self.calls.clear()
        retried = self.graph.start([bad, good], autonomous=True, incremental=True)
        self.assertEqual(retried.skipped_sources, [good])
        self.assertEqual(retried.written_targets, ["wiki/concepts/bad.md"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.statuses(), {bad: "certified", good: "certified"})

    def test_partial_quarantine_requires_retry_even_with_projected_units(self):
        self.graph.max_unit_bytes = 64
        mixed = self.raw("mixed", "# Good\n" + "A" * 50 + "\n\n# Bad\nB\n")
        self.broken = True
        run = self.graph.start([mixed], autonomous=True)
        self.assertEqual(run.status, "certified")
        self.assertEqual(run.coverage_receipts[0]["projectedUnits"], 1)
        self.assertEqual(len(run.quarantined_targets), 1)
        self.assertEqual(self.statuses(), {mixed: "needs_review"})
        self.broken = False
        retried = self.graph.start([mixed], incremental=True, autonomous=True)
        self.assertEqual(retried.skipped_sources, [])
        self.assertIn("wiki/concepts/bad.md", retried.written_targets)
        self.assertEqual(self.statuses(), {mixed: "certified"})

    def test_deliberate_omission_without_target_is_complete(self):
        omitted = self.raw("omit", "# Omit\nKnown duplicate.\n")
        run = self.graph.start([omitted], autonomous=True)
        self.assertEqual(run.status, "certified")
        self.assertEqual(run.coverage_receipts[0]["omittedUnits"], 1)
        self.assertEqual(self.statuses(), {omitted: "certified"})
        self.assertEqual(self.graph.start([omitted], incremental=True).skipped_sources, [omitted])

    def test_reverted_source_does_not_skip_based_on_an_older_hash(self):
        good = self.raw("good", "# Good\nInitial\n")
        self.assertEqual(self.graph.start([good], autonomous=True).status, "certified")
        self.raw("good", "# Good\nRevised\n")
        self.assertEqual(self.graph.start([good], autonomous=True).status, "certified")
        self.raw("good", "# Good\nInitial\n")
        self.assertEqual(self.statuses(), {good: "changed"})
        self.assertEqual(self.raw_issues(), {good: "stale_source"})
        self.assertEqual(self.graph.start([good], incremental=True, autonomous=True).skipped_sources, [])

    def test_symlink_target_cannot_satisfy_a_projection(self):
        good = self.raw("good", "# Good\nA\n")
        self.assertEqual(self.graph.start([good], autonomous=True).status, "certified")
        target = self.root / "wiki/concepts/good.md"
        target.unlink()
        try:
            target.symlink_to(self.root / good)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertEqual(self.statuses(), {good: "needs_review"})
        self.assertEqual(self.graph._previously_certified_source_hashes([good]), {})

    def test_old_receipt_survives_more_than_200_new_runs_but_not_target_deletion(self):
        good = self.raw("good", "# Good\nA\n")
        run = self.graph.start([good], autonomous=True)
        self.assertEqual(run.status, "certified")
        for i in range(201):
            self.app.store.save_graph_run(run_id=f"other{i}", graph_id="wiki_ingest", status="failed",
                                          state_record={"source_hashes": {"raw/other.md": str(i)}})
        self.assertEqual(self.statuses(), {good: "certified"})
        self.assertEqual(self.raw_issues(), {})
        self.assertEqual(self.graph.start([good], incremental=True).skipped_sources, [good])
        (self.root / "wiki/concepts/good.md").unlink()
        self.assertEqual(self.statuses(), {good: "needs_review"})
        self.assertEqual(self.raw_issues(), {good: "source_needs_review"})
        self.assertEqual(self.graph.start([good], incremental=True).written_targets, ["wiki/concepts/good.md"])
        self.assertEqual(self.statuses(), {good: "certified"})
