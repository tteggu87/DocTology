"""Release payload checks without requiring PyInstaller, Tauri or a real model."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("studio_package", ROOT / "packaging/build_backend.py")
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)


class StudioPackagingTests(unittest.TestCase):
    def setUp(self):
        self.bundle = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = self.bundle / "_internal"
        for asset in pack.resources():
            self.assertTrue((ROOT / asset).is_file(), asset)
            self.assertIn(asset.parts[0], (".agents", "studio"))
            self.make(self.runtime / asset)
        self.make(self.bundle / (pack.NAME + pack.EXE))
        self.make(self.runtime / "node" / ("node" + pack.EXE))
        self.make(self.runtime / "node/LICENSE")
        self.make(self.runtime / "studio/node_modules/kordoc/dist/index.js")
        self.make(self.runtime / "certifi/cacert.pem")

    @staticmethod
    def make(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        return path

    def test_allowlisted_payload_and_missing_retrieval_binding(self):
        pack.verify(self.bundle)
        (self.runtime / ".agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py").unlink()
        with self.assertRaisesRegex(ValueError, "Missing release file"):
            pack.verify(self.bundle)

    def test_rejects_model_material_and_user_data(self):
        for name in ("encoder/weights.ONNX", "model.onnx.data", "model.onnx_data", "model.safetensors",
                     "tokenizer.json", "model.bin", "studio_embedding_profiles.json",
                     "state/secret.json", "wiki/sources/one.md", ".env", "private.pem", "studio.db",
                     "studio_llm_config.json", "retrieval_config.json"):
            with self.subTest(name=name):
                item = self.make(self.runtime / name)
                with self.assertRaisesRegex(ValueError, "Unexpected release file"):
                    pack.verify(self.bundle)
                item.unlink()

    def test_exclude_only_kordoc_authoring_templates(self):
        names = ["dist", "templates", "LICENSE"]
        self.assertEqual(pack.parser_exclusions("node_modules/kordoc", names), {"templates"})
        self.assertFalse(pack.parser_exclusions("node_modules/other", names))

    def test_output_guard_rejects_any_existing_file(self):
        with self.assertRaisesRegex(ValueError, "empty output"):
            pack.build(self.bundle, Path("unused"))
