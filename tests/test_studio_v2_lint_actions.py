"""Follow a real health report to the source board without writing to the wiki."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from studio.api.server import StudioServerApp, _build_raw_source_board
from studio.core.gates import file_digest
from studio.core.llm import CallableLLMClient
from studio.graphs.lint_graph import WikiLintGraph


class LintActionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=CallableLLMClient(
            lambda _: json.dumps({"action": "project", "target_path": "wiki/page.md", "markdown": "# Page\nText."}),
        ))
        self.addCleanup(self.app.close)

    def actions(self, issues, *, mode="wiki", sources=None):
        if not shutil.which("node"):
            self.skipTest("Node.js is required for the Studio UI")
        if sources is None:
            sources = _build_raw_source_board(self.app)["sources"]
        script = """
            import { readFileSync } from "node:fs";
            import { lintAction, lintSelection } from "./studio/web/lint_actions.js";
            const { issues, mode, sources } = JSON.parse(readFileSync(0, "utf8"));
            console.log(JSON.stringify({
              rows: issues.map(issue => lintAction(issue, mode)),
              selection: lintSelection(issues, sources, mode),
            }));
        """
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script], cwd=Path(__file__).resolve().parents[1],
            input=json.dumps({"issues": issues, "mode": mode, "sources": sources}),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_board_matches_report_and_excludes_changed_or_blocked_files(self):
        stale = self.root / "raw/stale.txt"
        stale.write_text("First version.", encoding="utf-8")
        graph = self.app.create_ingest_graph()
        self.addCleanup(graph.close)
        self.assertEqual(graph.start(["raw/stale.txt"], autonomous=True).status, "certified")
        stale.write_text("Revised.", encoding="utf-8")
        retry = self.root / "raw/retry.md"
        retry.write_text("Retry.", encoding="utf-8")
        self.app.store.save_graph_run(
            run_id="test_failed", graph_id="wiki_ingest", status="failed",
            state_record={"source_hashes": {"raw/retry.md": file_digest(retry)}},
        )
        for name in ("새 자료.md", "changed.txt", "removed.txt", "original.pdf", "table.csv"):
            (self.root / "raw" / name).write_bytes(b"Source")
        report = WikiLintGraph(self.root, self.app.store).run().to_record()
        issues = report["issues"]
        by_path = {i["path"]: i for i in issues}
        for path, code in (("raw/stale.txt", "stale_source"), ("raw/retry.md", "source_needs_review"),
                           ("raw/새 자료.md", "unprocessed_source")):
            self.assertEqual(by_path[path]["code"], code)
            self.assertEqual(by_path[path]["sourceSha256"], file_digest(self.root / path))
        for path in ("raw/original.pdf", "raw/table.csv"):
            self.assertEqual(by_path[path]["code"], "extraction_required")
            self.assertNotIn("sourceSha256", by_path[path])

        (self.root / "raw/changed.txt").write_text("Edited after lint.", encoding="utf-8")
        (self.root / "raw/removed.txt").unlink()
        (self.root / "raw/added-later.md").write_text("New.", encoding="utf-8")
        result = self.actions(issues)
        self.assertEqual(result["selection"], {"paths": ["raw/retry.md", "raw/stale.txt", "raw/새 자료.md"],
                                                "skipped": 4})
        single = self.actions([by_path["raw/새 자료.md"]])
        self.assertEqual(single["selection"], {"paths": ["raw/새 자료.md"], "skipped": 0})
        self.assertEqual(single["rows"][0]["kind"], "ingest")

    def test_stale_status_legacy_report_and_unsafe_paths_are_not_selected(self):
        digest = "sha256:" + "a" * 64
        names = ["ok.md", "legacy.md", "certified.md", "blocked.md", "empty.md", "../escape.md",
                 "nested/../../outside.md", ".hidden.md", "nested\\file.md", "invalid.pdf"]
        issues = [{"code": "unprocessed_source", "path": f"raw/{name}", "sourceSha256": digest} for name in names]
        sources = [{"path": i["path"], "sha256": digest, "status": "new", "size": 8} for i in issues]
        del issues[1]["sourceSha256"]
        sources[2]["status"] = "certified"
        issues[3]["code"] = "source_needs_review"
        sources[3].update(status="needs_review", extractionIssues=["ORIGINAL_CHANGED"])
        sources[4]["size"] = 0
        result = self.actions([*issues, issues[0]], sources=sources)
        self.assertEqual(result["selection"], {"paths": ["raw/ok.md"], "skipped": len(names) - 1})
        self.assertEqual(result["rows"][1]["kind"], "review")
        project = self.actions(issues[:1], mode="project", sources=sources)
        self.assertEqual(project["rows"][0]["kind"], "manual")
        self.assertEqual(project["selection"]["paths"], [])

    def test_page_fixes_open_the_referrer_or_known_index_only(self):
        path = "wiki/page.md"
        issues = [{"path": path, "target": "../../outside.md", "code": code}
                  for code in ("missing_h1", "broken_link", "broken_wikilink", "orphan_page", "unindexed_page")]
        issues += [
            {"path": path, "code": "unindexed_page", "target": "wiki/_meta/index.md"},
            {"path": "wiki/index.md", "code": "missing_index"},
            {"path": "raw/notes.csv.extracted.md", "code": "extraction_incomplete"},
            {"path": "raw/gone.md", "code": "source_unavailable"},
        ]
        result = self.actions(issues)
        rows = result["rows"]
        self.assertTrue(all(row["hint"] for row in rows))
        self.assertEqual([r["kind"] for r in rows], ["document"] * 6 + ["manual", "review", "review"])
        self.assertEqual([r["path"] for r in rows[:7]], [path] * 5 + ["wiki/_meta/index.md", ""])
        self.assertEqual(result["selection"], {"paths": [], "skipped": 2})
