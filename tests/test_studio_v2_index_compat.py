"""Studio discovery must consume the same indexes the vault tools produce."""
from contextlib import closing
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from runtime.wiki_dashboard_index import StudioIndex
from studio.core.onnx_config import save_onnx_config
from studio.core.retrieval import MAX_FILE_BYTES, UnifiedRetrieval, WikiBootstrapBinding


class IndexCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.mod = WikiBootstrapBinding._load_module(self.root)
        self.scripts = Path(self.mod.__file__).parent
        schema = runpy.run_path(str(self.scripts / "bootstrap_llm_wiki.py"))["sqlite_operational_schema_sql"]()
        self.write("templates/llm-wiki-three-layer/sqlite_operational.schema.sql", schema)
        (self.root / "state").mkdir()
        self.retrieval = UnifiedRetrieval(self.root)

    def write(self, name, content):
        file = self.root / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(content, encoding="utf-8")
        return file

    def test_generated_wiki_body_match_after_scan_budget_in_large_index(self):
        for i in range(400):
            self.write(f"wiki/concepts/{i:03d}.md", f"# Topic {i}\n" + "ordinary " * 380)
        target = self.write("wiki/concepts/400.md", "# Final\nraremark")
        _, _, db = self.mod.indexer.rebuild(self.root, 65536)
        self.assertGreater(db.stat().st_size, MAX_FILE_BYTES)
        result = self.retrieval.search("raremark")
        self.assertTrue(result.metadata["scanLimited"])
        self.assertEqual([(c.path, c.source) for c in result.candidates],
                         [("wiki/concepts/400.md", "vault_wiki_fts")])
        self.assertEqual(result.warnings, [])
        self.assertTrue(self.retrieval.get_retrieval_status()["sqlite"]["fts"])
        target.write_text("# Changed\n", encoding="utf-8")
        self.assertEqual(self.retrieval.get_retrieval_status()["sqlite"]["state"], "stale")
        self.assertEqual(self.retrieval.search("raremark", max_scan_files=1).candidates, [])

    def test_generated_raw_short_korean_body_match_and_freshness(self):
        self.write("raw/a.md", "# Other\nignored")
        target = self.write("raw/z.md", "# Source\n배치 처리")
        raw = runpy.run_path(str(self.scripts / "raw_retrieval.py"))
        raw["rebuild"](self.root, self.root / "state/raw_index.sqlite", 65536)
        result = self.retrieval.search("배치", scope="raw", max_scan_files=1)
        self.assertEqual(result.warnings, [])
        self.assertEqual([(c.path, c.source) for c in result.candidates], [("raw/z.md", "vault_raw_fts")])
        status = self.retrieval.get_retrieval_status()["sqlite"]
        self.assertTrue(status["fts"])
        self.assertEqual(next(i for i in status["indexes"] if i["name"] == "raw_index")["rows"], 2)
        target.unlink()
        self.assertEqual(self.retrieval.get_retrieval_status()["sqlite"]["state"], "stale")

    def test_unsupported_schema_does_not_report_current_and_keeps_scan(self):
        self.write("wiki/a.md", "# Title\nraremark")
        with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as conn:
            conn.execute("CREATE TABLE chunk_fts(path TEXT, content TEXT)")
        status = self.retrieval.get_retrieval_status()["sqlite"]
        self.assertEqual(status["state"], "unsupported")
        self.assertFalse(status["fts"])
        self.assertEqual(self.retrieval.search("raremark").candidates[0].source, "lexical_scan")

    def test_trigram_short_query_admits_late_body_and_preserves_stamp_check(self):
        self.write("wiki/a.md", "# Other")
        target = self.write("wiki/b.md", "# Title\n배치 처리")
        StudioIndex(self.root).ensure(self.retrieval.inventory())
        result = self.retrieval.search("배치", max_scan_files=1)
        self.assertEqual([c.path for c in result.candidates], ["wiki/b.md"])
        target.write_text("# Updated", encoding="utf-8")
        self.assertEqual(self.retrieval.get_retrieval_status()["sqlite"]["state"], "stale")

    def test_windows_document_stamps_are_compatible_and_detect_restored_mtime(self):
        from runtime import wiki_dashboard_index
        from studio.core import retrieval

        self.enterContext(patch.object(retrieval, "_WINDOWS", True))
        self.enterContext(patch.object(self.mod, "_WINDOWS", True))
        self.enterContext(patch.object(wiki_dashboard_index, "_WINDOWS", True))
        wiki = self.write("wiki/concepts/entry.md", "# alpha")
        raw = self.write("raw/note.md", "# alpha")
        self.mod.indexer.rebuild(self.root, 65536)
        raw_helper = runpy.run_path(str(self.scripts / "raw_retrieval.py"))
        raw_helper["rebuild"](self.root, self.root / "state/raw_index.sqlite", 65536)
        index = StudioIndex(self.root)
        index.ensure(self.retrieval.inventory())

        def states():
            return {row["name"]: row["state"] for row in self.retrieval.get_retrieval_status()["sqlite"]["indexes"]}

        self.assertEqual(states(), dict(studio_search="current", wiki_index="current", raw_index="current"))
        # Emulate a Windows filesystem where all recorded stat fields stay identical.
        old = {path: path.stat() for path in (wiki, raw)}
        for path, stat in old.items():
            with path.open("r+b") as handle:
                handle.write(b"# bravo")
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        original_stat = Path.stat

        def frozen_stat(path, *args, **kwargs):
            if path in old:
                return old[path]
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", frozen_stat):
            self.assertEqual(states(), dict(studio_search="stale", wiki_index="stale", raw_index="stale"))
            self.assertIn("corpus_fingerprint", self.mod.lightweight_health(self.root)["stale_reasons"])
        self.mod.indexer.rebuild(self.root, 65536)
        raw_helper["rebuild"](self.root, self.root / "state/raw_index.sqlite", 65536, exact=True)
        index.ensure(self.retrieval.inventory())
        self.assertEqual(states(), dict(studio_search="current", wiki_index="current", raw_index="current"))

    def test_onnx_status_checks_active_identity_against_stored_cohort(self):
        self.write("wiki/concepts/topic.md", "# Topic\nbody")
        self.mod.indexer.rebuild(self.root, 65536)
        save_onnx_config(self.root, {
            "modelPath": str(self.write("model.onnx", "fake")),
            "tokenizerPath": str(self.write("tokenizer.json", "{}")),
        })
        provider = Mock(spec=["embed", "embed_query", "close", "model_identity",
                              "tokenizer_identity", "preprocessing_identity"],
                        model_identity="encoder", tokenizer_identity="vocab", preprocessing_identity="mean")
        provider.embed.side_effect = lambda texts: [[1., 0.] for _ in texts]
        with closing(self.mod.open_writable_index(self.root)) as db:
            self.mod.persist_embeddings(db, provider, "encoder", "vocab", "mean")
        with (patch.object(WikiBootstrapBinding, "_probe_packages", return_value={"allReady": True}),
              patch.object(self.mod, "provider_from_config", return_value=provider)):
            self.assertTrue(WikiBootstrapBinding.probe_onnx_status(self.root)["available"])
            for attr in ("model_identity", "tokenizer_identity", "preprocessing_identity"):
                with self.subTest(attr=attr), patch.object(provider, attr, "replacement"):
                    status = WikiBootstrapBinding.probe_onnx_status(self.root)
                    self.assertFalse(status["available"])
                    self.assertEqual(status["state"], "stale")
                    self.assertEqual(status["reason"], "onnx_vector_identity_mismatch")
            provider.embed_query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
