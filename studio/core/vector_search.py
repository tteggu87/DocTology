"""Read-only semantic scoring for Studio. No state survives a search or evaluation."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager, nullcontext
import hashlib
import math
from pathlib import Path
import sqlite3

from studio.core.model_preferences import disabled
from studio.core.passage_index import passage_blocks
from studio.core.extra_index import extra_blocks

# Avoid importing NumPy on the small-index path. ONNX normally already has it.
_MIN_CHUNKS = 256
_BLOCK_ROWS = 4096
# An extra window has many more chances to match by accident than the
# original document input. Keep the latter unless a tail is clearly stronger.
_PASSAGE_MARGIN = .065


class _BatchCancelled(Exception):
    pass


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise _BatchCancelled


class _Rows:
    """The two cursor operations used by the bootstrap semantic scorer."""

    def __init__(self, rows: list[sqlite3.Row]):
        self.rows = rows

    def fetchall(self) -> list[sqlite3.Row]:
        return self.rows

    def fetchone(self) -> sqlite3.Row | None:
        return self.rows[0] if self.rows else None


class _SemanticReads:
    """Share the bootstrap scorer's two reads only within this call."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.cache: dict[tuple[str, tuple], _Rows] = {}

    def execute(self, sql: str, parameters: tuple = ()) -> _Rows:
        key = sql, parameters
        if key not in self.cache:
            self.cache[key] = _Rows(self.connection.execute(sql, parameters).fetchall())
        return self.cache[key]


def _validated_block(rows: list[sqlite3.Row], dimensions: int, mod, np):
    for row in rows:
        packed = row["vector"]
        if hashlib.sha256(packed).hexdigest() != row["vector_fingerprint"]:
            raise mod.SemanticLaneUnavailable("semantic vector cohort contains a corrupt vector fingerprint")
        if len(packed) != dimensions * 4:
            raise mod.SemanticLaneUnavailable(
                f"stored vector byte length {len(packed)} does not match dimensions {dimensions}"
            )
    matrix = np.frombuffer(b"".join(row["vector"] for row in rows), dtype="<f4").reshape(-1, dimensions)
    if not np.isfinite(matrix).all():
        raise mod.SemanticLaneUnavailable("stored vector must contain finite values")
    # A finite nonzero float32 row always has finite, positive float64 magnitude.
    if not matrix.any(axis=1).all():
        raise mod.SemanticLaneUnavailable("stored vector must have finite non-zero magnitude")
    return matrix


def _merge_block(previous: list[dict], rows: list[sqlite3.Row], scores, query: list[float],
                 tolerance: float, limit: int, mod) -> list[dict]:
    # Keep the entire boundary tie, counting distinct pages before the limit.
    # A page below the block's first k pages cannot enter the global first k.
    pages = set()
    exact = {}
    cutoff = -math.inf
    for i in (-scores).argsort():
        if scores[i] < cutoff:
            break
        row = rows[i]
        if not row["embeds_text"]:
            continue
        pages.add(row["page_id"])
        if len(pages) == limit and cutoff == -math.inf:
            cutoff = scores[i] - tolerance

        # Use the binding's Python sum for exact scores and near ties.
        packed = row["vector"]
        if packed not in exact:
            stored = mod.unpack_vector(packed, len(query))
            exact[packed] = sum(x * y for x, y in zip(query, stored, strict=True))
        result = dict(row)
        for key in ("vector", "vector_fingerprint", "embeds_text"):
            del result[key]
        result["semantic_score"] = exact[packed]
        if result.get("passage_hash"):
            result["passage_cosine"] = exact[packed]
            result["semantic_score"] -= _PASSAGE_MARGIN
        previous.append(result)
    previous.sort(key=lambda item: (-item["semantic_score"], item["path"], item["chunk_index"]))
    best = {}
    for item in previous:
        best.setdefault(item["page_id"], item)
        if len(best) == limit:
            break
    return list(best.values())


def semantic_batch(conn: sqlite3.Connection, queries: list[str], provider, limit: int, mod, *,
                   scope: str = "all", cancelled: Callable[[], bool] | None = None) -> dict[str, list[dict]]:
    """Share one checked vector scan across unique questions in the caller's snapshot."""
    # Singleton inference preserves the live prefix, padding and query embedding.
    vectors = {}
    for q in dict.fromkeys(queries):
        _check_cancelled(cancelled)
        vectors[q] = mod.query_embedding(provider, q)
    _check_cancelled(cancelled)
    if not vectors:
        return {}
    reads = _SemanticReads(conn)
    count = mod.count_semantic_chunks(reads)
    if count == 0 or scope == "raw":
        hits = _include_passages(conn, provider, mod, vectors, {q: [] for q in vectors}, limit, scope, cancelled)
        if not count and not any(hits.values()):
            raise mod.SemanticLaneUnavailable("no current vectors match this search scope")
        return hits
    np = None
    if count >= _MIN_CHUNKS and limit > 0:
        try:
            import numpy as np
        except ImportError:
            pass
    if np is None:
        results = {}
        for q, vector in vectors.items():
            _check_cancelled(cancelled)
            results[q] = mod.semantic_rows(reads, vector, provider.model_identity, provider.tokenizer_identity,
                                           limit, provider.preprocessing_identity)
        return _include_passages(conn, provider, mod, vectors, results, limit, scope, cancelled)

    normalized = {q: mod.normalize_vector(vector) for q, vector in vectors.items()}
    dimensions = len(next(iter(normalized.values())))
    if any(len(vector) != dimensions for vector in normalized.values()):
        raise mod.SemanticLaneUnavailable("inconsistent query vector dimensions")
    # Same projection and cohort as bootstrap semantic_rows. Validate even
    # legacy blank rows, but exclude them from coverage and ranking.
    cursor = conn.execute(
        f"""
        SELECT e.vector, e.vector_fingerprint, c.id chunk_id, p.id page_id,
               p.path, p.title, c.chunk_index, c.heading_path, c.line_start,
               c.line_end, c.byte_start, c.byte_end,
               {mod.indexer.SEMANTIC_TEXT_SQL} AS embeds_text
        FROM chunk_embeddings e
        JOIN chunks c ON c.id = e.chunk_id AND c.content_hash = e.chunk_hash
        JOIN documents d ON d.id = c.document_id
        JOIN pages p ON p.id = d.page_id
        WHERE e.model_identity = ? AND e.tokenizer_identity = ?
          AND e.preprocessing_identity = ? AND e.dimensions = ?
        """,
        (provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity, dimensions),
    )
    results = {q: [] for q in vectors}
    covered = 0
    block_size = min(_BLOCK_ROWS, max(1, (8 << 20) // (4 * dimensions)))
    while rows := cursor.fetchmany(block_size):
        _check_cancelled(cancelled)
        matrix = _validated_block(rows, dimensions, mod, np)
        covered += sum(bool(row["embeds_text"]) for row in rows)
        # Both accumulation orders have O(d * eps) error times sum(abs(x*y)).
        # The latter is bounded by sqrt(d) * max(abs(x)) for a unit query.
        tolerance = 8 * dimensions * math.ulp(1.) * math.sqrt(dimensions) * float(np.abs(matrix).max())
        for q, query in normalized.items():
            _check_cancelled(cancelled)
            scores = np.einsum("ij,j->i", matrix, query, dtype=np.float64)
            results[q] = _merge_block(results[q], rows, scores, query, tolerance, limit, mod)
    if not covered:
        raise mod.SemanticLaneUnavailable("no current vectors match the model, tokenizer, and query dimensions")
    if covered != count:
        raise mod.SemanticLaneUnavailable(f"semantic vector cohort is incomplete ({covered}/{count} chunks)")
    return _include_passages(conn, provider, mod, vectors, results, limit, scope, cancelled)


def _include_passages(conn, provider, mod, vectors, primary, limit, scope, cancelled):
    """Validate each optional index in isolation before using its candidates."""
    if limit <= 0:
        return primary
    dimensions = len(next(iter(vectors.values())))
    sources = []
    if scope != "raw":
        sources.append(("passage", passage_blocks(conn, provider, dimensions, _BLOCK_ROWS)))
    sources.append(("extra", extra_blocks(conn, provider, dimensions, _BLOCK_ROWS, scope)))
    unavailable = []
    for name, blocks in sources:
        _check_cancelled(cancelled)
        merged = None
        try:
            for rows in blocks:
                _check_cancelled(cancelled)
                import numpy as np
                if merged is None:
                    merged = {q: list(items) for q, items in primary.items()}
                    normalized = {q: mod.normalize_vector(v) for q, v in vectors.items()}
                # The top-k cutoff assumes a constant correction within each
                # block. Keep first windows separate from discounted tails.
                for tail in (False, True):
                    group = [r for r in rows if bool(r.get("passage_hash")) == tail]
                    if not group:
                        continue
                    matrix = _validated_block(group, dimensions, mod, np)
                    tolerance = 8 * dimensions * math.ulp(1.) * math.sqrt(dimensions) * float(np.abs(matrix).max())
                    for q, query in normalized.items():
                        _check_cancelled(cancelled)
                        scores = np.einsum("ij,j->i", matrix, query, dtype=np.float64)
                        merged[q] = _merge_block(merged[q], group, scores, query, tolerance, limit, mod)
        except (ValueError, KeyError, OSError, TypeError, IndexError, OverflowError, ImportError,
                sqlite3.Error, mod.SemanticLaneUnavailable):
            unavailable.append(name)
            continue
        if merged is not None:
            primary = merged
    if unavailable and not any(primary.values()):
        raise mod.SemanticLaneUnavailable("No valid vectors in the requested scope")
    for hits in primary.values():
        if hits:
            for name in unavailable:
                hits[0][name + "_unavailable"] = True
    return primary


@contextmanager
def _semantic_snapshot(conn):
    # The coverage count and vector scan must see the same SQLite snapshot.
    # A savepoint also preserves a transaction already owned by the caller.
    conn.execute("SAVEPOINT studio_semantic")
    try:
        yield
    finally:
        conn.execute("RELEASE studio_semantic")


def semantic_candidates(conn: sqlite3.Connection, args: argparse.Namespace, config, mod) -> list[dict]:
    """Live search over the binding's current index, using one provider per call."""
    with closing(mod.provider_from_config(config)) as provider, _semantic_snapshot(conn):
        return semantic_batch(conn, [args.query], provider, args.limit, mod, scope=getattr(args, "scope", "all"))[args.query]


def prepare_ingest_semantic_candidates(
    workspace_root: Path,
    queries: Iterable[str],
    *,
    scope: str = "wiki",
    limit: int = 12,
    cancelled: Callable[[], bool] | None = None,
    prepared: tuple | None = None,
) -> tuple[dict[str, list[dict]], str | None]:
    """Prepare one run's unique queries. Limit is the semantic callback's row budget.

    Preflight can lend its (binding, config, provider) and remains responsible for closing it.
    """
    from studio.core.retrieval import WikiBootstrapBinding

    try:
        _check_cancelled(cancelled)
        if disabled(workspace_root):
            return {}, None
        unique = {}
        for query in queries:
            _check_cancelled(cancelled)
            if query.strip():
                unique[query] = None
        if not unique:
            return {}, None
        borrowed = None
        if prepared is None:
            mod = WikiBootstrapBinding._load_module(workspace_root)
            if mod is None:
                return {}, "ONNX 의미 검색 폴백 (검색 모듈을 불러올 수 없습니다.)"
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
        else:
            mod, config, borrowed = prepared
        if not (config.model_path and config.tokenizer_path):
            return {}, None
        _check_cancelled(cancelled)
        with closing(mod.open_current_index(workspace_root)) as conn:
            _check_cancelled(cancelled)
            session = nullcontext(borrowed) if borrowed is not None else closing(mod.provider_from_config(config))
            with session as provider, _semantic_snapshot(conn):
                results = semantic_batch(conn, list(unique), provider, max(limit, 12), mod,
                                         scope=scope, cancelled=cancelled)
                _check_cancelled(cancelled)
                provider.verify_artifacts(before_use=True)
        _check_cancelled(cancelled)
        return results, None
    except _BatchCancelled:
        return {}, None
    except Exception:
        # Provider errors may contain absolute paths, source text or model details.
        return {}, "ONNX 의미 검색 폴백 (위키 후보를 일괄 준비하지 못했습니다.)"
