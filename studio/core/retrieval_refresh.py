"""Refresh the local lexical index and the configured embedding cohort and atomically update any opted-in passage index."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3
from typing import Any, Callable

from studio.core import extra_index, search_profiles
from studio.core.model_preferences import disabled
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.retrieval_lock import preflight_write_lock
from studio.core.passage_index import INDEX, _invalid_cache, build_passages, passage_status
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


class _IngestResources(ExitStack):
    """Share a checked provider only through inspection and batch inference."""
    prepared: tuple[Any, Any, Any] | None = None
    primary_needed = False
    extra_needed = False


def _schema_ready(root):
    # Share the explicit rebuild's path checks, but never initialize a schema.
    from studio.core.onnx_config import _check_index_paths
    try:
        return _check_index_paths(root).is_file()
    except (OSError, ValueError):
        return False


def _preflight_config(root, checks):
    if disabled(root):
        return None, None, "embeddings_disabled"
    mod = WikiBootstrapBinding._load_module(root)
    if not mod:
        return None, None, "skill_binding_missing"
    config = mod.resolve_onnx_config(root, argparse.Namespace())
    if not (config.model_path and config.tokenizer_path):
        return None, None, "onnx_not_configured"
    checks.update(onnxConfigured=True, sqliteSchemaPresent=_schema_ready(root),
                  modelPresent=Path(config.model_path).is_file() and Path(config.tokenizer_path).is_file(),
                  packagesReady=WikiBootstrapBinding._probe_packages()["allReady"])
    if not checks["modelPresent"] or not checks["packagesReady"]:
        return mod, config, "onnx_runtime_or_model_missing"
    return mod, config, None


def inspect_ingest_wiki_retrieval(
    workspace_root: Path, *, resources: _IngestResources | None = None, passages: bool | None = None,
) -> dict[str, Any]:
    """Check wiki coverage only. A caller may reuse the lazy provider for its batch."""
    if resources is None:
        with _IngestResources() as owned:
            return inspect_ingest_wiki_retrieval(workspace_root, resources=owned, passages=passages)

    resources.primary_needed = resources.extra_needed = False
    inventory = {}
    indexed = set()
    checks = dict(onnxConfigured=False, modelPresent=False, packagesReady=False, sqliteSchemaPresent=False)

    def summary(status, reason):
        eligible = len(indexed)
        for rel in inventory.keys() - indexed:
            try:
                if extra_index._read(engine, rel, inventory[rel]) is None:
                    continue
            except (ValueError, OSError):
                continue
            eligible += 1
            if status == "ready" or reason == "wiki_extension_stale":
                if extra_index._canonical(rel, mod):
                    resources.primary_needed = True
                else:
                    resources.extra_needed = True
        if status == "ready" and eligible > len(indexed):
            status, reason = ("partial" if indexed else "missing"), "wiki_vectors_missing"
        if inventory and not eligible:
            status, reason = "empty", "no_eligible_wiki"
        if reason == "wiki_inspection_failed":
            resources.primary_needed = resources.extra_needed = False
        return dict(status=status, reason=reason, onnxReady=bool(indexed),
                    refreshNeeded=resources.primary_needed or resources.extra_needed,
                    wikiEligible=eligible, wikiIndexed=len(indexed), **checks)

    try:
        root = Path(workspace_root).resolve()
        mod, config, reason = _preflight_config(root, checks)
        if mod is None:
            status = {"embeddings_disabled": "disabled", "onnx_not_configured": "unconfigured"}
            return summary(status.get(reason, "unavailable"), reason)
        engine = UnifiedRetrieval(root)
        inventory = {p: f for p, f in engine.inventory().items()
                     if p.startswith("wiki/") and extra_index._eligible(p)}
        if not inventory:
            return summary("empty", "no_eligible_wiki")
        if reason:
            return summary("unavailable", reason)
        path = root / "state" / "wiki_index.sqlite"
        if not checks["sqliteSchemaPresent"]:
            if not path.is_file():
                return summary("missing", "wiki_index_missing")
            return summary("unavailable", "sqlite_not_configured")
        # The bootstrap refresher replaces SQLite before constructing its provider.
        # Verify the configured artifacts even for a missing or stale database.
        try:
            provider = resources.enter_context(closing(mod.provider_from_config(config)))
            identity = provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity
        except Exception:
            return summary("unavailable", "onnx_provider_unavailable")
        resources.primary_needed = True
        if not engine._is_safe_regular_file(path, max_bytes=None):
            return summary("missing", "wiki_index_missing")
        try:
            with closing(mod.open_index(root)) as conn:
                conn.execute("PRAGMA busy_timeout=0")
                health = mod.lightweight_health(root, conn)
                if health["state"] != "ready":
                    return summary("stale", "wiki_index_stale")
                if health["semantic_lane"] != "ready" and mod.count_semantic_chunks(conn):
                    return summary("unavailable", "wiki_vectors_unavailable")
                rows = conn.execute("""
                    SELECT DISTINCT p.path, e.dimensions FROM pages p JOIN documents d ON p.id=d.page_id
                    JOIN chunks c ON c.document_id=d.id JOIN chunk_embeddings e ON e.chunk_id=c.id
                    WHERE e.model_identity=? AND e.tokenizer_identity=? AND e.preprocessing_identity=?
                    AND e.chunk_hash=c.content_hash""", identity).fetchall()
                if health["semantic_vectors"] and not rows:
                    return summary("stale", "onnx_vector_identity_mismatch")
                resources.primary_needed = False
                stale = passage_status(conn, provider)["state"] == "stale"
        except (mod.IndexStateError, sqlite3.DatabaseError) as exc:
            cause = exc.__cause__ or exc
            if isinstance(cause, (OSError, sqlite3.Error)) and not _invalid_cache(cause):
                return summary("unavailable", "wiki_inspection_failed")
            return summary("unavailable", "wiki_index_invalid")
        extra, extra_stale = extra_index.indexed_extra_wiki(
            engine, inventory, provider, overflow=passages, dimensions=rows[0][1] if rows else None)
        resources.extra_needed = extra_stale
        indexed = ({row[0] for row in rows} | extra) & inventory.keys()
        resources.prepared = mod, config, provider
        if stale or extra_stale:
            return summary("partial" if indexed else "stale", "wiki_extension_stale")
        return summary("ready", "index_current")
    except Exception:
        return summary("unavailable", "wiki_inspection_failed")


def _wiki_plan(root, passages):
    with _IngestResources() as resources:
        check = inspect_ingest_wiki_retrieval(root, resources=resources, passages=passages)
        if not check["wikiEligible"] or not check["refreshNeeded"]:
            return False, False, "already_current" if check["status"] == "ready" else check["reason"]
        return resources.primary_needed, resources.extra_needed, None


def refresh_wiki_only_retrieval_index(
    workspace_root: Path, *, passages: bool | None = None,
    cancelled: Callable[[], bool] | None = None, lock_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Repair the prepared wiki lanes before drafting. Never opt in or approve a profile."""
    stopped = cancelled or (lambda: False)
    if stopped():
        return {"status": "cancelled", "reason": "cancelled"}
    root = Path(workspace_root).resolve()
    if not _schema_ready(root):
        return {"status": "skipped", "reason": "sqlite_not_configured"}
    result = dict(primaryRefreshed=False, extraRefreshed=False, profileFallback=False)

    def finish(status, reason):
        if stopped():
            status = reason = "cancelled"
        return dict(result, status=status, reason=reason)

    try:
        # Even creating an absent lock file would be a write on an unconfigured
        # or current workspace. Check again under the lease before committing.
        if (root / "state/retrieval.lock").exists():
            _, _, reason = _preflight_config(root, {})
        else:
            _, _, reason = _wiki_plan(root, passages)
        if reason:
            return finish("skipped", reason)
        with preflight_write_lock(root, lock_timeout_s, stopped) as busy:
            if busy:
                return finish("cancelled" if busy == "cancelled" else "skipped", busy)
            if stopped():
                return finish("cancelled", "cancelled")
            primary, extra, reason = _wiki_plan(root, passages)
            if reason:
                return finish("skipped", reason)
            before = search_profiles.load_profile(root)
            try:
                status, reason = _refresh_wiki_locked(root, primary, extra, passages, stopped, result)
            finally:
                after = search_profiles.load_profile(root)
                if before.get("source") == "validated" and before["id"] != after["id"]:
                    result.update(profileFallback=True, profileBefore=before["id"], profileAfter=after["id"])
            return finish(status, reason)
    except Exception:
        return finish("error", "refresh_failed")


def _refresh_wiki_locked(root, primary, extra, passages, stopped, result):
    if stopped():
        return "cancelled", "cancelled"
    overflow = overflow_enabled(root, strict=True) if passages is None else passages
    warning = None
    if primary:
        mod = WikiBootstrapBinding._load_module(root)
        # The vault indexer follows file links. Never let a wiki alias pull in raw data.
        engine = UnifiedRetrieval(root)
        for path in mod.indexer.wiki_page_paths(root):
            if stopped():
                return "cancelled", "cancelled"
            if not engine._is_safe_regular_file(path, max_bytes=None):
                return "skipped", "unsafe_wiki_path"
        args = argparse.Namespace(chunk_threshold=mod.indexer.DEFAULT_CHUNK_THRESHOLD)
        # refresh_retrieval is a blocking lock wrapper around this implementation.
        # We already own the very same retrieval.lock through the bounded lease.
        info = mod._refresh_retrieval(root, args, None)
        result["primaryRefreshed"] = bool(info["retrieval_ready"])
        if stopped():
            return "cancelled", "cancelled"
        if not info["retrieval_ready"]:
            return "error", "index_not_current"
        if info["semantic_status"] != "ready":
            with closing(mod.open_index(root)) as conn:
                if mod.count_semantic_chunks(conn):
                    return "partial", "wiki_vectors_unavailable"
        elif overflow:
            try:
                build_passages(root)
            except Exception:
                warning = "passages_failed"
        if stopped():
            return "cancelled", "cancelled"
        # A stale primary obscures the secondary manifest during initial inspection.
        # Compare again with the new dimensions, including deleted supplemental pages.
        still_stale, extra, reason = _wiki_plan(root, overflow)
        if still_stale or reason not in (None, "already_current", "wiki_extension_stale"):
            return "partial", reason or "index_not_current"
    if stopped():
        return "cancelled", "cancelled"
    if extra:
        try:
            info = refresh_extra(root, overflow=overflow, wiki_only=True)
            result["extraRefreshed"] = info["status"] == "ready"
        except Exception:
            return ("partial" if result["primaryRefreshed"] else "error"), "extra_failed"
        if info["status"] not in {"ready", "empty"}:
            return "partial", "extra_failed"
    return ("partial", warning) if warning else ("refreshed", None)
