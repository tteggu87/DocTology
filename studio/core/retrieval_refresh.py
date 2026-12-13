"""Refresh the local lexical index and the configured embedding cohort in one writer lease."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from studio.core.retrieval import WikiBootstrapBinding


def refresh_wiki_retrieval_index(workspace_root: Path) -> dict[str, Any]:
    """A missing optional model must not undo an otherwise successful wiki ingest."""
    root = Path(workspace_root).resolve()
    schema = root / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
    try:
        if schema.is_symlink() or not schema.is_file():
            return {"status": "skipped", "reason": "sqlite_not_configured"}
        mod = WikiBootstrapBinding._load_module(root)
        if mod is None:
            return {"status": "error", "error": "retrieval_binding_unavailable"}
        args = argparse.Namespace(chunk_threshold=mod.indexer.DEFAULT_CHUNK_THRESHOLD)
        info = mod.refresh_retrieval(root, args)
        if not info["retrieval_ready"]:
            return {"status": "error", "error": "index_not_current"}
        return {
            "status": "refreshed",
            "pages": info["pages"],
            "chunks": info["chunks"],
            "dbPath": "state/wiki_index.sqlite",
            "semanticStatus": info["semantic_status"],
            "semanticReason": info.get("semantic_reason"),
            "embedded": info["embedded_chunks"],
            "reused": info["reused_chunks"],
            "dimensions": info["dimensions"],
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
