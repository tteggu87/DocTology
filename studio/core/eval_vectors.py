"""Read-only ONNX candidate preparation for offline tuning."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from studio.core.retrieval import WikiBootstrapBinding


class _Rows:
    """The two cursor operations used by the bootstrap semantic scorer."""

    def __init__(self, rows: list[sqlite3.Row]):
        self.rows = rows

    def fetchall(self) -> list[sqlite3.Row]:
        return self.rows

    def fetchone(self) -> sqlite3.Row | None:
        return self.rows[0] if self.rows else None


class _SemanticReads:
    """Keep the cohort and chunk count for one evaluation only.

    The bootstrap scorer owns the SQL, vector checks, scoring and tie breaks.
    Only its two parameterized reads are shared between questions.
    """

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.cache: dict[tuple[str, tuple], _Rows] = {}

    def execute(self, sql: str, parameters: tuple = ()) -> _Rows:
        key = sql, parameters
        if key not in self.cache:
            self.cache[key] = _Rows(self.connection.execute(sql, parameters).fetchall())
        return self.cache[key]


def prepare_semantic(root: Path, queries: list[str], limit: int) -> dict[str, list[dict]]:
    """Return exactly the binding's candidates per unique query, or fail the run."""
    mod = WikiBootstrapBinding._load_module(root)
    if mod is None:
        raise ValueError("ONNX retrieval binding unavailable")
    try:
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        with (closing(mod.open_discovery_index(root)) as conn,
              closing(mod.provider_from_config(config)) as provider):
            conn.execute("BEGIN")
            health = mod.lightweight_health(root, conn)
            if health["state"] != "ready" or health["semantic_lane"] != "ready":
                reasons = health["stale_reasons"] + health["semantic_reasons"]
                raise ValueError(", ".join(reasons) or "no semantic vectors")
            reads = _SemanticReads(conn)
            results = {}
            # Singleton inference preserves the exact query prefix, padding and
            # floating-point results of a live call even for batch-sensitive graphs.
            for query in dict.fromkeys(queries):
                results[query] = mod.semantic_rows(
                    reads, mod.query_embedding(provider, query),
                    provider.model_identity, provider.tokenizer_identity,
                    max(limit * 2, 12), provider.preprocessing_identity,
                )
            provider.verify_artifacts(before_use=True)
            return results
    except Exception as exc:
        raise ValueError(f"ONNX evaluation unavailable: {exc}") from exc
