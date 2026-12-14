"""Studio ONNX discovery, canonical settings, and vector refresh contracts."""
import argparse
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.core.onnx_config import (
    _SCHEMA, _ensure_schema, clear_onnx_config, load_onnx_config_state, rebuild_onnx_vectors, save_onnx_config,
    scan_onnx_folder,
)
from studio.core.retrieval import WikiBootstrapBinding


class StudioOnnxTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.config_path = self.root / "state" / "retrieval_config.json"

    def file(self, relative, contents=""):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        return path

    def artifacts(self):
        return {"modelPath": str(self.file("models/model.onnx")),
                "tokenizerPath": str(self.file("models/tokenizer.json", "{}"))}

    def server(self, mode="wiki"):
        self.app = StudioServerApp(workspace_root=self.root, mode=mode, llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(self.app.close)
        server = create_server(self.app)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, route, body=None, token=True):
        headers = {"X-Studio-Token": self.app.token} if token else {}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request("GET" if body is None else "POST", "/api/v2/" + route,
                         body=None if body is None else json.dumps(body), headers=headers)
            response = conn.getresponse()
            return response.status, json.load(response)

    def test_scan_optimum_metadata_and_quantization(self):
        model = self.file("encoder/onnx/model_quantized.onnx", "model")
        tokenizer = self.file("encoder/tokenizer.json")
        self.file("encoder/1_Pooling/config.json", '{"pooling_mode_cls_token": true}')
        self.file("encoder/config.json", '{"max_position_embeddings": 8192, "pad_token_id": 1}')
        result = scan_onnx_folder(self.root / "encoder")
        self.assertFalse(result["truncated"])
        candidate, = result["models"]
        self.assertEqual((candidate["modelPath"], candidate["tokenizerPath"]), (str(model), str(tokenizer)))
        self.assertEqual((candidate["quantized"], candidate["suggestedPooling"], candidate["sizeBytes"]),
                         (True, "cls", 5))
        self.assertEqual((candidate["suggestedMaxSequenceLength"], candidate["suggestedPadTokenId"]), (1024, 1))

    def test_scan_model_families_depth_shards_and_symlinks(self):
        for folder in ["e5-small", "nomic-embed-text", "bge", ".hidden", "venv", "node_modules", "x/y/z/deeper"]:
            self.file(folder + "/model.onnx")
            self.file(folder + "/tokenizer/tokenizer.json")
        self.file("e5-small/model.onnx.data")
        self.file("e5-small/model.onnx_data")
        self.file("missing_tok/model.onnx")
        (self.root / "missing_tok/tokenizer.json").symlink_to(self.root / "e5-small/tokenizer/tokenizer.json")
        (self.root / "linked-dir").symlink_to(self.root / "e5-small", target_is_directory=True)
        (self.root / "e5-small/alias.onnx").symlink_to(self.root / "bge/model.onnx")
        models = scan_onnx_folder(self.root)["models"]
        self.assertEqual([m["name"] for m in models], [f"{f} / model.onnx" for f in ("bge", "e5-small", "nomic-embed-text")])
        self.assertEqual(models[0]["suggestedPooling"], "cls")
        self.assertEqual([(m["suggestedQueryPrefix"], m["suggestedDocumentPrefix"]) for m in models[1:]],
                         [("query: ", "passage: "), ("search_query: ", "search_document: ")])
        limited = scan_onnx_folder(self.root, max_models=1)
        self.assertEqual(limited["models"], models[:1])
        self.assertTrue(limited["truncated"])
        self.assertEqual(scan_onnx_folder(self.root, max_depth=0)["models"], [])
        with self.assertRaises(ValueError):
            scan_onnx_folder(self.root / "linked-dir")

    def test_scan_directory_budget_and_unusable_metadata(self):
        for index in range(500):
            (self.root / f"d{index:03}").mkdir()
        self.file("d000/model.onnx")
        self.file("d000/tokenizer.json")
        self.file("d000/config.json", " " * (1024 * 1024) + '{"max_position_embeddings": 256}')
        self.file("d000/1_Pooling/config.json", "{")
        self.file("d499/last.onnx")
        self.file("d499/tokenizer.json")
        result = scan_onnx_folder(self.root)
        self.assertTrue(result["truncated"])
        only, = result["models"]
        self.assertEqual((only["suggestedPooling"], only["suggestedMaxSequenceLength"], only["suggestedPadTokenId"]),
                         ("attention_mask_mean", 512, None))

    def test_http_scan_rejects_invalid_folders(self):
        self.server()
        files = self.artifacts()
        for body in ({}, {"folderPath": []}, {"folderPath": str(self.root / "missing")}, {"folderPath": files["modelPath"]}):
            with self.subTest(body=body):
                self.assertEqual(self.request("onnx/scan-folder", body)[0], 400)
        status, result = self.request("onnx/scan-folder", {"folderPath": str(self.root)})
        self.assertEqual((status, result["models"][0]["modelPath"]), (200, files["modelPath"]))

    def test_http_save_immediate_probes_environment_and_clear(self):
        self.server()
        payload = {**self.artifacts(), "expectedRoot": str(self.root), "batchSize": 128, "queryPrefix": "query: ",
                   "pooling": "cls", "documentPrefix": "passage: ", "padTokenId": 0}
        code, saved = self.request("onnx/config", payload)
        self.assertEqual(code, 200, saved)
        canonical = json.loads(self.config_path.read_text())
        mod = WikiBootstrapBinding._load_module(self.root)
        self.assertEqual(set(canonical), set(mod.ONNX_SETTINGS))
        resolved = mod.resolve_onnx_config(self.root, argparse.Namespace())
        self.assertEqual((resolved.batch_size, str(resolved.model_path), resolved.document_prefix),
                         (128, payload["modelPath"], "passage: "))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.assertEqual(self.request("onnx/config"), (200, saved))
        for status in (saved["status"], self.request("retrieval/status")[1]["onnx"]):
            self.assertTrue(status["modelConfigured"] and status["modelPresent"])
            self.assertEqual((status["modelPath"], status["tokenizerPath"]), (payload["modelPath"], payload["tokenizerPath"]))
        with patch.dict(os.environ, {"WIKI_ONNX_BATCH_SIZE": "7", "WIKI_TOKENIZER": payload["tokenizerPath"]}):
            effective = self.request("onnx/config")[1]
            self.assertEqual(effective["batchSize"], 7)
            self.assertEqual(effective["envOverrides"], {"WIKI_ONNX_BATCH_SIZE": "batchSize", "WIKI_TOKENIZER": "tokenizerPath"})
        code, state = self.request("onnx/config", {"clear": True, "expectedRoot": str(self.root)})
        self.assertEqual(code, 200)
        self.assertFalse(self.config_path.exists())
        self.assertFalse(state["status"]["modelConfigured"])
        self.assertFalse(self.request("retrieval/status")[1]["onnx"]["modelPresent"])

    def test_validation_is_atomic_and_refuses_symlinks(self):
        self.server()
        payload = {**self.artifacts(), "expectedRoot": str(self.root)}
        self.assertEqual(self.request("onnx/config", payload)[0], 200)
        original = self.config_path.read_bytes()
        for key, value in (("batchSize", 129), ("batchSize", True), ("maxSequenceLength", 0), ("outputIndex", -1),
                           ("pooling", "mean"), ("padTokenId", -1), ("queryPrefix", []), ("documentPrefix", 0),
                           ("modelPath", ""), ("tokenizerPath", payload["modelPath"])):
            with self.subTest(key=key, value=value):
                self.assertEqual(self.request("onnx/config", {**payload, key: value})[0], 400)
        model_link = self.root / "alias.onnx"
        model_link.symlink_to(payload["modelPath"])
        with self.assertRaises(ValueError):
            save_onnx_config(self.root, {**payload, "modelPath": str(model_link)})
        with patch("studio.core.onnx_config.os.replace", side_effect=OSError("write failed")):
            self.assertEqual(self.request("onnx/config", payload)[0], 500)
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(list(self.config_path.parent.glob(".retrieval_config-*")), [])
        target = self.file("external.json", "{}")
        self.config_path.unlink()
        self.config_path.symlink_to(target)
        with self.assertRaises(ValueError):
            save_onnx_config(self.root, payload)
        vault = self.root / "another-vault"
        vault.mkdir()
        (vault / "state").symlink_to(target.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            clear_onnx_config(vault)
        self.assertEqual(target.read_text(), "{}")

    def test_http_reindex_auth_root_and_missing_schema(self):
        self.server()
        body = {"expectedRoot": str(self.root)}
        status, result = self.request("onnx/reindex", body)
        self.assertEqual((status, result["status"], result["reason"]), (200, "error", "onnx_not_configured"))
        self.assertFalse((self.root / "templates").exists())
        result = {"status": "ready", "vectors": 2}
        with patch("studio.api.server.rebuild_onnx_vectors", return_value=result) as rebuild:
            self.assertEqual(self.request("onnx/reindex", body, token=False)[0], 403)
            self.assertEqual(self.request("onnx/reindex", {"expectedRoot": "wrong"})[0], 409)
            self.assertEqual(self.request("onnx/reindex", {})[0], 400)
            rebuild.assert_not_called()
            self.assertEqual(self.request("onnx/reindex", body), (200, result))
            rebuild.assert_called_once_with(self.root)
            self.assertEqual(self.request("onnx/reindex", {**body, "passages": "false"})[0], 400)
            self.assertEqual(self.request("onnx/reindex", {**body, "passages": True})[0], 200)
            rebuild.assert_called_with(self.root, passages=True)

    def test_http_project_mode_blocks_all_onnx_posts(self):
        self.server(mode="project")
        body = {"folderPath": str(self.root), "expectedRoot": str(self.root)}
        for route in ("onnx/config", "onnx/reindex", "onnx/scan-folder"):
            self.assertEqual(self.request(route, body)[0], 403)
        self.assertEqual(self.request("onnx/config")[0], 200)
        self.assertFalse(self.config_path.exists())

    def test_reindex_bootstraps_empty_wiki_only_for_an_active_model(self):
        self.server()
        (self.root / "wiki").mkdir(exist_ok=True)
        body = {"expectedRoot": str(self.root)}
        schema = self.root / _SCHEMA
        self.request("onnx/config", {**body, **self.artifacts(), "profileName": "업무", "saveOnly": True})
        self.assertEqual(self.request("onnx/reindex", body)[1]["reason"], "onnx_not_configured")
        self.request("onnx/config", {**body, "activateProfile": "업무"})
        self.request("onnx/config", {**body, "disabled": True})
        self.assertEqual(self.request("onnx/reindex", body)[1]["reason"], "embeddings_disabled")
        self.request("onnx/config", {**body, "disabled": False})
        self.assertFalse(schema.exists())
        mod = WikiBootstrapBinding._load_module(self.root)
        provider = Mock(spec=["embed", "close", "model_identity", "tokenizer_identity", "preprocessing_identity"],
                        model_identity="demo", tokenizer_identity="tokenizer", preprocessing_identity="mean")
        with (patch.object(WikiBootstrapBinding, "_probe_packages", return_value={"allReady": True}),
              patch.object(mod, "provider_from_config", return_value=provider)):
            status, result = self.request("onnx/reindex", body)
            self.assertEqual((status, result["status"]), (200, "skipped"), result)
            self.assertEqual(result["reason"], "no_indexable_documents")
            self.assertTrue(result["schemaCreated"])
            self.assertTrue((self.root / "state/wiki_index.sqlite").is_file())
            self.assertEqual(self.request("onnx/config")[1]["status"]["state"], "empty")
            page = self.file("wiki/concepts/page.md", "# Doc\nSample text")
            provider.embed.side_effect = lambda texts: [[1., 0.] for _ in texts]
            result = self.request("onnx/reindex", body)[1]
            self.assertEqual(result["status"], "ready", result)
            self.assertFalse(result["schemaCreated"])
            self.assertEqual(result["vectors"], 1)
            self.assertEqual(page.read_text(), "# Doc\nSample text")

    def test_first_schema_publication_is_safe_and_retryable(self):
        (self.root / "wiki").mkdir()
        schema = self.root / _SCHEMA
        with patch("studio.core.onnx_config.os.replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                _ensure_schema(self.root)
        self.assertFalse(schema.exists())
        self.assertEqual(list(schema.parent.iterdir()), [])
        self.assertTrue(_ensure_schema(self.root))
        schema.write_text("-- custom schema")
        self.assertFalse(_ensure_schema(self.root))
        self.assertEqual(schema.read_text(), "-- custom schema")
        schema.unlink()
        target = self.file("other.sql", "-- keep")
        for path in (self.root / "state/wiki_index.sqlite", schema):
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                _ensure_schema(self.root)
            path.unlink()
            self.assertFalse(schema.exists())
        self.assertEqual(target.read_text(), "-- keep")

    def test_rebuild_persists_vectors_and_semantic_query_reads_them(self):
        mod = WikiBootstrapBinding._load_module(self.root)
        bootstrap = runpy.run_path(str(Path(mod.__file__).with_name("bootstrap_llm_wiki.py")))
        self.file("templates/llm-wiki-three-layer/sqlite_operational.schema.sql", bootstrap["sqlite_operational_schema_sql"]())
        self.file("wiki/concepts/alpha.md", "# Alpha\nAlpha text.")
        self.file("wiki/concepts/beta.md", "# Beta\nBeta text.")
        self.assertTrue(load_onnx_config_state(self.root)["sqliteConfigured"])
        self.assertEqual(rebuild_onnx_vectors(self.root)["status"], "error")
        files = self.artifacts()
        save_onnx_config(self.root, files)
        provider = Mock(spec=["embed", "embed_query", "model_path", "model_identity", "tokenizer_identity", "preprocessing_identity", "close"])
        provider.model_path = Path(files["modelPath"])
        provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity = "encoder", "tokenizer", "mean"
        provider.embed.side_effect = lambda texts: [[1., 0.] if "Alpha" in text else [0., 1.] for text in texts]
        provider.embed_query.return_value = [1., 0.]
        packages = dict.fromkeys(("onnxruntime", "tokenizers", "numpy", "allReady"), True)
        with (patch.object(WikiBootstrapBinding, "_probe_packages", return_value=packages),
              patch.object(mod, "provider_from_config", return_value=provider),
              redirect_stdout(io.StringIO()) as output):
            result = rebuild_onnx_vectors(self.root)
            self.assertEqual(result["status"], "ready", result)
            self.assertEqual((result["pages"], result["chunks"], result["vectors"], result["dimensions"]), (2, 2, 2, 2))
            self.assertTrue(result["onnx"]["status"]["available"])
            rows, warning = WikiBootstrapBinding.query_semantic(self.root, "find alpha", 1)
            self.assertIsNone(warning)
            self.assertEqual(rows[0]["title"], "Alpha")
            provider.embed_query.assert_called_once_with("find alpha")
            self.assertEqual(output.getvalue(), "")
        with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[0], 2)
