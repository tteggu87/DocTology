"""Read-only ONNX candidate preparation for offline tuning."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

from studio.core.model_preferences import disabled
from studio.core.retrieval import WikiBootstrapBinding
from studio.core.vector_search import semantic_batch


def prepare_semantic(root: Path, queries: list[str], limit: int) -> dict[str, list[dict]]:
    """Return exactly the binding's candidates per unique query, or fail the run."""
    if disabled(root):
        raise ValueError("Studio embeddings are disabled")
    mod = WikiBootstrapBinding._load_module(root)
    if mod is None:
        raise ValueError("ONNX retrieval binding unavailable")
    try:
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        with (closing(mod.open_discovery_index(root)) as conn,
              closing(mod.provider_from_config(config)) as provider):
            conn.execute("BEGIN")
            health = mod.lightweight_health(root, conn)
            if health["state"] != "ready" or (health["semantic_lane"] != "ready" and mod.count_semantic_chunks(conn)):
                reasons = health["stale_reasons"] + health["semantic_reasons"]
                raise ValueError(", ".join(reasons) or "no semantic vectors")
            results = semantic_batch(conn, queries, provider, max(limit * 2, 12), mod)
            provider.verify_artifacts(before_use=True)
            return results
    except Exception as exc:
        raise ValueError(f"ONNX evaluation unavailable: {exc}") from exc
