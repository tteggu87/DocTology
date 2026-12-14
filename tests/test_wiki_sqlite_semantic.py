from __future__ import annotations

import builtins
import argparse
import hashlib
import importlib.util
import io
import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = (
    ROOT
    / ".agents"
    / "skills"
    / "llm-wiki-bootstrap"
    / "scripts"
    / "bootstrap_llm_wiki.py"
)


def load_module(name: str, path: Path):
    if path.name == "wiki_retrieval.py":
        sys.modules.pop("reindex_sqlite_operational", None)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ONNX_PACKAGES = ("onnx", "onnxruntime", "tokenizers", "numpy")
HAS_ONNX_PACKAGES = all(importlib.util.find_spec(name) for name in ONNX_PACKAGES)
SMOKE_MODEL = os.environ.get("WIKI_ONNX_MODEL")
SMOKE_TOKENIZER = os.environ.get("WIKI_TOKENIZER")


class FakeEmbedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            if "Alpha" in text:
                vectors.append([3.0, 0.0])
            elif "Beta" in text:
                vectors.append([0.0, 2.0])
            else:
                vectors.append([-1.0, 0.0])
        return vectors


class RecordingFakeEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return super().embed(texts)


class RefreshFakeProvider(RecordingFakeEmbedder):
    model_identity = "fake-model-v1"
    tokenizer_identity = "fake-tokenizer-v1"
    preprocessing_identity = "fake-preprocessing-v1"


class FakeEncoding:
    def __init__(self, width: int) -> None:
        self.ids = list(range(width))
        self.attention_mask = [1] * width
        self.type_ids = [0] * width


class RecordingTokenizer:
    def __init__(self, maximum: int) -> None:
        self.maximum = maximum
        self.batch_sizes: list[int] = []

    def encode_batch(self, texts: list[str]) -> list[FakeEncoding]:
        self.batch_sizes.append(len(texts))
        return [FakeEncoding(min(len(text), self.maximum)) for text in texts]


class FakeInput:
    def __init__(self, name: str) -> None:
        self.name = name


class RecordingSession:
    def __init__(self) -> None:
        self.input_shapes: list[tuple[int, int]] = []

    def get_inputs(self) -> list[FakeInput]:
        return [FakeInput("input_ids"), FakeInput("attention_mask")]

    def run(self, _outputs, feed):
        batch, width = feed["input_ids"].shape
        self.input_shapes.append((batch, width))
        return [FakeOutput(batch, width, 2)]


class FakeArray:
    def __init__(self, rows: list[list[int]]) -> None:
        self.rows = rows
        self.shape = (len(rows), len(rows[0]) if rows else 0)


class FakeNumpy:
    int64 = "int64"

    @staticmethod
    def asarray(rows: list[list[int]], *, dtype: str) -> FakeArray:
        if dtype != FakeNumpy.int64:
            raise TypeError(f"unexpected dtype: {dtype}")
        return FakeArray(rows)


class FakeOutput:
    ndim = 3

    def __init__(self, batch: int, width: int, dimensions: int) -> None:
        self.shape = (batch, width, dimensions)

    def tolist(self) -> list[list[list[float]]]:
        batch, width, dimensions = self.shape
        return [[[1.0] * dimensions for _ in range(width)] for _ in range(batch)]


class WikiSqliteSemanticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bootstrap = load_module("bootstrap_for_semantic_test", BOOTSTRAP_PATH)

    def setUp(self) -> None:
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name) / "vault"
        self.bootstrap.scaffold(self.root, force=False, profile="wiki-only")
        concepts = self.root / "wiki" / "concepts"
        (concepts / "alpha.md").write_text("# Alpha\nVector one.\n", encoding="utf-8")
        (concepts / "beta.md").write_text("# Beta\nVector two.\n", encoding="utf-8")
        self.run_cli("rebuild")
        sys.path.insert(0, str(self.root / "scripts"))
        self.addCleanup(lambda: sys.path.remove(str(self.root / "scripts")))
        self.retrieval = load_module(
            f"wiki_retrieval_semantic_test_{id(self)}",
            self.root / "scripts" / "wiki_retrieval.py",
        )

    def run_cli(
        self, *arguments: str, expected_returncode: int = 0
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [
                sys.executable,
                str(self.root / "scripts" / "wiki_retrieval.py"),
                "--repo-root",
                str(self.root),
                *arguments,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected_returncode, result.stderr)
        return result

    def invoke(self, *arguments: str) -> dict:
        args = self.retrieval.build_parser().parse_args(list(arguments))
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            self.assertEqual(args.handler(self.root, args), 0)
        return json.loads(output.getvalue())

    def persist_fake_embeddings(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        result = self.retrieval.persist_embeddings(
            connection, FakeEmbedder(), "fake-model-v1", "fake-tokenizer-v1"
        )
        self.assertEqual(result["dimensions"], 2)
        self.assertEqual(
            result["embedded_chunks"] + result["reused_chunks"],
            2,
        )
        return connection

    def test_embedding_persistence_binds_identity_hash_dimensions_and_fingerprint(
        self,
    ) -> None:
        with self.persist_fake_embeddings() as connection:
            rows = connection.execute(
                """
                SELECT e.*, c.content_hash current_hash
                FROM chunk_embeddings e JOIN chunks c ON c.id = e.chunk_id
                ORDER BY e.chunk_id
                """
            ).fetchall()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["chunk_hash"], row["current_hash"])
            self.assertEqual(row["model_identity"], "fake-model-v1")
            self.assertEqual(row["tokenizer_identity"], "fake-tokenizer-v1")
            self.assertEqual(
                row["preprocessing_identity"],
                self.retrieval.DEFAULT_PREPROCESSING_IDENTITY,
            )
            self.assertEqual(row["dimensions"], 2)
            self.assertEqual(
                row["vector_fingerprint"], hashlib.sha256(row["vector"]).hexdigest()
            )

    def test_embedding_persistence_streams_missing_chunks_in_bounded_batches(
        self,
    ) -> None:
        concepts = self.root / "wiki" / "concepts"
        for index in range(129):
            (concepts / f"bulk-{index}.md").write_text(
                f"# Bulk {index}\nVector payload {index}.\n", encoding="utf-8"
            )
        self.run_cli("rebuild")
        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        embedder = RecordingFakeEmbedder()
        result = self.retrieval.persist_embeddings(
            connection, embedder, "fake-model-v1", "fake-tokenizer-v1"
        )

        expected = 131
        self.assertEqual(result["embedded_chunks"], expected)
        self.assertEqual(result["reused_chunks"], 0)
        self.assertEqual([len(batch) for batch in embedder.calls], [128, 3])
        self.assertEqual(
            connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[0],
            expected,
        )

    def test_rebuild_reuses_only_current_structurally_valid_vectors(self) -> None:
        with self.persist_fake_embeddings():
            pass

        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                2,
            )

        alpha = self.root / "wiki" / "concepts" / "alpha.md"
        alpha.write_text("# Alpha\nVector one changed.\n", encoding="utf-8")
        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            carried = connection.execute(
                """
                SELECT p.title
                FROM chunk_embeddings e
                JOIN chunks c ON c.id = e.chunk_id
                JOIN documents d ON d.id = c.document_id
                JOIN pages p ON p.id = d.page_id
                """
            ).fetchall()
        self.assertEqual(carried, [("Beta",)])

        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        embedder = RecordingFakeEmbedder()
        result = self.retrieval.persist_embeddings(
            connection, embedder, "fake-model-v1", "fake-tokenizer-v1"
        )
        connection.close()
        self.assertEqual(result["reused_chunks"], 1)
        self.assertEqual(result["embedded_chunks"], 1)
        self.assertEqual(len(embedder.calls), 1)
        self.assertEqual(len(embedder.calls[0]), 1)
        self.assertIn("changed", embedder.calls[0][0])

        (self.root / "wiki" / "concepts" / "beta.md").unlink()
        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                1,
            )
            connection.execute(
                "UPDATE chunk_embeddings SET vector_fingerprint = 'corrupt'"
            )
            connection.commit()
        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                0,
            )

    def test_embedding_identity_change_never_reuses_prior_model_vectors(self) -> None:
        with self.persist_fake_embeddings():
            pass
        self.run_cli("rebuild")
        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        embedder = RecordingFakeEmbedder()

        result = self.retrieval.persist_embeddings(
            connection, embedder, "fake-model-v2", "fake-tokenizer-v1"
        )

        self.assertEqual(result["reused_chunks"], 0)
        self.assertEqual(result["embedded_chunks"], 2)
        self.assertEqual(len(embedder.calls[0]), 2)
        self.assertEqual(
            connection.execute(
                "SELECT count(*) FROM chunk_embeddings WHERE model_identity = ?",
                ("fake-model-v2",),
            ).fetchone()[0],
            2,
        )
        self.assertEqual(
            connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[0],
            2,
        )
        self.assertEqual(
            [
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT model_identity FROM chunk_embeddings"
                )
            ],
            ["fake-model-v2"],
        )
        connection.close()

    def test_rebuild_rejects_inconsistent_cohort_dimensions(self) -> None:
        with self.persist_fake_embeddings() as connection:
            row = connection.execute(
                "SELECT rowid, vector FROM chunk_embeddings ORDER BY rowid LIMIT 1"
            ).fetchone()
            shortened = bytes(row["vector"])[:4]
            connection.execute(
                """
                UPDATE chunk_embeddings
                SET dimensions = 1, vector = ?, vector_fingerprint = ?
                WHERE rowid = ?
                """,
                (shortened, hashlib.sha256(shortened).hexdigest(), row["rowid"]),
            )
            connection.commit()

        self.run_cli("rebuild")

        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                0,
            )

    def test_carry_forward_failure_preserves_prior_readable_index(self) -> None:
        with self.persist_fake_embeddings():
            pass
        database = self.root / "state" / "wiki_index.sqlite"

        with (
            mock.patch.object(
                self.retrieval.indexer,
                "carry_forward_embeddings",
                side_effect=sqlite3.DatabaseError("carry failed"),
            ),
            self.assertRaises(sqlite3.DatabaseError),
        ):
            self.retrieval.indexer.rebuild(
                self.root, self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD
            )

        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                2,
            )
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )

    def test_internal_carry_forward_read_error_preserves_prior_index(self) -> None:
        with self.persist_fake_embeddings():
            pass
        database = self.root / "state" / "wiki_index.sqlite"
        original_connect = sqlite3.connect

        def fail_read_only_connect(database_name, *args, **kwargs):
            if str(database_name).startswith("file:") and kwargs.get("uri"):
                raise sqlite3.DatabaseError("internal carry read failed")
            return original_connect(database_name, *args, **kwargs)

        with (
            mock.patch.object(
                self.retrieval.indexer.sqlite3,
                "connect",
                side_effect=fail_read_only_connect,
            ),
            self.assertRaisesRegex(sqlite3.DatabaseError, "internal carry read failed"),
        ):
            self.retrieval.indexer.rebuild(
                self.root, self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD
            )

        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                2,
            )
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )

    def test_internal_carry_forward_os_error_preserves_prior_index(self) -> None:
        with self.persist_fake_embeddings():
            pass
        database = self.root / "state" / "wiki_index.sqlite"
        original_open = Path.open

        def fail_existing_index_read(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if path == database and mode == "rb":
                raise OSError("internal carry file read failed")
            return original_open(path, *args, **kwargs)

        with (
            mock.patch.object(
                Path,
                "open",
                autospec=True,
                side_effect=fail_existing_index_read,
            ),
            self.assertRaisesRegex(OSError, "internal carry file read failed"),
        ):
            self.retrieval.indexer.rebuild(
                self.root, self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD
            )

        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                2,
            )
            self.assertEqual(
                connection.execute("PRAGMA quick_check").fetchone()[0], "ok"
            )

    def test_non_finite_vectors_are_never_reused_or_served(self) -> None:
        with self.persist_fake_embeddings() as connection:
            rowid = connection.execute(
                "SELECT rowid FROM chunk_embeddings ORDER BY rowid LIMIT 1"
            ).fetchone()[0]
            invalid = struct.pack("<2f", float("nan"), 0.0)
            connection.execute(
                """
                UPDATE chunk_embeddings
                SET vector = ?, vector_fingerprint = ?
                WHERE rowid = ?
                """,
                (invalid, hashlib.sha256(invalid).hexdigest(), rowid),
            )
            connection.execute(
                """
                UPDATE index_metadata SET value = ?
                WHERE key = 'semantic_cohort_fingerprint'
                """,
                (self.retrieval.indexer.semantic_cohort_fingerprint(connection),),
            )
            connection.commit()

            with self.assertRaisesRegex(
                self.retrieval.SemanticLaneUnavailable, "finite values"
            ):
                self.retrieval.semantic_rows(
                    connection,
                    [1.0, 0.0],
                    "fake-model-v1",
                    "fake-tokenizer-v1",
                    10,
                )

        status = json.loads(self.run_cli("status").stdout)
        self.assertEqual(status["semantic_lane"], "unavailable")
        self.assertIn("vector_values", status["semantic_reasons"])
        doctor = json.loads(self.run_cli("doctor", expected_returncode=1).stdout)
        self.assertIn("vector_values", doctor["stale_reasons"])

        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        embedder = RecordingFakeEmbedder()
        result = self.retrieval.persist_embeddings(
            connection, embedder, "fake-model-v1", "fake-tokenizer-v1"
        )
        connection.close()
        self.assertEqual(result["reused_chunks"], 1)
        self.assertEqual(result["embedded_chunks"], 1)

        with self.persist_fake_embeddings() as connection:
            rowid = connection.execute(
                "SELECT rowid FROM chunk_embeddings ORDER BY rowid LIMIT 1"
            ).fetchone()[0]
            invalid = struct.pack("<2f", float("inf"), 0.0)
            connection.execute(
                """
                UPDATE chunk_embeddings
                SET vector = ?, vector_fingerprint = ?
                WHERE rowid = ?
                """,
                (invalid, hashlib.sha256(invalid).hexdigest(), rowid),
            )
            connection.commit()
        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                1,
            )

    def test_zero_vectors_are_never_attested_reused_or_served(self) -> None:
        with self.persist_fake_embeddings() as connection:
            rowid = connection.execute(
                "SELECT rowid FROM chunk_embeddings ORDER BY rowid LIMIT 1"
            ).fetchone()[0]
            zero = struct.pack("<2f", 0.0, 0.0)
            connection.execute(
                """
                UPDATE chunk_embeddings
                SET vector = ?, vector_fingerprint = ?
                WHERE rowid = ?
                """,
                (zero, hashlib.sha256(zero).hexdigest(), rowid),
            )
            connection.execute(
                """
                UPDATE index_metadata SET value = ?
                WHERE key = 'semantic_cohort_fingerprint'
                """,
                (self.retrieval.indexer.semantic_cohort_fingerprint(connection),),
            )
            connection.commit()

            with self.assertRaisesRegex(
                self.retrieval.SemanticLaneUnavailable, "non-zero magnitude"
            ):
                self.retrieval.semantic_rows(
                    connection,
                    [1.0, 0.0],
                    "fake-model-v1",
                    "fake-tokenizer-v1",
                    10,
                )
            with self.assertRaisesRegex(
                self.retrieval.indexer.RebuildError, "finite non-zero vectors"
            ):
                self.retrieval.indexer.attest_semantic_vectors(connection)

        status = json.loads(self.run_cli("status").stdout)
        self.assertEqual(status["semantic_lane"], "unavailable")
        self.assertIn("vector_values", status["semantic_reasons"])
        doctor = json.loads(self.run_cli("doctor", expected_returncode=1).stdout)
        self.assertIn("vector_values", doctor["stale_reasons"])

        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        result = self.retrieval.persist_embeddings(
            connection,
            RecordingFakeEmbedder(),
            "fake-model-v1",
            "fake-tokenizer-v1",
        )
        connection.close()
        self.assertEqual(result["reused_chunks"], 1)
        self.assertEqual(result["embedded_chunks"], 1)

        with self.persist_fake_embeddings() as connection:
            rowid = connection.execute(
                "SELECT rowid FROM chunk_embeddings ORDER BY rowid LIMIT 1"
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE chunk_embeddings
                SET vector = ?, vector_fingerprint = ?
                WHERE rowid = ?
                """,
                (zero, hashlib.sha256(zero).hexdigest(), rowid),
            )
            connection.commit()
        self.run_cli("rebuild")
        with sqlite3.connect(self.root / "state" / "wiki_index.sqlite") as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[
                    0
                ],
                1,
            )

    def test_exact_cosine_order_excludes_stale_vectors_and_dimension_mismatch(
        self,
    ) -> None:
        with self.persist_fake_embeddings() as connection:
            ordered = self.retrieval.semantic_rows(
                connection, [1.0, 0.0], "fake-model-v1", "fake-tokenizer-v1", 10
            )
            self.assertEqual(ordered[0]["title"], "Alpha")
            self.assertGreater(
                ordered[0]["semantic_score"], ordered[1]["semantic_score"]
            )

            connection.execute(
                "UPDATE chunk_embeddings SET chunk_hash = 'stale' WHERE chunk_id = ?",
                (ordered[0]["chunk_id"],),
            )
            connection.commit()
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                self.retrieval.semantic_rows(
                    connection,
                    [1.0, 0.0],
                    "fake-model-v1",
                    "fake-tokenizer-v1",
                    10,
                )
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                self.retrieval.semantic_rows(
                    connection,
                    [1.0, 0.0, 0.0],
                    "fake-model-v1",
                    "fake-tokenizer-v1",
                    10,
                )

    def test_provider_is_lazy_and_missing_optional_runtime_is_graceful(self) -> None:
        model = self.root / "model.onnx"
        tokenizer = self.root / "tokenizer.json"
        model.write_bytes(b"model")
        tokenizer.write_text("{}", encoding="utf-8")
        provider = self.retrieval.OnnxSemanticProvider(model, tokenizer)

        real_import = builtins.__import__

        def guarded_import(name, *args, **kwargs):
            if name == "onnxruntime":
                raise ImportError("not installed for test")
            return real_import(name, *args, **kwargs)

        with (
            mock.patch("builtins.__import__", side_effect=guarded_import),
            mock.patch.object(type(provider), "model_identity", "fixture"),
            self.assertRaisesRegex(self.retrieval.SemanticLaneUnavailable, "onnxruntime"),
        ):
            provider.embed(["query"])

        unavailable = self.run_cli("semantic", "query", expected_returncode=1)
        self.assertEqual(json.loads(unavailable.stdout)["semantic_lane"], "unavailable")
        lexical = self.run_cli("search", "Alpha", "--hops", "0")
        self.assertEqual(json.loads(lexical.stdout)["results"][0]["title"], "Alpha")

        both = self.run_cli("search", "Alpha", "--mode", "both", "--hops", "0")
        payload = json.loads(both.stdout)
        self.assertEqual(payload["semantic_lane"], "unavailable")
        self.assertEqual(payload["lanes"]["lexical"]["anchors"][0]["title"], "Alpha")
        self.assertEqual(payload["lanes"]["semantic"]["anchors"], [])
        self.assertIn("reason", payload["lanes"]["semantic"])

    def test_standalone_semantic_checks_current_markdown_before_provider(self) -> None:
        alpha = self.root / "wiki" / "concepts" / "alpha.md"
        alpha.write_text("# Alpha\nStale vector source.\n", encoding="utf-8")
        args = argparse.Namespace(query="query", limit=10)
        with (
            mock.patch.object(
                self.retrieval,
                "semantic_provider",
                side_effect=AssertionError("stale semantic search must not load ONNX"),
            ),
            self.assertRaisesRegex(self.retrieval.IndexStateError, "stale"),
        ):
            self.retrieval.command_semantic(self.root, args)

    def test_artifact_reads_and_dependency_loader_failures_are_lane_unavailable(
        self,
    ) -> None:
        model = self.root / "model.onnx"
        tokenizer = self.root / "tokenizer.json"
        model.write_bytes(b"model")
        tokenizer.write_text("{}", encoding="utf-8")
        provider = self.retrieval.OnnxSemanticProvider(model, tokenizer)

        with mock.patch.object(Path, "open", side_effect=OSError("read denied")):
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                _ = provider.model_identity

        with mock.patch("builtins.__import__", side_effect=OSError("loader failed")):
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                provider.embed(["query"])

    def test_onnx_provider_bounds_tokenizer_width_and_batch_size(self) -> None:
        provider = self.retrieval.OnnxSemanticProvider(
            self.root / "unused.onnx",
            self.root / "unused-tokenizer.json",
            max_sequence_length=5,
            batch_size=2,
        )
        tokenizer = RecordingTokenizer(maximum=1000)
        session = RecordingSession()
        provider._tokenizer = tokenizer
        provider._session = session
        provider._numpy = FakeNumpy

        vectors = provider.embed(["a" * 100] * 5)

        self.assertEqual(len(vectors), 5)
        self.assertEqual(tokenizer.batch_sizes, [2, 2, 1])
        self.assertEqual(session.input_shapes, [(2, 5), (2, 5), (1, 5)])

    def test_windows_artifact_key_stable_across_stat_and_fstat(self) -> None:
        key = self.retrieval._artifact_stat_key
        values = dict(st_dev=1, st_ino=2, st_size=3, st_mtime_ns=4)
        path_info = SimpleNamespace(**values, st_birthtime_ns=5, st_ctime_ns=5)
        file_info = SimpleNamespace(**values, st_birthtime_ns=5, st_ctime_ns=9)
        with mock.patch.object(self.retrieval, "_WINDOWS", True):
            self.assertEqual(key(path_info), (1, 2, 3, 4, 5))
            self.assertEqual(key(path_info), key(file_info))
            self.assertEqual(key(SimpleNamespace(**values, st_ctime_ns=9)), (1, 2, 3, 4, 0))
            for field in (*values, "st_birthtime_ns"):
                replacement = SimpleNamespace(**{**vars(file_info), field: 42})
                self.assertNotEqual(key(path_info), key(replacement))
        with mock.patch.object(self.retrieval, "_WINDOWS", False):
            self.assertNotEqual(key(path_info), key(file_info))

    def test_windows_artifact_restored_mtime_requires_content_recheck(self) -> None:
        tokenizer = self.root / "tokenizer.json"
        tokenizer.write_bytes(b"ABCD")
        # Make creation time and ChangeTime diverge even on a fast NTFS volume.
        os.utime(tokenizer, (1_700_000_000, 1_700_000_000))
        before = tokenizer.stat()
        provider = self.retrieval.OnnxSemanticProvider(Path("model"), tokenizer)
        self.addCleanup(provider.close)
        with mock.patch.object(self.retrieval, "_WINDOWS", True):
            with tokenizer.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                self.assertEqual(self.retrieval._artifact_stat_key(before),
                                 self.retrieval._artifact_stat_key(opened))
            self.assertTrue(provider.tokenizer_identity.endswith(hashlib.sha256(b"ABCD").hexdigest()))
            provider.verify_artifacts(before_use=True)
            with tokenizer.open("r+b") as handle:
                handle.write(b"EFGH")
            os.utime(tokenizer, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(self.retrieval._artifact_stat_key(before),
                             self.retrieval._artifact_stat_key(tokenizer.stat()))
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                provider.verify_artifacts(before_use=True)
            with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                provider._stage_artifact(tokenizer, self.root / "staged.json")

    def test_streamed_identity_detects_same_stat_rewrite_on_next_operation(self) -> None:
        tokenizer = self.root / "tokenizer.json"
        payload = b"m" * (2 * 1024 * 1024 + 11)
        tokenizer.write_bytes(payload)
        before = tokenizer.stat()
        provider = self.retrieval.OnnxSemanticProvider(Path("model"), tokenizer)
        original_open = Path.open
        reads = []

        def open_artifact(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            wrapper = mock.MagicMock(wraps=stream)
            wrapper.__enter__.return_value = wrapper
            wrapper.__exit__.side_effect = stream.__exit__

            def read(size):
                reads.append(size)
                return stream.read(size)

            wrapper.read.side_effect = read
            return wrapper

        with (
            mock.patch.object(
                Path, "read_bytes", side_effect=AssertionError("whole-file read")
            ),
            mock.patch.object(Path, "open", autospec=True, side_effect=open_artifact),
        ):
            digest = provider.tokenizer_identity
            self.assertTrue(digest.endswith(hashlib.sha256(payload).hexdigest()))
            self.assertGreaterEqual(len(reads), 3)
            self.assertEqual(set(reads), {1024 * 1024})

        replacement = b"n" + payload[1:]
        tokenizer.write_bytes(replacement)
        os.utime(tokenizer, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = tokenizer.stat()
        self.assertEqual(before.st_ino, after.st_ino)
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)
        next_provider = self.retrieval.OnnxSemanticProvider(Path("model"), tokenizer)
        self.assertTrue(
            next_provider.tokenizer_identity.endswith(hashlib.sha256(replacement).hexdigest())
        )

    def test_padding_ids_follow_tokenizer_and_explicit_override(self) -> None:
        for explicit, configured, token_ids, expected in (
            (0, {"pad_id": 4}, {"<pad>": 9}, 0),
            (None, {"pad_id": 4}, {"<pad>": 9}, 4),
            (None, None, {"<pad>": 9, "[PAD]": 10}, 9),
            (None, {}, {"[PAD]": 10}, 10),
            (None, {}, {"<|endoftext|>": 11}, 11),
            (None, {}, {}, 0),
        ):
            with self.subTest(
                explicit=explicit, configured=configured, token_ids=token_ids
            ):
                provider = self.retrieval.OnnxSemanticProvider(
                    Path("model"), Path("tokenizer"), pad_token_id=explicit
                )
                tokenizer = RecordingTokenizer(5)
                tokenizer.padding = configured
                tokenizer.token_to_id = token_ids.get
                session = RecordingSession()
                provider._session, provider._tokenizer, provider._numpy = (
                    session,
                    tokenizer,
                    FakeNumpy,
                )
                provider._fixed_width = 3
                with mock.patch.object(session, "run", wraps=session.run) as run:
                    provider.embed(["a", "abc"])
                feed = run.call_args.args[1]
                self.assertEqual(feed["input_ids"].rows[0], [0, expected, expected])
                self.assertEqual(feed["attention_mask"].rows[0], [1, 0, 0])

    def test_cls_pooling_rejects_output_with_no_attended_tokens(self) -> None:
        provider = self.retrieval.OnnxSemanticProvider(
            Path("model"), Path("tokenizer"), pooling="cls"
        )
        provider._numpy = FakeNumpy
        provider._tokenizer = RecordingTokenizer(3)
        provider._session = RecordingSession()
        encoding = FakeEncoding(3)
        encoding.attention_mask = [0, 0, 0]

        with self.assertRaisesRegex(
            self.retrieval.SemanticLaneUnavailable,
            "CLS pooling requires an attended token",
        ):
            provider._infer_batch([encoding], 3)

    def test_prefix_and_pad_identity_distinguishes_legacy_padding(self) -> None:
        def identity(**kwargs):
            provider = self.retrieval.OnnxSemanticProvider(
                Path("model"), Path("tokenizer"), max_sequence_length=32, **kwargs
            )
            return provider.preprocessing_identity

        base = identity()
        self.assertNotEqual(
            base,
            "preprocess:max_sequence_length=32;output_index=0;pooling=attention_mask_mean",
        )
        self.assertEqual(
            base, identity(query_prefix="", document_prefix="", pad_token_id=None)
        )
        variants = [
            identity(query_prefix="q: "),
            identity(document_prefix="q: "),
            identity(pad_token_id=0),
        ]
        self.assertEqual(len(set([base, *variants])), 4)
        self.assertEqual(variants[0], identity(query_prefix="q: "))

    def test_preprocessing_identity_covers_sequence_output_and_pooling(self) -> None:
        base = self.retrieval.OnnxSemanticProvider(
            Path("model"), Path("tokenizer"), max_sequence_length=32
        )
        variants = (
            self.retrieval.OnnxSemanticProvider(
                Path("model"), Path("tokenizer"), max_sequence_length=64
            ),
            self.retrieval.OnnxSemanticProvider(
                Path("model"), Path("tokenizer"), output_index=1
            ),
            self.retrieval.OnnxSemanticProvider(
                Path("model"), Path("tokenizer"), pooling="cls"
            ),
        )
        self.assertEqual(
            len(
                {
                    base.preprocessing_identity,
                    *(item.preprocessing_identity for item in variants),
                }
            ),
            4,
        )

    def test_all_semantic_pipeline_exceptions_are_lane_unavailable(self) -> None:
        class RaisingTokenizer:
            def encode_batch(self, _texts):
                raise RuntimeError("tokenizer boom")

        class BrokenEncodingTokenizer:
            def encode_batch(self, _texts):
                return [object()]

        class RaisingInputsSession:
            def get_inputs(self):
                raise RuntimeError("inputs boom")

        class RaisingRunSession(RecordingSession):
            def run(self, _outputs, _feed):
                raise RuntimeError("inference boom")

        cases = (
            (RaisingTokenizer(), RecordingSession(), 0),
            (BrokenEncodingTokenizer(), RecordingSession(), 0),
            (RecordingTokenizer(5), RaisingInputsSession(), 0),
            (RecordingTokenizer(5), RaisingRunSession(), 0),
            (RecordingTokenizer(5), RecordingSession(), 1),
        )
        for tokenizer, session, output_index in cases:
            with self.subTest(session=type(session).__name__, output=output_index):
                provider = self.retrieval.OnnxSemanticProvider(
                    Path("model"), Path("tokenizer"), output_index=output_index
                )
                provider._tokenizer = tokenizer
                provider._session = session
                provider._numpy = FakeNumpy
                with self.assertRaises(self.retrieval.SemanticLaneUnavailable):
                    provider.embed(["query"])

    def test_status_never_reports_incomplete_or_corrupt_cohort_ready(self) -> None:
        with self.persist_fake_embeddings() as connection:
            connection.execute("DELETE FROM chunk_embeddings WHERE rowid = 1")
            connection.commit()
        partial = json.loads(self.run_cli("status").stdout)
        self.assertEqual(partial["state"], "ready")
        self.assertEqual(partial["semantic_lane"], "unavailable")
        self.assertIn("vector_rows", partial["semantic_reasons"])

        self.run_cli("rebuild")
        with self.persist_fake_embeddings() as connection:
            connection.execute(
                "UPDATE chunk_embeddings SET vector_fingerprint = 'corrupt'"
            )
            connection.commit()
        corrupt = json.loads(self.run_cli("status").stdout)
        self.assertEqual(corrupt["semantic_lane"], "unavailable")
        self.assertIn("vector_fingerprints", corrupt["semantic_reasons"])

    def test_doctor_rejects_corrupt_vector_fingerprints(self) -> None:
        with self.persist_fake_embeddings() as connection:
            connection.execute(
                "UPDATE chunk_embeddings SET vector_fingerprint = 'corrupt'"
            )
            connection.commit()
        result = self.run_cli("doctor", expected_returncode=1)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["state"], "stale")
        self.assertIn("vector_fingerprints", payload["stale_reasons"])
        self.assertEqual(payload["semantic_lane"], "unavailable")

    def test_doctor_rejects_stale_and_partial_embedding_cohorts(self) -> None:
        with self.persist_fake_embeddings() as connection:
            connection.execute(
                "UPDATE chunk_embeddings SET chunk_hash = 'stale' WHERE rowid = 1"
            )
            connection.commit()
        stale = self.run_cli("doctor", expected_returncode=1)
        self.assertIn("vector_rows", json.loads(stale.stdout)["stale_reasons"])

        self.run_cli("rebuild")
        with self.persist_fake_embeddings() as connection:
            connection.execute("DELETE FROM chunk_embeddings WHERE rowid = 1")
            connection.commit()
        partial = self.run_cli("doctor", expected_returncode=1)
        self.assertIn("vector_rows", json.loads(partial.stdout)["stale_reasons"])

    def test_lanes_keep_separate_ranks_and_deduplicate_lexical_first(self) -> None:
        concepts = self.root / "wiki" / "concepts"
        (concepts / "alpha.md").write_text(
            "# Alpha\nVector one links to [[shared]].\n", encoding="utf-8"
        )
        (concepts / "shared.md").write_text(
            "# Shared\nLinked context.\n", encoding="utf-8"
        )
        self.run_cli("rebuild")
        connection = sqlite3.connect(self.root / "state" / "wiki_index.sqlite")
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        result = self.retrieval.persist_embeddings(
            connection, FakeEmbedder(), "fake-model-v1", "fake-tokenizer-v1"
        )
        self.assertEqual(result["embedded_chunks"], 3)
        with connection:
            lexical = self.retrieval.lexical_rows(connection, "Alpha", 10)
            semantic = self.retrieval.semantic_rows(
                connection, [1.0, 0.0], "fake-model-v1", "fake-tokenizer-v1", 2
            )
            lexical, semantic = self.retrieval.prepare_lane_rows(lexical, semantic)
            self.retrieval.attach_lane_neighbors(
                connection, (lexical, semantic), 1, 5, 50
            )

        self.assertEqual([row["title"] for row in lexical], ["Alpha"])
        self.assertEqual([row["title"] for row in semantic], ["Beta"])
        self.assertEqual(lexical[0]["lane_rank"], 1)
        self.assertEqual(semantic[0]["lane_rank"], 1)
        self.assertEqual(semantic[0]["candidate_role"], "similarity_candidate")
        self.assertEqual(semantic[0]["provenance"]["truth_source"], "markdown")
        self.assertNotEqual(lexical[0]["chunk_id"], semantic[0]["chunk_id"])
        self.assertEqual([row["title"] for row in lexical[0]["neighbors"]], ["Shared"])
        self.assertEqual(
            lexical[0]["neighbors"][0]["provenance"]["relation"], "resolved_wikilink"
        )

    def test_search_freshness_uses_weakest_requested_lane_guarantee(self) -> None:
        semantic_row = {
            "chunk_id": "semantic-candidate",
            "page_id": "semantic-page",
            "path": "wiki/concepts/semantic.md",
            "title": "Semantic",
            "chunk_index": 0,
            "heading_path": "Semantic",
            "line_start": 1,
            "line_end": 2,
            "byte_start": 0,
            "byte_end": 1,
            "semantic_score": 1.0,
        }

        def query(mode: str) -> dict[str, object]:
            output = io.StringIO()
            args = argparse.Namespace(
                query="Alpha",
                mode=mode,
                limit=10,
                neighbor_limit=5,
                graph_cap=50,
                hops=0,
            )
            with (
                mock.patch.object(
                    self.retrieval, "semantic_candidates", return_value=[semantic_row]
                ),
                mock.patch("sys.stdout", output),
            ):
                self.assertEqual(self.retrieval.command_search(self.root, args), 0)
            return json.loads(output.getvalue())

        lexical = query("lexical")
        semantic = query("semantic")
        both = query("both")

        self.assertEqual(lexical["freshness"], "unchecked")
        self.assertEqual(lexical["lanes"]["lexical"]["freshness"], "unchecked")
        self.assertEqual(semantic["freshness"], "stat")
        self.assertEqual(semantic["lanes"]["semantic"]["freshness"], "stat")
        self.assertEqual(both["freshness"], "unchecked")
        self.assertEqual(both["lanes"]["lexical"]["freshness"], "unchecked")
        self.assertEqual(both["lanes"]["semantic"]["freshness"], "stat")

    def test_semantic_rows_select_best_chunk_per_page_before_limit(self) -> None:
        (self.root / "wiki/concepts/alpha.md").write_text(
            "# Alpha\n## One\nBeta first.\n## Two\nBeta second.\n", encoding="utf-8"
        )
        self.run_cli("rebuild", "--chunk-threshold", "23")
        connection = sqlite3.connect(self.root / "state/wiki_index.sqlite")
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        self.retrieval.persist_embeddings(
            connection, FakeEmbedder(), "model", "tokenizer"
        )
        rows = self.retrieval.semantic_rows(
            connection, [0.0, 1.0], "model", "tokenizer", 2
        )
        self.assertGreater(
            connection.execute("SELECT count(*) FROM chunks").fetchone()[0], 2
        )
        self.assertEqual([row["title"] for row in rows], ["Alpha", "Beta"])
        self.assertEqual(rows[0]["chunk_index"], 1)

    def test_vault_configuration_round_trip_precedence_and_clear(self) -> None:
        path = self.root / "state/retrieval_config.json"
        self.run_cli(
            "configure",
            "--model-path",
            "models/model.onnx",
            "--tokenizer-path",
            "tok.json",
            "--max-sequence-length",
            "81",
            "--batch-size",
            "3",
            "--query-prefix",
            "q: ",
        )
        self.run_cli("configure", "--document-prefix", "d: ")
        saved = json.loads(path.read_text())
        self.assertEqual(saved["document_prefix"], "d: ")
        self.assertEqual(saved["query_prefix"], "q: ")
        self.assertEqual(
            json.loads(self.run_cli("configure", "--show").stdout)["config"], saved
        )

        args = self.retrieval.build_parser().parse_args(
            ["search", "query", "--batch-size", "7"]
        )
        with mock.patch.dict(
            os.environ,
            {
                "WIKI_ONNX_BATCH_SIZE": "8",
                "WIKI_ONNX_OUTPUT_INDEX": "2",
                "WIKI_ONNX_MAX_SEQUENCE_LENGTH": "",
            },
        ):
            provider = self.retrieval.semantic_provider(args, repo_root=self.root)
        self.assertEqual(
            provider.model_path, (self.root / "models/model.onnx").resolve()
        )
        self.assertEqual(provider.tokenizer_path, (self.root / "tok.json").resolve())
        self.assertEqual(provider.batch_size, 7)
        self.assertEqual(provider.output_index, 2)
        self.assertEqual(provider.max_sequence_length, 81)
        self.assertEqual(provider.pooling, self.retrieval.DEFAULT_POOLING)
        self.assertEqual(provider.query_prefix, "q: ")
        self.assertEqual(provider.document_prefix, "d: ")
        self.run_cli("configure", "--clear")
        self.assertFalse(path.exists())
        self.assertEqual(
            json.loads(self.run_cli("configure", "--show").stdout)["config"], {}
        )

    def test_concurrent_configure_merges_updates_after_lock_release(self) -> None:
        first_ready, second_started = Event(), Event()
        real_lock = self.retrieval.indexer.sqlite_write_lock
        real_write = self.retrieval.write_onnx_config

        def write(path, config):
            if config.get("model_path") and "tokenizer_path" not in config:
                first_ready.set()
                self.assertTrue(second_started.wait(5), "second writer never started")
            real_write(path, config)

        def lock(repo_root):
            if first_ready.is_set():
                second_started.set()
            return real_lock(repo_root)

        def update(flag, value):
            args = self.retrieval.build_parser().parse_args(["configure", flag, value])
            return self.retrieval.command_configure(self.root, args)

        with (
            mock.patch.object(self.retrieval, "write_onnx_config", side_effect=write),
            mock.patch.object(self.retrieval.indexer, "sqlite_write_lock", side_effect=lock),
            mock.patch.object(self.retrieval, "emit"),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first = workers.submit(update, "--model-path", "one.onnx")
            self.assertTrue(first_ready.wait(5))
            second = workers.submit(update, "--tokenizer-path", "two.json")
            second.add_done_callback(lambda _: second_started.set())
            self.assertEqual(first.result(timeout=10), 0)
            self.assertEqual(second.result(timeout=10), 0)
        self.assertEqual(
            self.invoke("configure", "--show")["config"],
            {"model_path": "one.onnx", "tokenizer_path": "two.json"},
        )

    def test_auto_skips_stat_scan_without_configuration_or_vectors(self) -> None:
        with (
            mock.patch.object(
                self.retrieval.indexer,
                "source_stat_fingerprint",
                side_effect=AssertionError("Markdown stat scan"),
            ),
            mock.patch.object(
                self.retrieval,
                "semantic_candidates",
                side_effect=AssertionError("semantic search"),
            ),
        ):
            for flags in (
                (),
                ("--model-path", "missing.onnx", "--tokenizer-path", "missing.json"),
            ):
                result = self.invoke("search", "Alpha", "--mode", "auto", *flags)
                self.assertEqual(result["freshness"], "unchecked")
                self.assertEqual([row["title"] for row in result["results"]], ["Alpha"])
            self.persist_fake_embeddings().close()
            self.assertEqual(
                self.invoke("search", "Alpha", "--mode", "auto")["freshness"],
                "unchecked",
            )

    def test_auto_degrades_on_stale_artifacts_or_invalid_configuration(self) -> None:
        self.persist_fake_embeddings().close()
        self.run_cli(
            "configure",
            "--model-path",
            "missing.onnx",
            "--tokenizer-path",
            "missing.json",
        )
        path = self.root / "state/retrieval_config.json"
        for config in (path.read_text(), "{invalid"):
            path.write_text(config)
            result = self.invoke("search", "Alpha", "--mode", "auto")
            self.assertEqual(result["semantic_lane"], "unavailable")
            self.assertTrue(result["lanes"]["semantic"]["reason"])
            self.assertEqual([row["title"] for row in result["results"]], ["Alpha"])
            self.assertEqual(
                self.invoke("search", "Alpha")["results"][0]["title"], "Alpha"
            )
        refresh = self.invoke("refresh")
        self.assertEqual(refresh["lexical_status"], "ready")
        self.assertEqual(refresh["semantic_status"], "unavailable")

    def test_auto_and_both_keep_lexical_hits_when_markdown_disappears_during_stat(
        self,
    ) -> None:
        self.persist_fake_embeddings().close()
        self.run_cli(
            "configure", "--model-path", "model.onnx", "--tokenizer-path", "tok.json"
        )
        with mock.patch.object(
            self.retrieval.indexer,
            "source_stat_fingerprint",
            side_effect=FileNotFoundError("page moved during stat scan"),
        ):
            for mode in ("auto", "both"):
                result = self.invoke("search", "Alpha", "--mode", mode)
                self.assertEqual([row["title"] for row in result["results"]], ["Alpha"])
                self.assertEqual(result["semantic_lane"], "unavailable")
                self.assertIn("page moved", result["lanes"]["semantic"]["reason"])
            with self.assertRaisesRegex(
                (
                    OSError,
                    self.retrieval.IndexStateError,
                    self.retrieval.SemanticLaneUnavailable,
                ),
                "page moved",
            ):
                self.invoke("search", "Alpha", "--mode", "semantic")

    def test_auto_keeps_lexical_hits_on_vector_probe_database_error(self) -> None:
        self.persist_fake_embeddings().close()
        self.run_cli(
            "configure", "--model-path", "model.onnx", "--tokenizer-path", "tok.json"
        )
        open_index = self.retrieval.open_discovery_index
        denied = []

        def authorize(operation, table, _column, _database, _view):
            if operation == sqlite3.SQLITE_READ and table == "chunk_embeddings":
                denied.append(table)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def restricted_index(repo_root):
            connection = open_index(repo_root)
            connection.set_authorizer(authorize)
            return connection

        with mock.patch.object(
            self.retrieval, "open_discovery_index", side_effect=restricted_index
        ):
            result = self.invoke("search", "Alpha", "--mode", "auto")
        self.assertTrue(denied)
        self.assertEqual([row["title"] for row in result["results"]], ["Alpha"])
        self.assertEqual(result["semantic_lane"], "unavailable")
        self.assertTrue(result["lanes"]["semantic"]["reason"])

    def test_refresh_and_search_use_configured_document_and_query_prefixes(
        self,
    ) -> None:
        (self.root / "model.onnx").write_bytes(b"model")
        (self.root / "tokenizer.json").write_text("{}")
        self.run_cli(
            "configure",
            "--model-path",
            "model.onnx",
            "--tokenizer-path",
            "tokenizer.json",
            "--query-prefix",
            "query: ",
            "--document-prefix",
            "passage: ",
        )
        embedder = RecordingFakeEmbedder()
        with (
            mock.patch.object(self.retrieval.OnnxSemanticProvider, "model_identity", "fixture"),
            mock.patch.object(
                self.retrieval.OnnxSemanticProvider, "embed", side_effect=embedder.embed
            ),
        ):
            refresh = self.invoke("refresh")
            self.assertEqual(refresh["semantic_status"], "ready")
            self.assertEqual(refresh["embedded_chunks"], 2)
            self.assertTrue(
                all(text.startswith("passage: ") for text in embedder.calls[0])
            )

            for mode in ("both", "auto"):
                with self.subTest(mode=mode):
                    result = self.invoke(
                        "search", "Alpha", "--mode", mode, "--limit", "1"
                    )
                    self.assertEqual(
                        [r["title"] for r in result["results"]], ["Alpha", "Beta"]
                    )
                    self.assertEqual(
                        result["results"],
                        result["lanes"]["lexical"]["anchors"]
                        + result["lanes"]["semantic"]["anchors"],
                    )
                    self.assertEqual(
                        [r["lane_rank"] for r in result["results"]], [1, 1]
                    )
                    self.assertEqual(embedder.calls[-1], ["query: Alpha"])
                    with mock.patch.object(
                        self.retrieval,
                        "raw_fallback_lane",
                        side_effect=AssertionError("raw fallback"),
                    ):
                        miss = self.invoke(
                            "search", "unknown", "--mode", mode, "--raw-fallback"
                        )
                    self.assertEqual(miss["lanes"]["lexical"]["anchors"], [])
                    self.assertEqual(miss["lanes"]["raw"]["status"], "not_needed")
                    self.assertTrue(miss["lanes"]["semantic"]["anchors"])

            search = self.invoke("search", "Beta", "--mode", "semantic")
            self.assertEqual(search["results"], search["lanes"]["semantic"]["anchors"])
            self.assertEqual(search["results"][0]["title"], "Beta")
            self.assertEqual(
                self.invoke("semantic", "Alpha")["results"][0]["title"], "Alpha"
            )
            self.assertEqual(embedder.calls[-1], ["query: Alpha"])

    def test_missing_model_parser_degrades_semantics_and_retains_lexical_hits(
        self,
    ) -> None:
        self.persist_fake_embeddings().close()
        (self.root / "model.onnx").write_bytes(b"model")
        (self.root / "tokenizer.json").write_text("{}")
        self.run_cli(
            "configure",
            "--model-path",
            "model.onnx",
            "--tokenizer-path",
            "tokenizer.json",
        )
        with mock.patch.dict(sys.modules, {"onnx": None}):
            refresh = self.invoke("refresh")
            self.assertEqual(refresh["semantic_status"], "unavailable")
            self.assertIn("install", refresh["semantic_reason"].lower())
            self.assertIn("onnx", refresh["semantic_reason"].lower().split())
            auto = self.invoke("search", "Alpha", "--mode", "auto")
            self.assertEqual(auto["semantic_lane"], "unavailable")
            self.assertEqual([r["title"] for r in auto["results"]], ["Alpha"])

    def configure_padding_sensitive_model(
        self,
        *,
        external: bool,
        declare_attention_mask: bool = False,
        input_shape: tuple[int | str, int | str] = ("batch", "width"),
    ) -> Path:
        import numpy as np
        import onnx
        from onnx import TensorProto, helper, numpy_helper
        from tokenizers import Tokenizer, models, pre_tokenizers

        weights = np.array([[1, 1], [-1, 1], [3, 0], [0, 3]], dtype=np.float32)
        inputs = [
            helper.make_tensor_value_info("input_ids", TensorProto.INT64, input_shape)
        ]
        if declare_attention_mask:
            # Valid graphs may expose an input that does not affect this output.
            inputs.append(
                helper.make_tensor_value_info(
                    "attention_mask", TensorProto.INT64, input_shape
                )
            )
        graph = helper.make_graph(
            [
                helper.make_node("Gather", ["weights", "input_ids"], ["tokens"]),
                helper.make_node(
                    "ReduceMean", ["tokens"], ["embedding"], axes=[1], keepdims=0
                ),
            ],
            "padding_sensitive_embeddings",
            inputs,
            [
                helper.make_tensor_value_info(
                    "embedding", TensorProto.FLOAT, [input_shape[0], 2]
                )
            ],
            [numpy_helper.from_array(weights, name="weights")],
        )
        model = helper.make_model(
            graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]
        )
        model_path = self.root / "fixture.onnx"
        onnx.save_model(
            model,
            model_path,
            save_as_external_data=external,
            location="arbitrary-weight-file",
            size_threshold=0,
        )
        tokenizer = Tokenizer(
            models.WordLevel(
                {"[UNK]": 0, "[PAD]": 1, "Alpha": 2, "Beta": 3}, unk_token="[UNK]"
            )
        )
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(self.root / "tok.json"))
        concepts = self.root / "wiki/concepts"
        (concepts / "alpha.md").write_text("# Alpha\nAlpha\n", encoding="utf-8")
        (concepts / "beta.md").write_text("# Beta\nBeta Beta Beta\n", encoding="utf-8")
        self.run_cli(
            "configure", "--model-path", model_path.name, "--tokenizer-path", "tok.json"
        )
        return model_path

    def stored_page_vectors(self) -> dict[str, tuple[float, float]]:
        with closing(
            sqlite3.connect(self.root / "state/wiki_index.sqlite")
        ) as connection:
            rows = connection.execute(
                """SELECT p.title, e.vector FROM chunk_embeddings e
                   JOIN chunks c ON c.id = e.chunk_id JOIN documents d ON d.id = c.document_id
                   JOIN pages p ON p.id = d.page_id"""
            )
            return {title: struct.unpack("<2f", vector) for title, vector in rows}

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_cls_pooling_skips_padding_and_reembeds_legacy_vectors(self) -> None:
        import onnx
        from onnx import TensorProto, helper
        from tokenizers import Tokenizer, models, pre_tokenizers, processors

        model = self.root / "cls.onnx"
        graph = helper.make_graph(
            [helper.make_node("Gather", ["weights", "input_ids"], ["hidden_states"])],
            "per_token_embeddings",
            [
                helper.make_tensor_value_info(
                    "input_ids", TensorProto.INT64, ["batch", 7]
                )
            ],
            [
                helper.make_tensor_value_info(
                    "hidden_states", TensorProto.FLOAT, ["batch", 7, 2]
                )
            ],
            [
                helper.make_tensor(
                    "weights", TensorProto.FLOAT, [3, 2], [1, 1, 0, 1, 1, 0]
                )
            ],
        )
        onnx.save_model(
            helper.make_model(
                graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]
            ),
            model,
        )
        tokenizer_path = self.root / "cls-tokenizer.json"
        tokenizer = Tokenizer(
            models.WordLevel({"[UNK]": 0, "[PAD]": 1, "[CLS]": 2}, unk_token="[UNK]")
        )
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.post_processor = processors.TemplateProcessing(
            single="[CLS] $A", special_tokens=[("[CLS]", 2)]
        )
        tokenizer.enable_padding(direction="left", pad_id=1, length=7)
        tokenizer.save(str(tokenizer_path))
        query = tokenizer.encode("Alpha")
        self.assertEqual(query.ids[0], 1)
        self.assertEqual(query.ids[query.attention_mask.index(1)], 2)
        self.run_cli(
            "configure",
            "--model-path",
            model.name,
            "--tokenizer-path",
            tokenizer_path.name,
            "--pooling",
            "cls",
        )

        # The former CLI pooled index 0, so both left-padded pages stored PAD.
        legacy_embedder = mock.Mock(spec=["embed"])
        legacy_embedder.embed.side_effect = lambda texts: [[0.0, 1.0] for _ in texts]
        legacy_identity = (
            "preprocess:max_sequence_length=512;output_index=0;pooling=cls;padding=v2"
        )
        with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as db:
            db.row_factory = sqlite3.Row
            self.retrieval.persist_embeddings(
                db,
                legacy_embedder,
                f"onnx:{model.name}:{hashlib.sha256(model.read_bytes()).hexdigest()}",
                f"tokenizer:{tokenizer_path.name}:{hashlib.sha256(tokenizer_path.read_bytes()).hexdigest()}",
                legacy_identity,
            )
        self.assertEqual(self.stored_page_vectors(), {"Alpha": (0, 1), "Beta": (0, 1)})
        self.run_cli("semantic", "Alpha", expected_returncode=1)

        refreshed = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(
            (refreshed["embedded_chunks"], refreshed["reused_chunks"]), (2, 0)
        )
        expected = {"Alpha": (1, 0), "Beta": (1, 0)}
        self.assertEqual(self.stored_page_vectors(), expected)
        result = json.loads(self.run_cli("semantic", "Alpha").stdout)
        self.assertTrue(result["results"])
        self.assertTrue(all(row["semantic_score"] == 1.0 for row in result["results"]))
        reused = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual((reused["embedded_chunks"], reused["reused_chunks"]), (0, 2))

        tokenizer.enable_padding(direction="right", pad_id=1, length=7)
        tokenizer.save(str(tokenizer_path))
        right_padded = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(right_padded["semantic_status"], "ready")
        self.assertEqual(
            (right_padded["embedded_chunks"], right_padded["reused_chunks"]), (2, 0)
        )
        self.assertEqual(self.stored_page_vectors(), expected)

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_blank_markdown_remains_lexical_and_does_not_enter_semantic_cohort(
        self,
    ) -> None:
        self.configure_padding_sensitive_model(external=False)
        self.run_cli("refresh")
        baseline = self.stored_page_vectors()
        draft = self.root / "wiki/concepts/draft.md"
        draft.write_text(" \t\u3000\n", encoding="utf-8")

        result = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual((result["chunks"], result["reused_chunks"]), (3, 2))
        self.assertEqual(result["semantic_status"], "ready")
        self.assertEqual(self.stored_page_vectors(), baseline)
        lexical = json.loads(
            self.run_cli("search", "draft", "--mode", "lexical").stdout
        )
        self.assertEqual(
            [row["path"] for row in lexical["results"]], ["wiki/concepts/draft.md"]
        )
        semantic = json.loads(self.run_cli("semantic", "Alpha").stdout)
        self.assertEqual(
            [row["title"] for row in semantic["results"]], ["Alpha", "Beta"]
        )
        self.run_cli("doctor")

        # A forged metadata count cannot make a partial cohort searchable.
        with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as db, db:
            db.execute(
                "DELETE FROM chunk_embeddings WHERE chunk_id IN "
                "(SELECT c.id FROM chunks c JOIN documents d ON c.document_id = d.id "
                "WHERE d.path = 'wiki/concepts/beta.md')"
            )
            db.execute(
                "UPDATE index_metadata SET value = '1' WHERE key = 'semantic_chunk_count'"
            )
        rejected = self.run_cli("semantic", "Alpha", expected_returncode=1)
        self.assertIn("cohort is incomplete", json.loads(rejected.stdout)["reason"])
        self.run_cli("doctor", expected_returncode=1)

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_reused_vectors_do_not_bypass_model_bounds_or_runtime_import(self) -> None:
        self.configure_padding_sensitive_model(external=False, input_shape=(2, 5))
        self.assertEqual(
            json.loads(self.run_cli("refresh").stdout)["semantic_status"], "ready"
        )
        baseline = self.stored_page_vectors()
        with mock.patch(
            "onnxruntime.InferenceSession", side_effect=AssertionError("no inference")
        ):
            reused = self.invoke("refresh")
        self.assertEqual(reused["semantic_status"], "ready")
        self.assertEqual((reused["embedded_chunks"], reused["reused_chunks"]), (0, 2))

        self.run_cli("configure", "--batch-size", "1")
        refresh = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(refresh["semantic_status"], "unavailable")
        self.assertIn("fixed dimension 0", refresh["semantic_reason"])
        explicit = self.run_cli("embed", expected_returncode=1)
        self.assertIn("fixed dimension 0", json.loads(explicit.stdout)["reason"])
        fallback = json.loads(self.run_cli("search", "Alpha", "--mode", "auto").stdout)
        self.assertEqual(fallback["semantic_lane"], "unavailable")
        self.assertEqual([row["title"] for row in fallback["results"]], ["Alpha"])
        self.assertEqual(self.stored_page_vectors(), baseline)

        self.run_cli("configure", "--batch-size", "2")
        with mock.patch.dict(sys.modules, {"onnxruntime": None}):
            missing_runtime = self.invoke("refresh")
        self.assertEqual(missing_runtime["semantic_status"], "unavailable")
        self.assertIn("onnxruntime", missing_runtime["semantic_reason"])
        self.assertEqual(self.stored_page_vectors(), baseline)

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_inference_reads_verified_sidecar_when_original_symlink_flips(self) -> None:
        import onnxruntime as ort

        self.configure_padding_sensitive_model(external=True)
        weight_link = self.root / "arbitrary-weight-file"
        original = self.root / "initial.bin"
        alternate = self.root / "alternate.bin"
        weight_link.rename(original)
        alternate.write_bytes(struct.pack("<8f", 1, 1, -1, 1, 0, 3, 3, 0))
        try:
            weight_link.symlink_to(original.name)
        except OSError as exc:
            self.skipTest(f"cannot create symbolic link: {exc}")

        session_constructor = ort.InferenceSession
        staged_models = []

        def exchange_link(target):
            replacement = self.root / "replacement-link"
            replacement.symlink_to(target.name)
            os.replace(replacement, weight_link)

        def load_during_link_switch(path, *args, **kwargs):
            staged_models.append(Path(path))
            exchange_link(alternate)
            try:
                return session_constructor(path, *args, **kwargs)
            finally:
                exchange_link(original)

        with mock.patch.object(
            ort, "InferenceSession", side_effect=load_during_link_switch
        ):
            result = self.invoke("refresh")
        self.assertEqual(result["semantic_status"], "ready", result)
        self.assertEqual(len(staged_models), 1)
        self.assertFalse(staged_models[0].exists())
        stored = self.stored_page_vectors()
        self.assertAlmostEqual(stored["Alpha"][0], 7 / math.hypot(7, 1))
        control = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual((control["embedded_chunks"], control["reused_chunks"]), (0, 2))
        self.assertEqual(self.stored_page_vectors(), stored)
        with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as db, db:
            db.execute(
                "UPDATE chunk_embeddings SET model_identity = "
                "replace(model_identity, ':external:v2:', ':external:')"
            )
        upgraded = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(
            (upgraded["embedded_chunks"], upgraded["reused_chunks"]), (2, 0)
        )
        self.assertEqual(self.stored_page_vectors(), stored)

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_training_sidecar_is_not_required_for_inference_or_reuse(self) -> None:
        import numpy as np
        import onnx
        from onnx import TensorProto, helper, numpy_helper

        model_path = self.configure_padding_sensitive_model(external=False)
        model = onnx.load_model(model_path)
        auxiliary = numpy_helper.from_array(
            np.array([1.0], dtype=np.float32), "auxiliary"
        )
        training_path = self.root / "training.bin"
        training_path.write_bytes(auxiliary.raw_data)
        onnx.external_data_helper.set_external_data(
            auxiliary, location=training_path.name
        )
        auxiliary.ClearField("raw_data")
        model.training_info.add().initialization.CopyFrom(
            helper.make_graph(
                [helper.make_node("Identity", ["auxiliary"], ["state"])],
                "training_init",
                [],
                [helper.make_tensor_value_info("state", TensorProto.FLOAT, [1])],
                [auxiliary],
            )
        )
        model_path.write_bytes(model.SerializeToString())
        onnx.checker.check_model(str(model_path))
        first = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(first["semantic_status"], "ready", first)
        baseline = self.stored_page_vectors()
        training_path.unlink()
        reuse = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(reuse["semantic_status"], "ready", reuse)
        self.assertEqual((reuse["embedded_chunks"], reuse["reused_chunks"]), (0, 2))
        search = json.loads(self.run_cli("semantic", "Alpha").stdout)
        self.assertEqual(search["results"][0]["title"], "Alpha")
        self.assertEqual(self.stored_page_vectors(), baseline)

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_upgrade_from_zero_padding_matches_clean_rebuild(self) -> None:
        import numpy as np
        import onnxruntime as ort

        model = self.configure_padding_sensitive_model(external=False)
        self.run_cli("rebuild")
        database = self.root / "state/wiki_index.sqlite"
        # The original helper's batch was padded with zero to the longest text.
        # Compute this historical fixture with ORT, independently of today's provider.
        legacy_ids = np.array([[0, 2, 2, 0, 0], [0, 3, 3, 3, 3]], dtype=np.int64)
        session = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
        alpha, beta = session.run(None, {"input_ids": legacy_ids})[0].tolist()
        by_text = {"# Alpha\nAlpha\n": alpha, "# Beta\nBeta Beta Beta\n": beta}
        legacy_embedder = mock.Mock(spec=["embed"])
        legacy_embedder.embed.side_effect = lambda texts: [by_text[t] for t in texts]
        tokenizer = self.root / "tok.json"
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            self.retrieval.persist_embeddings(
                connection,
                legacy_embedder,
                f"onnx:{model.name}:{hashlib.sha256(model.read_bytes()).hexdigest()}",
                f"tokenizer:{tokenizer.name}:{hashlib.sha256(tokenizer.read_bytes()).hexdigest()}",
                "preprocess:max_sequence_length=512;output_index=0;pooling=attention_mask_mean",
            )
        before = self.stored_page_vectors()["Alpha"]
        self.assertAlmostEqual(before[0], 9 / math.hypot(9, 3))
        refreshed = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(refreshed["embedded_chunks"], 2, refreshed)
        upgraded = self.stored_page_vectors()
        # With no mask input the short page receives [UNK, Alpha, Alpha].
        self.assertAlmostEqual(upgraded["Alpha"][0], 7 / math.hypot(7, 1))
        self.assertAlmostEqual(upgraded["Alpha"][1], 1 / math.hypot(7, 1))
        database.unlink()
        self.run_cli("refresh")
        self.assertEqual(upgraded, self.stored_page_vectors())

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_partial_refresh_matches_clean_vectors_for_dynamic_and_fixed_models(
        self,
    ) -> None:
        database = self.root / "state/wiki_index.sqlite"
        for shape, with_mask in (
            (("batch", "width"), False),
            (("batch", "width"), True),
            ((2, 5), False),
            ((2, 5), True),
        ):
            with self.subTest(shape=shape, declares_mask=with_mask):
                self.configure_padding_sensitive_model(
                    external=False, input_shape=shape, declare_attention_mask=with_mask
                )
                database.unlink(missing_ok=True)
                first = json.loads(self.run_cli("refresh").stdout)
                self.assertEqual(first["semantic_status"], "ready", first)
                (self.root / "wiki/concepts/alpha.md").write_text(
                    "# Alpha\n", encoding="utf-8"
                )
                partial = json.loads(self.run_cli("refresh").stdout)
                self.assertEqual(
                    (partial["embedded_chunks"], partial["reused_chunks"]),
                    (1, 1),
                    partial,
                )
                incremental = self.stored_page_vectors()
                # [UNK, Alpha] has sum (4,1). Fixed-width inputs require
                # three PAD tokens of id 1, each contributing (-1,1).
                x, y = (1, 4) if shape[1] == 5 else (4, 1)
                for actual, expected in zip(incremental["Alpha"], (x, y), strict=True):
                    self.assertAlmostEqual(actual, expected / math.hypot(x, y))
                query = json.loads(
                    self.run_cli("search", "# Alpha", "--mode", "semantic").stdout
                )
                self.assertEqual(
                    [row["title"] for row in query["results"]], ["Alpha", "Beta"]
                )
                self.assertAlmostEqual(query["results"][0]["semantic_score"], 1.0)
                database.unlink()
                self.run_cli("refresh")
                self.assertEqual(incremental, self.stored_page_vectors())

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_external_weights_only_change_invalidates_then_reuses_new_vectors(
        self,
    ) -> None:
        import onnx

        model = self.configure_padding_sensitive_model(external=True)
        graph_bytes = model.read_bytes()
        self.run_cli("refresh")
        baseline = self.stored_page_vectors()
        weights = self.root / "arbitrary-weight-file"
        weights.write_bytes(struct.pack("<8f", 1, 1, -1, 1, 0, 3, 3, 0))
        self.assertEqual(model.read_bytes(), graph_bytes)
        # A query with the new model must never rank the old document vectors.
        stale = json.loads(self.run_cli("search", "Alpha", "--mode", "auto").stdout)
        self.assertEqual(stale["semantic_lane"], "unavailable")
        self.assertEqual([row["title"] for row in stale["results"]], ["Alpha"])
        refreshed = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(
            (refreshed["embedded_chunks"], refreshed["reused_chunks"]), (2, 0)
        )
        regenerated = self.stored_page_vectors()
        self.assertNotEqual(baseline, regenerated)
        self.assertAlmostEqual(regenerated["Alpha"][0], 1 / math.hypot(1, 7))
        ranked = json.loads(
            self.run_cli("search", "Alpha", "--mode", "semantic").stdout
        )
        self.assertEqual([row["title"] for row in ranked["results"]], ["Alpha", "Beta"])
        control = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual((control["embedded_chunks"], control["reused_chunks"]), (0, 2))
        (self.root / "state/wiki_index.sqlite").unlink()
        self.run_cli("refresh")
        self.assertEqual(regenerated, self.stored_page_vectors())
        # The graph remains part of the identity even when tensor files exist.
        changed_graph = onnx.load(model, load_external_data=False)
        changed_graph.producer_name = "new graph revision"
        model.write_bytes(changed_graph.SerializeToString())
        self.assertEqual(
            json.loads(self.run_cli("refresh").stdout)["embedded_chunks"], 2
        )
        weights.unlink()
        missing = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(missing["semantic_status"], "unavailable")
        self.assertEqual(missing["lexical_status"], "ready")

    @unittest.skipUnless(HAS_ONNX_PACKAGES, "requires the local ONNX dependencies")
    def test_sidecar_change_during_refresh_rolls_back_new_vectors(self) -> None:
        self.configure_padding_sensitive_model(external=True)
        self.run_cli("refresh")
        baseline = self.stored_page_vectors()
        weights = self.root / "arbitrary-weight-file"

        def change_after_snapshot(texts):
            timestamp = weights.stat()
            weights.write_bytes(struct.pack("<8f", 1, 1, -1, 1, 0, 3, 3, 0))
            os.utime(weights, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
            return [[1.0, 0.0] for _ in texts]

        # A changed prefix forces replacement inside the existing transaction.
        with mock.patch.object(
            self.retrieval.OnnxSemanticProvider,
            "embed_documents",
            side_effect=change_after_snapshot,
        ):
            result = self.invoke("refresh", "--document-prefix", "new ")
        self.assertEqual(result["semantic_status"], "unavailable", result)
        self.assertEqual(result["lexical_status"], "ready")
        self.assertIn("changed", result["semantic_reason"].lower())
        self.assertEqual(self.stored_page_vectors(), baseline)

    @unittest.skipUnless(
        SMOKE_MODEL and SMOKE_TOKENIZER and HAS_ONNX_PACKAGES,
        "set WIKI_ONNX_MODEL and WIKI_TOKENIZER and install optional ONNX dependencies",
    )
    def test_real_onnx_refresh_and_auto_search(self) -> None:
        self.run_cli(
            "configure",
            "--model-path",
            str(Path(SMOKE_MODEL).expanduser().resolve()),
            "--tokenizer-path",
            str(Path(SMOKE_TOKENIZER).expanduser().resolve()),
            "--query-prefix",
            "query: ",
            "--document-prefix",
            "passage: ",
        )
        ready = json.loads(self.run_cli("refresh").stdout)
        self.assertEqual(ready["semantic_status"], "ready", ready)
        self.assertGreater(ready["dimensions"], 0)
        result = json.loads(
            self.run_cli("search", "novelterm", "--mode", "auto").stdout
        )
        self.assertEqual(result["semantic_lane"], "ready")
        self.assertEqual({row["title"] for row in result["results"]}, {"Alpha", "Beta"})
        self.assertTrue(all(row["lane"] == "semantic" for row in result["results"]))

    def test_refresh_reuses_vectors_and_embeds_only_changed_chunks(self) -> None:
        provider = RefreshFakeProvider()
        args = argparse.Namespace(
            chunk_threshold=self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD,
            model_path="configured-model.onnx",
            tokenizer_path="configured-tokenizer.json",
            max_sequence_length=self.retrieval.DEFAULT_MAX_SEQUENCE_LENGTH,
            batch_size=self.retrieval.DEFAULT_EMBED_BATCH_SIZE,
            output_index=self.retrieval.DEFAULT_OUTPUT_INDEX,
            pooling=self.retrieval.DEFAULT_POOLING,
        )

        first = self.retrieval.refresh_retrieval(
            self.root, args, provider_factory=lambda _args: provider
        )
        self.assertTrue(first["retrieval_ready"])
        self.assertEqual(first["semantic_status"], "ready")
        self.assertEqual(first["embedded_chunks"], 2)
        self.assertIsNotNone(first["corpus_fingerprint"])
        self.assertIsNotNone(first["semantic_cohort_fingerprint"])
        first_cohort_fingerprint = first["semantic_cohort_fingerprint"]

        provider.calls.clear()
        second = self.retrieval.refresh_retrieval(
            self.root, args, provider_factory=lambda _args: provider
        )
        self.assertEqual(second["embedded_chunks"], 0)
        self.assertEqual(second["reused_chunks"], 2)
        self.assertEqual(provider.calls, [])

        alpha = self.root / "wiki" / "concepts" / "alpha.md"
        alpha.write_text("# Alpha\nVector one changed.\n", encoding="utf-8")
        third = self.retrieval.refresh_retrieval(
            self.root, args, provider_factory=lambda _args: provider
        )
        self.assertEqual(third["embedded_chunks"], 1)
        self.assertEqual(third["reused_chunks"], 1)
        self.assertEqual(len(provider.calls), 1)
        self.assertNotEqual(
            third["semantic_cohort_fingerprint"], first_cohort_fingerprint
        )

    def test_refresh_without_onnx_configuration_keeps_lexical_ready(self) -> None:
        args = argparse.Namespace(
            chunk_threshold=self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD,
            model_path=None,
            tokenizer_path=None,
            max_sequence_length=self.retrieval.DEFAULT_MAX_SEQUENCE_LENGTH,
            batch_size=self.retrieval.DEFAULT_EMBED_BATCH_SIZE,
            output_index=self.retrieval.DEFAULT_OUTPUT_INDEX,
            pooling=self.retrieval.DEFAULT_POOLING,
        )
        with mock.patch.dict(
            self.retrieval.os.environ,
            {"WIKI_ONNX_MODEL": "", "WIKI_TOKENIZER": ""},
        ):
            result = self.retrieval.refresh_retrieval(self.root, args)
        self.assertTrue(result["retrieval_ready"])
        self.assertEqual(result["lexical_status"], "ready")
        self.assertEqual(result["semantic_status"], "unavailable")

    def test_refresh_with_missing_onnx_artifacts_is_non_blocking(self) -> None:
        args = argparse.Namespace(
            chunk_threshold=self.retrieval.indexer.DEFAULT_CHUNK_THRESHOLD,
            model_path=str(self.root / "missing-model.onnx"),
            tokenizer_path=str(self.root / "missing-tokenizer.json"),
            max_sequence_length=self.retrieval.DEFAULT_MAX_SEQUENCE_LENGTH,
            batch_size=self.retrieval.DEFAULT_EMBED_BATCH_SIZE,
            output_index=self.retrieval.DEFAULT_OUTPUT_INDEX,
            pooling=self.retrieval.DEFAULT_POOLING,
        )
        result = self.retrieval.refresh_retrieval(self.root, args)
        self.assertTrue(result["retrieval_ready"])
        self.assertEqual(result["lexical_status"], "ready")
        self.assertEqual(result["semantic_status"], "unavailable")
        self.assertIn("missing", result["semantic_reason"])


if __name__ == "__main__":
    unittest.main()
