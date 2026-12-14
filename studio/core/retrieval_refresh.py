"""Refresh the local lexical index and the configured embedding cohort and atomically update any opted-in passage index."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
from typing import Any

from studio.core.model_preferences import disabled
from studio.core.retrieval import WikiBootstrapBinding
from studio.core.passage_index import INDEX, build_passages
from studio.core.extra_index import refresh_extra, overflow_enabled


def refresh_wiki_retrieval_index(workspace_root: Path, *, passages: bool | None = None) -> dict[str, Any]:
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
        if disabled(root):
            pages, chunks, _ = mod.indexer.rebuild(root, args.chunk_threshold)
            return {"status": "refreshed", "pages": pages, "chunks": chunks,
                    "dbPath": "state/wiki_index.sqlite", "semanticStatus": "disabled",
                    "semanticReason": "embeddings_disabled", "embedded": 0, "reused": 0, "dimensions": 0}
        info = mod.refresh_retrieval(root, args)
        if not info["retrieval_ready"]:
            return {"status": "error", "error": "index_not_current"}
        extension = root / "state" / INDEX
        passage_info = None
        extra = None
        empty = not info["chunks"]
        if not empty and info["semantic_status"] != "ready":
            with closing(mod.open_index(root)) as conn:
                empty = not mod.count_semantic_chunks(conn)
        if info["semantic_status"] == "ready" or empty:
            if passages is None:
                passages = overflow_enabled(root)
            if not passages and (extension.exists() or extension.is_symlink()):
                with mod.indexer.sqlite_write_lock(root):
                    if extension.is_symlink() or extension.parent.is_symlink():
                        raise ValueError("Unsafe passage index")
                    extension.unlink(missing_ok=True)
            elif passages and not empty:
                try:
                    passage_info = build_passages(root)
                except Exception as exc:
                    # The primary index is already complete. Do not discard it.
                    passage_info = {"error": str(exc)}
            extra = refresh_extra(root, overflow=passages)
            if empty and extra.get("documents"):
                info.update(semantic_status="ready", semantic_reason=None, dimensions=extra["dimensions"])
            elif empty and extra.get("documents") == 0 and info["semantic_status"] == "pending":
                info.update(semantic_status="empty", semantic_reason="no_indexable_documents")
        return {
            "status": "refreshed",
            "extra": extra,
            "passages": passage_info,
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
