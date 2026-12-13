"""Studio must keep an extraction and its originating file valid through publication."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from studio.core import extractors
from studio.core.gates import file_digest, verify_ingest_gates
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph
from studio.core.store import StudioStore
from studio.graphs import ingest_graph
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph


class TestExtractionGuards(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.original = self.root / "raw/amounts.csv"
        self.original.write_bytes(b"id,total\n1,70\n")
        self.source = "raw/amounts.csv.extracted.md"
        self.companion = self.root / self.source
        self.store = StudioStore(self.root / "state/studio.db", workspace_root=self.root)
        self.addCleanup(self.store.close)
        self.calls = []
        self.broken = False
        self.graph = WikiIngestGraph(self.root, CallableLLMClient(self.reply), self.store, max_retries=2)
        self.addCleanup(self.graph.close)

    def extract(self):
        result = extractors.extract_to_markdown(self.original, "raw/amounts.csv")
        self.companion.write_bytes(result["markdown"].encode())
        self.assertEqual(extractors.extraction_issues(self.root, self.source), [])

    def reply(self, req):
        self.calls.append(req)
        system = req.messages[0].content
        if "repair worker" in system:
            self.original.write_bytes(b"id,total\n1,99\n")
            return json.dumps({"files": {"wiki/table.md": "# Fixed\n"}})
        if "semantic merge worker" in system:
            return "{}"
        body = "[broken](./missing.md)" if self.broken else "Total 70."
        return json.dumps({"action": "project", "target_path": "wiki/table.md", "markdown": "# Table\n" + body})

    def assert_blocked(self, state, issue):
        self.assertEqual(state.status, "failed")
        self.assertTrue(any(error.startswith("extraction_incomplete:") and issue in error
                            for error in state.gate_errors), state.gate_errors)
        self.assertEqual(state.written_targets, [])
        self.assertEqual(state.coverage_receipts, [])
        self.assertEqual(self.store.get_graph_run(state.run_id)["status"], "failed")
        self.assertFalse((self.root / "state/studio_ingest" / state.run_id / "receipt.json").exists())

    def test_truncated_legacy_csv_blocked_before_model_and_in_standalone_gate_and_lint(self):
        digest = hashlib.sha256(self.original.read_bytes()).hexdigest()
        self.companion.write_text(
            f"---\noriginal_source: raw/amounts.csv\noriginal_sha256: {digest}\nsource_format: csv\n---\n"
            "# Amounts\n\n[Table truncated after 500 rows.]\n", encoding="utf-8",
        )
        state = self.graph.start([self.source], autonomous=True, incremental=True)
        self.assert_blocked(state, "TRUNCATED_TABLE")
        self.assertFalse(self.calls)
        gate, _, _ = verify_ingest_gates(
            self.root, source_hashes={self.source: file_digest(self.companion)}, planned_units=[],
            unit_mappings=[], written_targets=[],
        )
        self.assertFalse(gate.passed)
        self.assertIn("TRUNCATED_TABLE", str(gate.errors))
        issues = [i for i in WikiLintGraph(self.root).run().issues if i.path.startswith("raw/")]
        self.assertEqual([(i.path, i.code, i.severity) for i in issues],
                         [(self.source, "extraction_incomplete", "error")])
        self.assertIn("TRUNCATED_TABLE", issues[0].detail)

    def test_original_cannot_bypass_extraction_checks(self):
        run = self.graph.start(["raw/amounts.csv"], autonomous=True)
        self.assertEqual(run.status, "failed")
        self.assertTrue(run.gate_errors[0].startswith("extraction_required:"))
        self.assertFalse(self.calls)

    def test_changed_original_excludes_stale_companion_from_chat_prompt(self):
        self.extract()
        self.original.write_bytes(b"id,total\n1,95\n")
        graph = WikiChatGraph(UnifiedRetrieval(self.root), CallableLLMClient(self.reply))
        result = list(graph.run_stream(query="amounts", conversation_id="test"))[-1][1]
        self.assertTrue(any("ORIGINAL_CHANGED" in w for w in result.warnings))
        self.assertFalse(result.read_receipts)
        self.assertFalse(self.calls)
        self.assertEqual(result.retrieval_usage["evidenceCheck"]["reason"], "no_excerpts")
        self.assertNotIn("70", result.draft_answer)

    def test_incomplete_or_unreadable_extraction_does_not_enter_drafting(self):
        self.extract()
        for code in ("PARTIAL_PARSE", "NEEDS_OCR", "OCR_LOW_CONF", "OCR_FAILED", "STALE_EXTRACTION"):
            with self.subTest(code=code), patch.object(extractors, "extraction_issues", return_value=[code]):
                self.assert_blocked(self.graph.start([self.source], autonomous=True), code)
        self.companion.write_bytes(self.companion.read_bytes() + b"extra\n")
        self.assert_blocked(self.graph.start([self.source]), "COMPANION_CHANGED")
        self.assertFalse(self.calls)

    def test_incremental_does_not_skip_changed_original_with_unchanged_markdown(self):
        self.extract()
        state = self.graph.start([self.source], autonomous=True)
        self.assertEqual(state.status, "certified", state.gate_errors)
        self.calls.clear()
        self.original.write_bytes(b"id,total\n1,80\n")
        rerun = self.graph.start([self.source], incremental=True)
        self.assert_blocked(rerun, "ORIGINAL_CHANGED")
        self.assertEqual(rerun.skipped_sources, [])
        self.assertFalse(self.calls)
        self.assertEqual(WikiLintGraph(self.root, self.store)._raw_source_issues()[0].code, "extraction_incomplete")

    def test_review_approval_rechecks_original_even_for_mixed_incremental_inputs(self):
        self.extract()
        self.assertEqual(self.graph.start([self.source], autonomous=True).status, "certified")
        (self.root / "raw/next.md").write_text("# More\n", encoding="utf-8")
        before = (self.root / "wiki/table.md").read_bytes()
        paused = self.graph.start([self.source, "raw/next.md"], incremental=True, require_review=True)
        self.assertEqual(paused.status, "interrupted")
        self.assertEqual(paused.skipped_sources, [self.source])
        self.original.unlink()
        self.assert_blocked(self.graph.resume(paused.run_id, decision="approve"), "MISSING_ORIGINAL")
        self.assertEqual((self.root / "wiki/table.md").read_bytes(), before)

    def test_original_change_in_repair_rolls_back_and_is_not_repaired_or_quarantined(self):
        self.extract()
        self.broken = True
        state = self.graph.start([self.source], autonomous=True)
        self.assert_blocked(state, "ORIGINAL_CHANGED")
        self.assertEqual(state.repair_attempts, 1)
        self.assertFalse(state.quarantined_targets)
        self.assertFalse((self.root / "wiki/table.md").exists())

    def test_original_change_during_meta_sync_rolls_back_entire_publication(self):
        self.extract()
        sync = ingest_graph.sync_wiki_meta

        def replace_after_sync(*args, **kwargs):
            result = sync(*args, **kwargs)
            self.original.write_bytes(b"id,total\n1,90\n")
            return result

        with patch.object(ingest_graph, "sync_wiki_meta", side_effect=replace_after_sync):
            state = self.graph.start([self.source])
        self.assert_blocked(state, "ORIGINAL_CHANGED")
        self.assertEqual(list((self.root / "wiki").rglob("*.md")), [])
