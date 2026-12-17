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
        for module in pack.NATIVE_MODULES:
            self.make(self.runtime / pack.native_path(module))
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

    def test_weekly_tracker_module_is_in_release_payload(self):
        self.assertIn(Path("studio/web/tracker.js"), tuple(pack.resources()))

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

    def test_core_has_no_python_fallback_or_development_files(self):
        self.assertIn("studio.core.retrieval", pack.NATIVE_MODULES)
        self.assertIn("studio.core.sleek_ranking", pack.NATIVE_MODULES)
        for artifact in ("retrieval.py", "__pycache__/retrieval.cpython-312.pyc", "precision.c",
                         "query_terms.pdb", "evidence_check.pyx"):
            with self.subTest(artifact=artifact):
                path = self.make(self.runtime / "studio/core" / artifact)
                with self.assertRaisesRegex(ValueError, "Unexpected release file"):
                    pack.verify(self.bundle)
                path.unlink()
        (self.runtime / pack.native_path("studio.core.retrieval")).unlink()
        with self.assertRaisesRegex(ValueError, "Missing release file"):
            pack.verify(self.bundle)

    def test_protected_modules_must_be_excluded_from_embedded_archives(self):
        pack.check_archive_entries(["studio.core.llm", "studio.api.server"])
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            pack.check_archive_entries([])
        for name in (*pack.NATIVE_MODULES, "studio/core/retrieval.pyc", r"studio\core\precision.py"):
            with self.subTest(module=name), self.assertRaisesRegex(ValueError, "Protected module"):
                pack.check_archive_entries(["studio.core.llm", name])

    def test_every_extension_is_required_and_has_a_matching_exclusion(self):
        with self.assertRaisesRegex(ValueError, "Missing native extension"):
            pack.native_options(self.bundle)
        for module in pack.NATIVE_MODULES:
            self.make(self.bundle / "native" / pack.native_path(module))
        options = pack.native_options(self.bundle)
        for module in pack.NATIVE_MODULES:
            pos = options.index(module)
            self.assertEqual(options[pos - 1], "--exclude-module")
            self.assertEqual(options[pos + 1], "--add-binary")
            self.assertIn(pack.native_path(module).name + ":studio/core", options[pos + 2])

    def test_output_guard_rejects_any_existing_file(self):
        with self.assertRaisesRegex(ValueError, "empty output"):
            pack.build(self.bundle, Path("unused"))

    def test_outlook_packaging_dependencies_and_hidden_imports(self):
        req_studio = (ROOT / "requirements-studio.txt").read_text(encoding="utf-8")
        req_pack = (ROOT / "packaging/requirements.txt").read_text(encoding="utf-8")
        self.assertIn("-r ../requirements-studio.txt", req_pack)
        self.assertIn("html2text", req_studio)
        self.assertRegex(req_studio, r'pywin32[^\n]*sys_platform\s*==\s*"win32"')

        win_imports = set(pack.hidden_imports(platform="win32"))
        for mod in ("html2text", "pythoncom", "pywintypes", "win32com", "win32com.client",
                    "win32com.client.dynamic", "win32com.client.gencache"):
            self.assertIn(mod, win_imports)
        mac_imports = set(pack.hidden_imports(platform="darwin"))
        self.assertIn("html2text", mac_imports)
        self.assertNotIn("pythoncom", mac_imports)
        self.assertIn("html2text", pack.COPY_METADATA_PACKAGES)
