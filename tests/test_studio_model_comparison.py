"""Verify isolated embedding comparison without external model downloads."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import compare_studio_models as comparison


class ModelComparisonTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.tmp / "private-wiki"
        self.target = "wiki/concepts/private.md"
        self.page = self.root / self.target
        self.page.parent.mkdir(parents=True)
        self.page.write_text("Alpha", encoding="utf-8")
        self.labels = self.tmp / "private.jsonl"
        self.row = {"id": "private-query", "query": "alias", "expected_paths": [self.target],
                    "evidence_ranges": [{"path": self.target, "start": 0, "end": 5,
                                         "sha256": hashlib.sha256(b"Alpha").hexdigest()}]}
        self.labels.write_text(json.dumps(self.row))
        self.config = {"profiles": [{"name": "private-a"}, {"name": "private-b"}],
                       "activeProfile": "private-a", "configured": True, "envOverrides": {}}

    def test_rejects_missing_duplicate_disabled_or_overridden_profiles(self):
        with patch.object(comparison, "load_onnx_config_state", return_value=self.config), \
                patch.object(comparison, "prepare", side_effect=AssertionError):
            for name in ("absent", "private-a"):
                with self.assertRaises(ValueError):
                    comparison.compare(self.root, self.labels, name)
            self.config["disabled"] = True
            with self.assertRaises(ValueError):
                comparison.compare(self.root, self.labels, "private-b")
            self.config["envOverrides"] = {"WIKI_TOKENIZER": "tokenizerPath"}
            with self.assertRaises(ValueError):
                comparison.compare(self.root, self.labels, "private-b", baseline="private-a")
        self.assertFalse((self.root / "state").exists())

    def test_bad_labels_fail_before_inference_and_keep_paths_out_of_cli_errors(self):
        with patch.object(comparison, "load_onnx_config_state", return_value=self.config), \
                patch.object(comparison, "prepare", side_effect=AssertionError):
            for row in [
                {"query": "alias", "expected_paths": ["../private-secret"]},
                {"query": "alias", "expected_paths": [self.target],
                 "expected_evidence": [{"path": self.target, "text": "missing quote"}]},
                {**self.row, "evidence_ranges": [{**self.row["evidence_ranges"][0], "sha256": "stale"}]},
            ]:
                self.labels.write_text(json.dumps(row))
                with self.assertRaises(ValueError):
                    comparison.compare(self.root, self.labels, "private-b")
            stream = io.StringIO()
            with contextlib.redirect_stderr(stream), self.assertRaises(SystemExit):
                comparison.main(["--root", str(self.root), "--questions", str(self.labels),
                                 "--candidate", "private-b"])
            self.assertNotIn("private", stream.getvalue())

    def test_snapshot_is_disposable_and_changed_source_is_rejected(self):
        (self.root / "state").mkdir()
        (self.root / "state/secret.json").write_text("must remain local")
        seen = []

        def fake(folder, config, rows, policy, passages):
            seen.append(folder)
            self.assertEqual((folder / self.target).read_text(), "Alpha")
            self.assertFalse((folder / "state/secret.json").exists())
            self.assertEqual(rows[0]["expected_evidence"][0]["text"], "Alpha")
            self.page.write_text("New input")

        with patch.object(comparison, "load_onnx_config_state", return_value=self.config), \
                patch.object(comparison, "_measure", side_effect=fake), self.assertRaisesRegex(ValueError, "changed"):
            comparison.compare(self.root, self.labels, "private-b")
        self.assertEqual(len(set(seen)), 2)
        self.assertFalse(any(path.exists() for path in seen))

    @unittest.skipUnless(all(importlib.util.find_spec(pkg) for pkg in ("numpy", "onnx", "onnxruntime", "tokenizers")),
                         "requires optional local ONNX packages")
    def test_real_models_separate_indexes_private_output_and_unchanged_workspace(self):
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers
        from studio.core.onnx_config import save_onnx_config

        self.page.with_name("other.md").write_text("Beta")
        tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "Alpha": 1, "Beta": 2, "alias": 3}, unk_token="[UNK]"))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(self.tmp / "tokenizer.json"))
        for name, anchor in (("private-b", [1, 0]), ("private-a", [0, 1])):
            graph = helper.make_graph(
                [helper.make_node("Gather", ["weights", "input_ids"], ["tokens"])], "test",
                [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", "width"])],
                [helper.make_tensor_value_info("tokens", TensorProto.FLOAT, ["batch", "width", 2])],
                [helper.make_tensor("weights", TensorProto.FLOAT, [4, 2], [0, 0, 1, 0, 0, 1, *anchor])])
            model = helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)])
            file = self.tmp / (name + ".onnx")
            save_model(model, file)
            save_onnx_config(self.root, {"profileName": name, "modelPath": str(file),
                                         "tokenizerPath": str(self.tmp / "tokenizer.json")})

        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), \
                patch("studio.core.sleek_ranking._rerank_passages", side_effect=AssertionError):
            comparison.main(["--root", str(self.root), "--questions", str(self.labels),
                             "--candidate", "private-b", "--passages"])
        self.assertEqual(snapshot(), before)
        self.assertNotIn("private", stream.getvalue())
        result = json.loads(stream.getvalue())
        self.assertFalse(result["rerank"] or result["applied"])
        self.assertEqual(result["baseline"]["retrieval"]["top1"], 0.)
        self.assertEqual(result["candidate"]["retrieval"]["top1"], 1.)
        self.assertEqual(result["candidate"]["retrieval"]["evidenceHits"], 1)
        self.assertEqual(result["candidate"]["retrieval"]["onnxUsedQueries"], 1)

        # Selecting two named models must also work without enabling embedding
        # in the source workspace or borrowing a disabled active model.
        save_onnx_config(self.root, {"disabled": True})
        before = snapshot()
        reverse = comparison.compare(self.root, self.labels, "private-a", baseline="private-b")
        self.assertEqual(reverse["baseline"]["retrieval"]["top1"], 1.)
        self.assertEqual(reverse["candidate"]["retrieval"]["top1"], 0.)
        self.assertEqual(snapshot(), before)
        (self.tmp / "private-b.onnx").unlink()
        with self.assertRaises(ValueError):
            comparison.compare(self.root, self.labels, "private-b", baseline="private-a")
        self.assertEqual(snapshot(), before)
