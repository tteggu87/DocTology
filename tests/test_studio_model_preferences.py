"""Workspace model profiles and explicit lexical-only mode."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio.core.eval_vectors import prepare_semantic
from studio.core.model_preferences import FILENAME, write_json
from studio.core.onnx_config import load_onnx_config_state, rebuild_onnx_vectors, save_onnx_config
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index
from studio.core.search_profiles import index_identity


class ModelPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.root = self.tmp / "문서 폴더"
        self.other = self.tmp / "other wiki"
        for root in (self.root, self.other):
            pages = root / "wiki/concepts"
            pages.mkdir(parents=True)
            (pages / "page.md").write_text("# Alpha\nBeta keyword", encoding="utf-8")
        self.models = self.tmp / "모델"
        self.models.mkdir()
        for name in ("a.onnx", "b.onnx", "tokenizer.json"):
            (self.models / name).write_text("{}")
        self.config = self.root / "state/retrieval_config.json"

    def params(self, name):
        return {"profileName": name, "modelPath": str(self.models / f"{name}.onnx"),
                "tokenizerPath": str(self.models / "tokenizer.json"), "batchSize": 7}

    def save(self, **payload):
        return save_onnx_config(self.root, payload)

    def test_isolation_save_only_switch_and_delete_keep_external_files(self):
        self.assertFalse(load_onnx_config_state(self.root)["configured"])
        self.save(**self.params("a"))
        original = self.config.read_bytes()
        identity = index_identity(self.root)
        saved = self.save(**self.params("b"), saveOnly=True, queryPrefix="질의: ")
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(index_identity(self.root), identity)
        self.assertEqual((saved["activeProfile"], len(saved["profiles"])), ("a", 2))
        self.assertEqual(load_onnx_config_state(self.other)["profiles"], [])
        with self.assertRaises(ValueError):
            self.save(**self.params("a"), saveOnly=True)
        saved = self.save(activateProfile="b")
        self.assertEqual((saved["queryPrefix"], saved["activeProfile"]), ("질의: ", "b"))
        self.assertNotIn("profileName", json.loads(self.config.read_text()))
        saved = self.save(deleteProfile="b")
        self.assertTrue(saved["configured"])
        self.assertIsNone(saved["activeProfile"])
        self.assertEqual(len(self.save(clear=True)["profiles"]), 1)
        self.assertFalse(self.config.exists())
        self.assertEqual(len(list(self.models.iterdir())), 3)
        self.assertEqual(self.save(activateProfile="a")["activeProfile"], "a")

    def test_invalid_or_missing_preset_cannot_replace_the_active_model(self):
        self.save(**self.params("a"))
        self.save(**self.params("b"), saveOnly=True)
        (self.models / "b.onnx").unlink()
        previous = self.config.read_bytes()
        for payload in ({"activateProfile": "b"}, {"activateProfile": "gone"}, {"disabled": 1},
                        {"clear": True, "activateProfile": "a"}, {"saveOnly": True},
                        {"deleteProfile": []}, {"disabled": "false"}, {"profileName": " "},
                        {"activateProfile": "x" * 65}, {"deleteProfile": "x\n"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.save(**payload)
        self.assertEqual(previous, self.config.read_bytes())

    def test_rollback_and_catalog_boundary(self):
        self.save(**self.params("a"))
        def fail_config(path, data):
            if path == self.config:
                raise OSError("simulated full disk")
            write_json(path, data)
        with patch("studio.core.onnx_config.write_json", side_effect=fail_config):
            with self.assertRaises(OSError):
                self.save(**self.params("b"))
        current = load_onnx_config_state(self.root)
        self.assertEqual([item["name"] for item in current["profiles"]], ["a"])
        self.assertEqual(current["activeProfile"], "a")
        catalog = self.config.with_name(FILENAME)
        catalog.unlink()
        catalog.symlink_to(self.config)
        with self.assertRaises(ValueError):
            self.save(**self.params("b"))
        self.assertEqual(WikiBootstrapBinding.probe_onnx_status(self.root)["state"], "disabled")

    def test_disabled_is_local_and_takes_precedence_over_environment_and_ingest(self):
        from studio.core.onnx_config import _ensure_schema
        _ensure_schema(self.root)
        self.save(**self.params("a"))
        before = self.config.read_bytes()
        identity = index_identity(self.root)
        self.save(disabled=True)
        mod = WikiBootstrapBinding._load_module(self.root)
        with patch.dict(os.environ, {"WIKI_ONNX_MODEL": str(self.models / "b.onnx")}), \
                patch.object(mod, "provider_from_config", side_effect=AssertionError("must not embed")):
            ret = UnifiedRetrieval(self.root)
            self.assertEqual(ret.get_retrieval_status()["onnx"]["state"], "disabled")
            self.assertEqual(ret.get_retrieval_status()["vectorCoverage"]["state"], "off")
            self.assertNotEqual(identity, index_identity(self.root))
            result = ret.search("keyword")
            self.assertEqual(result.candidates[0].path, "wiki/concepts/page.md")
            self.assertFalse(result.metadata["onnxUsed"])
            self.assertEqual(rebuild_onnx_vectors(self.root)["reason"], "embeddings_disabled")
            self.assertEqual(refresh_wiki_retrieval_index(self.root)["semanticStatus"], "disabled")
            with self.assertRaisesRegex(ValueError, "disabled"):
                prepare_semantic(self.root, ["keyword"], 5)
            self.assertFalse(load_onnx_config_state(self.other)["disabled"])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.save(disabled=False)["activeProfile"], "a")
