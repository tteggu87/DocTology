"""Studio's semantic search path with a tiny local CPU model and no network."""
import importlib.util
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from scripts.bench_studio_v2 import run_benchmark
from studio.core.onnx_config import rebuild_onnx_vectors, save_onnx_config
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index


@unittest.skipUnless(
    all(importlib.util.find_spec(pkg) for pkg in ("numpy", "onnx", "onnxruntime", "tokenizers")),
    "requires the optional ONNX packages",
)
class StudioCpuOnnxTests(unittest.TestCase):
    def test_rebuild_query_and_detect_changed_weights(self):
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers

        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.startswith("WIKI_ONNX_") or name == "WIKI_TOKENIZER":
                del os.environ[name]
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        bootstrap = Path(__file__).resolve().parents[1] / ".agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py"
        schema = root / "templates/llm-wiki-three-layer/sqlite_operational.schema.sql"
        schema.parent.mkdir(parents=True)
        schema.write_text(runpy.run_path(str(bootstrap))["sqlite_operational_schema_sql"](), encoding="utf-8")
        pages = root / "wiki/concepts"
        pages.mkdir(parents=True)
        for title in ("Alpha", "Beta"):
            (pages / f"{title}.md").write_text(f"# {title}\n{title}\n", encoding="utf-8")

        # The query token occurs in neither page. Its nearest neighbor depends
        # entirely on the model weights, independently of lexical ranking.
        tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "Alpha": 1, "Beta": 2, "alias": 3}, unk_token="[UNK]"))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(root / "tokenizer.json"))

        def write_model(alias):
            graph = helper.make_graph(
                [helper.make_node("Gather", ["weights", "input_ids"], ["tokens"])],
                "studio_embeddings",
                [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", "width"])],
                [helper.make_tensor_value_info("tokens", TensorProto.FLOAT, ["batch", "width", 2])],
                [helper.make_tensor("weights", TensorProto.FLOAT, [4, 2], [0, 0, 1, 0, 0, 1, *alias])],
            )
            model = helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)])
            save_model(model, root / "model.onnx")

        write_model([1, 0])
        save_onnx_config(root, {"modelPath": "model.onnx", "tokenizerPath": "tokenizer.json"})
        result = rebuild_onnx_vectors(root)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual((result["vectors"], result["dimensions"]), (2, 2))
        self.assertTrue(result["onnx"]["status"]["available"])
        retrieval = UnifiedRetrieval(root)
        self.assertEqual(retrieval.search("alias").candidates[0].title, "Alpha")

        write_model([0, 1])
        status = WikiBootstrapBinding.probe_onnx_status(root)
        self.assertFalse(status["available"])
        self.assertEqual(status["state"], "stale", status)
        fallback = retrieval.search("Alpha")
        self.assertFalse(fallback.metadata["onnxUsed"])
        self.assertEqual(fallback.candidates[0].title, "Alpha")
        self.assertTrue(fallback.warnings)
        rebuilt = rebuild_onnx_vectors(root)
        self.assertEqual(rebuilt["status"], "ready", rebuilt)
        self.assertEqual(retrieval.search("alias").candidates[0].title, "Beta")

        questions = root / "questions.jsonl"
        questions.write_text('{"query":"alias","expected_paths":["wiki/concepts/Beta.md"]}\n', encoding="utf-8")
        before = (root / "state/retrieval_config.json").read_bytes()
        report = run_benchmark(root, questions, limit=1, require_onnx=True)
        self.assertEqual(report["profiles"]["lexical"]["recallAtK"], 0)
        self.assertEqual(report["profiles"]["hybrid"]["recallAtK"], 1)
        self.assertEqual(report["profiles"]["hybrid_rerank"]["onnxUsedQueries"], 1)
        self.assertEqual(report["recommendedProfile"], "hybrid")
        self.assertEqual((root / "state/retrieval_config.json").read_bytes(), before)
        # Post-ingest refresh must keep the previously configured semantic lane
        # working even when only one of the two input pages was modified.
        (pages / "Alpha.md").write_text("# Alpha\nChanged text\n", encoding="utf-8")
        update = refresh_wiki_retrieval_index(root)
        self.assertEqual(update["semanticStatus"], "ready", update)
        self.assertEqual((update["embedded"], update["reused"]), (1, 1))
        self.assertTrue(retrieval.search("alias").metadata["onnxUsed"])
