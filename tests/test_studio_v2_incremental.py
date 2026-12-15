"""Selective reuse must preserve coverage and never edit a removed or externally changed page."""
import json
from pathlib import Path
import tempfile
import unittest

from studio.api.server import StudioServerApp, _build_raw_source_board
from studio.core.llm import CallableLLMClient


class IncrementalDraftsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.raw = self.root / "raw/notice.md"
        self.first_section = "# A\n" + "First " * 9 + "\n"
        self.raw.write_text(self.first_section + "# B\nSecond\n")
        self.prompts = {}
        self.calls = []
        self.same_page = False

        def reply(request):
            if "merge worker" in request.messages[0].content:
                return "{}"
            text = request.messages[-1].content.split("--- UNIT CONTENT ---\n")[-1].split("--- END UNIT ---")[0]
            key = text.splitlines()[0][2:]
            self.calls.append(key)
            self.prompts[key] = request.messages[-1].content
            target = "A" if self.same_page else key
            return json.dumps(dict(action="project", target_path=f"wiki/{target}.md", markdown=text))

        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(reply))
        self.addCleanup(self.app.close)
        self.graph = self.app.create_ingest_graph()
        self.graph.max_unit_bytes = 64

    def ingest(self, review=False):
        self.calls.clear()
        self.prompts.clear()
        run = self.graph.start(["raw/notice.md"], incremental=True, require_review=review)
        self.assertEqual(run.status, "interrupted" if review else "certified", run.gate_errors)
        return run

    def test_changes_reuse_only_unchanged_page_and_keep_complete_mapping(self):
        first = self.ingest()
        a = self.root / "wiki/A.md"
        before = a.stat().st_ino, a.read_bytes()
        self.raw.write_text(self.first_section + "# B\nSecond updated\n")
        result = self.ingest()
        self.assertEqual(self.calls, ["B"])
        self.assertEqual((a.stat().st_ino, a.read_bytes()), before)
        self.assertEqual(result.written_targets, ["wiki/B.md"])
        self.assertEqual(result.unit_mappings[0]["reusedFromRunId"], first.run_id)
        receipt = result.coverage_receipts[0]
        self.assertEqual((receipt["reusedUnits"], receipt["projectedUnits"], receipt["totalUnits"]), (1, 2, 2))
        self.assertEqual(self.ingest().skipped_sources, ["raw/notice.md"])
        self.assertEqual(self.calls, [])

    def test_user_edit_invalidates_prior_result(self):
        self.ingest()
        (self.root / "wiki/A.md").write_text("# A\nHuman change\n")
        self.assertEqual(_build_raw_source_board(self.app)["summary"]["certified"], 0)
        self.assertEqual(self.ingest().coverage_receipts[0]["reusedUnits"], 0)
        self.assertIn("A", self.calls)

    def test_external_edit_during_review_blocks_reuse_and_writes(self):
        self.ingest()
        self.raw.write_text(self.first_section + "# B\nChanged\n")
        paused = self.ingest(review=True)
        self.assertEqual(self.calls, ["B"])
        a, b = self.root / "wiki/A.md", self.root / "wiki/B.md"
        before = b.read_bytes()
        a.write_text("# A\nEdited\n")
        result = self.graph.resume(paused.run_id, decision="approve")
        self.assertEqual(result.status, "failed")
        self.assertEqual(a.read_text(), "# A\nEdited\n")
        self.assertEqual(b.read_bytes(), before)

    def test_deleted_section_warns_without_removing_its_page(self):
        self.ingest()
        self.raw.write_text(self.first_section)
        result = self.ingest()
        self.assertTrue(any(w.startswith("removed_sections:") for w in result.warnings))
        self.assertEqual(self.calls, [])
        self.assertTrue((self.root / "wiki/B.md").exists())

    def test_new_draft_collision_redrafts_both_units(self):
        self.ingest()
        self.same_page = True
        self.raw.write_text(self.first_section + "# B\nChanged\n")
        result = self.ingest(review=True)
        self.assertCountEqual(self.calls, ["A", "B"])
        for index, key in enumerate(("A", "B"), 1):
            self.assertIn(f"Document Position: chunk {index}/2", self.prompts[key])
            self.assertIn("Document Outline:\nA\nB\n", self.prompts[key])
        self.assertFalse(any(m.get("reusedFromRunId") for m in result.unit_mappings))
