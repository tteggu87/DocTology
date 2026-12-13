"""Check the standalone model setup path without installing anything in a user vault."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.prepare_studio_index import prepare
from studio.core.onnx_config import _SCHEMA
from studio.core.retrieval import WikiBootstrapBinding


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.source = self.root / "wiki/article.md"
        self.source.write_text("# 유지\n", encoding="utf-8")
        self.cfg = {"modelPath": "test.onnx", "tokenizerPath": "tokenizer.json"}

    def test_setup_is_explicit_and_confined_to_schema_and_state(self):
        (self.root / "test.onnx").touch()
        (self.root / "tokenizer.json").write_text("{}")
        with patch("scripts.prepare_studio_index.rebuild_onnx_vectors", return_value={
            "status":"ready", "model":"test", "pages":1, "vectors":1, "chunks":1, "durationMs":30, "dimensions":4,
        }):
            self.assertEqual(prepare(self.root, self.cfg)["pages"], 1)
        self.assertTrue((self.root / _SCHEMA).is_file())
        self.assertEqual(self.source.read_text(), "# 유지\n")
        self.assertFalse((self.root / "scripts").exists())
        self.assertFalse((self.root / "AGENTS.md").exists())
        with self.assertRaisesRegex(ValueError, "already exist"):
            prepare(self.root, self.cfg)

    def test_missing_artifacts_or_symlinks_do_not_bootstrap(self):
        with self.assertRaisesRegex(ValueError, "Missing"):
            prepare(self.root, self.cfg)
        (self.root / "templates").symlink_to(self.root / "wiki", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlinked"):
            prepare(self.root, self.cfg)
        self.assertFalse((self.root / _SCHEMA).exists())

    def test_workspace_does_not_select_adapter_code(self):
        local = self.root / ".agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py"
        local.parent.mkdir(parents=True)
        local.touch()
        self.assertNotEqual(WikiBootstrapBinding._resolve_script(self.root), local)
