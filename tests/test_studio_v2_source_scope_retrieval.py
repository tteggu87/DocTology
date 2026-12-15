"""Source scope must apply before indexed ranking can exhaust its candidate budget."""
from contextlib import closing
from importlib.util import find_spec
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from runtime.wiki_dashboard_index import StudioIndex
from scripts.prepare_studio_index import prepare
from studio.core.retrieval import DocumentInventory, UnifiedRetrieval, WikiBootstrapBinding, _fts_query


DISTRACTORS = 425
RAW_TARGET = "raw/outlook/inbox/target.md"
WIKI_TARGET = "wiki/sources/outlook/inbox/target.md"
QUERY = "needle"


class SourceScopeFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "state").mkdir()
        self.engine = UnifiedRetrieval(self.root, profile="baseline")

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def populate(self, prefix, text, target, target_text):
        for i in range(DISTRACTORS):
            self.write(f"{prefix}/doc{i:03}.md", text)
        self.write(target, target_text)

    def email_only_inventory(self, target):
        return DocumentInventory(self.engine, {target: self.root / target})

    def assert_full_workspace_excludes_target(self, target, **options):
        full = self.engine.search(QUERY, **options)
        self.assertEqual(full, self.engine.search(QUERY, inventory=self.engine.inventory(), **options))
        self.assertTrue(full.metadata["scanLimited"])
        self.assertTrue(full.candidates)
        self.assertNotIn(target, [hit.path for hit in full.candidates])
        return full


class SourceScopeFTSTests(SourceScopeFixture):
    def test_studio_and_generated_raw_fts_filter_before_limit(self):
        self.populate("raw/general", "needle " * 30, RAW_TARGET, "needle " + "ordinary " * 29)
        raw_db = self.root / "state/raw_index.sqlite"
        mod = WikiBootstrapBinding._load_module(self.root)
        raw = runpy.run_path(str(Path(mod.__file__).with_name("raw_retrieval.py")))
        raw["rebuild"](self.root, raw_db, 65536)
        studio = StudioIndex(self.root)
        studio.ensure(self.engine.inventory())

        for source, db in (("studio_fts", studio.path), ("vault_raw_fts", raw_db)):
            with self.subTest(source=source):
                if source == "vault_raw_fts":
                    studio.path.unlink()
                with closing(sqlite3.connect(db)) as conn:
                    _, sql = _fts_query(conn)
                    ranked = [path for (path,) in conn.execute(sql, (QUERY, -1))]
                    self.assertEqual(len(ranked), DISTRACTORS + 1)
                    self.assertEqual(ranked[-1], RAW_TARGET)
                full = self.assert_full_workspace_excludes_target(RAW_TARGET, lexical_only=True, limit=32)
                self.assertEqual(full.candidates[0].source, source)
                scoped = self.engine.search(
                    QUERY, lexical_only=True, limit=32, inventory=self.email_only_inventory(RAW_TARGET),
                )
                self.assertEqual([(hit.path, hit.source) for hit in scoped.candidates], [(RAW_TARGET, source)])
                self.assertEqual(scoped.warnings, [])

    def test_short_literal_filter_promotes_target_past_the_scan_cap(self):
        self.populate("raw/general", "배치", RAW_TARGET, "배치")
        for i in range(400):
            self.write(f"raw/outlook/archive/doc{i:03}.md", "ordinary")
        all_paths = self.engine.inventory()
        studio = StudioIndex(self.root)
        studio.ensure(all_paths)
        inv = DocumentInventory(self.engine, {p: all_paths[p] for p in all_paths if p.startswith("raw/outlook/")})
        scoped = self.engine.search("배치", lexical_only=True, limit=32, inventory=inv)
        self.assertTrue(scoped.metadata["scanLimited"])
        self.assertEqual([(hit.path, hit.source) for hit in scoped.candidates], [(RAW_TARGET, "sqlite_literal")])

    def test_legacy_metadata_filter_precedes_limit(self):
        self.populate("raw/general", QUERY, RAW_TARGET, QUERY)
        with closing(sqlite3.connect(self.root / "state/studio_search.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE documents(path TEXT, title TEXT)")
            conn.executemany("INSERT INTO documents VALUES (?, ?)", ((p, QUERY) for p in self.engine.inventory()))
        scoped = self.engine.search(QUERY, lexical_only=True, limit=32, inventory=self.email_only_inventory(RAW_TARGET))
        self.assertEqual([(hit.path, hit.source) for hit in scoped.candidates], [(RAW_TARGET, "sqlite_metadata")])


class SourceScopeCallbackTests(SourceScopeFixture):
    def test_legacy_semantic_callback_receives_a_workspace_sized_request_for_a_subset(self):
        self.populate("raw/general", "body", RAW_TARGET, "body")
        rows = [{"path": p, "score": 1.0} for p in self.engine.inventory() if p != RAW_TARGET]
        rows.append({"path": RAW_TARGET, "score": 0.5})
        self.engine = UnifiedRetrieval(self.root, semantic_search_fn=lambda _query, n: rows[:n], profile="baseline")
        self.assert_full_workspace_excludes_target(RAW_TARGET, limit=48)
        scoped = self.engine.search(QUERY, limit=48, inventory=self.email_only_inventory(RAW_TARGET))
        self.assertEqual([(hit.path, hit.source) for hit in scoped.candidates], [(RAW_TARGET, "onnx_semantic")])


@unittest.skipUnless(all(find_spec(p) for p in ("numpy", "onnx", "onnxruntime", "tokenizers")),
                     "requires optional local ONNX packages")
class SourceScopeVectorTests(SourceScopeFixture):
    def setUp(self):
        super().setUp()
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers

        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        tokenizer = Tokenizer(models.WordLevel(
            {"[UNK]": 0, "strong": 1, "weak": 2, "mail": 3, QUERY: 4}, unk_token="[UNK]",
        ))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(self.root / "tokenizer.json"))
        graph = helper.make_graph(
            [helper.make_node("Gather", ["weights", "input_ids"], ["output"])], "test",
            [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", 16])],
            [helper.make_tensor_value_info("output", TensorProto.FLOAT, ["batch", 16, 2])],
            [helper.make_tensor("weights", TensorProto.FLOAT, [5, 2], [0, 0, 1, 0, 0, 1, 1, 1, 1, 0])],
        )
        save_model(helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]),
                   self.root / "model.onnx")
        self.config = dict(modelPath="model.onnx", tokenizerPath="tokenizer.json", maxSequenceLength=16)

    def assert_scoped_semantic_hit(self, target, *, passage=False):
        scoped = self.engine.search(QUERY, limit=48, inventory=self.email_only_inventory(target))
        self.assertEqual(scoped.warnings, [])
        self.assertTrue(scoped.metadata["onnxUsed"])
        self.assertEqual([(hit.path, hit.source) for hit in scoped.candidates], [(target, "onnx_semantic")])
        self.assertEqual(scoped.metadata["passageHits"], int(passage))
        if passage:
            self.assertGreater(scoped.candidates[0].passage.start, 0)

    def test_primary_vector_filters_in_numpy_and_bootstrap_scorers(self):
        self.populate("wiki/sources/general", "strong", WIKI_TARGET, "mail")
        prepare(self.root, self.config, passages=False)
        full = self.assert_full_workspace_excludes_target(WIKI_TARGET, limit=48)
        self.assertTrue(full.metadata["onnxUsed"])
        self.assert_scoped_semantic_hit(WIKI_TARGET)
        with patch("studio.core.vector_search._MIN_CHUNKS", DISTRACTORS + 2):
            self.assert_scoped_semantic_hit(WIKI_TARGET)

    def test_supplemental_vectors_filter_before_limit(self):
        self.populate("raw/general", "strong", RAW_TARGET, "mail")
        info = prepare(self.root, self.config, passages=False)
        self.assertEqual(info["extra"]["documents"], DISTRACTORS + 1)
        full = self.assert_full_workspace_excludes_target(RAW_TARGET, limit=48)
        self.assertTrue(full.metadata["onnxUsed"])
        self.assert_scoped_semantic_hit(RAW_TARGET)

    def test_overflow_passages_filter_before_limit(self):
        leading = "weak " * 32
        self.populate("wiki/sources/general", leading + "strong " * 18, WIKI_TARGET, leading + "mail " * 18)
        info = prepare(self.root, self.config, passages=True)
        self.assertEqual(info["passages"]["extendedChunks"], DISTRACTORS + 1)
        full = self.assert_full_workspace_excludes_target(WIKI_TARGET, limit=48)
        self.assertEqual(full.metadata["passageHits"], 48)
        self.assert_scoped_semantic_hit(WIKI_TARGET, passage=True)
