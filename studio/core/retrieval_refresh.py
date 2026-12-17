"""Refresh the local lexical index and the configured embedding cohort and atomically update any opted-in passage index."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from studio.core.model_preferences import disabled
from studio.core.retrieval import WikiBootstrapBinding
from studio.core.passage_index import INDEX, build_passages
from studio.core.extra_index import refresh_extra, overflow_enabled


def refresh_wiki_retrieval_index(
    workspace_root: Path,
    *,
    passages: bool | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    background: bool = False,
) -> dict[str, Any]:
    """A missing optional model must not undo an otherwise successful wiki ingest."""
    root = Path(workspace_root).resolve()
    raw_refresh = WikiBootstrapBinding.refresh_raw_fts_index(root)
    raw_details = {"rawIndexRefresh": raw_refresh} if raw_refresh["status"] != "skipped" else {}
    schema = root / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
    try:
        if schema.is_symlink() or not schema.is_file():
            return {"status": "skipped", "reason": "sqlite_not_configured", **raw_details}
        mod = WikiBootstrapBinding._load_module(root)
        if mod is None:
            return {"status": "error", "error": "retrieval_binding_unavailable", **raw_details}
        args = argparse.Namespace(chunk_threshold=mod.indexer.DEFAULT_CHUNK_THRESHOLD)
        if disabled(root):
            pages, chunks, _ = mod.indexer.rebuild(root, args.chunk_threshold)
            return {"status": "refreshed", "pages": pages, "chunks": chunks,
                    "dbPath": "state/wiki_index.sqlite", "semanticStatus": "disabled",
                    "semanticReason": "embeddings_disabled", "embedded": 0, "reused": 0, "dimensions": 0,
                    **raw_details}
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
            return {"status": "error", "error": "index_not_current", **raw_details}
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
            options = {"on_progress": extra_cb} if extra_cb is not None else {}
            if background:
                options["background"] = True
            extra = refresh_extra(root, overflow=passages, **options)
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
            **raw_details,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc), **raw_details}
