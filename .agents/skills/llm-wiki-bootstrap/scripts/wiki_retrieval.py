#!/usr/bin/env python3
"""Query the disposable Markdown-derived SQLite wiki index."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import sqlite3
import stat
import struct
import sys
import tempfile
from collections import Counter, deque
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Protocol, Sequence

import reindex_sqlite_operational as indexer


ROOT = indexer.ROOT
DEFAULT_RESULT_LIMIT = 10
DEFAULT_NEIGHBOR_LIMIT = 5
DEFAULT_GRAPH_CAP = 50
MAX_GRAPH_CAP = 100
DEFAULT_MAX_SEQUENCE_LENGTH = 512
DEFAULT_EMBED_BATCH_SIZE = 8
DEFAULT_OUTPUT_INDEX = 0
DEFAULT_POOLING = "attention_mask_mean"
DEFAULT_PREPROCESSING_IDENTITY = (
    "preprocess:max_sequence_length=unspecified;output_index=0;pooling=provider"
)
MAX_SEQUENCE_LENGTH = 8192
MAX_EMBED_BATCH_SIZE = 128
REQUIRED_TABLES = {
    "pages",
    "documents",
    "chunks",
    "chunk_fts",
    "chunk_embeddings",
    "page_links",
    "page_sources",
    "tags",
    "index_metadata",
}
REQUIRED_METADATA = {
    "schema_version",
    "schema_fingerprint",
    "corpus_fingerprint",
    "source_stat_fingerprint",
    "semantic_cohort_fingerprint",
    "semantic_finite_attestation",
    "chunk_threshold_bytes",
    "truth_source",
    "rebuildable",
}
SQLITE_HEADER = b"SQLite format 3\x00"
_WINDOWS = os.name == "nt"


class IndexStateError(RuntimeError):
    """Raised when derived SQLite state cannot safely serve a query."""


class SemanticLaneUnavailable(RuntimeError):
    """Raised when optional local semantic retrieval cannot safely run."""


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


def _artifact_stat_key(info: os.stat_result) -> tuple[int, ...]:
    # On Windows 3.12 a path stat can report creation time in st_ctime_ns
    # while fstat reports ChangeTime. Keep the five integer slots and use
    # creation time consistently (a neutral slot on older interpreters).
    timestamp = getattr(info, "st_birthtime_ns", 0) if _WINDOWS else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, timestamp


def _artifact_digest(
    path: Path,
    stat_key: tuple[int, ...],
    *,
    inspect: Callable[[BinaryIO], None] | None = None,
    copy_to: Path | None = None,
) -> str:
    digest = hashlib.sha256()
    with ExitStack() as stack:
        handle = stack.enter_context(path.open("rb"))
        if _artifact_stat_key(os.fstat(handle.fileno())) != stat_key:
            raise SemanticLaneUnavailable(f"artifact changed before hashing: {path}")
        destination = (
            stack.enter_context(copy_to.open("wb")) if copy_to is not None else None
        )
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            if destination is not None:
                destination.write(block)
        if inspect is not None:
            handle.seek(0)
            inspect(handle)
        if _artifact_stat_key(os.fstat(handle.fileno())) != stat_key:
            raise SemanticLaneUnavailable(f"artifact changed while hashing: {path}")
    return digest.hexdigest()


def _external_tensor_locations(message, tensor_type):
    """Visit every populated protobuf message, including sparse tensors and subgraphs."""
    if isinstance(message, tensor_type):
        if message.data_location == tensor_type.EXTERNAL:
            locations = [
                item.value for item in message.external_data if item.key == "location"
            ]
            if len(locations) != 1 or not locations[0]:
                raise SemanticLaneUnavailable(
                    "external ONNX tensor requires one location"
                )
            yield locations[0]
        return
    for field, value in message.ListFields():
        if field.message_type is None:
            continue
        if hasattr(value, "ListFields"):
            yield from _external_tensor_locations(value, tensor_type)
        else:
            for child in value:
                yield from _external_tensor_locations(child, tensor_type)


class OnnxSemanticProvider:
    """One retrieval operation's artifact snapshot and lazily loaded CPU session."""

    def __init__(
        self,
        model_path: Path,
        tokenizer_path: Path,
        max_sequence_length: int = DEFAULT_MAX_SEQUENCE_LENGTH,
        batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
        output_index: int = DEFAULT_OUTPUT_INDEX,
        pooling: str = DEFAULT_POOLING,
        query_prefix: str = "",
        document_prefix: str = "",
        pad_token_id: int | None = None,
    ) -> None:
        if not 1 <= max_sequence_length <= MAX_SEQUENCE_LENGTH:
            raise SemanticLaneUnavailable(
                f"maximum sequence length must be between 1 and {MAX_SEQUENCE_LENGTH}"
            )
        if not 1 <= batch_size <= MAX_EMBED_BATCH_SIZE:
            raise SemanticLaneUnavailable(
                f"embedding batch size must be between 1 and {MAX_EMBED_BATCH_SIZE}"
            )
        if output_index < 0:
            raise SemanticLaneUnavailable("ONNX output index must be non-negative")
        if pooling not in ("attention_mask_mean", "cls"):
            raise SemanticLaneUnavailable("pooling must be attention_mask_mean or cls")
        if not isinstance(query_prefix, str) or not isinstance(document_prefix, str):
            raise SemanticLaneUnavailable("query and document prefixes must be strings")
        if pad_token_id is not None and (
            type(pad_token_id) is not int or pad_token_id < 0
        ):
            raise SemanticLaneUnavailable(
                "padding token ID must be a non-negative integer"
            )
        self.model_path = model_path
        self.tokenizer_path = tokenizer_path
        self.max_sequence_length = max_sequence_length
        self.batch_size = batch_size
        self.output_index = output_index
        self.pooling = pooling
        self.query_prefix = query_prefix
        self.document_prefix = document_prefix
        self.pad_token_id = pad_token_id
        self._session = None
        self._tokenizer = None
        self._numpy = None
        self._fixed_batch_size: int | None = None
        self._fixed_width: int | None = None

        self._model_identity: str | None = None
        self._tokenizer_identity: str | None = None
        self._artifacts: dict[Path, tuple[tuple[int, ...], str]] = {}
        self._model_sidecars: list[tuple[Path, Path]] = []
        self._snapshot: tempfile.TemporaryDirectory | None = None

    def close(self) -> None:
        # ORT can memory-map external tensors, so release it before deleting files.
        self._session = None
        if self._snapshot is not None:
            self._snapshot.cleanup()
            self._snapshot = None

    def _hash_artifact(
        self, kind: str, path: Path, *, inspect: Callable[[BinaryIO], None] | None = None
    ) -> str:
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise SemanticLaneUnavailable(f"{kind} path is not a file: {path}")
            key = _artifact_stat_key(info)
            digest = _artifact_digest(path, key, inspect=inspect)
        except FileNotFoundError as exc:
            raise SemanticLaneUnavailable(f"{kind} file is missing: {path}") from exc
        except OSError as exc:
            raise SemanticLaneUnavailable(
                f"cannot read {kind} file {path}: {exc}"
            ) from exc
        self._artifacts[path] = key, digest
        return digest

    def _stage_artifact(self, path: Path, destination: Path) -> None:
        key, digest = self._artifacts[path]
        destination.parent.mkdir(parents=True, exist_ok=True)
        if _artifact_digest(path, key, copy_to=destination) != digest:
            raise SemanticLaneUnavailable(
                f"semantic artifact changed while preparing inference: {path}; retry"
            )

    def verify_artifacts(self, *, before_use: bool = False) -> None:
        """Fail a changing operation before accepting inference or publishing vectors."""
        for path, (key, digest) in self._artifacts.items():
            try:
                changed = _artifact_stat_key(path.stat()) != key
                # Windows ctime may mean creation time, even for an in-place write.
                if not changed and before_use and _WINDOWS:
                    changed = _artifact_digest(path, key) != digest
            except OSError as exc:
                raise SemanticLaneUnavailable(
                    f"cannot recheck semantic artifact {path}: {exc}"
                ) from exc
            if changed:
                raise SemanticLaneUnavailable(
                    f"semantic artifact changed during retrieval: {path}; retry"
                )

    @property
    def model_identity(self) -> str:
        if self._model_identity is None:
            locations = set()

            def inspect(stream: BinaryIO) -> None:
                try:
                    import onnx
                except Exception as exc:
                    raise SemanticLaneUnavailable(
                        "install the onnx package to identify model weights for semantic retrieval"
                    ) from exc
                model = onnx.load_model(stream, load_external_data=False)
                self._inspect_graph(model.graph)
                # TrainingInfoProto can reference tensors unused during inference.
                for graph in (model.graph, *model.functions):
                    locations.update(_external_tensor_locations(graph, onnx.TensorProto))

            try:
                graph_digest = self._hash_artifact(
                    "onnx", self.model_path, inspect=inspect
                )
                base = self.model_path.parent.resolve()
                sidecars = []
                model_sidecars = []
                for location in sorted(locations):
                    relative = Path(location)
                    if relative.is_absolute() or ".." in relative.parts:
                        raise SemanticLaneUnavailable(
                            f"invalid external ONNX location: {location}"
                        )
                    path = base / relative
                    if not path.resolve().is_relative_to(base):
                        raise SemanticLaneUnavailable(
                            f"external ONNX location leaves model directory: {location}"
                        )
                    sidecars.append(
                        (location, self._hash_artifact("external ONNX tensor", path))
                    )
                    model_sidecars.append((path, relative))
            except SemanticLaneUnavailable:
                raise
            except Exception as exc:
                raise SemanticLaneUnavailable(
                    f"cannot inspect ONNX model {self.model_path}: {exc}"
                ) from exc
            identity = f"onnx:{self.model_path.name}:{graph_digest}"
            if sidecars:
                manifest = json.dumps(sidecars, separators=(",", ":")).encode()
                # Older fingerprints could pair these bytes with weights loaded
                # via a mutable path. Rebuild those cohorts once.
                identity += ":external:v2:" + hashlib.sha256(manifest).hexdigest()
            self._model_sidecars = model_sidecars
            self._model_identity = identity
        self.verify_artifacts()
        return self._model_identity

    @property
    def tokenizer_identity(self) -> str:
        if self._tokenizer_identity is None:
            digest = self._hash_artifact("tokenizer", self.tokenizer_path)
            self._tokenizer_identity = f"tokenizer:{self.tokenizer_path.name}:{digest}"
        self.verify_artifacts()
        return self._tokenizer_identity

    @property
    def preprocessing_identity(self) -> str:
        identity = (
            f"preprocess:max_sequence_length={self.max_sequence_length};"
            f"output_index={self.output_index};pooling={self.pooling};padding=v2"
        )
        if self.pooling == "cls":
            identity += ";cls=first_attended"
        if self.query_prefix or self.document_prefix or self.pad_token_id is not None:
            options = json.dumps(
                [self.query_prefix, self.document_prefix, self.pad_token_id],
                separators=(",", ":"),
            )
            identity += ";prefix_pad=" + hashlib.sha256(options.encode()).hexdigest()
        return identity

    def _validate_input_sizes(self, shapes: Sequence[Sequence[int | str | None]]) -> None:
        dimensions = []
        for axis, limit in enumerate((self.batch_size, self.max_sequence_length)):
            fixed = {
                shape[axis]
                for shape in shapes
                if len(shape) == 2 and type(shape[axis]) is int
            }
            if len(fixed) > 1:
                raise SemanticLaneUnavailable(
                    "ONNX token inputs have conflicting fixed shapes"
                )
            size = next(iter(fixed), None)
            if size is not None and not 1 <= size <= limit:
                raise SemanticLaneUnavailable(
                    f"ONNX fixed dimension {axis} ({size}) exceeds configured input bounds (1..{limit})"
                )
            dimensions.append(size)
        self._fixed_batch_size, self._fixed_width = dimensions

    def _inspect_graph(self, graph) -> None:
        initializers = {item.name for item in graph.initializer}
        initializers.update(item.values.name for item in graph.sparse_initializer)
        inputs = [item for item in graph.input if item.name not in initializers]
        token_inputs = {"input_ids", "attention_mask", "token_type_ids"}
        if not any(item.name == "input_ids" for item in inputs):
            raise SemanticLaneUnavailable("ONNX model does not expose input_ids")
        if self.output_index >= len(graph.output):
            raise SemanticLaneUnavailable(
                f"ONNX output index {self.output_index} is out of range"
            )
        self._validate_input_sizes(
            [
                [
                    dim.dim_value if dim.HasField("dim_value") else None
                    for dim in item.type.tensor_type.shape.dim
                ]
                for item in inputs
                if item.name in token_inputs
            ]
        )

    @staticmethod
    def _runtime_libraries():
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except Exception as exc:
            raise SemanticLaneUnavailable(
                "optional semantic dependencies are unavailable; install numpy, "
                "onnxruntime, and tokenizers"
            ) from exc
        return np, ort, Tokenizer

    def _load(self) -> None:
        if self._session is not None:
            return
        self.model_identity
        self.tokenizer_identity
        np, ort, Tokenizer = self._runtime_libraries()
        snapshot = None
        session = None
        try:
            snapshot = tempfile.TemporaryDirectory(prefix="wiki-onnx-")
            staged_model = Path(snapshot.name) / "model" / self.model_path.name
            self._stage_artifact(self.model_path, staged_model)
            for original, relative in self._model_sidecars:
                self._stage_artifact(original, staged_model.parent / relative)
            staged_tokenizer = Path(snapshot.name) / "tokenizer.json"
            self._stage_artifact(self.tokenizer_path, staged_tokenizer)
            session = ort.InferenceSession(
                str(staged_model), providers=["CPUExecutionProvider"]
            )
            shapes = [
                item.shape
                for item in session.get_inputs()
                if item.name in {"input_ids", "attention_mask", "token_type_ids"}
                and item.shape
            ]
            self._validate_input_sizes(shapes)
            tokenizer = Tokenizer.from_file(str(staged_tokenizer))
            tokenizer.enable_truncation(
                max_length=self._fixed_width or self.max_sequence_length
            )
            if self._fixed_width and tokenizer.padding:
                # Preserve tokenizer padding direction and type IDs, using the graph's width.
                tokenizer.enable_padding(
                    **(
                        tokenizer.padding
                        | {"length": self._fixed_width, "pad_to_multiple_of": None}
                    )
                )
            self.verify_artifacts(before_use=True)
            self._session = session
            self._tokenizer = tokenizer
            self._numpy = np
            self._snapshot = snapshot
        except Exception as exc:
            session = None
            if snapshot is not None:
                snapshot.cleanup()
            raise SemanticLaneUnavailable(
                f"cannot load semantic artifacts: {exc}"
            ) from exc

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self._load()
        assert self._session is not None and self._tokenizer is not None
        assert self._numpy is not None
        results: list[list[float]] = []
        batch_size = self._fixed_batch_size or self.batch_size
        for start in range(0, len(texts), batch_size):
            results.extend(self._embed_batch(list(texts[start : start + batch_size])))
        self.verify_artifacts()
        return results

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if self.document_prefix:
            texts = [self.document_prefix + text for text in texts]
        return self.embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return self.embed([self.query_prefix + text])[0]

    def _resolve_pad_token_id(self) -> int:
        if self.pad_token_id is not None:
            return self.pad_token_id
        padding = getattr(self._tokenizer, "padding", None)
        if isinstance(padding, dict) and type(padding.get("pad_id")) is int:
            return padding["pad_id"]
        token_to_id = getattr(self._tokenizer, "token_to_id", None)
        if token_to_id is not None:
            for token in ("<pad>", "[PAD]", "<|endoftext|>"):
                token_id = token_to_id(token)
                if type(token_id) is int:
                    return token_id
        return 0

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        assert self._session is not None and self._tokenizer is not None
        assert self._numpy is not None
        try:
            # A serialized "pad to longest" strategy changes encoding with its
            # neighbors. Singleton tokenization preserves its fixed length,
            # padding direction, and pad-to-multiple policy for each document.
            if getattr(self._tokenizer, "padding", None):
                encodings = [self._tokenizer.encode_batch([text])[0] for text in texts]
            else:
                encodings = self._tokenizer.encode_batch(texts)
            if len(encodings) != len(texts):
                raise ValueError("tokenizer did not return one encoding per text")
            groups = {}
            for index, encoding in enumerate(encodings):
                length = min(len(encoding.ids), self.max_sequence_length)
                if length == 0:
                    raise ValueError("tokenizer produced no input tokens")
                width = self._fixed_width or length
                groups.setdefault(width, []).append((index, encoding))
        except Exception as exc:
            raise SemanticLaneUnavailable(f"tokenizer failed: {exc}") from exc

        ordered = {}
        for width, group in groups.items():
            # Equal-width batching gives each row the same input on incremental
            # and clean builds, even when an exported graph ignores its mask.
            items = [encoding for _, encoding in group]
            if self._fixed_batch_size:
                items.extend([items[-1]] * (self._fixed_batch_size - len(items)))
            vectors = self._infer_batch(items, width)
            for (index, _), vector in zip(group, vectors[: len(group)], strict=True):
                ordered[index] = vector
        return [ordered[index] for index in range(len(texts))]

    def _infer_batch(self, encodings: list, width: int) -> list[list[float]]:
        np = self._numpy
        try:
            clipped_ids = [list(item.ids[:width]) for item in encodings]
            input_rows, mask_rows, type_rows = [], [], []
            pad_id = self._resolve_pad_token_id()
            for encoding, ids in zip(encodings, clipped_ids, strict=True):
                attention = encoding.attention_mask or []
                token_types = encoding.type_ids or []
                mask = list(attention[: len(ids)]) or [1] * len(ids)
                types = list(token_types[: len(ids)]) or [0] * len(ids)
                if self.pad_token_id is not None:
                    # Serialized tokenizers may already have padded their encodings.
                    ids = [
                        token if keep else pad_id
                        for token, keep in zip(ids, mask, strict=True)
                    ]
                padding = width - len(ids)
                input_rows.append(ids + [pad_id] * padding)
                mask_rows.append(mask + [0] * padding)
                type_rows.append(types + [0] * padding)
            available = {
                "input_ids": np.asarray(input_rows, dtype=np.int64),
                "attention_mask": np.asarray(mask_rows, dtype=np.int64),
                "token_type_ids": np.asarray(type_rows, dtype=np.int64),
            }
        except SemanticLaneUnavailable:
            raise
        except Exception as exc:
            raise SemanticLaneUnavailable(
                f"semantic preprocessing failed: {exc}"
            ) from exc
        try:
            inputs = self._session.get_inputs()
            feed = {
                item.name: available[item.name]
                for item in inputs
                if item.name in available
            }
        except Exception as exc:
            raise SemanticLaneUnavailable(
                f"ONNX input discovery failed: {exc}"
            ) from exc
        if "input_ids" not in feed:
            raise SemanticLaneUnavailable("ONNX model does not expose input_ids")
        try:
            outputs = self._session.run(None, feed)
        except Exception as exc:
            raise SemanticLaneUnavailable(f"ONNX inference failed: {exc}") from exc
        try:
            output = outputs[self.output_index]
            # Reduce actual token tensors before transferring them to Python.
            # Accumulate in float64 like the scalar path. Keep non-floating
            # outputs and array-like runtime adapters on the compatible path.
            if (output.ndim == 3 and isinstance(output, getattr(np, "ndarray", ()))
                    and output.dtype.kind == "f" and output.dtype.itemsize <= 4):
                mask = available["attention_mask"]
                if output.shape[:2] != mask.shape or len(output) != len(encodings):
                    raise ValueError("ONNX token output and attention mask widths differ")
                if self.pooling == "cls":
                    attended = mask != 0
                    if not attended.any(axis=1).all():
                        raise ValueError("CLS pooling requires an attended token")
                    return output[np.arange(len(output)), attended.argmax(axis=1)].tolist()
                if ((mask == 0) | (mask == 1)).all():
                    totals = np.einsum("btd,bt->bd", output, mask, dtype=np.float64)
                    if output.dtype.itemsize == 4:
                        # Exact binary64 sums fit 24 mantissa bits plus the
                        # column exponent spread and at most ceil(log2(width))
                        # carry bits. Preserve Python's sum for outliers where
                        # cancellation could otherwise change a cached vector.
                        # Binary16 fits even at MAX_SEQUENCE_LENGTH (8192).
                        spread = 53 - 24 - (width - 1).bit_length()
                        for i, tokens in enumerate(output):
                            powers = np.frexp(tokens)[1]
                            low = powers.min(axis=0, where=tokens != 0, initial=200)
                            for j in np.flatnonzero(powers.max(axis=0) - low > spread):
                                totals[i, j] = sum(
                                    float(value) * weight for value, weight in
                                    zip(tokens[:, j], mask_rows[i], strict=True)
                                )
                    counts = np.maximum(mask.sum(axis=1, dtype=np.float64), 1)
                    return (totals / counts[:, None]).tolist()
            values = output.tolist()
            if output.ndim == 3:
                pooled = []
                for tokens, mask in zip(values, mask_rows, strict=True):
                    if self.pooling == "cls":
                        if len(tokens) != len(mask):
                            raise ValueError("ONNX token output and attention mask widths differ")
                        first_attended = next(
                            (index for index, keep in enumerate(mask) if keep), None
                        )
                        if first_attended is None:
                            raise ValueError("CLS pooling requires an attended token")
                        pooled.append(tokens[first_attended])
                        continue
                    count = max(sum(mask), 1)
                    pooled.append(
                        [
                            sum(
                                token[index] * weight
                                for token, weight in zip(tokens, mask, strict=True)
                            )
                            / count
                            for index in range(len(tokens[0]))
                        ]
                    )
                values = pooled
            if output.ndim != 2 and not (output.ndim == 3 and values):
                raise ValueError(f"unexpected ONNX output shape: {output.shape}")
            if len(values) != len(encodings):
                raise ValueError(f"unexpected ONNX output shape: {output.shape}")
            return [[float(value) for value in row] for row in values]
        except Exception as exc:
            raise SemanticLaneUnavailable(
                f"ONNX output processing failed: {exc}"
            ) from exc


def emit(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def validate_limit(value: int, label: str) -> int:
    if not 1 <= value <= MAX_GRAPH_CAP:
        raise IndexStateError(f"{label} must be between 1 and {MAX_GRAPH_CAP}")
    return value


def validate_cap(value: int) -> int:
    return validate_limit(value, "graph cap")


def database_path(repo_root: Path) -> Path:
    return repo_root / "state" / "wiki_index.sqlite"


def open_index(repo_root: Path) -> sqlite3.Connection:
    path = database_path(repo_root)
    if not path.is_file():
        raise IndexStateError(
            f"derived SQLite index is missing: {path}; run the rebuild command"
        )
    try:
        with path.open("rb") as handle:
            if handle.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
                raise IndexStateError("malformed derived SQLite index header")
    except OSError as exc:
        raise IndexStateError(f"cannot read derived SQLite index: {exc}") from exc
    connection = None
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        raise IndexStateError(f"cannot open derived SQLite index: {exc}") from exc


def open_writable_index(repo_root: Path) -> sqlite3.Connection:
    path = database_path(repo_root)
    if not path.is_file():
        raise IndexStateError(
            f"derived SQLite index is missing: {path}; run the rebuild command"
        )
    connection = None
    try:
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        raise IndexStateError(f"cannot open derived SQLite index: {exc}") from exc


def metadata(
    connection: sqlite3.Connection, *, integrity_check: bool = False
) -> dict[str, str]:
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        missing = sorted(REQUIRED_TABLES - tables)
        if missing:
            raise IndexStateError(
                f"malformed derived SQLite index; missing: {', '.join(missing)}"
            )
        if integrity_check:
            quick_check = connection.execute("PRAGMA quick_check").fetchone()[0]
            if quick_check != "ok":
                raise IndexStateError(f"malformed derived SQLite index: {quick_check}")
        values = dict(connection.execute("SELECT key, value FROM index_metadata"))
        missing_metadata = sorted(REQUIRED_METADATA - values.keys())
        if missing_metadata:
            raise IndexStateError(
                "malformed derived SQLite metadata; missing: "
                + ", ".join(missing_metadata)
            )
        return values
    except sqlite3.Error as exc:
        raise IndexStateError(f"malformed derived SQLite index: {exc}") from exc


def expected_fingerprints(repo_root: Path, threshold: int) -> tuple[str, str]:
    schema = indexer.schema_path_for(repo_root).read_text(encoding="utf-8")
    pages = indexer.page_records(repo_root)
    corpus = indexer.corpus_fingerprint(
        [indexer.page_metadata(page) for page in pages], threshold
    )
    return indexer.sha256(schema.encode()), corpus


def count_semantic_chunks(connection: sqlite3.Connection) -> int:
    return connection.execute(
        f"SELECT count(*) FROM chunks c WHERE {indexer.SEMANTIC_TEXT_SQL}"
    ).fetchone()[0]


def semantic_cohort_state(
    connection: sqlite3.Connection, semantic_chunk_count: int
) -> tuple[str, int, list[str]]:
    rows = connection.execute(
        f"""
        SELECT e.vector, e.vector_fingerprint, e.chunk_hash, c.content_hash,
               e.model_identity, e.tokenizer_identity, e.preprocessing_identity,
               e.dimensions, {indexer.SEMANTIC_TEXT_SQL} AS embeds_text
        FROM chunk_embeddings e
        LEFT JOIN chunks c ON c.id = e.chunk_id
        """
    ).fetchall()
    if not rows:
        return "unavailable", 0, []
    reasons: list[str] = []
    cohorts: dict[tuple[str, str, str], int] = {}
    valid_rows = 0
    for row in rows:
        identity = (
            row["model_identity"],
            row["tokenizer_identity"],
            row["preprocessing_identity"],
        )
        if row["embeds_text"]:
            cohorts[identity] = cohorts.get(identity, 0) + 1
        payload = bytes(row["vector"])
        if (
            row["content_hash"] != row["chunk_hash"]
            or len(payload) != row["dimensions"] * 4
        ):
            reasons.append("vector_rows")
            continue
        if hashlib.sha256(payload).hexdigest() != row["vector_fingerprint"]:
            reasons.append("vector_fingerprints")
            continue
        try:
            unpack_vector(payload, int(row["dimensions"]))
        except (SemanticLaneUnavailable, TypeError, ValueError):
            reasons.append("vector_values")
            continue
        valid_rows += bool(row["embeds_text"])
    if any(count != semantic_chunk_count for count in cohorts.values()):
        reasons.append("vector_rows")
    reasons = list(dict.fromkeys(reasons))
    return ("ready" if valid_rows and not reasons else "unavailable"), valid_rows, reasons


def lightweight_semantic_cohort_state(
    connection: sqlite3.Connection, semantic_chunk_count: str | None
) -> tuple[str, int, list[str]]:
    """Validate cohort metadata and counts without materializing vector BLOBs."""
    # Legacy databases may still contain rows for blank chunks. Fresh rebuilds
    # filter those rows and record the semantic count without a body scan here.
    legacy_filter = (
        f"WHERE c.id IS NULL OR {indexer.SEMANTIC_TEXT_SQL}"
        if semantic_chunk_count is None
        else ""
    )
    rows = connection.execute(
        f"""
        SELECT e.model_identity, e.tokenizer_identity, e.preprocessing_identity,
               count(*) row_count,
               sum(CASE WHEN c.content_hash = e.chunk_hash THEN 1 ELSE 0 END) current_rows,
               min(e.dimensions) min_dimensions, max(e.dimensions) max_dimensions,
               sum(CASE WHEN length(e.vector_fingerprint) = 64 THEN 1 ELSE 0 END)
                   fingerprint_metadata_rows
        FROM chunk_embeddings e
        LEFT JOIN chunks c ON c.id = e.chunk_id
        {legacy_filter}
        GROUP BY e.model_identity, e.tokenizer_identity, e.preprocessing_identity
        """
    ).fetchall()
    if not rows:
        return "unavailable", 0, []
    required_chunks = (
        count_semantic_chunks(connection)
        if semantic_chunk_count is None
        else int(semantic_chunk_count)
    )
    reasons: list[str] = []
    current_rows = 0
    for row in rows:
        row_count = int(row["row_count"])
        cohort_current = int(row["current_rows"] or 0)
        current_rows += cohort_current
        if row_count != required_chunks or cohort_current != required_chunks:
            reasons.append("vector_rows")
        if not row["min_dimensions"] or row["min_dimensions"] != row["max_dimensions"]:
            reasons.append("vector_metadata")
        if int(row["fingerprint_metadata_rows"] or 0) != row_count:
            reasons.append("vector_fingerprints")
    reasons = list(dict.fromkeys(reasons))
    return ("unavailable" if reasons else "ready"), current_rows, reasons


def lightweight_health(
    repo_root: Path, connection: sqlite3.Connection | None = None
) -> dict[str, object]:
    path = database_path(repo_root)
    owns_connection = connection is None
    if connection is None:
        connection = open_index(repo_root)
    try:
        values = metadata(connection)
        try:
            threshold = int(values["chunk_threshold_bytes"])
            if threshold <= 0:
                raise ValueError("chunk threshold must be positive")
            schema = indexer.schema_path_for(repo_root).read_text(encoding="utf-8")
            stale_reasons = []
            if values.get("schema_version") != indexer.SCHEMA_VERSION:
                stale_reasons.append("schema_version")
            if values.get("schema_fingerprint") != indexer.sha256(schema.encode()):
                stale_reasons.append("schema_fingerprint")
            if values.get("source_stat_fingerprint") != indexer.source_stat_fingerprint(
                repo_root
            ):
                stale_reasons.append("source_stat_fingerprint")
            elif _WINDOWS and values.get("corpus_fingerprint") != indexer.corpus_fingerprint_from_disk(
                repo_root, threshold
            ):
                # Keep the shared stat-only key for passive dashboard readers.
                # The existing corpus key covers the exact bytes, even on an old DB.
                stale_reasons.append("corpus_fingerprint")
            if values.get("truth_source") != "markdown":
                stale_reasons.append("truth_source")
            if values.get("rebuildable") != "true":
                stale_reasons.append("rebuildable")
            page_count = connection.execute("SELECT count(*) FROM pages").fetchone()[0]
            chunk_count = connection.execute("SELECT count(*) FROM chunks").fetchone()[
                0
            ]
            semantic_lane, semantic_vectors, semantic_reasons = (
                lightweight_semantic_cohort_state(
                    connection, values.get("semantic_chunk_count")
                )
            )
            if values.get(
                "semantic_cohort_fingerprint"
            ) != indexer.semantic_cohort_fingerprint(connection):
                semantic_reasons.append("semantic_cohort_fingerprint")
                semantic_lane = "unavailable"
            if values.get(
                "semantic_finite_attestation"
            ) != indexer.semantic_finite_attestation(connection):
                semantic_reasons.append("vector_values")
                semantic_lane = "unavailable"
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            raise IndexStateError(f"malformed derived SQLite metadata: {exc}") from exc
    finally:
        if owns_connection:
            connection.close()
    return {
        "index": str(path),
        "state": "stale" if stale_reasons else "ready",
        "stale_reasons": stale_reasons,
        "pages": page_count,
        "chunks": chunk_count,
        "truth_source": values.get("truth_source"),
        "rebuildable": values.get("rebuildable") == "true",
        "corpus_fingerprint": values.get("corpus_fingerprint"),
        "semantic_lane": semantic_lane,
        "semantic_vectors": semantic_vectors,
        "semantic_reasons": semantic_reasons,
        "semantic_cohort_fingerprint": values.get("semantic_cohort_fingerprint"),
        "readiness_check": (
            "metadata_and_markdown_content" if _WINDOWS else "metadata_and_markdown_path_stat"
        ),
    }


def health(repo_root: Path) -> dict[str, object]:
    path = database_path(repo_root)
    with closing(open_index(repo_root)) as connection:
        values = metadata(connection, integrity_check=True)
        try:
            threshold = int(values["chunk_threshold_bytes"])
            schema_expected, corpus_expected = expected_fingerprints(
                repo_root, threshold
            )
            stale_reasons = []
            if values.get("schema_version") != indexer.SCHEMA_VERSION:
                stale_reasons.append("schema_version")
            if values.get("schema_fingerprint") != schema_expected:
                stale_reasons.append("schema_fingerprint")
            if values.get("corpus_fingerprint") != corpus_expected:
                stale_reasons.append("corpus_fingerprint")
            if values.get("truth_source") != "markdown":
                stale_reasons.append("truth_source")
            if values.get("rebuildable") != "true":
                stale_reasons.append("rebuildable")
            expected_pages = indexer.page_records(repo_root)
            expected_chunks = [
                chunk
                for page in expected_pages
                for chunk in indexer.chunks_for_page(page, threshold)
            ]
            expected_page_rows = sorted(
                (
                    page.id,
                    page.path,
                    page.title,
                    page.page_type,
                    page.updated_at,
                    page.checksum,
                )
                for page in expected_pages
            )
            page_rows = sorted(
                tuple(row)
                for row in connection.execute(
                    "SELECT id, path, title, page_type, updated_at, checksum FROM pages"
                )
            )
            expected_document_rows = sorted(
                (
                    f"document-{page.id}",
                    page.id,
                    page.path,
                    page.title,
                    page.checksum,
                    page.byte_size,
                )
                for page in expected_pages
            )
            document_rows = sorted(
                tuple(row)
                for row in connection.execute(
                    "SELECT id, page_id, path, title, checksum, byte_size FROM documents"
                )
            )
            expected_chunk_rows = sorted(
                (
                    chunk.id,
                    chunk.document_id,
                    chunk.chunk_index,
                    chunk.heading_path,
                    chunk.line_start,
                    chunk.line_end,
                    chunk.byte_start,
                    chunk.byte_end,
                    chunk.content,
                    chunk.content_hash,
                )
                for chunk in expected_chunks
            )
            chunk_rows = sorted(
                tuple(row)
                for row in connection.execute(
                    """
                    SELECT id, document_id, chunk_index, heading_path, line_start,
                           line_end, byte_start, byte_end, content, content_hash
                    FROM chunks
                    """
                )
            )
            titles = {
                f"document-{page.id}": (page.title, page.path)
                for page in expected_pages
            }
            expected_fts_rows = sorted(
                (
                    chunk.id,
                    *titles[chunk.document_id],
                    chunk.heading_path,
                    chunk.content,
                )
                for chunk in expected_chunks
            )
            fts_rows = sorted(
                tuple(row)
                for row in connection.execute(
                    "SELECT chunk_id, title, path, heading_path, content FROM chunk_fts"
                )
            )
            page_count = len(page_rows)
            chunk_count = len(chunk_rows)
            semantic_chunk_count = sum(
                bool(chunk.content.strip(indexer.SEMANTIC_WHITESPACE))
                for chunk in expected_chunks
            )
            if "semantic_chunk_count" in values and (
                values["semantic_chunk_count"] != str(semantic_chunk_count)
            ):
                stale_reasons.append("semantic_chunk_count")
            if page_rows != expected_page_rows:
                stale_reasons.append("page_rows")
            if document_rows != expected_document_rows:
                stale_reasons.append("document_rows")
            if chunk_rows != expected_chunk_rows:
                stale_reasons.append("chunk_rows")
            if fts_rows != expected_fts_rows:
                stale_reasons.append("fts_rows")
            expected_link_rows = Counter(
                row[:4] for row in indexer.link_records(expected_pages)
            )
            link_rows = Counter(
                tuple(row)
                for row in connection.execute(
                    "SELECT from_page_id, to_page_id, to_link_text, status FROM page_links"
                )
            )
            expected_source_rows, expected_tag_rows = indexer.source_and_tag_records(
                expected_pages
            )
            source_rows = sorted(
                tuple(row)
                for row in connection.execute(
                    "SELECT page_id, source_id, relation_type FROM page_sources"
                )
            )
            tag_rows = sorted(
                tuple(row)
                for row in connection.execute("SELECT page_id, tag FROM tags")
            )
            if link_rows != expected_link_rows:
                stale_reasons.append("page_link_rows")
            if source_rows != sorted(set(expected_source_rows)):
                stale_reasons.append("page_source_rows")
            if tag_rows != sorted(set(expected_tag_rows)):
                stale_reasons.append("tag_rows")
            semantic_lane, current_embeddings, vector_reasons = semantic_cohort_state(
                connection, semantic_chunk_count
            )
            if values.get(
                "semantic_cohort_fingerprint"
            ) != indexer.semantic_cohort_fingerprint(connection):
                vector_reasons.append("semantic_cohort_fingerprint")
            if values.get(
                "semantic_finite_attestation"
            ) != indexer.semantic_finite_attestation(connection):
                vector_reasons.append("vector_values")
            stale_reasons.extend(vector_reasons)
            stale_reasons = list(dict.fromkeys(stale_reasons))
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            raise IndexStateError(f"malformed derived SQLite metadata: {exc}") from exc
    return {
        "index": str(path),
        "state": "stale" if stale_reasons else "ready",
        "stale_reasons": stale_reasons,
        "pages": page_count,
        "chunks": chunk_count,
        "truth_source": values.get("truth_source"),
        "rebuildable": values.get("rebuildable") == "true",
        "semantic_lane": semantic_lane,
        "semantic_vectors": current_embeddings,
    }


def discovery_metadata(
    connection: sqlite3.Connection, repo_root: Path = ROOT
) -> dict[str, str]:
    """Accept a structurally compatible derived index without scanning Markdown."""
    values = metadata(connection)
    try:
        schema = indexer.schema_path_for(repo_root).read_text(encoding="utf-8")
    except OSError as exc:
        raise IndexStateError(f"cannot read SQLite schema contract: {exc}") from exc
    if values.get("schema_version") != indexer.SCHEMA_VERSION:
        raise IndexStateError("derived SQLite index schema is stale; run rebuild")
    if values.get("schema_fingerprint") != indexer.sha256(schema.encode()):
        raise IndexStateError("derived SQLite index schema is stale; run rebuild")
    if values.get("truth_source") != "markdown" or values.get("rebuildable") != "true":
        raise IndexStateError(
            "derived SQLite index metadata is incompatible; run rebuild"
        )
    return values


def open_discovery_index(repo_root: Path) -> sqlite3.Connection:
    """Open one reusable connection for candidate discovery or link traversal."""
    connection: sqlite3.Connection | None = None
    try:
        connection = open_index(repo_root)
        discovery_metadata(connection, repo_root)
        return connection
    except (IndexStateError, sqlite3.Error):
        if connection is not None:
            connection.close()
        raise


def open_current_index(repo_root: Path) -> sqlite3.Connection:
    """Open one current index connection for operations that require fresh vectors."""
    connection = open_discovery_index(repo_root)
    try:
        state = lightweight_health(repo_root, connection)
        if state["state"] != "ready":
            reasons = ", ".join(state["stale_reasons"])
            raise IndexStateError(
                f"derived SQLite index is stale ({reasons}); run rebuild"
            )
        return connection
    except Exception:
        connection.close()
        raise


def require_ready(repo_root: Path) -> None:
    """Compatibility gate for callers that require current derived state."""
    with closing(open_current_index(repo_root)):
        pass


def resolve_page(connection: sqlite3.Connection, reference: str) -> sqlite3.Row:
    folded = reference.strip().casefold()
    rows = connection.execute(
        """
        SELECT id, path, title, page_type
        FROM pages
        WHERE lower(id) = ? OR lower(title) = ? OR lower(path) = ?
           OR lower(substr(path, 1, length(path) - 3)) = ?
        ORDER BY CASE
          WHEN lower(id) = ? THEN 0
          WHEN lower(title) = ? THEN 1
          WHEN lower(path) = ? THEN 2
          ELSE 3
        END, path
        LIMIT 2
        """,
        (folded, folded, folded, folded, folded, folded, folded),
    ).fetchall()
    if not rows:
        raise IndexStateError(f"page not found: {reference}")
    if len(rows) > 1 and rows[0]["title"].casefold() == rows[1]["title"].casefold():
        raise IndexStateError(f"ambiguous page reference: {reference}")
    return rows[0]


def adjacent_rows(connection: sqlite3.Connection, page_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT p.id, p.path, p.title, p.page_type,
               CASE WHEN links.from_page_id = ? THEN 'outgoing' ELSE 'incoming' END direction
        FROM page_links links
        JOIN pages p ON p.id = CASE
          WHEN links.from_page_id = ? THEN links.to_page_id ELSE links.from_page_id END
        WHERE links.status = 'resolved'
          AND (links.from_page_id = ? OR links.to_page_id = ?)
        ORDER BY p.path, direction
        """,
        (page_id, page_id, page_id, page_id),
    ).fetchall()


def bounded_neighbors(
    connection: sqlite3.Connection, page_id: str, hops: int, limit: int
) -> list[dict[str, object]]:
    queue: deque[tuple[str, int]] = deque([(page_id, 0)])
    visited = {page_id}
    results: list[dict[str, object]] = []
    while queue and len(results) < limit:
        current, distance = queue.popleft()
        if distance >= hops:
            continue
        for row in adjacent_rows(connection, current):
            target_id = row["id"]
            if target_id in visited:
                continue
            visited.add(target_id)
            next_distance = distance + 1
            results.append(
                {
                    "page_id": target_id,
                    "path": row["path"],
                    "title": row["title"],
                    "page_type": row["page_type"],
                    "distance": next_distance,
                    "direction": row["direction"] if distance == 0 else "traversed",
                }
            )
            if len(results) >= limit:
                break
            queue.append((target_id, next_distance))
    return results


def fts_expression(query: str) -> str | None:
    terms = re.findall(r"[\w-]+", query, flags=re.UNICODE)
    if not terms:
        return None
    return " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)


def lexical_rows(
    connection: sqlite3.Connection, query: str, limit: int
) -> list[dict[str, object]]:
    folded = query.strip().casefold()
    exact = connection.execute(
        """
        WITH ranked AS (
          SELECT c.id chunk_id, p.id page_id, p.path, p.title, c.chunk_index,
                 c.heading_path, c.line_start, c.line_end, c.byte_start, c.byte_end,
                 CASE WHEN lower(p.title) = ? THEN 0 ELSE 1 END exact_priority,
                 row_number() OVER (
                   PARTITION BY p.id ORDER BY c.chunk_index
                 ) page_rank
          FROM pages p
          JOIN documents d ON d.page_id = p.id
          JOIN chunks c ON c.document_id = d.id
          WHERE lower(p.title) = ? OR lower(p.path) = ?
        )
        SELECT chunk_id, page_id, path, title, chunk_index, heading_path,
               line_start, line_end, byte_start, byte_end
        FROM ranked
        WHERE page_rank = 1
        ORDER BY exact_priority, path, chunk_index
        LIMIT ?
        """,
        (folded, folded, folded, limit),
    ).fetchall()
    results = [
        dict(row) | {"match_kind": "exact", "lexical_score": None} for row in exact
    ]
    seen_pages = {row["page_id"] for row in exact}
    expression = fts_expression(query)
    if expression and len(results) < limit:
        try:
            rows = connection.execute(
                """
                WITH matched AS (
                  SELECT c.id chunk_id, p.id page_id, p.path, p.title, c.chunk_index,
                         c.heading_path, c.line_start, c.line_end, c.byte_start, c.byte_end,
                         bm25(chunk_fts) lexical_score
                  FROM chunk_fts
                  JOIN chunks c ON c.id = chunk_fts.chunk_id
                  JOIN documents d ON d.id = c.document_id
                  JOIN pages p ON p.id = d.page_id
                  WHERE chunk_fts MATCH ?
                ), ranked AS (
                  SELECT *, row_number() OVER (
                    PARTITION BY page_id ORDER BY lexical_score, chunk_index
                  ) page_rank
                  FROM matched
                )
                SELECT chunk_id, page_id, path, title, chunk_index, heading_path,
                       line_start, line_end, byte_start, byte_end, lexical_score
                FROM ranked
                WHERE page_rank = 1
                ORDER BY lexical_score, path, chunk_index
                LIMIT ?
                """,
                (expression, limit + len(results)),
            ).fetchall()
        except sqlite3.Error as exc:
            raise IndexStateError(f"lexical search failed: {exc}") from exc
        for row in rows:
            if row["page_id"] not in seen_pages:
                results.append(dict(row) | {"match_kind": "fts"})
                seen_pages.add(row["page_id"])
                if len(results) >= limit:
                    break
    return results


def normalize_vector(values: Sequence[float]) -> list[float]:
    vector = [float(value) for value in values]
    if not vector or any(not math.isfinite(value) for value in vector):
        raise SemanticLaneUnavailable("embedding vector must contain finite values")
    magnitude = math.hypot(*vector)
    if not math.isfinite(magnitude) or magnitude <= 0:
        raise SemanticLaneUnavailable(
            "embedding vector magnitude must be finite and positive"
        )
    return [value / magnitude for value in vector]


def pack_vector(vector: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(payload: bytes, dimensions: int) -> list[float]:
    expected = dimensions * 4
    if len(payload) != expected:
        raise SemanticLaneUnavailable(
            f"stored vector byte length {len(payload)} does not match dimensions {dimensions}"
        )
    vector = list(struct.unpack(f"<{dimensions}f", payload))
    if any(not math.isfinite(value) for value in vector):
        raise SemanticLaneUnavailable("stored vector must contain finite values")
    magnitude = math.hypot(*vector)
    if not math.isfinite(magnitude) or magnitude <= 0:
        raise SemanticLaneUnavailable(
            "stored vector must have finite non-zero magnitude"
        )
    return vector


def persist_embeddings(
    connection: sqlite3.Connection,
    embedder: Embedder,
    model_identity: str,
    tokenizer_identity: str,
    preprocessing_identity: str = DEFAULT_PREPROCESSING_IDENTITY,
) -> dict[str, int]:
    chunk_count = count_semantic_chunks(connection)
    if not chunk_count:
        return {"embedded_chunks": 0, "reused_chunks": 0, "dimensions": 0}
    reusable_ids: set[str] = set()
    reused_dimensions: set[int] = set()
    for row in connection.execute(
        f"""
        SELECT c.id, c.content_hash, e.chunk_hash, e.dimensions, e.vector,
               e.vector_fingerprint
        FROM chunks c
        LEFT JOIN chunk_embeddings e
          ON e.chunk_id = c.id AND e.model_identity = ?
         AND e.tokenizer_identity = ? AND e.preprocessing_identity = ?
        WHERE {indexer.SEMANTIC_TEXT_SQL}
        ORDER BY c.id
        """,
        (model_identity, tokenizer_identity, preprocessing_identity),
    ):
        if row["chunk_hash"] is not None:
            try:
                payload = bytes(row["vector"])
                dimensions = int(row["dimensions"])
            except (TypeError, ValueError):
                continue
            if (
                row["chunk_hash"] == row["content_hash"]
                and dimensions > 0
                and len(payload) == dimensions * 4
                and hashlib.sha256(payload).hexdigest() == row["vector_fingerprint"]
            ):
                try:
                    unpack_vector(payload, dimensions)
                except SemanticLaneUnavailable:
                    continue
                reusable_ids.add(str(row["id"]))
                reused_dimensions.add(dimensions)
    if len(reused_dimensions) > 1:
        reusable_ids.clear()
        reused_dimensions.clear()
    if len(reusable_ids) == chunk_count and isinstance(embedder, OnnxSemanticProvider):
        # The graph bounds are checked as part of its identity. Loading the
        # imports here covers dependency failures without staging or inference.
        embedder._runtime_libraries()
    dimensions = next(iter(reused_dimensions), 0)
    now = datetime.now(timezone.utc).isoformat()
    embedded_chunks = 0
    embed_documents = getattr(embedder, "embed_documents", embedder.embed)

    def store_batch(batch: list[sqlite3.Row]) -> int:
        nonlocal dimensions
        vectors = list(embed_documents([row["content"] for row in batch]))
        if len(vectors) != len(batch):
            raise SemanticLaneUnavailable(
                f"embedder returned {len(vectors)} vectors for {len(batch)} chunks"
            )
        normalized = [normalize_vector(vector) for vector in vectors]
        batch_dimensions = {len(vector) for vector in normalized}
        if len(batch_dimensions) != 1:
            raise SemanticLaneUnavailable("embedder returned inconsistent dimensions")
        batch_dimension = batch_dimensions.pop()
        if dimensions and batch_dimension != dimensions:
            raise SemanticLaneUnavailable(
                "new embedding dimensions do not match reusable semantic cohort"
            )
        dimensions = batch_dimension
        rows = []
        for chunk, vector in zip(batch, normalized, strict=True):
            packed = pack_vector(vector)
            rows.append(
                (
                    chunk["id"],
                    chunk["content_hash"],
                    model_identity,
                    tokenizer_identity,
                    preprocessing_identity,
                    dimensions,
                    packed,
                    hashlib.sha256(packed).hexdigest(),
                    now,
                )
            )
        connection.executemany(
            """
            DELETE FROM chunk_embeddings
            WHERE chunk_id = ? AND model_identity = ? AND tokenizer_identity = ?
              AND preprocessing_identity = ?
            """,
            [
                (row["id"], model_identity, tokenizer_identity, preprocessing_identity)
                for row in batch
            ],
        )
        connection.executemany(
            """
            INSERT INTO chunk_embeddings(
              chunk_id, chunk_hash, model_identity, tokenizer_identity,
              preprocessing_identity, dimensions, vector, vector_fingerprint, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        return len(rows)

    with connection:
        connection.execute(
            """
            DELETE FROM chunk_embeddings
            WHERE model_identity != ? OR tokenizer_identity != ?
              OR preprocessing_identity != ?
            """,
            (model_identity, tokenizer_identity, preprocessing_identity),
        )
        connection.execute(
            f"""
            DELETE FROM chunk_embeddings AS e
            WHERE model_identity = ? AND tokenizer_identity = ?
              AND preprocessing_identity = ?
              AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.id = e.chunk_id
                              AND {indexer.SEMANTIC_TEXT_SQL})
            """,
            (model_identity, tokenizer_identity, preprocessing_identity),
        )
        batch: list[sqlite3.Row] = []
        for chunk in connection.execute(
            f"""
            SELECT c.id, c.content, c.content_hash
            FROM chunks c WHERE {indexer.SEMANTIC_TEXT_SQL} ORDER BY c.id
            """
        ):
            if str(chunk["id"]) in reusable_ids:
                continue
            batch.append(chunk)
            if len(batch) == MAX_EMBED_BATCH_SIZE:
                embedded_chunks += store_batch(batch)
                batch.clear()
        if batch:
            embedded_chunks += store_batch(batch)
        connection.execute(
            "INSERT OR REPLACE INTO index_metadata (key, value) VALUES ('semantic_chunk_count', ?)",
            (str(chunk_count),),
        )
        connection.execute(
            """
            INSERT INTO index_metadata(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (
                "semantic_cohort_fingerprint",
                indexer.semantic_cohort_fingerprint(connection),
            ),
        )
        connection.execute(
            """
            INSERT INTO index_metadata(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (
                "semantic_finite_attestation",
                indexer.attest_semantic_vectors(connection),
            ),
        )
        if isinstance(embedder, OnnxSemanticProvider):
            embedder.verify_artifacts(before_use=True)
    return {
        "embedded_chunks": embedded_chunks,
        "reused_chunks": len(reusable_ids),
        "dimensions": dimensions,
    }


def semantic_rows(
    connection: sqlite3.Connection,
    query_vector: Sequence[float],
    model_identity: str,
    tokenizer_identity: str,
    limit: int,
    preprocessing_identity: str = DEFAULT_PREPROCESSING_IDENTITY,
    *,
    excluded_page_ids: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    query = normalize_vector(query_vector)
    dimensions = len(query)
    rows = connection.execute(
        f"""
        SELECT e.vector, e.vector_fingerprint, c.id chunk_id, p.id page_id,
               p.path, p.title, c.chunk_index, c.heading_path, c.line_start,
               c.line_end, c.byte_start, c.byte_end,
               {indexer.SEMANTIC_TEXT_SQL} AS embeds_text
        FROM chunk_embeddings e
        JOIN chunks c ON c.id = e.chunk_id AND c.content_hash = e.chunk_hash
        JOIN documents d ON d.id = c.document_id
        JOIN pages p ON p.id = d.page_id
        WHERE e.model_identity = ? AND e.tokenizer_identity = ?
          AND e.preprocessing_identity = ?
          AND e.dimensions = ?
        """,
        (model_identity, tokenizer_identity, preprocessing_identity, dimensions),
    ).fetchall()
    chunk_count = count_semantic_chunks(connection)
    if not rows or not chunk_count:
        raise SemanticLaneUnavailable(
            "no current vectors match the model, tokenizer, and query dimensions"
        )
    covered = sum(bool(row["embeds_text"]) for row in rows)
    if covered != chunk_count:
        raise SemanticLaneUnavailable(
            f"semantic vector cohort is incomplete ({covered}/{chunk_count} chunks)"
        )
    results = []
    for row in rows:
        packed = bytes(row["vector"])
        if hashlib.sha256(packed).hexdigest() != row["vector_fingerprint"]:
            raise SemanticLaneUnavailable(
                "semantic vector cohort contains a corrupt vector fingerprint"
            )
        stored = unpack_vector(packed, dimensions)
        if not row["embeds_text"] or row["page_id"] in excluded_page_ids:
            continue
        score = sum(left * right for left, right in zip(query, stored, strict=True))
        result = dict(row)
        result.pop("vector")
        result.pop("vector_fingerprint")
        result.pop("embeds_text")
        result["semantic_score"] = score
        results.append(result)
    results.sort(
        key=lambda item: (-item["semantic_score"], item["path"], item["chunk_index"])
    )
    best_by_page = {}
    for result in results:
        best_by_page.setdefault(result["page_id"], result)
    return list(best_by_page.values())[:limit]


# These settings are shared by explicit semantic commands, auto search and refresh.
ONNX_SETTINGS = {
    "model_path": ("WIKI_ONNX_MODEL", None),
    "tokenizer_path": ("WIKI_TOKENIZER", None),
    "max_sequence_length": ("WIKI_ONNX_MAX_SEQUENCE_LENGTH", DEFAULT_MAX_SEQUENCE_LENGTH),
    "batch_size": ("WIKI_ONNX_BATCH_SIZE", DEFAULT_EMBED_BATCH_SIZE),
    "output_index": ("WIKI_ONNX_OUTPUT_INDEX", DEFAULT_OUTPUT_INDEX),
    "pooling": ("WIKI_ONNX_POOLING", DEFAULT_POOLING),
    "query_prefix": ("WIKI_ONNX_QUERY_PREFIX", ""),
    "document_prefix": ("WIKI_ONNX_DOCUMENT_PREFIX", ""),
    "pad_token_id": ("WIKI_ONNX_PAD_TOKEN_ID", None),
}
ONNX_INTEGER_BOUNDS = {
    "max_sequence_length": (1, MAX_SEQUENCE_LENGTH),
    "batch_size": (1, MAX_EMBED_BATCH_SIZE),
    "output_index": (0, None),
    "pad_token_id": (0, None),
}


def read_onnx_config(path: Path) -> dict[str, object]:
    try:
        with path.open(encoding="utf-8") as stream:
            config = json.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SemanticLaneUnavailable(
            f"cannot read retrieval config {path}: {exc}"
        ) from exc
    if not isinstance(config, dict):
        raise SemanticLaneUnavailable(f"retrieval config must be a JSON object: {path}")
    unknown = config.keys() - ONNX_SETTINGS.keys()
    if unknown:
        fields = ", ".join(sorted(unknown))
        raise SemanticLaneUnavailable(f"unknown retrieval config keys: {fields}")
    return config


def normalize_onnx_setting(
    name: str, value: object, path_base: Path
) -> str | int | Path | None:
    if value is None and ONNX_SETTINGS[name][1] is None:
        return None
    if name in ONNX_INTEGER_BOUNDS:
        if type(value) is not int and not isinstance(value, str):
            raise SemanticLaneUnavailable(f"{name} must be an integer")
        try:
            value = int(value)
        except ValueError as exc:
            raise SemanticLaneUnavailable(f"{name} must be an integer") from exc
        minimum, maximum = ONNX_INTEGER_BOUNDS[name]
        if value < minimum or (maximum is not None and value > maximum):
            raise SemanticLaneUnavailable(f"{name} is out of range: {value}")
    elif name in ("model_path", "tokenizer_path"):
        if not isinstance(value, (str, Path)) or not str(value):
            raise SemanticLaneUnavailable(f"{name} must be a non-empty path")
        try:
            value = (path_base / Path(value).expanduser()).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise SemanticLaneUnavailable(f"invalid {name}: {exc}") from exc
    elif not isinstance(value, str):
        raise SemanticLaneUnavailable(f"{name} must be a string")
    elif name == "pooling" and value not in ("attention_mask_mean", "cls"):
        raise SemanticLaneUnavailable("pooling must be attention_mask_mean or cls")
    return value


def resolve_onnx_config(repo_root: Path, args: argparse.Namespace) -> argparse.Namespace:
    stored = read_onnx_config(repo_root / "state" / "retrieval_config.json")
    resolved = {}
    for name, (env_key, default) in ONNX_SETTINGS.items():
        value = getattr(args, name, None)
        base = Path()
        if value is None:
            value = os.environ.get(env_key) or None
        if value is None:
            value = stored.get(name, default)
            base = repo_root
        resolved[name] = normalize_onnx_setting(name, value, base)
    return argparse.Namespace(**resolved)


def provider_from_config(config: argparse.Namespace) -> OnnxSemanticProvider:
    if not config.model_path or not config.tokenizer_path:
        raise SemanticLaneUnavailable(
            "configure --model-path and --tokenizer-path (or WIKI_ONNX_MODEL and WIKI_TOKENIZER)"
        )
    return OnnxSemanticProvider(**vars(config))


def semantic_provider(
    args: argparse.Namespace, repo_root: Path | None = None
) -> OnnxSemanticProvider:
    if repo_root is None:
        repo_root = Path(getattr(args, "repo_root", None) or ROOT)
    return provider_from_config(resolve_onnx_config(repo_root, args))


def write_onnx_config(path: Path, config: dict[str, object]) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=".retrieval_config-", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2, sort_keys=True, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def command_configure(repo_root: Path, args: argparse.Namespace) -> int:
    path = repo_root / "state" / "retrieval_config.json"
    updates = {
        name: getattr(args, name)
        for name in ONNX_SETTINGS
        if getattr(args, name, None) is not None
    }
    if updates and (args.show or args.clear):
        raise IndexStateError(
            "--show and --clear cannot be combined with configuration changes"
        )

    if not (updates or args.clear):
        config = read_onnx_config(path)
    else:
        with indexer.sqlite_write_lock(repo_root):
            if args.clear:
                path.unlink(missing_ok=True)
                config = {}
            else:
                config = read_onnx_config(path)
                config.update(updates)
                for name, value in config.items():
                    normalize_onnx_setting(name, value, repo_root)
                write_onnx_config(path, config)
    emit({"operation": "configure", "config": config})
    return 0


def prepare_lane_rows(
    lexical: list[dict[str, object]], semantic: list[dict[str, object]]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Label independent lanes and deterministically remove cross-lane duplicates."""
    prepared: list[list[dict[str, object]]] = []
    prior_chunks: set[str] = set()
    prior_pages: set[str] = set()
    for lane, rows in (("lexical", lexical), ("semantic", semantic)):
        lane_rows: list[dict[str, object]] = []
        lane_chunks: set[str] = set()
        for row in rows:
            chunk_id = str(row["chunk_id"])
            page_id = str(row["page_id"])
            if (
                chunk_id in lane_chunks
                or chunk_id in prior_chunks
                or page_id in prior_pages
            ):
                continue
            lane_chunks.add(chunk_id)
            item = dict(row)
            item["lane"] = lane
            item["lane_rank"] = len(lane_rows) + 1
            item["candidate_role"] = (
                "lexical_candidate" if lane == "lexical" else "similarity_candidate"
            )
            item["provenance"] = {
                "truth_source": "markdown",
                "index": "state/wiki_index.sqlite",
                "page_id": page_id,
                "chunk_id": chunk_id,
                "path": item["path"],
                "heading_path": item["heading_path"],
                "line_start": item["line_start"],
                "line_end": item["line_end"],
                "byte_start": item["byte_start"],
                "byte_end": item["byte_end"],
            }
            lane_rows.append(item)
        prepared.append(lane_rows)
        prior_chunks.update(str(row["chunk_id"]) for row in lane_rows)
        prior_pages.update(str(row["page_id"]) for row in lane_rows)
    return prepared[0], prepared[1]


def attach_lane_neighbors(
    connection: sqlite3.Connection,
    lanes: Sequence[list[dict[str, object]]],
    hops: int,
    neighbor_limit: int,
    graph_cap: int,
) -> None:
    """Attach bounded links while deduplicating neighbor pages across all lanes."""
    anchor_pages = {str(row["page_id"]) for lane_rows in lanes for row in lane_rows}
    seen_neighbor_pages: set[str] = set()
    remaining = graph_cap
    for lane_rows in lanes:
        for row in lane_rows:
            neighbors = []
            if hops and remaining:
                candidates = bounded_neighbors(
                    connection,
                    str(row["page_id"]),
                    hops,
                    remaining,
                )
                for candidate in candidates:
                    page_id = str(candidate["page_id"])
                    if page_id in anchor_pages or page_id in seen_neighbor_pages:
                        continue
                    candidate["provenance"] = {
                        "truth_source": "markdown",
                        "relation": "resolved_wikilink",
                        "anchor_page_id": row["page_id"],
                        "page_id": page_id,
                    }
                    neighbors.append(candidate)
                    seen_neighbor_pages.add(page_id)
                    remaining -= 1
                    if len(neighbors) >= neighbor_limit or remaining == 0:
                        break
            row["neighbors"] = neighbors


def query_embedding(provider: Embedder, text: str) -> Sequence[float]:
    embed_query = getattr(provider, "embed_query", None)
    if embed_query is not None:
        return embed_query(text)
    vectors = list(provider.embed([text]))
    if len(vectors) != 1:
        raise SemanticLaneUnavailable("embedder did not return one query vector")
    return vectors[0]


def semantic_candidates(
    connection: sqlite3.Connection,
    args: argparse.Namespace,
    config: argparse.Namespace,
    excluded_page_ids: frozenset[str],
) -> list[dict[str, object]]:
    with closing(provider_from_config(config)) as provider:
        return semantic_rows(
            connection,
            query_embedding(provider, args.query),
            provider.model_identity,
            provider.tokenizer_identity,
            args.limit,
            provider.preprocessing_identity,
            excluded_page_ids=excluded_page_ids,
        )


def command_rebuild(repo_root: Path, args: argparse.Namespace) -> int:
    pages, chunks, path = indexer.rebuild(repo_root, args.chunk_threshold)
    emit({"operation": "rebuild", "index": str(path), "pages": pages, "chunks": chunks})
    return 0


def refresh_retrieval(
    repo_root: Path,
    args: argparse.Namespace,
    provider_factory=None,
) -> dict[str, object]:
    """Refresh lexical state and opportunistically complete one semantic cohort."""
    with indexer.sqlite_write_lock(repo_root):
        return _refresh_retrieval(repo_root, args, provider_factory)


def _refresh_retrieval(
    repo_root: Path,
    args: argparse.Namespace,
    provider_factory,
) -> dict[str, object]:
    pages, chunks, path = indexer.rebuild_locked(repo_root, args.chunk_threshold)
    semantic_status = "unavailable"
    semantic_reason = "model and tokenizer artifacts are not configured"
    embedding_result = {"embedded_chunks": 0, "reused_chunks": 0, "dimensions": 0}
    requested_identity: tuple[str, str, str] | None = None

    try:
        config = resolve_onnx_config(repo_root, args)
        if config.model_path or config.tokenizer_path:
            with ExitStack() as stack:
                provider = (provider_factory or provider_from_config)(config)
                if isinstance(provider, OnnxSemanticProvider):
                    stack.callback(provider.close)
                requested_identity = (
                    provider.model_identity,
                    provider.tokenizer_identity,
                    provider.preprocessing_identity,
                )
                connection = stack.enter_context(closing(open_writable_index(repo_root)))
                metadata(connection)
                embedding_result = persist_embeddings(
                    connection,
                    provider,
                    *requested_identity,
                )
            semantic_status = "ready"
            semantic_reason = None
    except SemanticLaneUnavailable as exc:
        semantic_reason = str(exc)
        current = 0
        eligible_chunks = chunks
        if requested_identity is not None:
            with closing(open_index(repo_root)) as connection:
                eligible_chunks = count_semantic_chunks(connection)
                current = connection.execute(
                    f"""
                    SELECT count(*) FROM chunk_embeddings e
                    JOIN chunks c ON e.chunk_id = c.id
                    WHERE model_identity = ? AND tokenizer_identity = ?
                      AND preprocessing_identity = ?
                      AND {indexer.SEMANTIC_TEXT_SQL}
                    """,
                    requested_identity,
                ).fetchone()[0]
        semantic_status = "partial" if 0 < current < eligible_chunks else "unavailable"

    readiness = lightweight_health(repo_root)
    if semantic_status == "ready" and readiness["semantic_lane"] != "ready":
        semantic_status = "partial" if readiness["semantic_vectors"] else "pending"
        semantic_reason = "semantic cohort did not pass bounded readiness"
    payload: dict[str, object] = {
        "operation": "refresh",
        "index": str(path),
        "pages": pages,
        "chunks": chunks,
        "retrieval_ready": readiness["state"] == "ready",
        "retrieval_status": "ready" if readiness["state"] == "ready" else "partial",
        "lexical_status": "ready" if readiness["state"] == "ready" else "partial",
        "semantic_status": semantic_status,
        "corpus_fingerprint": readiness["corpus_fingerprint"],
        "semantic_cohort_fingerprint": readiness["semantic_cohort_fingerprint"],
        "readiness_check": readiness["readiness_check"],
        **embedding_result,
    }
    if semantic_reason:
        payload["semantic_reason"] = semantic_reason
    return payload


def command_refresh(repo_root: Path, args: argparse.Namespace) -> int:
    emit(refresh_retrieval(repo_root, args))
    return 0


def command_status(repo_root: Path, _args: argparse.Namespace) -> int:
    payload = lightweight_health(repo_root)
    emit(payload)
    return 0 if payload["state"] == "ready" else 1


def raw_fallback_lane(
    repo_root: Path, query: str, limit: int
) -> dict[str, object]:
    """Query the optional raw index without making it a wiki prerequisite."""
    script = Path(__file__).with_name("raw_retrieval.py")
    unavailable: dict[str, object] = {
        "status": "unavailable",
        "score_kind": "bm25",
        "freshness": "unavailable",
        "candidate_role": "raw_source_candidate_reopen_before_use",
        "anchors": [],
    }
    if not script.is_file():
        unavailable["reason"] = "raw retrieval helper is not installed"
        return unavailable
    try:
        spec = importlib.util.spec_from_file_location("wiki_raw_fallback", script)
        if spec is None or spec.loader is None:
            raise RuntimeError("raw retrieval helper could not be loaded")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        payload = module.search(
            repo_root,
            module.database_path(repo_root, None),
            query,
            limit,
        )
    except Exception as exc:
        unavailable["reason"] = str(exc)
        return unavailable
    anchors = payload["results"]
    return {
        "status": "candidate" if anchors else "empty",
        "score_kind": "bm25",
        "freshness": payload["freshness"],
        "candidate_role": "raw_source_candidate_reopen_before_use",
        "anchors": anchors,
    }


def command_search(repo_root: Path, args: argparse.Namespace) -> int:
    validate_limit(args.limit, "search limit")
    validate_limit(args.neighbor_limit, "neighbor limit")
    cap = validate_cap(args.graph_cap)
    if args.hops not in (0, 1, 2):
        raise IndexStateError("search hops must be 0, 1, or 2")
    use_lexical = args.mode in ("lexical", "both", "auto")
    raw_fallback = getattr(args, "raw_fallback", False)
    if raw_fallback and not use_lexical:
        raise IndexStateError("raw fallback requires lexical, both, or auto mode")
    lexical: list[dict[str, object]] = []
    semantic: list[dict[str, object]] = []
    semantic_status = "not_requested"
    semantic_reason = None
    lexical_freshness = "unchecked" if use_lexical else "not_requested"
    semantic_freshness = "not_requested"
    with closing(open_discovery_index(repo_root)) as connection:
        if use_lexical:
            lexical = lexical_rows(connection, args.query, args.limit)
        if args.mode != "lexical":
            try:
                config = resolve_onnx_config(repo_root, args)
                use_semantic = args.mode != "auto" or (
                    config.model_path
                    and config.tokenizer_path
                    and connection.execute("SELECT 1 FROM chunk_embeddings LIMIT 1").fetchone()
                    is not None
                )
                if use_semantic:
                    readiness = lightweight_health(repo_root, connection)
                    if readiness["state"] != "ready":
                        semantic_freshness = "stale"
                        reasons = ", ".join(readiness["stale_reasons"])
                        raise IndexStateError(
                            f"semantic retrieval requires a current derived index ({reasons}); run rebuild"
                        )
                    semantic_freshness = "stat"
                    lexical_pages = frozenset(str(row["page_id"]) for row in lexical)
                    semantic = semantic_candidates(connection, args, config, lexical_pages)
                    semantic_status = "ready"
            except (SemanticLaneUnavailable, IndexStateError, OSError, sqlite3.Error) as exc:
                if args.mode == "semantic":
                    raise
                semantic_status = "unavailable"
                semantic_reason = str(exc)
        lexical, semantic = prepare_lane_rows(lexical, semantic)
        attach_lane_neighbors(
            connection,
            (lexical, semantic),
            args.hops,
            args.neighbor_limit,
            cap,
        )
    lanes = {
        "lexical": {
            "status": "candidate" if use_lexical else "not_requested",
            "score_kind": "exact_then_bm25",
            "freshness": lexical_freshness,
            "candidate_role": "verify_against_canonical_markdown",
            "anchors": lexical,
        },
        "semantic": {
            "status": semantic_status,
            "score_kind": "cosine",
            "freshness": semantic_freshness,
            "candidate_role": "similarity_candidate_not_evidence",
            "anchors": semantic,
        },
    }
    if semantic_reason:
        lanes["semantic"]["reason"] = semantic_reason
    if raw_fallback:
        if lexical or semantic:
            lanes["raw"] = {
                "status": "not_needed",
                "score_kind": "bm25",
                "freshness": "not_requested",
                "candidate_role": "raw_source_candidate_reopen_before_use",
                "anchors": [],
            }
        else:
            lanes["raw"] = raw_fallback_lane(repo_root, args.query, args.limit)
    emit(
        {
            "operation": "query",
            "query": args.query,
            "mode": args.mode,
            "default_link_hops": args.hops,
            "graph_cap": cap,
            "freshness": (
                "unchecked" if lexical_freshness == "unchecked" else semantic_freshness
            ),
            "canonical": False,
            "deduplication": "one_best_chunk_per_page_lexical_then_semantic",
            "semantic_lane": semantic_status,
            "lanes": lanes,
            "results": [*lexical, *semantic],
        }
    )
    return 0


def command_embed(repo_root: Path, args: argparse.Namespace) -> int:
    with indexer.sqlite_write_lock(repo_root):
        require_ready(repo_root)
        with (
            closing(semantic_provider(args, repo_root)) as provider,
            closing(open_writable_index(repo_root)) as connection,
        ):
            metadata(connection)
            model_identity = provider.model_identity
            tokenizer_identity = provider.tokenizer_identity
            result = persist_embeddings(
                connection,
                provider,
                model_identity,
                tokenizer_identity,
                provider.preprocessing_identity,
            )
            emit(
                {
                    "operation": "embed",
                    "semantic_lane": "ready" if result["dimensions"] else "pending",
                    "model_identity": model_identity,
                    "tokenizer_identity": tokenizer_identity,
                    "preprocessing_identity": provider.preprocessing_identity,
                    **result,
                }
            )
    return 0


def command_semantic(repo_root: Path, args: argparse.Namespace) -> int:
    validate_limit(args.limit, "semantic limit")
    with (
        closing(open_current_index(repo_root)) as connection,
        closing(semantic_provider(args, repo_root)) as provider,
    ):
        results = semantic_rows(
            connection,
            query_embedding(provider, args.query),
            provider.model_identity,
            provider.tokenizer_identity,
            args.limit,
            provider.preprocessing_identity,
        )
    emit(
        {
            "operation": "semantic_search",
            "semantic_lane": "ready",
            "query": args.query,
            "freshness": "stat",
            "canonical": False,
            "results": results,
        }
    )
    return 0


def command_neighbors(repo_root: Path, args: argparse.Namespace) -> int:
    cap = validate_cap(args.limit)
    if args.hops not in (1, 2):
        raise IndexStateError("neighbors hops must be 1 or 2")
    with closing(open_discovery_index(repo_root)) as connection:
        origin = resolve_page(connection, args.page)
        results = bounded_neighbors(connection, origin["id"], args.hops, cap)
    emit(
        {
            "operation": "neighbors",
            "origin": dict(origin),
            "hops": args.hops,
            "freshness": "unchecked",
            "canonical": False,
            "results": results,
        }
    )
    return 0


def command_path(repo_root: Path, args: argparse.Namespace) -> int:
    cap = validate_cap(args.graph_cap)
    if not 1 <= args.max_depth <= 10:
        raise IndexStateError("path max depth must be between 1 and 10")
    with closing(open_discovery_index(repo_root)) as connection:
        start = resolve_page(connection, args.from_page)
        goal = resolve_page(connection, args.to_page)
        queue: deque[tuple[str, list[str]]] = deque([(start["id"], [start["id"]])])
        visited = {start["id"]}
        found: list[str] | None = None
        while queue and len(visited) <= cap:
            current, current_path = queue.popleft()
            if current == goal["id"]:
                found = current_path
                break
            if len(current_path) - 1 >= args.max_depth:
                continue
            for row in adjacent_rows(connection, current):
                target_id = row["id"]
                if target_id in visited or len(visited) >= cap:
                    continue
                visited.add(target_id)
                queue.append((target_id, [*current_path, target_id]))
        pages = []
        if found:
            placeholders = ",".join("?" for _ in found)
            rows = connection.execute(
                f"SELECT id, path, title, page_type FROM pages WHERE id IN ({placeholders})",
                found,
            ).fetchall()
            by_id = {row["id"]: dict(row) for row in rows}
            pages = [by_id[page_id] for page_id in found]
    emit(
        {
            "operation": "path",
            "found": found is not None,
            "max_depth": args.max_depth,
            "graph_cap": cap,
            "visited": len(visited),
            "freshness": "unchecked",
            "canonical": False,
            "pages": pages,
        }
    )
    return 0 if found else 1


def command_doctor(repo_root: Path, _args: argparse.Namespace) -> int:
    payload = health(repo_root)
    payload["operation"] = "doctor"
    emit(payload)
    return 0 if payload["state"] == "ready" else 1


def add_onnx_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model-path")
    parser.add_argument("--tokenizer-path")
    parser.add_argument("--max-sequence-length", type=int)
    parser.add_argument("--batch-size", type=int)
    parser.add_argument("--output-index", type=int)
    parser.add_argument("--pooling", choices=("attention_mask_mean", "cls"))
    parser.add_argument("--query-prefix")
    parser.add_argument("--document-prefix")
    parser.add_argument("--pad-token-id", type=int)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=str(ROOT), help="Wiki repository root.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser(
        "configure", help="Save vault-local settings for optional ONNX retrieval."
    )
    add_onnx_arguments(configure)
    actions = configure.add_mutually_exclusive_group()
    actions.add_argument("--show", action="store_true", help="Show stored settings.")
    actions.add_argument("--clear", action="store_true", help="Remove stored settings.")
    configure.set_defaults(handler=command_configure)

    rebuild = subparsers.add_parser(
        "rebuild", help="Rebuild the derived index from Markdown."
    )
    rebuild.add_argument(
        "--chunk-threshold", type=int, default=indexer.DEFAULT_CHUNK_THRESHOLD
    )
    rebuild.set_defaults(handler=command_rebuild)

    refresh = subparsers.add_parser(
        "refresh",
        help="Atomically rebuild lexical state and incrementally refresh optional ONNX vectors.",
    )
    refresh.add_argument(
        "--chunk-threshold", type=int, default=indexer.DEFAULT_CHUNK_THRESHOLD
    )
    add_onnx_arguments(refresh)
    refresh.set_defaults(handler=command_refresh)

    subparsers.add_parser(
        "status", help="Report index readiness and drift."
    ).set_defaults(handler=command_status)

    search = subparsers.add_parser(
        "search", help="Query separate lexical and optional semantic retrieval lanes."
    )
    search.add_argument("query")
    search.add_argument(
        "--mode", choices=("lexical", "semantic", "both", "auto"), default="lexical"
    )
    search.add_argument("--limit", type=int, default=DEFAULT_RESULT_LIMIT)
    search.add_argument(
        "--hops",
        type=int,
        default=1,
        help="Bounded link expansion: 0, 1 (default), or explicit 2.",
    )
    search.add_argument("--neighbor-limit", type=int, default=DEFAULT_NEIGHBOR_LIMIT)
    search.add_argument("--graph-cap", type=int, default=DEFAULT_GRAPH_CAP)
    search.add_argument(
        "--raw-fallback",
        action="store_true",
        help="Query the separate raw lexical index only when all requested wiki lanes are empty.",
    )
    add_onnx_arguments(search)
    search.set_defaults(handler=command_search)

    embed = subparsers.add_parser(
        "embed", help="Build optional ONNX embeddings for current Markdown chunks."
    )
    add_onnx_arguments(embed)
    embed.set_defaults(handler=command_embed)

    semantic = subparsers.add_parser(
        "semantic", help="Run exact cosine search over current optional ONNX vectors."
    )
    semantic.add_argument("query")
    semantic.add_argument("--limit", type=int, default=DEFAULT_RESULT_LIMIT)
    add_onnx_arguments(semantic)
    semantic.set_defaults(handler=command_semantic)

    neighbors = subparsers.add_parser(
        "neighbors", help="Inspect bounded resolved wikilink neighbors."
    )
    neighbors.add_argument("page")
    neighbors.add_argument("--hops", type=int, choices=(1, 2), default=1)
    neighbors.add_argument("--limit", type=int, default=DEFAULT_GRAPH_CAP)
    neighbors.set_defaults(handler=command_neighbors)

    path = subparsers.add_parser("path", help="Find an explicit bounded wikilink path.")
    path.add_argument("from_page")
    path.add_argument("to_page")
    path.add_argument("--max-depth", type=int, default=2)
    path.add_argument("--graph-cap", type=int, default=DEFAULT_GRAPH_CAP)
    path.set_defaults(handler=command_path)

    subparsers.add_parser(
        "doctor", help="Validate schema, integrity, and Markdown drift."
    ).set_defaults(handler=command_doctor)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    repo_root = Path(args.repo_root).resolve()
    try:
        return args.handler(repo_root, args)
    except SemanticLaneUnavailable as exc:
        emit({"semantic_lane": "unavailable", "reason": str(exc)})
        return 1
    except (
        IndexStateError,
        indexer.RebuildError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        print(f"wiki retrieval error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
