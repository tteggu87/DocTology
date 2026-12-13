"""Tests for the standalone llm-wiki-query skill CLI and 40-query benchmark harness."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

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

    def test_canonical_model_config_enables_status_and_semantic_retrieval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"WIKI_ONNX_MODEL": "", "WIKI_TOKENIZER": ""}
        ), patch.object(sys, "path", sys.path.copy()):
            root = Path(tmp).resolve()
            (root / "wiki").mkdir()
            (root / "wiki/title.md").write_text("# Title\nUnrelated literal terms.")
            (root / "state").mkdir()
            (root / "state/model.onnx").touch()
            (root / "state/tokenizer.json").touch()
            config = {"model_path": "state/model.onnx", "tokenizer_path": "state/tokenizer.json",
                      "query_prefix": "query: ", "document_prefix": "passage: "}
            (root / "state/retrieval_config.json").write_text(json.dumps(config))
            vault = runpy.run_path(str(WIKI_QUERY_CLI))["ReadOnlyVault"](root)
            binding = vault._load_bootstrap()
            self.assertIsNotNone(binding)
            health = {"state": "ready", "semantic_lane": "ready", "semantic_vectors": 1}
            matches = [{"path": "wiki/title.md", "semantic_score": .9}]
            with patch.object(binding, "lightweight_health", return_value=health), \
                    patch.object(binding, "open_current_index", return_value=sqlite3.connect(":memory:")), \
                    patch.object(binding, "semantic_candidates", return_value=matches) as semantic:
                info = vault.status()["onnx"]
                self.assertTrue(info["modelConfigured"] and info["modelPresent"])
                self.assertEqual(info["vectorsRows"], 1)
                result = vault.ask("다른 표현")
                self.assertTrue(result["metadata"]["onnxUsed"])
                self.assertEqual(result["receipts"][0]["path"], "wiki/title.md")
                resolved = semantic.call_args.args[2]
                self.assertEqual(resolved.model_path, root / "state/model.onnx")
                self.assertEqual(resolved.query_prefix, "query: ")
                self.assertEqual(resolved.document_prefix, "passage: ")
            self.assertFalse((root / "state/wiki_index.sqlite").exists())

    def test_large_index_status_keeps_markdown_budget_and_read_only_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            (root / "wiki").mkdir()
            (root / "wiki/oversized.md").write_bytes(b"x" * 2_000_001)
            index = root / "state/wiki_index.sqlite"
            db = sqlite3.connect(index)
            try:
                db.execute("CREATE TABLE documents (data BLOB)")
                db.execute("INSERT INTO documents VALUES (zeroblob(2100000))")
                db.commit()
            finally:
                db.close()
            before = index.stat().st_mtime_ns
            result = self._run_cli("status", "--repo-root", str(root), "--json")
            self.assertEqual(result["inventoryDocs"], 0)
            self.assertEqual(result["sqlite"]["state"], "current")
            self.assertEqual(result["sqlite"]["indexes"][1]["rows"], 1)
            self.assertEqual(index.stat().st_mtime_ns, before)

    def test_stem_lookup_is_built_once_per_scoped_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "path", sys.path.copy()):
            root = Path(tmp)
            for folder in ("wiki", "raw"):
                (root / folder).mkdir()
                (root / folder / "shared.md").write_text("# Shared")
            (root / "wiki/start.md").write_text("# Start\n[[shared]] [[unique]]")
            (root / "wiki/unique.md").write_text("# Unique")
            vault = runpy.run_path(str(WIKI_QUERY_CLI))["ReadOnlyVault"](root)
            with patch.object(vault, "_stem_index", wraps=vault._stem_index) as stems, \
                    patch.object(vault, "_load_bootstrap", return_value=None):
                outbound, _ = vault.build_graph()
                self.assertEqual(stems.call_count, 1)
                self.assertEqual(outbound["wiki/start.md"], ["wiki/unique.md"])
                vault.ask("start", scope="wiki")
                self.assertEqual(stems.call_count, 2)
                self.assertNotIn("raw/shared.md", stems.call_args.args[0])
                (root / "raw/shared.md").unlink()
                outbound, _ = vault.build_graph()
                self.assertEqual(stems.call_count, 3)
                self.assertEqual(outbound["wiki/start.md"], ["wiki/shared.md", "wiki/unique.md"])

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
