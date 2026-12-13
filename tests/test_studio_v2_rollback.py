"""Regression coverage for failed Studio v2 publication under the writer lease."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from studio.core.llm import CallableLLMClient
from studio.core.store import StudioStore
from studio.graphs import ingest_graph
from studio.graphs.ingest_graph import WikiIngestGraph


class IngestRollbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki/_meta").mkdir(parents=True)
        self.before = b"# Original\r\n\r\nHand edited.\r\n"
        self.existing = self.root / "wiki/bad.md"
        self.existing.write_bytes(self.before)
        self.new = self.root / "wiki/good.md"
        for name in ("bad", "good"):
            (self.root / f"raw/{name}.md").write_text(f"# {name}\n", encoding="utf-8")
        self.store = StudioStore(self.root / "state/studio.db")
        self.addCleanup(self.store.close)
        self.repair = lambda: {}
        self.graph = WikiIngestGraph(self.root, CallableLLMClient(self.reply), self.store, max_retries=1)
        self.addCleanup(self.graph.close)

    def reply(self, request):
        system = request.messages[0].content
        if "repair worker" in system:
            return json.dumps(self.repair())
        if "semantic merge worker" in system:
            return "{}"  # retain the original plus draft, including the broken link
        bad = "Source: raw/bad.md" in request.messages[-1].content
        return json.dumps({
            "action": "project",
            "target_path": "wiki/bad.md" if bad else "wiki/good.md",
            "markdown": "# Broken\n\n[missing](./absent.md)" if bad else "# Good\n\nFact.",
        })

    def assert_rolled_back(self, state):
        self.assertEqual(state.status, "failed")
        self.assertEqual(self.existing.read_bytes(), self.before)
        self.assertFalse(self.new.exists())
        self.assertEqual(state.written_targets, [])
        self.assertEqual(state.coverage_receipts, [])
        self.assertEqual(state.meta_updates, [])
        self.assertEqual(state.corpus_fingerprint, "")
        saved = self.store.get_graph_run(state.run_id)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["state"]["written_targets"], [])
        self.assertFalse((self.root / f"state/studio_ingest/{state.run_id}/receipt.json").exists())

    def test_unrecoverable_single_target_restores_original_bytes(self):
        state = self.graph.start(["raw/bad.md"], autonomous=True)
        self.assertTrue(any("broken_markdown_link" in error for error in state.gate_errors))
        self.assert_rolled_back(state)

    def test_failed_batch_rolls_back_existing_and_new_pages_after_repair(self):
        self.repair = lambda: {"files": {"wiki/bad.md": "# Repair\n\n[broken](absent.md)"}}
        state = self.graph.start(["raw/bad.md", "raw/good.md"], autonomous=False)
        self.assertEqual(state.repair_attempts, 1)
        self.assert_rolled_back(state)

    def test_provider_error_during_repair_is_rolled_back_without_leaking_details(self):
        def crash():
            raise RuntimeError("provider secret")

        self.repair = crash
        state = self.graph.start(["raw/bad.md", "raw/good.md"], autonomous=True)
        self.assert_rolled_back(state)
        self.assertIn("apply_failed:", str(state.gate_errors))
        self.assertNotIn("provider secret", str(state.gate_errors))

    def test_receipt_write_failure_restores_all_metadata(self):
        index = self.root / "wiki/_meta/index.md"
        index.write_bytes(self.before)
        real_write = ingest_graph._atomic_write_text

        def fail_receipt(path, text):
            if path.name == "receipt.json":
                raise OSError("disk full")
            real_write(path, text)

        with patch.object(ingest_graph, "_atomic_write_text", side_effect=fail_receipt):
            state = self.graph.start(["raw/good.md"])
        self.assert_rolled_back(state)
        self.assertEqual(index.read_bytes(), self.before)
        self.assertEqual(list((self.root / "wiki/_meta").rglob("*.md")), [index])

    def test_source_change_during_repair_invalidates_whole_batch(self):
        def change_source():
            (self.root / "raw/bad.md").write_bytes(b"# Revised source\n")
            return {"files": {"wiki/bad.md": "# Repaired"}}

        self.repair = change_source
        state = self.graph.start(["raw/bad.md", "raw/good.md"], autonomous=True)
        self.assert_rolled_back(state)
        self.assertTrue(any(error.startswith("stale_source:") for error in state.gate_errors))
        self.assertEqual((self.root / "raw/bad.md").read_bytes(), b"# Revised source\n")

    def test_rollback_preserves_external_changes_and_reports_conflict(self):
        def edit():
            self.existing.write_bytes(b"# External\n")
            return {}

        self.repair = edit
        state = self.graph.start(["raw/bad.md", "raw/good.md"], autonomous=False)
        self.assertEqual(state.status, "failed")
        self.assertEqual(self.existing.read_bytes(), b"# External\n")
        self.assertFalse(self.new.exists())
        self.assertTrue(any("rollback_failed: wiki/bad.md" in error for error in state.gate_errors))

    def test_repair_only_writes_planned_targets(self):
        self.repair = lambda: {"files": {"wiki/bad.md": "# Repaired", "wiki/unrelated.md": "# Other"}}
        state = self.graph.start(["raw/bad.md"])
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.written_targets, ["wiki/bad.md"])
        self.assertFalse((self.root / "wiki/unrelated.md").exists())


if __name__ == "__main__":
    unittest.main()
