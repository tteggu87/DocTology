"""Tests for the standalone llm-wiki-query skill CLI and 40-query benchmark harness."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WIKI_QUERY_CLI = ROOT / ".agents" / "skills" / "llm-wiki-query" / "scripts" / "wiki_query.py"
BENCH_SCRIPT = ROOT / "scripts" / "bench_wiki_query.py"


class TestWikiQuerySkill(unittest.TestCase):
    def _run_cli(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, str(WIKI_QUERY_CLI), *args],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_status_ask_neighbors_path_and_evidence_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            (vault / "raw").mkdir()
            (vault / "wiki" / "alpha.md").write_text(
                "# 알파 엔진\n\n알파는 [[bridge]]와 연결됩니다.\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "bridge.md").write_text(
                "# 브릿지 허브\n\n알파와 베타를 잇는 공통 규약입니다.\n",
                encoding="utf-8",
            )
            (vault / "wiki" / "beta.md").write_text(
                "# 베타 엔진\n\n베타도 [[bridge]]를 참조합니다.\n",
                encoding="utf-8",
            )

            status = self._run_cli("status", "--repo-root", str(vault), "--json")
            self.assertEqual(status["inventoryDocs"], 3)
            self.assertIn("onnx", status)
            self.assertFalse((vault / "state").exists())  # Strict Read-Only: must not create state/

            ask = self._run_cli("ask", "--repo-root", str(vault), "--query", "알파 엔진과 베타 엔진 비교", "--json")
            paths = [c["path"] for c in ask["candidates"]]
            self.assertIn("wiki/alpha.md", paths)
            self.assertIn("wiki/beta.md", paths)
            self.assertTrue(ask["receipts"])
            first_receipt = ask["receipts"][0]

            nbr = self._run_cli("neighbors", "--repo-root", str(vault), "--path", "wiki/bridge.md", "--json")
            self.assertEqual(set(nbr["inbound"]), {"wiki/alpha.md", "wiki/beta.md"})

            path_res = self._run_cli(
                "path",
                "--repo-root",
                str(vault),
                "--from-path",
                "wiki/alpha.md",
                "--to-path",
                "wiki/beta.md",
                "--json",
            )
            self.assertTrue(path_res["found"])
            self.assertEqual(path_res["hops"], 2)
            self.assertEqual(path_res["path"], ["wiki/alpha.md", "wiki/bridge.md", "wiki/beta.md"])

            ev = self._run_cli(
                "evidence",
                "--repo-root",
                str(vault),
                "--paths",
                first_receipt["path"],
                "--verify-sha",
                first_receipt["sha256"],
                "--json",
            )
            self.assertTrue(ev["receipts"][0]["shaMatch"])
            self.assertFalse((vault / "state").exists())

    def test_golden_benchmark_promotion_gates(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BENCH_SCRIPT), "--json"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["totalQueries"], 40)
        sleek = summary["profiles"]["sleek_v3_scr_lite"]
        pure = summary["profiles"]["pure_vector"]
        self.assertGreaterEqual(sleek["top1"], pure["top1"])
        self.assertGreaterEqual(sleek["recallAtK"], 0.95)
        self.assertGreaterEqual(sleek["allEntityRecall"], 0.95)
        self.assertLess(sleek["p95Ms"], 20.0)


if __name__ == "__main__":
    unittest.main()
