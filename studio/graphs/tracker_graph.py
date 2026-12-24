"""TrackerSyncGraph: native LangGraph StateGraph with Send parallel fan-out for Weekly Tracker sync."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import math
import operator
from pathlib import Path
import queue
import threading
import time
from typing import Annotated, Any, Callable, TypedDict
import uuid

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from studio.core.llm import LLMCancelledError, LLMClient, merge_usage_summary
from studio.core.store import StudioStore
from studio.core.tracker_projection import (
    cluster_tracker_observations,
    normalize_tracker_department,
    resolve_tracker_pairs,
    tracker_title_vectors,
)
from studio.core.tracker_risks import invalidate_tracker_alibis

_MIN_PARALLELISM = 1
_MAX_PARALLELISM = 8


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


class _TrackerLGState(TypedDict, total=False):
    run_id: str
    workspace: str
    date_from: str
    date_to: str
    force_reprocess: bool
    source_path: str
    parallelism: int
    reasoning_effort: str
    batch_size: int
    revision: int
    projection_dirty: bool
    total: int
    skipped_sources: list[str]
    empty_skipped: int
    batch_count: int
    batches: list[dict[str, Any]]
    # Fan-out accumulator (reduced across Send branches)
    batch_outcomes: Annotated[list[dict[str, Any]], operator.add]
    completed: int
    quarantined_count: int
    failures: list[dict[str, str]]
    cancelled: bool
    llm_usage: dict[str, Any]
    stage_timings: dict[str, int]
    embed_stats: dict[str, int]
    pair_count: int
    linked_pairs: int
    item_count: int


class TrackerSyncGraph:
    """Native LangGraph 6-stage DAG for fast, observable Weekly Tracker synchronization.

    Stages:
      1. scan_and_batch   — discover Outlook reports, SHA-256 skip, 0-LLM empty skip, micro-batching
      2. extract_batch    — parallel LangGraph Send fan-out with worker slots + micro-batch LLM extraction
      3. verify_and_store — aggregate evidence verification, quarantine counts, and ledger persistence
      4. embed_and_cluster — SQLite-cached ONNX title embeddings + local clustering
      5. tie_break_links  — batched LLM tie-break for borderline similarity pairs
      6. project_radar    — persist tie-breaks, reproject tracker items, invalidate alibi cache
    """

    def __init__(
        self,
        root: str | Path,
        store: StudioStore,
        llm: LLMClient | None,
        *,
        parallelism: int = 4,
    ) -> None:
        self.root = Path(root).resolve(strict=True)
        self.workspace = str(self.root)
        self.store = store
        self.llm = llm
        self.parallelism = max(_MIN_PARALLELISM, min(_MAX_PARALLELISM, int(parallelism)))

    def run(
        self,
        *,
        date_from: str = "",
        date_to: str = "",
        force_reprocess: bool = False,
        source_path: str = "",
        parallelism: int | None = None,
        reasoning_effort: str = "",
        batch_size: int | None = None,
        run_id: str = "",
        cancel_check: Callable[[], bool] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        from studio.core.weekly_tracker import (
            _BATCH_MAX_REPORTS,
            _build_extraction_batches,
            _configured,
            _date_bounds,
            _extract_batch,
            _is_empty_report_body,
            _preprocess_report,
            _read_report,
            _reports,
        )

        start_day, end_day = _date_bounds(date_from, date_to)
        eff_parallelism = max(
            _MIN_PARALLELISM,
            min(_MAX_PARALLELISM, self.parallelism if parallelism is None else int(parallelism)),
        )
        eff_batch_size = max(1, min(8, _BATCH_MAX_REPORTS if batch_size is None else int(batch_size)))
        rid = run_id or f"tracker_{uuid.uuid4().hex[:12]}"
        cache_key = "studio-weekly-tracker-extraction:" + hashlib.sha256(self.workspace.encode()).hexdigest()[:32]

        stopping = threading.Event()
        state_lock = threading.Lock()
        commit_lock = threading.Lock()
        progress_counters = {"completed": 0, "failed": 0, "quarantined": 0, "total": 0}
        usage_acc: dict[str, Any] = {}
        stage_timings: dict[str, int] = {}
        slot_pool: queue.Queue[int] = queue.Queue()
        for slot in range(1, eff_parallelism + 1):
            slot_pool.put(slot)

        # Runtime-only objects kept out of LangGraph state (non-serializable or large)
        runtime: dict[str, Any] = {
            "previous": {},
            "config": {},
            "aliases": {},
            "revision": 0,
            "prefetched": {},
            "vectors": {},
            "pairs": [],
            "picked": {},
            "proj_revision": 0,
            "conflict_error": None,
        }

        def is_cancelled() -> bool:
            if stopping.is_set():
                return True
            if cancel_check and cancel_check():
                stopping.set()
                return True
            return False

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            if on_event is None:
                return
            try:
                on_event(event_type, {"runId": rid, **payload})
            except Exception:
                pass

        def emit_progress(payload: dict[str, Any]) -> None:
            if on_progress is None:
                return
            on_progress(payload)

        def record_usage(delta: dict[str, Any]) -> None:
            if not delta:
                return
            with state_lock:
                usage_acc.update(merge_usage_summary(usage_acc, {
                    "prompt_tokens": delta.get("promptTokens", 0),
                    "completion_tokens": delta.get("completionTokens", 0),
                    "total_tokens": delta.get("totalTokens", 0),
                    "prompt_tokens_details": {"cached_tokens": delta.get("cachedTokens", 0)},
                }))

        def persist_source(source: dict[str, Any], observations: list[dict[str, Any]] | None, metadata: dict[str, Any]) -> None:
            path = source["source_path"]
            ok = self.store.replace_tracker_source(
                self.workspace,
                {**source, **metadata},
                observations,
                expected_source=runtime["previous"].get(path),
                expected_revision=runtime["revision"],
                reproject=False,
            )
            if not ok:
                err = ValueError("Tracker data changed during synchronization. Retry synchronization.")
                with state_lock:
                    runtime["conflict_error"] = err
                stopping.set()
                raise err

        # ---- Node 1: scan_and_batch ----
        def scan_and_batch(state: _TrackerLGState) -> dict[str, Any]:
            t0 = time.monotonic()
            emit("node_start", {
                "node": "scan_and_batch",
                "parallelism": eff_parallelism,
            })
            snapshot = self.store.tracker_snapshot(self.workspace)
            config = snapshot["config"]
            revision = snapshot["sync_revision"]
            previous = {s["source_path"]: s for s in snapshot["sources"]}
            runtime["previous"] = previous
            runtime["config"] = config
            runtime["aliases"] = config["department_aliases"]
            runtime["revision"] = revision

            if source_path:
                if not _configured(config, source_path):
                    raise ValueError("Target source is outside the configured Outlook folders")
                report = _read_report(self.root, source_path, config)
                if report is None:
                    raise ValueError("Target source has no report date or does not match the subject filter")
                discovered = [report[0]]
            else:
                discovered = list(_reports(self.root, config, cancel_check=is_cancelled))

            pending: list[dict[str, Any]] = []
            skipped_sources: list[str] = []
            dept_updates: dict[str, tuple[str, str]] = {}
            for source in discovered:
                old = previous.get(source["source_path"]) or {}
                from datetime import date as _date
                day = _date.fromisoformat(source["report_date"])
                if old.get("excluded"):
                    skipped_sources.append(source["source_path"])
                    continue
                if not source_path and ((start_day and day < start_day) or (end_day and day > end_day)):
                    continue
                if source_path or force_reprocess or old.get("sha256") != source["sha256"]:
                    pending.append(source)
                else:
                    skipped_sources.append(source["source_path"])
                    if (
                        old.get("department") != source["department"]
                        or old.get("raw_department") != source["raw_department"]
                    ):
                        dept_updates[source["source_path"]] = (source["department"], source["raw_department"])

            if dept_updates and not is_cancelled():
                refreshed = self.store.refresh_tracker_source_departments(
                    self.workspace, dept_updates, reproject=True,
                )
                if refreshed["updatedSources"] > 0:
                    invalidate_tracker_alibis(self.store)
                    snapshot = self.store.tracker_snapshot(self.workspace)
                    revision = snapshot["sync_revision"]
                    previous = {s["source_path"]: s for s in snapshot["sources"]}
                    runtime["previous"] = previous
                    runtime["revision"] = revision

            pending.sort(key=lambda row: (row["received_at"], row["source_path"]))
            total = len(pending)
            progress_counters["total"] = total

            if is_cancelled():
                dt = _elapsed_ms(t0)
                stage_timings["scan_and_batch"] = dt
                emit("node_end", {
                    "node": "scan_and_batch",
                    "sourceCount": len(discovered),
                    "activeSourceCount": total,
                    "skippedSources": skipped_sources,
                    "durationMs": dt,
                    "status": "cancelled",
                })
                return {
                    "revision": revision,
                    "projection_dirty": bool(snapshot["projection_dirty"]),
                    "total": total,
                    "skipped_sources": skipped_sources,
                    "empty_skipped": 0,
                    "batch_count": 0,
                    "batches": [],
                    "cancelled": True,
                }

            # Prepare pending entries: separate 0-LLM empty reports & group duplicate sha256s
            llm_entries: list[dict[str, Any]] = []
            duplicate_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
            seen_sha: set[str] = set()
            empty_entries: list[dict[str, Any]] = []
            unit_cards: list[dict[str, Any]] = []

            prefetched_bytes = 0
            max_prefetched_bytes = 16 * 1024 * 1024
            for source in pending:
                path = source["source_path"]
                unit_cards.append({
                    "unitId": path,
                    "sourcePath": path,
                    "title": source.get("subject") or Path(path).stem,
                    "headingPath": source.get("department") or "",
                })
                sha = source["sha256"]
                if sha in seen_sha:
                    duplicate_map[sha].append(source)
                    continue
                seen_sha.add(sha)
                # Peek preprocessed body for 0-LLM empty report detection & char length
                try:
                    current = _read_report(self.root, path, config)
                except Exception:
                    current = None
                if current is not None and current[0] == source:
                    body, first_line, fields = _preprocess_report(current[1])
                    if not (source_path or force_reprocess) and _is_empty_report_body(body):
                        empty_entries.append(source)
                        continue
                    char_len = len(body)
                    raw_size = len(current[1].encode("utf-8"))
                    if prefetched_bytes + raw_size <= max_prefetched_bytes:
                        runtime["prefetched"][path] = current
                        prefetched_bytes += raw_size
                else:
                    char_len = 0
                llm_entries.append({
                    "source": source,
                    "char_len": char_len,
                })

            # Immediately persist 0-LLM empty reports so they count as completed without LLM calls
            empty_completed = 0
            empty_failures: list[dict[str, str]] = []
            for source in empty_entries:
                if is_cancelled():
                    break
                path = source["source_path"]
                dup_list = duplicate_map.pop(source["sha256"], [])
                for item_src in (source, *dup_list):
                    meta = {"skipped_count": 0, "warnings_json": "[]"}
                    try:
                        persist_source(item_src, [], meta)
                        with state_lock:
                            progress_counters["completed"] += 1
                            done_now = progress_counters["completed"]
                            fail_now = progress_counters["failed"]
                        empty_completed += 1
                        emit("unit_done", {
                            "unitId": item_src["source_path"],
                            "sourcePath": item_src["source_path"],
                            "title": item_src.get("subject") or Path(item_src["source_path"]).stem,
                            "headingPath": item_src.get("department") or "",
                            "action": "empty_skip",
                            "itemCount": 0,
                            "skippedCount": 0,
                            "durationMs": 0,
                        })
                        emit_progress({
                            "total": total,
                            "sourcePath": item_src["source_path"],
                            "completed": done_now,
                            "failed": fail_now,
                            "skippedCount": 0,
                            "emptySkipped": True,
                        })
                    except Exception as exc:
                        if runtime["conflict_error"] is not None:
                            raise
                        empty_failures.append({"sourcePath": item_src["source_path"], "error": str(exc)})
                        with state_lock:
                            progress_counters["failed"] += 1

            if batch_size is None:
                auto_batch = min(_BATCH_MAX_REPORTS, max(1, math.ceil(len(llm_entries) / eff_parallelism)))
            else:
                auto_batch = eff_batch_size
            raw_batches = _build_extraction_batches(llm_entries, max_reports=auto_batch)
            batches: list[dict[str, Any]] = []
            for idx, group in enumerate(raw_batches, 1):
                batch_sources = []
                for entry in group:
                    src = entry["source"]
                    batch_sources.append({
                        "source": src,
                        "duplicates": duplicate_map.pop(src["sha256"], []),
                    })
                batches.append({
                    "batch_id": f"batch_{idx}",
                    "items": batch_sources,
                })

            dt = _elapsed_ms(t0)
            stage_timings["scan_and_batch"] = dt
            emit("node_end", {
                "node": "scan_and_batch",
                "sourceCount": len(discovered),
                "activeSourceCount": total,
                "skippedSources": skipped_sources,
                "emptySkipped": empty_completed,
                "batchCount": len(batches),
                "unitCount": total,
                "units": unit_cards,
                "durationMs": dt,
            })

            return {
                "revision": revision,
                "projection_dirty": bool(snapshot["projection_dirty"]),
                "total": total,
                "skipped_sources": skipped_sources,
                "empty_skipped": empty_completed,
                "batch_count": len(batches),
                "batches": batches,
                "batch_outcomes": [{
                    "completed": empty_completed,
                    "quarantined": 0,
                    "failures": empty_failures,
                    "cancelled": is_cancelled(),
                }] if (empty_completed or empty_failures) else [],
                "cancelled": is_cancelled(),
            }

        # ---- Router: fan-out to extract_batch via LangGraph Send ----
        def route_after_scan(state: _TrackerLGState):
            if state.get("cancelled"):
                return "verify_and_store"
            batches = state.get("batches") or []
            if not batches:
                return "verify_and_store"
            return [
                Send("extract_batch", {
                    "batch": batch,
                    "total": state.get("total", 0),
                    "force_reprocess": bool(state.get("force_reprocess")),
                    "source_path": state.get("source_path", ""),
                    "reasoning_effort": state.get("reasoning_effort", ""),
                })
                for batch in batches
            ]

        # ---- Node 2: extract_batch (parallel LangGraph Send worker) ----
        def extract_batch(payload: dict[str, Any]) -> dict[str, Any]:
            batch = payload["batch"]
            total = payload.get("total", 0)
            force_re = bool(payload.get("force_reprocess"))
            single_path = payload.get("source_path", "")
            effort = payload.get("reasoning_effort", "")
            config = runtime["config"]
            aliases = runtime["aliases"]

            if is_cancelled():
                return {"batch_outcomes": [{"completed": 0, "quarantined": 0, "failures": [], "cancelled": True}]}

            slot = slot_pool.get()
            t0 = time.monotonic()
            completed_here = 0
            quarantined_here = 0
            failures_here: list[dict[str, str]] = []
            try:
                # 1. Read each primary source, serve from SQLite cache when eligible
                need_llm: list[tuple[dict[str, Any], str, list[dict[str, Any]]]] = []
                for entry in batch["items"]:
                    if is_cancelled():
                        break
                    source = entry["source"]
                    duplicates = entry["duplicates"]
                    path = source["source_path"]
                    emit("unit_started", {
                        "unitId": path,
                        "sourcePath": path,
                        "title": source.get("subject") or Path(path).stem,
                        "headingPath": source.get("department") or "",
                        "workerSlot": slot,
                        "batchId": batch["batch_id"],
                    })
                    try:
                        current = runtime["prefetched"].pop(path, None)
                        if current is None:
                            current = _read_report(self.root, path, config)
                        if not current or current[0] != source:
                            raise ValueError(f"Tracker source changed during discovery: {path}")
                        # Check SQLite extraction cache / shared sha256 observations
                        cached_result = None
                        if not (single_path or force_re):
                            cached_meta = self.store.tracker_cached_extraction(self.workspace, path, source["sha256"])
                            if cached_meta is not None:
                                cached_result = (None, cached_meta)
                            else:
                                shared_obs = self.store.tracker_cached_observations(self.workspace, source["sha256"])
                                if shared_obs is not None:
                                    obs_rows, meta_row = shared_obs
                                    if all(row["line_start"] > 0 for row in obs_rows):
                                        remapped = [
                                            {**row, "department": normalize_tracker_department(row["raw_department"], aliases)
                                             if row["raw_department"] else source["department"]}
                                            for row in obs_rows
                                        ]
                                        cached_result = (remapped, meta_row)
                        if cached_result is not None:
                            obs, meta = cached_result
                            with commit_lock:
                                if is_cancelled():
                                    break
                                persist_source(source, obs, meta)
                                completed_here += 1
                                quarantined_here += int(meta.get("skipped_count", 0))
                                with state_lock:
                                    progress_counters["completed"] += 1
                                    done_now = progress_counters["completed"]
                                    fail_now = progress_counters["failed"]
                                emit("unit_done", {
                                    "unitId": path,
                                    "sourcePath": path,
                                    "title": source.get("subject") or Path(path).stem,
                                    "headingPath": source.get("department") or "",
                                    "workerSlot": slot,
                                    "durationMs": _elapsed_ms(t0),
                                    "skippedCount": int(meta.get("skipped_count", 0)),
                                    "cached": True,
                                })
                                emit_progress({
                                    "total": total,
                                    "sourcePath": path,
                                    "completed": done_now,
                                    "failed": fail_now,
                                    "skippedCount": int(meta.get("skipped_count", 0)),
                                })
                                for dup in duplicates:
                                    if is_cancelled():
                                        break
                                    dup_obs = (
                                        [{**row, "department": normalize_tracker_department(row["raw_department"], aliases)
                                          if row["raw_department"] else dup["department"]} for row in obs]
                                        if obs is not None else None
                                    )
                                    persist_source(dup, dup_obs, meta)
                                    completed_here += 1
                                    with state_lock:
                                        progress_counters["completed"] += 1
                                        done_now = progress_counters["completed"]
                                    emit_progress({
                                        "total": total,
                                        "sourcePath": dup["source_path"],
                                        "completed": done_now,
                                        "failed": fail_now,
                                        "skippedCount": int(meta.get("skipped_count", 0)),
                                    })
                        else:
                            need_llm.append((source, current[1], duplicates))
                    except LLMCancelledError:
                        stopping.set()
                        break
                    except Exception as exc:
                        if runtime["conflict_error"] is not None:
                            raise
                        failures_here.append({"sourcePath": path, "error": str(exc)})
                        with state_lock:
                            progress_counters["failed"] += 1
                            done_now = progress_counters["completed"]
                            fail_now = progress_counters["failed"]
                        emit("unit_failed", {
                            "unitId": path,
                            "sourcePath": path,
                            "workerSlot": slot,
                            "error": str(exc),
                            "durationMs": _elapsed_ms(t0),
                        })
                        emit_progress({
                            "total": total,
                            "sourcePath": path,
                            "completed": done_now,
                            "failed": fail_now,
                            "error": str(exc),
                        })

                # 2. Run micro-batch LLM extraction for remaining sources in this batch
                if need_llm and not is_cancelled():
                    if self.llm is None:
                        for source, _, _ in need_llm:
                            err_msg = "Weekly Tracker extraction requires an LLM"
                            failures_here.append({"sourcePath": source["source_path"], "error": err_msg})
                            with state_lock:
                                progress_counters["failed"] += 1
                                done_now = progress_counters["completed"]
                                fail_now = progress_counters["failed"]
                            emit("unit_failed", {
                                "unitId": source["source_path"],
                                "sourcePath": source["source_path"],
                                "workerSlot": slot,
                                "error": err_msg,
                                "durationMs": _elapsed_ms(t0),
                            })
                            emit_progress({
                                "total": total,
                                "sourcePath": source["source_path"],
                                "completed": done_now,
                                "failed": fail_now,
                                "error": err_msg,
                            })
                    else:
                        batch_usage: dict[str, Any] = {}
                        t_llm = time.monotonic()
                        extracted_map = _extract_batch(
                            self.llm,
                            [(src, text) for src, text, _ in need_llm],
                            aliases,
                            cache_key,
                            is_cancelled,
                            reasoning_effort=effort,
                            usage_out=batch_usage,
                        )
                        record_usage(batch_usage)
                        dt_llm = _elapsed_ms(t_llm)
                        for source, _, duplicates in need_llm:
                            if is_cancelled():
                                break
                            path = source["source_path"]
                            outcome = extracted_map.get(path)
                            if outcome is None or outcome.get("error") is not None:
                                err_msg = (outcome or {}).get("error") or "Extraction failed"
                                failures_here.append({"sourcePath": path, "error": err_msg})
                                with state_lock:
                                    progress_counters["failed"] += 1
                                    done_now = progress_counters["completed"]
                                    fail_now = progress_counters["failed"]
                                emit("unit_failed", {
                                    "unitId": path,
                                    "sourcePath": path,
                                    "workerSlot": slot,
                                    "error": err_msg,
                                    "durationMs": dt_llm,
                                })
                                emit_progress({
                                    "total": total,
                                    "sourcePath": path,
                                    "completed": done_now,
                                    "failed": fail_now,
                                    "error": err_msg,
                                })
                                continue
                            # Re-verify file didn't change during extraction
                            try:
                                confirmed = _read_report(self.root, path, config)
                                if not confirmed or confirmed[0]["sha256"] != source["sha256"]:
                                    raise ValueError(f"Tracker source changed during extraction: {path}")
                                observations = outcome["observations"]
                                warnings = outcome["warnings"]
                                meta = {
                                    "skipped_count": len(warnings),
                                    "warnings_json": json.dumps(warnings, ensure_ascii=False),
                                }
                                with commit_lock:
                                    if is_cancelled():
                                        break
                                    persist_source(source, observations, meta)
                                    completed_here += 1
                                    quarantined_here += len(warnings)
                                    with state_lock:
                                        progress_counters["completed"] += 1
                                        done_now = progress_counters["completed"]
                                        fail_now = progress_counters["failed"]
                                    emit("unit_done", {
                                        "unitId": path,
                                        "sourcePath": path,
                                        "title": source.get("subject") or Path(path).stem,
                                        "headingPath": source.get("department") or "",
                                        "workerSlot": slot,
                                        "durationMs": dt_llm,
                                        "itemCount": len(observations),
                                        "skippedCount": len(warnings),
                                    })
                                    emit_progress({
                                        "total": total,
                                        "sourcePath": path,
                                        "completed": done_now,
                                        "failed": fail_now,
                                        "skippedCount": len(warnings),
                                    })
                                    for dup in duplicates:
                                        if is_cancelled():
                                            break
                                        dup_obs = [
                                            {**row, "department": normalize_tracker_department(row["raw_department"], aliases)
                                             if row["raw_department"] else dup["department"]}
                                            for row in observations
                                        ]
                                        persist_source(dup, dup_obs, meta)
                                        completed_here += 1
                                        with state_lock:
                                            progress_counters["completed"] += 1
                                            done_now = progress_counters["completed"]
                                        emit("unit_done", {
                                            "unitId": dup["source_path"],
                                            "sourcePath": dup["source_path"],
                                            "title": dup.get("subject") or Path(dup["source_path"]).stem,
                                            "headingPath": dup.get("department") or "",
                                            "workerSlot": slot,
                                            "durationMs": 0,
                                            "itemCount": len(dup_obs),
                                            "skippedCount": len(warnings),
                                        })
                                        emit_progress({
                                            "total": total,
                                            "sourcePath": dup["source_path"],
                                            "completed": done_now,
                                            "failed": fail_now,
                                            "skippedCount": len(warnings),
                                        })
                            except Exception as exc:
                                if runtime["conflict_error"] is not None:
                                    raise
                                failures_here.append({"sourcePath": path, "error": str(exc)})
                                with state_lock:
                                    progress_counters["failed"] += 1
                                    done_now = progress_counters["completed"]
                                    fail_now = progress_counters["failed"]
                                emit("unit_failed", {
                                    "unitId": path,
                                    "sourcePath": path,
                                    "workerSlot": slot,
                                    "error": str(exc),
                                    "durationMs": dt_llm,
                                })
                                emit_progress({
                                    "total": total,
                                    "sourcePath": path,
                                    "completed": done_now,
                                    "failed": fail_now,
                                    "error": str(exc),
                                })
            finally:
                slot_pool.put(slot)

            return {
                "batch_outcomes": [{
                    "completed": completed_here,
                    "quarantined": quarantined_here,
                    "failures": failures_here,
                    "cancelled": is_cancelled(),
                }],
            }

        # ---- Node 3: verify_and_store ----
        def verify_and_store(state: _TrackerLGState) -> dict[str, Any]:
            t0 = time.monotonic()
            emit("node_start", {"node": "verify_and_store"})
            if runtime["conflict_error"] is not None:
                raise runtime["conflict_error"]
            outcomes = state.get("batch_outcomes") or []
            completed = sum(o.get("completed", 0) for o in outcomes)
            quarantined = sum(o.get("quarantined", 0) for o in outcomes)
            failures = [f for o in outcomes for f in (o.get("failures") or [])]
            cancelled = bool(state.get("cancelled")) or any(o.get("cancelled") for o in outcomes) or is_cancelled()
            dt = _elapsed_ms(t0)
            stage_timings["verify_and_store"] = dt
            emit("node_end", {
                "node": "verify_and_store",
                "completed": completed,
                "quarantinedCount": quarantined,
                "failedCount": len(failures),
                "durationMs": dt,
            })
            return {
                "completed": completed,
                "quarantined_count": quarantined,
                "failures": failures,
                "cancelled": cancelled,
            }

        # ---- Node 4: embed_and_cluster ----
        def embed_and_cluster(state: _TrackerLGState) -> dict[str, Any]:
            t0 = time.monotonic()
            completed = state.get("completed", 0)
            dirty = bool(state.get("projection_dirty"))
            cancelled = bool(state.get("cancelled")) or is_cancelled()
            if not completed and not dirty:
                emit("node_end", {"node": "embed_and_cluster", "status": "skipped", "durationMs": 0})
                return {"embed_stats": {"totalTitles": 0, "cachedVectors": 0, "embeddedVectors": 0}, "pair_count": 0}
            if cancelled or self.llm is None:
                emit("node_end", {"node": "embed_and_cluster", "status": "skipped", "durationMs": 0})
                return {"embed_stats": {"totalTitles": 0, "cachedVectors": 0, "embeddedVectors": 0}, "pair_count": 0}
            emit("node_start", {"node": "embed_and_cluster"})
            with self.store._lock, self.store._conn:
                self.store._conn.execute("BEGIN")
                proj_rev = self.store.tracker_revision(self.workspace)
                observations, _, _, decisions = self.store._tracker_projection_input(self.workspace)
            titles = list(dict.fromkeys(row["title"] for row in observations))
            embed_stats: dict[str, int] = {}
            vectors = tracker_title_vectors(self.root, titles, is_cancelled, store=self.store, stats_out=embed_stats)
            _, pairs, _ = cluster_tracker_observations(observations, decisions, vectors, collect_pairs=True)
            runtime["proj_revision"] = proj_rev
            runtime["vectors"] = vectors
            runtime["pairs"] = pairs
            dt = _elapsed_ms(t0)
            stage_timings["embed_and_cluster"] = dt
            emit("node_end", {
                "node": "embed_and_cluster",
                "totalTitles": embed_stats.get("totalTitles", len(titles)),
                "cachedVectors": embed_stats.get("cachedVectors", 0),
                "embeddedVectors": embed_stats.get("embeddedVectors", 0),
                "pairCount": len(pairs),
                "durationMs": dt,
            })
            return {"embed_stats": embed_stats, "pair_count": len(pairs)}

        # ---- Node 5: tie_break_links ----
        def tie_break_links(state: _TrackerLGState) -> dict[str, Any]:
            t0 = time.monotonic()
            pairs = runtime["pairs"]
            cancelled = bool(state.get("cancelled")) or is_cancelled()
            if not pairs or cancelled or self.llm is None:
                emit("node_end", {"node": "tie_break_links", "status": "skipped", "pairCount": 0, "durationMs": 0})
                return {"linked_pairs": 0}
            emit("node_start", {"node": "tie_break_links", "pairCount": len(pairs)})
            tb_usage: dict[str, Any] = {}
            picked = resolve_tracker_pairs(self.llm, pairs, is_cancelled, usage_out=tb_usage)
            record_usage(tb_usage)
            runtime["picked"] = picked
            linked = sum(1 for v in picked.values() if v)
            dt = _elapsed_ms(t0)
            stage_timings["tie_break_links"] = dt
            emit("node_end", {
                "node": "tie_break_links",
                "pairCount": len(pairs),
                "linkedPairs": linked,
                "durationMs": dt,
            })
            return {"linked_pairs": linked}

        # ---- Node 6: project_radar ----
        def project_radar(state: _TrackerLGState) -> dict[str, Any]:
            t0 = time.monotonic()
            completed = state.get("completed", 0)
            dirty = bool(state.get("projection_dirty"))
            cancelled = bool(state.get("cancelled")) or is_cancelled()
            if not completed and not dirty:
                emit("node_end", {"node": "project_radar", "status": "skipped", "durationMs": 0})
                return {"item_count": 0, "llm_usage": dict(usage_acc), "stage_timings": dict(stage_timings)}
            emit("node_start", {"node": "project_radar"})
            vectors = runtime["vectors"]
            pairs = runtime["pairs"]
            picked = runtime["picked"]
            proj_rev = runtime["proj_revision"]
            with self.store._tracker_write():
                if not cancelled and self.llm is not None and self.store.tracker_revision(self.workspace) == proj_rev:
                    if picked:
                        self.store._conn.executemany(
                            "INSERT OR REPLACE INTO tracker_match_decisions VALUES (?, ?, ?, ?)",
                            ((self.workspace, *pair["edge"], picked[pair["pair_id"]])
                             for pair in pairs if pair["pair_id"] in picked),
                        )
                    self.store._project_tracker(self.workspace, vectors)
                else:
                    self.store._project_tracker(self.workspace)
            if not cancelled:
                invalidate_tracker_alibis(self.store)
            snap = self.store.tracker_snapshot(self.workspace)
            item_count = sum(1 for it in snap["items"] if not it.get("merged_into") and it.get("deleted_at") is None)
            dt = _elapsed_ms(t0)
            stage_timings["project_radar"] = dt
            emit("node_end", {
                "node": "project_radar",
                "itemCount": item_count,
                "llmUsage": dict(usage_acc),
                "durationMs": dt,
            })
            return {
                "item_count": item_count,
                "llm_usage": dict(usage_acc),
                "stage_timings": dict(stage_timings),
            }

        builder = StateGraph(_TrackerLGState)
        builder.add_node("scan_and_batch", scan_and_batch)
        builder.add_node("extract_batch", extract_batch)
        builder.add_node("verify_and_store", verify_and_store)
        builder.add_node("embed_and_cluster", embed_and_cluster)
        builder.add_node("tie_break_links", tie_break_links)
        builder.add_node("project_radar", project_radar)

        builder.add_edge(START, "scan_and_batch")
        builder.add_conditional_edges("scan_and_batch", route_after_scan, ["extract_batch", "verify_and_store"])
        builder.add_edge("extract_batch", "verify_and_store")
        builder.add_edge("verify_and_store", "embed_and_cluster")
        builder.add_edge("embed_and_cluster", "tie_break_links")
        builder.add_edge("tie_break_links", "project_radar")
        builder.add_edge("project_radar", END)

        compiled = builder.compile()
        initial: _TrackerLGState = {
            "run_id": rid,
            "workspace": self.workspace,
            "date_from": date_from,
            "date_to": date_to,
            "force_reprocess": bool(force_reprocess),
            "source_path": source_path,
            "parallelism": eff_parallelism,
            "reasoning_effort": reasoning_effort,
            "batch_size": eff_batch_size,
            "batch_outcomes": [],
        }
        final_state = compiled.invoke(initial, config={"max_concurrency": eff_parallelism})
        cancelled = bool(final_state.get("cancelled")) or is_cancelled()
        return {
            "runId": rid,
            "completed": int(final_state.get("completed", 0)),
            "total": int(final_state.get("total", 0)),
            "cancelled": cancelled,
            "failures": list(final_state.get("failures") or []),
            "skipped": len(final_state.get("skipped_sources") or []),
            "emptySkipped": int(final_state.get("empty_skipped", 0)),
            "batches": int(final_state.get("batch_count", 0)),
            "quarantined": int(final_state.get("quarantined_count", 0)),
            "parallelism": eff_parallelism,
            "llmUsage": dict(final_state.get("llm_usage") or usage_acc),
            "stageTimings": dict(final_state.get("stage_timings") or stage_timings),
            "embedStats": dict(final_state.get("embed_stats") or {}),
            "pairCount": int(final_state.get("pair_count", 0)),
            "linkedPairs": int(final_state.get("linked_pairs", 0)),
            "itemCount": int(final_state.get("item_count", 0)),
        }
