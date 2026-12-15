"""Source-impact comparison uses saved pointers, including historical partial/failed retries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.extractors import extract_to_markdown
from studio.core.impact import source_impact
from studio.core.llm import CallableLLMClient
from studio.core.store import StudioStore
from studio.graphs.ingest_graph import WikiIngestGraph


class TestSourceImpact(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.path = "raw/plan.md"
        self.source = self.root / self.path
        self.limit = 64
        self.store = StudioStore(None, workspace_root=self.root)
        self.addCleanup(self.store.close)

    def compare(self, content):
        self.source.write_text(content, encoding="utf-8")
        return source_impact(self.root, self.store, self.path, max_unit_bytes=self.limit)

    def baseline(self, content):
        self.source.write_text(content, encoding="utf-8")

        def reply(req):
            text = req.messages[-1].content
            title = next(k for k in ("First", "Second", "Third") if k in text.split("--- UNIT CONTENT ---")[-1])
            return json.dumps({
                "action": "project", "target_path": f"wiki/{title}.md", "markdown": f"# {title}\n",
            })

        graph = WikiIngestGraph(self.root, CallableLLMClient(reply), self.store, max_unit_bytes=self.limit)
        self.addCleanup(graph.close)
        run = graph.start([self.path], autonomous=True)
        self.assertEqual(run.status, "certified", run.gate_errors)
        return run

    def test_new_unchanged_and_changed_sections_report_no_bodies_or_writes(self):
        first = "# 계획\nFirst old text for the launch plan\n"
        text = first + "# 검토\nSecond secret for the review\n# 결과\nThird secret for the results\n"
        self.assertEqual(self.compare(text)["status"], "no_baseline")
        baseline = self.baseline(text)
        same = self.compare(text)
        self.assertEqual(same["status"], "compared")
        self.assertFalse(same["contentChanged"])
        self.assertEqual(same["sections"], [])
        # An insertion shifts the IDs of unchanged sections.
        report = self.compare("# 신규\nNew note announcing the meeting\n" + first + "# 검토\nChanged private amount\n")
        self.assertEqual(report["baselineRunId"], baseline.run_id)
        self.assertEqual((report["added"], report["changed"], report["deleted"]), (1, 1, 1))
        self.assertEqual(report["affectedTargets"], ["wiki/Second.md", "wiki/Third.md"])
        self.assertEqual([s["heading"] for s in report["sections"]], ["신규", "검토", "결과"])
        self.assertNotIn("secret", str(report))
        self.assertNotIn("private", str(report))
        self.assertEqual(len(self.store.list_graph_runs()), 1)

    def test_duplicate_heading_pairing_and_ignoring_failed_or_quarantined_baselines(self):
        baseline = self.baseline("# 동일\nFirst item in the draft report\n# 동일\nSecond item in the draft report\n")
        # Keep the original receipt for comparison even if the new page has disappeared.
        (self.root / "wiki/First.md").unlink()
        state = baseline.to_record()
        state["quarantined_targets"] = [{"unitIds": [state["planned_units"][0]["unitId"]]}]
        self.store.save_graph_run(run_id="quarantined", graph_id="wiki_ingest", status="certified", state_record=state)
        self.store.save_graph_run(run_id="failed", graph_id="wiki_ingest", status="failed", state_record=state)
        report = self.compare("# 동일\nSecond item in the draft report\n# 동일\nFirst revised item in the report\n")
        self.assertEqual(report["baselineRunId"], baseline.run_id)
        self.assertEqual(report["affectedTargets"], ["wiki/First.md"])
        self.assertEqual(report["changed"], 1)

    def test_large_result_preserves_totals_without_unbounded_list(self):
        self.baseline("# Start\nFirst\n")
        report = self.compare("".join(f"# Section {n}\nBody of the numbered section\n" for n in range(150)))
        self.assertTrue(report["truncated"])
        self.assertEqual(report["added"], 150)
        self.assertEqual(len(report["sections"]), 80)
        self.assertEqual(report["affectedTargets"], ["wiki/First.md"])

    def test_long_section_groups_all_split_parts_as_one_change(self):
        self.limit = 65536
        text = "# Long\n" + "First item\n" * 6500
        baseline = self.baseline(text)
        self.assertEqual(len(baseline.planned_units), 2)
        report = self.compare(text + "New amount\n")
        self.assertEqual(report["sections"], [{"kind": "changed", "heading": "Long",
                                               "targets": ["wiki/First.md"]}])

    def test_http_impact_and_mode_boundary(self):
        self.limit = 65536
        text = "# Intro\nFirst\n## Notes\n" + "Notes\n" * 4000
        baseline = self.baseline(text)
        self.assertEqual(len(baseline.planned_units), 1)
        self.source.write_text(text + "Revised\n", encoding="utf-8")
        for mode in ("wiki", "project"):
            with self.subTest(mode=mode):
                app = StudioServerApp(workspace_root=self.root, store=self.store, mode=mode,
                                      llm=CallableLLMClient(lambda _: self.fail("Unexpected LLM call")))
                self.addCleanup(app.close)
                server = self.enterContext(create_server(app))
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                self.addCleanup(thread.join)
                self.addCleanup(server.shutdown)
                base = f"http://127.0.0.1:{server.server_port}/api/v2/ingest/impact?"
                if mode == "wiki":
                    with urlopen(base + urlencode({"path": self.path}), timeout=5) as response:
                        report = json.load(response)
                    self.assertEqual((report["changed"], report["added"], report["affectedTargets"]),
                                         (1, 0, ["wiki/First.md"]))
                with self.assertRaises(HTTPError) as error:
                    path = self.path if mode == "project" else "raw/../wiki/First.md"
                    urlopen(base + urlencode({"path": path}), timeout=5)
                with error.exception as response:
                    self.assertEqual(response.code, 403 if mode == "project" else 400)

    def test_untrusted_paths_and_stale_extractions_are_rejected(self):
        self.source.write_text("# Test\n")
        (self.root / "raw/link.md").symlink_to(self.source)
        for relative in ("wiki/plan.md", "raw/../wiki/plan.md", "raw/link.md", str(self.source), "raw/.hidden.md"):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                source_impact(self.root, self.store, relative)
        original = self.root / "raw/data.csv"
        original.write_bytes(b"item,price\nOrange,100\n")
        result = extract_to_markdown(original, "raw/data.csv")
        path = "raw/data.csv.extracted.md"
        (self.root / path).write_bytes(result["markdown"].encode())
        original.unlink()
        report = source_impact(self.root, self.store, path)
        self.assertEqual(report["status"], "unavailable")
        self.assertIn("MISSING_ORIGINAL", report["reason"])
