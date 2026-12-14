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
from studio.core.retrieval_lock import WriterBusy, preflight_publish_lock, preflight_write_lock
from studio.core.passage_index import INDEX, _invalid_cache, build_passages, passage_status
from studio.core.extra_index import refresh_extra, overflow_enabled


def refresh_wiki_retrieval_index(
    workspace_root: Path,
    *,
    passages: bool | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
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
        planned_passages = overflow_enabled(root) if passages is None else passages
        stage_total = 3 if planned_passages else 2

        def report(stage: str, stage_index: int, label: str, completed: int, total: int | None,
                   *, embedded: int | None = None, reused: int | None = None) -> None:
            if on_progress is None:
                return
            payload: dict[str, Any] = {
                "stage": stage, "stageIndex": stage_index, "stageTotal": stage_total,
                "label": label, "completed": completed, "total": total,
            }
            if embedded is not None:
                payload["embedded"] = embedded
            if reused is not None:
                payload["reused"] = reused
            on_progress(payload)

        if on_progress is not None:
            report("primary", 1, "기본 위키 벡터 생성 중", 0, None)
            primary_state = {"done": 0, "total": None}

            def tracked_provider_factory(config):
                provider = mod.provider_from_config(config)
                orig_embed = getattr(provider, "embed_documents", None)
                if callable(orig_embed):
                    def wrapped_embed(texts):
                        if primary_state["total"] is None:
                            try:
                                with closing(mod.open_index(root)) as conn:
                                    primary_state["total"] = int(mod.count_semantic_chunks(conn))
                            except Exception:
                                primary_state["total"] = None
                        vectors = orig_embed(texts)
                        primary_state["done"] += len(texts)
                        total = primary_state["total"]
                        done = min(primary_state["done"], total) if total else primary_state["done"]
                        report("primary", 1, "기본 위키 벡터 생성 중", done, total, embedded=done)
                        return vectors
                    provider.embed_documents = wrapped_embed
                return provider

            info = mod.refresh_retrieval(root, args, provider_factory=tracked_provider_factory)
        else:
            info = mod.refresh_retrieval(root, args)
        if not info["retrieval_ready"]:
            return {"status": "error", "error": "index_not_current"}
        primary_done = int(info.get("embedded_chunks", 0)) + int(info.get("reused_chunks", 0))
        report("primary", 1, "기본 위키 벡터 생성 완료", primary_done, max(primary_done, int(info.get("chunks", 0))),
               embedded=int(info.get("embedded_chunks", 0)), reused=int(info.get("reused_chunks", 0)))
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
                    report("passages", 2, "긴 문서 추가 구간 벡터 생성 중", 0, None)
                    passage_cb = (
                        (lambda **kw: report("passages", 2, "긴 문서 추가 구간 벡터 생성 중",
                                             kw["completed"], kw["total"],
                                             embedded=kw.get("embedded"), reused=kw.get("reused")))
                        if on_progress is not None else None
                    )
                    passage_info = build_passages(root, on_progress=passage_cb) if passage_cb is not None else build_passages(root)
                except Exception as exc:
                    # The primary index is already complete. Do not discard it.
                    passage_info = {"error": str(exc)}
            extra_stage = 3 if planned_passages else 2
            report("extra", extra_stage, "원문·추가 위키 벡터 생성 중", 0, None)
            extra_cb = (
                (lambda **kw: report("extra", extra_stage, "원문·추가 위키 벡터 생성 중",
                                     kw["completed"], kw["total"],
                                     embedded=kw.get("embedded"), reused=kw.get("reused")))
                if on_progress is not None else None
            )
            extra = refresh_extra(root, overflow=passages, on_progress=extra_cb) if extra_cb is not None else refresh_extra(root, overflow=passages)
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
    passages_needed: bool = False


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

    resources.prepared = None
    resources.primary_needed = resources.extra_needed = resources.passages_needed = False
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
            resources.primary_needed = resources.extra_needed = resources.passages_needed = False
        return dict(status=status, reason=reason, onnxReady=bool(indexed),
                    refreshNeeded=resources.primary_needed or resources.extra_needed or resources.passages_needed,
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
        resources.prepared = mod, config, provider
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
                # A stale passage file itself indicates opt-in unless explicitly disabled.
                resources.passages_needed = (passages is not False and bool(rows)
                                             and passage_status(conn, provider)["state"] == "stale")
        except (mod.IndexStateError, sqlite3.DatabaseError) as exc:
            cause = exc.__cause__ or exc
            if isinstance(cause, (OSError, sqlite3.Error)) and not _invalid_cache(cause):
                return summary("unavailable", "wiki_inspection_failed")
            return summary("unavailable", "wiki_index_invalid")
        indexed = {row[0] for row in rows} & inventory.keys()
        try:
            extra, extra_stale = extra_index.indexed_extra_wiki(
                engine, inventory, provider, overflow=passages, dimensions=rows[0][1] if rows else None)
        except extra_index.ExtraReindexRequired:
            return summary("partial" if indexed else "unavailable", "extra_full_reindex_required")
        resources.extra_needed = extra_stale
        indexed.update(extra)
        if resources.passages_needed or extra_stale:
            return summary("partial" if indexed else "stale", "wiki_extension_stale")
        return summary("ready", "index_current")
    except Exception:
        return summary("unavailable", "wiki_inspection_failed")


def _wiki_plan(root, passages, resources):
    """Populate the repair flags and return a reason to skip, if any."""
    check = inspect_ingest_wiki_retrieval(root, resources=resources, passages=passages)
    if not check["wikiEligible"] or not check["refreshNeeded"]:
        return "already_current" if check["status"] == "ready" else check["reason"]
    return None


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
            with _IngestResources() as probe:
                reason = _wiki_plan(root, passages, probe)
        if reason:
            return finish("skipped", reason)
        with preflight_write_lock(root, lock_timeout_s, stopped) as busy, _IngestResources() as plan:
            if busy:
                return finish("cancelled" if busy == "cancelled" else "skipped", busy)
            if stopped():
                return finish("cancelled", "cancelled")
            reason = _wiki_plan(root, passages, plan)
            if reason:
                return finish("skipped", reason)
            before = search_profiles.load_profile(root)
            try:
                status, reason = _refresh_wiki_locked(root, plan, passages, stopped, result)
            except WriterBusy:
                status = "partial" if result["primaryRefreshed"] else "skipped"
                reason = "writer_lock_contended"
            finally:
                after = search_profiles.load_profile(root)
                if before.get("source") == "validated" and before["id"] != after["id"]:
                    result.update(profileFallback=True, profileBefore=before["id"], profileAfter=after["id"])
            return finish(status, reason)
    except Exception:
        return finish("error", "refresh_failed")


def _refresh_primary(root, plan, overflow, stopped, result):
    mod, _, provider = plan.prepared
    try:
        # Identities alone do not parse the tokenizer or create the CPU session.
        provider._load()
    except Exception:
        return "error", "onnx_load_failed"

    # The bootstrap wrapper publishes lexical SQLite before embedding. Split its
    # two steps so the document writer is excluded only through lexical publication.
    with preflight_publish_lock(root):
        engine = UnifiedRetrieval(root)
        for path in mod.indexer.wiki_page_paths(root):
            if stopped():
                return "cancelled", "cancelled"
            if not engine._is_safe_regular_file(path, max_bytes=None, wiki_only=True):
                return "skipped", "unsafe_wiki_path"
        if stopped():
            return "cancelled", "cancelled"
        mod.indexer.rebuild_locked(root, mod.indexer.DEFAULT_CHUNK_THRESHOLD)
        result["primaryRefreshed"] = True

    with closing(mod.open_writable_index(root)) as conn:
        mod.metadata(conn)
        try:
            mod.persist_embeddings(conn, provider, provider.model_identity, provider.tokenizer_identity,
                                   provider.preprocessing_identity)
        except mod.SemanticLaneUnavailable:
            return "partial", "wiki_vectors_unavailable"
        health = mod.lightweight_health(root, conn)
        if health["state"] != "ready":
            return "error", "index_not_current"
        if health["semantic_lane"] != "ready" and mod.count_semantic_chunks(conn):
            return "partial", "wiki_vectors_unavailable"
        plan.passages_needed = overflow and health["semantic_lane"] == "ready"
    return None


def _refresh_wiki_locked(root, plan, passages, stopped, result):
    if stopped():
        return "cancelled", "cancelled"
    overflow = overflow_enabled(root, strict=True) if passages is None else passages
    warning = None
    if plan.primary_needed:
        failure = _refresh_primary(root, plan, overflow, stopped, result)
        plan.close()
        if failure:
            return failure
    if stopped():
        return "cancelled", "cancelled"
    if plan.passages_needed:
        try:
            build_passages(root)
        except WriterBusy:
            raise
        except Exception:
            warning = "passages_failed"
    if stopped():
        return "cancelled", "cancelled"
    if result["primaryRefreshed"]:
        # A stale primary obscures the secondary manifest during initial inspection.
        # Compare again with the new dimensions, including deleted supplemental pages.
        reason = _wiki_plan(root, overflow, plan)
        if plan.primary_needed or reason not in (None, "already_current", "wiki_extension_stale"):
            return "partial", reason or "index_not_current"
    if stopped():
        return "cancelled", "cancelled"
    if plan.extra_needed:
        try:
            info = refresh_extra(root, overflow=overflow, wiki_only=True)
            result["extraRefreshed"] = info["status"] == "ready"
        except WriterBusy:
            raise
        except Exception:
            return ("partial" if result["primaryRefreshed"] else "error"), "extra_failed"
        if info["status"] not in {"ready", "empty"}:
            return "partial", "extra_failed"
    return ("partial", warning) if warning else ("refreshed", None)
