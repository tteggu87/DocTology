"""Offline ONNX preparation keeps the live binding's scoring and failure rules."""
from contextlib import closing
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from studio.core.eval_vectors import prepare_semantic
from studio.core.retrieval import WikiBootstrapBinding


class EvalVectorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.mod = WikiBootstrapBinding._load_module(self.root)
        self.enterContext(patch.dict(os.environ))
        for key, _ in self.mod.ONNX_SETTINGS.values():
            os.environ.pop(key, None)
        self.db = self.root / "state/wiki_index.sqlite"
        self.provider = Mock(spec=["embed", "embed_query", "close", "verify_artifacts",
                                   "model_identity", "tokenizer_identity", "preprocessing_identity"])
        self.provider.model_identity = "encoder"
        self.provider.tokenizer_identity = "tokenizer"
        self.provider.preprocessing_identity = "prefix"
        self.provider.embed.side_effect = lambda texts: [
            [1., 0.] if "Alpha" in text else [0., 1.] for text in texts
        ]
        self.provider.embed_query.side_effect = lambda text: [1., 0.] if text == "A" else [0., 1.]

    def index(self):
        bootstrap = runpy.run_path(str(Path(self.mod.__file__).with_name("bootstrap_llm_wiki.py")))
        schema = self.root / "templates/llm-wiki-three-layer/sqlite_operational.schema.sql"
        schema.parent.mkdir(parents=True)
        schema.write_text(bootstrap["sqlite_operational_schema_sql"](), encoding="utf-8")
        (self.root / "wiki/concepts").mkdir(parents=True)
        for i in range(18):
            (self.root / f"wiki/concepts/{i}.md").write_text(f"# Alpha {i}\nFirst\n## Beta\nSecond\n", encoding="utf-8")
        self.mod.indexer.rebuild(self.root, 20)
        with closing(self.mod.open_writable_index(self.root)) as conn:
            self.mod.persist_embeddings(conn, self.provider, "encoder", "tokenizer", "prefix")
        (self.root / "state/retrieval_config.json").write_text(
            '{"model_path":"model.onnx","tokenizer_path":"tokenizer.json"}', encoding="utf-8")
        self.factory = self.enterContext(patch.object(self.mod, "provider_from_config", return_value=self.provider))

    def test_one_session_and_cohort_read_match_live_scores_and_ties(self):
        self.index()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        statements = []
        original_open = self.mod.open_index

        def observe(root):
            conn = original_open(root)
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(self.mod, "open_index", side_effect=observe) as opened:
            rows = prepare_semantic(self.root, ["A", "B", "A"], 8)
            opened.assert_called_once_with(self.root)
        self.factory.assert_called_once()
        self.assertEqual(self.provider.embed_query.call_args_list, [call("A"), call("B")])
        self.provider.verify_artifacts.assert_called_once_with(before_use=True)
        self.provider.close.assert_called_once()
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        # A second distinct query adds inference, but no SQLite statements.
        multiple = statements.copy()
        statements.clear()
        with patch.object(self.mod, "open_index", side_effect=observe):
            single = prepare_semantic(self.root, ["A"], 8)
        self.assertEqual(statements, multiple)
        self.assertEqual(single["A"], rows["A"])
        for limit, count, actual in [(8, 16, rows), (1, 12, prepare_semantic(self.root, ["A", "B"], 1))]:
            for query in ["A", "B"]:
                live, warning = WikiBootstrapBinding.query_semantic(self.root, query, limit)
                self.assertIsNone(warning)
                self.assertEqual(len(live), count)
                self.assertEqual(actual[query], live)
            self.assertNotEqual(actual["A"][0]["chunk_id"], actual["B"][0]["chunk_id"])

    def test_unconfigured_fails_without_creating_state(self):
        with self.assertRaises(ValueError):
            prepare_semantic(self.root, ["A"], 1)
        self.assertFalse((self.root / "state").exists())

    def test_stale_index_and_mismatched_cohort_do_not_fall_back(self):
        self.index()
        self.provider.preprocessing_identity = "changed"
        with self.assertRaisesRegex(ValueError, "no current vectors"):
            prepare_semantic(self.root, ["A"], 1)
        self.provider.preprocessing_identity = "prefix"
        (self.root / "wiki/concepts/0.md").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source_stat_fingerprint"):
            prepare_semantic(self.root, ["A"], 1)

    def test_corrupt_vector_and_changing_artifacts_discard_results(self):
        self.index()
        self.provider.verify_artifacts.side_effect = RuntimeError("artifacts changed")
        with self.assertRaisesRegex(ValueError, "artifacts changed"):
            prepare_semantic(self.root, ["A", "B"], 1)
        self.provider.close.assert_called_once()
        self.provider.verify_artifacts.side_effect = None
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE chunk_embeddings SET vector=zeroblob(length(vector))")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            prepare_semantic(self.root, ["A"], 1)
