"""Optimized semantic scoring must agree with bootstrap on real SQLite rows."""
from contextlib import closing
import hashlib
from importlib.util import find_spec
from pathlib import Path
import random
import runpy
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from studio.core.retrieval import WikiBootstrapBinding
from studio.core.vector_search import semantic_batch, semantic_candidates


class VectorSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = WikiBootstrapBinding._load_module(Path.cwd())
        bootstrap = runpy.run_path(str(Path(self.mod.__file__).with_name("bootstrap_llm_wiki.py")))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(bootstrap["sqlite_operational_schema_sql"]())
        self.provider = SimpleNamespace(
            model_identity="model", tokenizer_identity="tokenizer", preprocessing_identity="prefix",
            embed_query=Mock(side_effect=lambda q: self.queries[q]), close=Mock(),
        )
        self.queries = {"A": [1., 0.], "B": [0., 1.]}

    def add(self, page, vector, chunk=0, text="body"):
        page_id = str(page)
        chunk_id = f"{page_id}-{chunk}"
        path = f"wiki/{page:05}.md"
        if chunk == 0:
            self.db.execute("INSERT INTO pages VALUES (?,?,?,'concept','','')", (page_id, path, page_id))
            self.db.execute("INSERT INTO documents VALUES (?,?,?,?,'',1)", (page_id, page_id, path, page_id))
        self.db.execute("INSERT INTO chunks VALUES (?,?,?,'Heading',1,1,0,1,?,'hash')",
                        (chunk_id, page_id, chunk, text))
        packed = self.mod.pack_vector(vector)
        self.db.execute("INSERT INTO chunk_embeddings VALUES (?,'hash','model','tokenizer','prefix',?,?,?,'')",
                        (chunk_id, len(vector), packed, hashlib.sha256(packed).hexdigest()))

    def canonical(self, query, limit):
        return self.mod.semantic_rows(self.db, self.queries[query], "model", "tokenizer", limit, "prefix")

    @unittest.skipUnless(find_spec("numpy"), "optional NumPy acceleration")
    def test_large_batch_matches_live_and_canonical_including_ties_and_repeated_pages(self):
        rng = random.Random(410)
        self.queries = {q: [rng.random() - .5 for _ in range(48)] for q in ("A", "B")}
        for page in reversed(range(1040)):
            self.add(page, [rng.random() - .5 for _ in range(48)])
        # Many tied chunks span block boundaries, including a legacy blank row.
        for i in range(1, 30):
            self.add(0, self.queries["A"], i)
        for i in range(1, 24):
            self.add(i, self.queries["A"], 1)
        self.add(1040, [10 * x for x in self.queries["A"]], text=" \n ")
        expected = {q: self.canonical(q, 12) for q in self.queries}
        statements = []
        self.db.set_trace_callback(statements.append)
        with (patch("studio.core.vector_search._BLOCK_ROWS", 263),
              patch.object(self.mod, "semantic_rows", side_effect=AssertionError("unexpected fallback"))):
            result = semantic_batch(self.db, ["A", "B", "A"], self.provider, 12, self.mod)
            self.assertEqual(result, expected)
            self.assertEqual(self.provider.embed_query.call_count, 2)
            self.assertEqual(sum("FROM chunk_embeddings" in sql for sql in statements), 1)
            args = SimpleNamespace(query="B", limit=12)
            with patch.object(self.mod, "provider_from_config", return_value=self.provider):
                self.assertEqual(semantic_candidates(self.db, args, None, self.mod), expected["B"])
            self.provider.close.assert_called_once()

    @unittest.skipUnless(find_spec("numpy"), "optional NumPy acceleration")
    def test_near_boundary_scores_use_python_sum_before_truncation(self):
        # Permutations of cancellation-prone terms can change order under a
        # vectorized sum. Keep the exact best chunk even for a limit of one.
        self.queries["A"] = [1.] * 24
        rng = random.Random(412)
        for page in range(270):
            values = [1., -1., 1.e-16, 2.e-17] * 6
            rng.shuffle(values)
            self.add(page, values)
        expected = self.canonical("A", 1)
        actual = semantic_batch(self.db, ["A"], self.provider, 1, self.mod)
        self.assertEqual(actual["A"], expected)

    @unittest.skipUnless(find_spec("numpy"), "optional NumPy acceleration")
    def test_invalid_rows_fail_even_below_cutoff_and_after_successful_search(self):
        for page in range(300):
            self.add(page, [1., 0.])
        self.add(300, [-1., 0.])

        def search():
            return semantic_batch(self.db, ["A"], self.provider, 1, self.mod)

        self.assertEqual(search()["A"], self.canonical("A", 1))
        for vector, message in (([0., 0.], "non-zero"), ([float("nan"), 0.], "finite"),
                                ([float("inf"), 0.], "finite"), ([1.], "byte length")):
            with self.subTest(message=message):
                packed = self.mod.pack_vector(vector)
                self.db.execute("UPDATE chunk_embeddings SET vector=?, vector_fingerprint=? WHERE chunk_id='300-0'",
                                (packed, hashlib.sha256(packed).hexdigest()))
                with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, message):
                    search()
        self.db.execute("UPDATE chunk_embeddings SET vector_fingerprint='bad' WHERE chunk_id='300-0'")
        with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, "fingerprint"):
            search()
        for column in ("model_identity", "tokenizer_identity", "preprocessing_identity", "chunk_hash", "dimensions"):
            with self.subTest(column=column):
                self.db.execute("SAVEPOINT change")
                value = 3 if column == "dimensions" else "changed"
                self.db.execute(f"UPDATE chunk_embeddings SET {column}=? WHERE chunk_id='300-0'", (value,))
                with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, "incomplete"):
                    search()
                self.db.execute("ROLLBACK TO change")
                self.db.execute("RELEASE change")
        self.queries["A"] = [0., 0.]
        with self.assertRaisesRegex(self.mod.SemanticLaneUnavailable, "positive"):
            search()

    def test_numpy_missing_uses_bootstrap(self):
        for page in range(300):
            self.add(page, [1., 0.])
        expected = self.canonical("A", 8)
        with (patch.dict(sys.modules, numpy=None),
              patch.object(self.mod, "semantic_rows", wraps=self.mod.semantic_rows) as scorer):
            self.assertEqual(semantic_batch(self.db, ["A"], self.provider, 8, self.mod)["A"], expected)
            scorer.assert_called_once()
