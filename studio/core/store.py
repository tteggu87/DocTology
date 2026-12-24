"""SQLite persistence for Studio v2 conversations, graph runs, and tracker state."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
import unicodedata
import uuid

from studio.core.tracker_projection import (
    cluster_tracker_observations,
    is_generic_folder_name,
    normalize_tracker_department,
    resolve_tracker_pairs,
    tracker_department_hint,
    tracker_title_vectors,
    tracker_text_similarity,
)


_MAX_SAFE_TIMING_INT = (1 << 53) - 1
_CHAT_TOOLS = ("filter_meta", "grep_literal", "peek_outline", "read_lines", "traverse_links")
_DRILLDOWN_KINDS = ("identifier", "unread_doc", "truncated_section", "expand_scope")
_TRACKER_CONFIG_JSON = {
    "source_folders": "[]",
    "subject_keywords": "[]",
    "department_aliases": "{}",
    "department_presets": "[]",
    "visible_departments": "null",
}
_TRACKER_SOURCE_FIELDS = (
    "source_path", "sha256", "report_week", "report_date",
    "department", "received_at", "subject", "sender",
)
_TRACKER_OBSERVATION_FIELDS = (
    "title", "owner", "analysis_status", "summary", "next_action", "due_date", "evidence_quote",
    "raw_department", "department", "line_start",
)
_TRACKER_OVERRIDE_FIELDS = (
    "manual_status", "pinned", "note", "owner_override", "due_date_override",
    "title_override", "department_override", "merged_into", "deleted_at",
)
_TRACKER_STATUSES = ("not_analyzed", "in_progress", "done", "blocked")
_UNSET = object()


def _tracker_signature(department: str, title: str) -> str:
    def normalize(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", text).casefold().strip()
        return re.sub(r"[\W_]+", "", normalized) or normalized

    return json.dumps([normalize(department), normalize(title)], ensure_ascii=False)


def _tracker_date(value: Any) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _tracker_strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value)


def _validate_tracker_config(patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if key in {"source_folders", "subject_keywords"}:
            valid = _tracker_strings(value)
        elif key == "visible_departments":
            valid = value is None or _tracker_strings(value)
        elif key == "department_aliases":
            valid = isinstance(value, dict) and _tracker_strings(list(value)) and _tracker_strings(list(value.values()))
        elif key == "department_presets":
            valid = isinstance(value, list) and all(
                isinstance(preset, dict) and isinstance(preset.get("name"), str)
                and preset["name"].strip() and _tracker_strings(preset.get("departments"))
                for preset in value
            )
            if valid:
                valid = len({preset["name"] for preset in value}) == len(value)
        elif key in {"stalled_weeks", "drop_weeks"}:
            valid = type(value) is int and value >= 1
        elif key == "auto_sync_on_ingest":
            valid = type(value) is bool
        else:
            valid = False
        if not valid:
            raise ValueError(f"Invalid tracker config field: {key}")


def _validate_tracker_item(patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if key == "manual_status":
            valid = value in (None, "done", "active", "archived")
        elif key == "pinned":
            valid = type(value) is bool
        elif key in {"title", "department"}:
            valid = isinstance(value, str) and bool(value.strip())
        elif key in {"owner", "note"}:
            valid = isinstance(value, str)
        elif key == "due_date":
            valid = value == "" or _tracker_date(value)
        else:
            valid = False
        if not valid:
            raise ValueError(f"Invalid tracker item field: {key}")


def _nonnegative_counts(data: dict[str, Any], *keys: str) -> dict[str, int]:
    return {key: data[key] for key in keys if type(data.get(key)) is int and data[key] >= 0}


def _safe_timing_int(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_SAFE_TIMING_INT


def _usage_summary(usage: dict[str, Any]) -> dict[str, Any]:
    """Persist bounded retrieval metadata without candidate lists or document bodies."""
    summary: dict[str, Any] = _nonnegative_counts(
        usage, "scanCount", "scanTotal", "scanLimit", "readCalls", "passageHits"
    )
    for key in ("onnxUsed", "scanLimited", "followupCarryover"):
        if isinstance(usage.get(key), bool):
            summary[key] = usage[key]
    for key in ("searchProfile", "searchProfileLabel", "fusionMode"):
        if isinstance(usage.get(key), str):
            summary[key] = usage[key]
    search_mode = usage.get("searchMode")
    if search_mode in ("auto", "fast", "deep"):
        summary["searchMode"] = search_mode
    rounds = usage.get("searchRounds")
    if type(rounds) is int and 1 <= rounds <= 5:
        summary["searchRounds"] = rounds
    queries = usage.get("followupQueries")
    if isinstance(queries, list):
        summary["followupQueries"] = [query.strip()[:120] for query in queries
                                      if isinstance(query, str) and query.strip()][:12]
    lanes = usage.get("lanes")
    if isinstance(lanes, dict):
        summary["lanes"] = {
            key: lanes[key] for key in ("onnx", "fts", "scan", "ppr_bridge", "wikilink")
            if type(lanes.get(key)) is int and lanes[key] >= 0
        }
    missing = usage.get("missingEntities")
    if isinstance(missing, list):
        summary["missingEntities"] = [item for item in missing if isinstance(item, str)]
    source_scope = usage.get("sourceScope")
    if isinstance(source_scope, dict):
        keys = ("general", "email", "wiki", "raw")
        if all(type(source_scope.get(k)) is bool for k in keys):
            summary["sourceScope"] = {k: source_scope[k] for k in keys}
    run_id = usage.get("runId")
    if isinstance(run_id, str) and run_id.strip():
        summary["runId"] = run_id.strip()[:64]
    lane = usage.get("lane")
    if lane in ("fast", "investigate", "map_reduce", "drill_down"):
        summary["lane"] = lane
    tools = usage.get("toolsUsed")
    if isinstance(tools, list):
        summary["toolsUsed"] = [
            {"tool": item["tool"], "summary": item["summary"][:100], "hits": item["hits"],
             "durationMs": item["durationMs"]}
            for item in tools
            if isinstance(item, dict) and item.get("tool") in _CHAT_TOOLS
            and isinstance(item.get("summary"), str)
            and type(item.get("hits")) is int and item["hits"] >= 0
            and _safe_timing_int(item.get("durationMs"))
        ][:12]
    notebook = usage.get("notebook")
    if isinstance(notebook, dict):
        clean_notebook: dict[str, Any] = _nonnegative_counts(notebook, "cluesCount", "conflictsCount")
        slots = notebook.get("slots")
        if isinstance(slots, list):
            clean_notebook["slots"] = [
                {"label": item["label"][:40], "status": item["status"]}
                for item in slots
                if isinstance(item, dict) and isinstance(item.get("label"), str)
                and item.get("status") in ("covered", "open")
            ][:4]
        summary["notebook"] = clean_notebook
    map_reduce = usage.get("mapReduce")
    if isinstance(map_reduce, dict):
        clean_map: dict[str, Any] = _nonnegative_counts(
            map_reduce, "totalMatched", "selectedDocs", "batches", "docsProcessed", "failedBatches"
        )
        if map_reduce.get("mode") in ("aggregate", "briefing"):
            clean_map["mode"] = map_reduce["mode"]
        summary["mapReduce"] = clean_map
    drilldowns = usage.get("drillDowns")
    if isinstance(drilldowns, list):
        summary["drillDowns"] = [
            {"id": item["id"][:32], "kind": item["kind"], "label": item["label"][:80]}
            for item in drilldowns
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
            and item.get("kind") in _DRILLDOWN_KINDS and isinstance(item.get("label"), str)
        ][:3]
    timings = usage.get("timings")
    if isinstance(timings, dict):
        clean_timings: dict[str, Any] = {}
        for key in ("totalMs", "ttftMs"):
            if _safe_timing_int(timings.get(key)):
                clean_timings[key] = timings[key]
        nodes = timings.get("nodes")
        if isinstance(nodes, dict):
            clean_nodes = {
                key: nodes[key]
                for key in ("classify_query", "hybrid_retrieve", "read_and_expand", "plan_followup",
                            "execute_tools", "clarify_scope", "map_reduce", "synthesize_answer",
                            "verify_citations")
                if _safe_timing_int(nodes.get(key))
            }
            if clean_nodes:
                clean_timings["nodes"] = clean_nodes
        channels = timings.get("channels")
        if isinstance(channels, dict):
            clean_channels: dict[str, dict[str, Any]] = {}
            for key in ("inventory", "onnx", "fts", "scan", "fusion", "ppr"):
                entry = channels.get(key)
                if not isinstance(entry, dict):
                    continue
                item: dict[str, Any] = {}
                for num_key in ("durationMs", "hits", "docs", "total", "scanned"):
                    if _safe_timing_int(entry.get(num_key)):
                        item[num_key] = entry[num_key]
                for bool_key in ("active", "limited", "pprBridge"):
                    if type(entry.get(bool_key)) is bool:
                        item[bool_key] = entry[bool_key]
                if item:
                    clean_channels[key] = item
            if clean_channels:
                clean_timings["channels"] = clean_channels
        if clean_timings:
            summary["timings"] = clean_timings
    return summary


class StudioStore:
    """Port-independent SQLite store; uses :memory: for read-only/project workspaces."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        workspace_root: Path | None = None,
        read_only_workspace: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.read_only_workspace = bool(read_only_workspace)
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        if self.read_only_workspace or db_path is None:
            self.db_path = None
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            candidate = Path(db_path)
            self._validate_db_path(candidate)
            candidate.parent.mkdir(parents=True, exist_ok=True)
            self._validate_db_path(candidate)
            self.db_path = candidate.resolve() if candidate.exists() else candidate
            self._conn = sqlite3.connect(str(candidate), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _validate_db_path(self, candidate: Path) -> None:
        if self.workspace_root is not None:
            resolved_parent = candidate.parent.resolve()
            if not resolved_parent.is_relative_to(self.workspace_root):
                raise ValueError("Studio database path escapes workspace root")
            for protected in ("raw", "wiki"):
                if resolved_parent.is_relative_to(self.workspace_root / protected):
                    raise ValueError("Studio database path must not enter raw/ or wiki/")
        for check_path in (candidate.parent, candidate):
            if (
                check_path.is_symlink()
                or getattr(check_path, "is_junction", lambda: False)()
                or (os.name == "nt" and check_path.exists() and check_path.resolve() != check_path.absolute())
            ):
                raise ValueError("Studio database path or parent must not be a symlink")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(candidate) + suffix)
            if sidecar.is_symlink():
                raise ValueError("Studio database sidecar must not be a symlink")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA trusted_schema=OFF")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    receipts_json TEXT NOT NULL,
                    warnings_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_retrieval (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    read_paths_json TEXT NOT NULL,
                    usage_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS graph_runs (
                    id TEXT PRIMARY KEY,
                    graph_id TEXT NOT NULL,
                    conversation_id TEXT,
                    status TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_graph_runs_graph_status
                    ON graph_runs(graph_id, status, updated_at DESC);
                CREATE TABLE IF NOT EXISTS tracker_config (
                    workspace_root TEXT PRIMARY KEY,
                    source_folders_json TEXT NOT NULL DEFAULT '[]',
                    subject_keywords_json TEXT NOT NULL DEFAULT '[]',
                    department_aliases_json TEXT NOT NULL DEFAULT '{}',
                    department_presets_json TEXT NOT NULL DEFAULT '[]',
                    visible_departments_json TEXT NOT NULL DEFAULT 'null',
                    stalled_weeks INTEGER NOT NULL DEFAULT 2,
                    drop_weeks INTEGER NOT NULL DEFAULT 1,
                    auto_sync_on_ingest INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tracker_processed_sources (
                    workspace_root TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    report_week TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    department TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    processed_at REAL,
                    PRIMARY KEY (workspace_root, source_path)
                );
                CREATE TABLE IF NOT EXISTS tracker_items (
                    id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL,
                    department TEXT NOT NULL,
                    owner TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    first_seen_week TEXT NOT NULL,
                    last_seen_week TEXT NOT NULL,
                    due_date TEXT NOT NULL DEFAULT '',
                    analysis_status TEXT NOT NULL,
                    latest_next_action TEXT NOT NULL DEFAULT '',
                    manual_status TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',
                    owner_override TEXT,
                    due_date_override TEXT,
                    merged_into TEXT,
                    deleted_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tracker_mentions (
                    id TEXT PRIMARY KEY,
                    item_id TEXT NOT NULL REFERENCES tracker_items(id) ON DELETE CASCADE,
                    origin_item_id TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    report_week TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    source_position INTEGER NOT NULL,
                    analysis_status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    next_action TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    due_date TEXT NOT NULL DEFAULT '',
                    evidence_quote TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tracker_observations (
                    observation_id TEXT PRIMARY KEY,
                    workspace_root TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    source_position INTEGER NOT NULL,
                    department TEXT NOT NULL,
                    raw_department TEXT NOT NULL,
                    title TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    analysis_status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    next_action TEXT NOT NULL,
                    due_date TEXT NOT NULL,
                    evidence_quote TEXT NOT NULL,
                    line_start INTEGER NOT NULL,
                    conversation_id TEXT NOT NULL,
                    report_week TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    received_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tracker_observations_by_source
                    ON tracker_observations(workspace_root, source_path, source_sha256);
                CREATE TABLE IF NOT EXISTS tracker_extraction_cache (
                    workspace_root TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    skipped_count INTEGER NOT NULL,
                    warnings_json TEXT NOT NULL,
                    PRIMARY KEY (workspace_root, source_path, sha256)
                );
                CREATE INDEX IF NOT EXISTS tracker_extractions_by_hash
                    ON tracker_extraction_cache(workspace_root, sha256);
                CREATE TABLE IF NOT EXISTS tracker_overrides (
                    workspace_root TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    manual_status TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',
                    owner_override TEXT,
                    due_date_override TEXT,
                    title_override TEXT,
                    department_override TEXT,
                    merged_into TEXT,
                    deleted_at REAL,
                    PRIMARY KEY (workspace_root, item_id)
                );
                CREATE TABLE IF NOT EXISTS tracker_observation_items (
                    observation_id TEXT PRIMARY KEY
                        REFERENCES tracker_observations(observation_id) ON DELETE CASCADE,
                    workspace_root TEXT NOT NULL,
                    item_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tracker_observation_items_by_workspace
                    ON tracker_observation_items(workspace_root);
                CREATE TABLE IF NOT EXISTS tracker_match_decisions (
                    workspace_root TEXT NOT NULL,
                    previous_id TEXT NOT NULL
                        REFERENCES tracker_observations(observation_id) ON DELETE CASCADE,
                    current_id TEXT NOT NULL
                        REFERENCES tracker_observations(observation_id) ON DELETE CASCADE,
                    linked INTEGER NOT NULL,
                    PRIMARY KEY (workspace_root, previous_id, current_id)
                );
                CREATE TABLE IF NOT EXISTS tracker_suppressed_signatures (
                    workspace_root TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (workspace_root, signature)
                );
                CREATE TABLE IF NOT EXISTS tracker_title_vectors (
                    workspace_root TEXT NOT NULL,
                    model_key TEXT NOT NULL,
                    title_hash TEXT NOT NULL,
                    vector_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (workspace_root, model_key, title_hash)
                );
                CREATE INDEX IF NOT EXISTS tracker_sources_by_date
                    ON tracker_processed_sources(workspace_root, report_date);
                CREATE INDEX IF NOT EXISTS tracker_items_by_department
                    ON tracker_items(workspace_root, department);
                CREATE INDEX IF NOT EXISTS tracker_mentions_by_item
                    ON tracker_mentions(item_id, report_date);
                CREATE INDEX IF NOT EXISTS tracker_mentions_by_source
                    ON tracker_mentions(workspace_root, source_path);
                """
            )
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._migrate_tracker_schema()
                if not self.read_only_workspace:
                    dirty_roots = self._conn.execute(
                        "SELECT workspace_root FROM tracker_config WHERE projection_dirty = 1"
                    ).fetchall()
                    for row in dirty_roots:
                        self._project_tracker(row["workspace_root"])

    def create_conversation(
        self,
        workspace_root: str,
        *,
        title: str = "새 대화",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        cid = conversation_id or f"conv_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations(id, workspace_root, title, created_at, updated_at) VALUES (?,?,?,?,?)",
                (cid, str(workspace_root), str(title)[:200], now, now),
            )
            self._conn.commit()
        return {
            "id": cid,
            "workspaceRoot": str(workspace_root),
            "title": str(title)[:200],
            "createdAt": now,
            "updatedAt": now,
        }

    def list_conversations(self, workspace_root: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if workspace_root is not None:
                rows = self._conn.execute(
                    "SELECT id, workspace_root, title, created_at, updated_at FROM conversations WHERE workspace_root = ? ORDER BY updated_at DESC LIMIT ?",
                    (str(workspace_root), int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, workspace_root, title, created_at, updated_at FROM conversations ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [
            {
                "id": row["id"],
                "workspaceRoot": row["workspace_root"],
                "title": row["title"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            conv = self._conn.execute(
                "SELECT id, workspace_root, title, created_at, updated_at FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if conv is None:
                return None
            msgs = self._conn.execute(
                """SELECT m.id, m.role, m.content, m.receipts_json, m.warnings_json, m.created_at,
                          r.read_paths_json, r.usage_json
                   FROM messages m LEFT JOIN message_retrieval r
                     ON r.message_id = m.id AND m.role = 'assistant'
                   WHERE m.conversation_id = ? ORDER BY m.created_at, m.rowid""",
                (conversation_id,),
            ).fetchall()
        return {
            "id": conv["id"],
            "workspaceRoot": conv["workspace_root"],
            "title": conv["title"],
            "createdAt": conv["created_at"],
            "updatedAt": conv["updated_at"],
            "messages": [
                {
                    "id": m["id"],
                    "role": m["role"],
                    "content": m["content"],
                    "receipts": json.loads(m["receipts_json"]),
                    "warnings": json.loads(m["warnings_json"]),
                    "createdAt": m["created_at"],
                    **({"readPaths": json.loads(m["read_paths_json"]),
                        "retrievalUsage": json.loads(m["usage_json"])}
                       if m["read_paths_json"] is not None else {}),
                }
                for m in msgs
            ],
        }

    def conversation_has_turns(self, conversation_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'assistant' LIMIT 1",
                (conversation_id,),
            ).fetchone() is not None

    def chat_context(
        self,
        conversation_id: str,
        workspace_root: str,
        *,
        source_scope: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Load only the last three committed turns, with bounded text for the model."""
        from studio.core.retrieval import is_full_source_scope, normalize_source_scope, path_matches_source_scope

        scope_cfg = normalize_source_scope(source_scope)
        restricted = not is_full_source_scope(scope_cfg)
        with self._lock:
            conv = self._conn.execute(
                "SELECT workspace_root FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            if conv is None:
                return []
            if conv["workspace_root"] != workspace_root:
                raise ValueError("Conversation belongs to another workspace")
            rows = self._conn.execute(
                """SELECT m.role, substr(m.content, 1, 1500) AS content, m.receipts_json, r.read_paths_json
                   FROM messages m
                   LEFT JOIN message_retrieval r ON r.message_id = m.id AND m.role = 'assistant'
                   WHERE m.conversation_id = ? AND m.role IN ('user', 'assistant')
                   ORDER BY m.rowid DESC LIMIT 6""",
                (conversation_id,),
            ).fetchall()
        ordered = list(reversed(rows))
        if not restricted:
            return [
                {"role": row["role"], "content": row["content"], "receipts": json.loads(row["receipts_json"])}
                for row in ordered
            ]
        filtered: list[dict[str, Any]] = []
        idx = 0
        while idx < len(ordered):
            row = ordered[idx]
            if row["role"] == "user" and idx + 1 < len(ordered) and ordered[idx + 1]["role"] == "assistant":
                assistant = ordered[idx + 1]
                receipts = json.loads(assistant["receipts_json"])
                read_paths = json.loads(assistant["read_paths_json"]) if assistant["read_paths_json"] else []
                paths = [p for p in read_paths if isinstance(p, str) and p] + [
                    r["path"] for r in receipts if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"]
                ]
                if paths and all(path_matches_source_scope(p, scope_cfg) for p in paths):
                    filtered.append({"role": row["role"], "content": row["content"], "receipts": json.loads(row["receipts_json"])})
                    filtered.append({
                        "role": assistant["role"],
                        "content": assistant["content"],
                        "receipts": receipts,
                        "readPaths": [p for p in read_paths if isinstance(p, str) and p],
                    })
                idx += 2
            else:
                idx += 1
        return filtered

    def delete_conversation(self, conversation_id: str, *, run_ids: list[str] | None = None) -> bool:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
            cursor = self._conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            rows = self._conn.execute(
                "SELECT id, status FROM graph_runs WHERE graph_id = 'wiki_chat' AND conversation_id = ?",
                (conversation_id,),
            ).fetchall()
            self._conn.execute(
                """UPDATE graph_runs SET status = 'cancelled',
                       state_json = json_set(state_json, '$.status', 'cancelled'), updated_at = ?
                   WHERE graph_id = 'wiki_chat' AND conversation_id = ? AND status <> 'cancelled'""",
                (time.time(), conversation_id),
            )
        if run_ids is not None:
            run_ids.extend(row["id"] for row in rows)
        return cursor.rowcount > 0 or any(row["status"] != "cancelled" for row in rows)

    def append_turn_atomic(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        user_content: str,
        assistant_content: str,
        receipts: list[dict[str, Any]],
        warnings: list[str],
        run_record: dict[str, Any],
        title_if_new: str | None = None,
        require_resuming: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        user_id = f"msg_{uuid.uuid4().hex[:12]}"
        assistant_id = f"msg_{uuid.uuid4().hex[:12]}"
        run_id = str(run_record.get("run_id") or f"run_{uuid.uuid4().hex[:12]}")
        graph_id = str(run_record.get("graph_id") or "wiki_chat")
        status = str(run_record.get("status") or "completed")
        state_json = json.dumps(run_record, ensure_ascii=False)
        receipts_json = json.dumps(receipts, ensure_ascii=False)
        warnings_json = json.dumps(warnings, ensure_ascii=False)

        with self._lock:
            with self._conn:
                if require_resuming:
                    claimed = self._conn.execute(
                        """UPDATE graph_runs SET updated_at = ?
                           WHERE id = ? AND graph_id = 'wiki_chat' AND status = 'resuming'
                             AND conversation_id = ? AND json_extract(state_json, '$.workspace_root') = ?""",
                        (now, run_id, conversation_id, workspace_root),
                    )
                    if not claimed.rowcount:
                        raise ValueError("Chat resume is no longer active")
                existing = self._conn.execute(
                    "SELECT id, title FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if existing is None:
                    title = (title_if_new or user_content.strip().splitlines()[0] or "새 대화")[:80]
                    self._conn.execute(
                        "INSERT INTO conversations(id, workspace_root, title, created_at, updated_at) VALUES (?,?,?,?,?)",
                        (conversation_id, str(workspace_root), title, now, now),
                    )
                else:
                    self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now, conversation_id),
                    )
                self._conn.execute(
                    "INSERT INTO messages(id, conversation_id, role, content, receipts_json, warnings_json, created_at) VALUES (?,?,?,?,?,?,?)",
                    (user_id, conversation_id, "user", user_content, "[]", "[]", now),
                )
                self._conn.execute(
                    "INSERT INTO messages(id, conversation_id, role, content, receipts_json, warnings_json, created_at) VALUES (?,?,?,?,?,?,?)",
                    (assistant_id, conversation_id, "assistant", assistant_content, receipts_json, warnings_json, now + 0.0001),
                )
                # Only this transaction knows the exact run-to-answer pairing.
                # Never infer one for old messages by matching text or timestamps.
                reads = run_record.get("read_receipts")
                if graph_id == "wiki_chat" and status == "completed" and isinstance(reads, list):
                    paths = list(dict.fromkeys(
                        item["path"] for item in reads
                        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]
                    ))
                    usage = run_record.get("retrieval_usage")
                    summary = _usage_summary(usage) if isinstance(usage, dict) else {}
                    self._conn.execute(
                        "INSERT INTO message_retrieval(message_id, read_paths_json, usage_json) VALUES (?,?,?)",
                        (assistant_id, json.dumps(paths, ensure_ascii=False), json.dumps(summary, ensure_ascii=False)),
                    )
                self._conn.execute(
                    "INSERT OR REPLACE INTO graph_runs(id, graph_id, conversation_id, status, state_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (run_id, graph_id, conversation_id, status, state_json, now, now),
                )
        return {
            "conversationId": conversation_id,
            "userMessageId": user_id,
            "assistantMessageId": assistant_id,
            "runId": run_id,
        }

    def save_graph_run(
        self,
        *,
        run_id: str,
        graph_id: str,
        status: str,
        state_record: dict[str, Any],
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        state_json = json.dumps(state_record, ensure_ascii=False)
        with self._lock:
            existing = self._conn.execute(
                "SELECT created_at FROM graph_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing is not None else now
            self._conn.execute(
                "INSERT OR REPLACE INTO graph_runs(id, graph_id, conversation_id, status, state_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, graph_id, conversation_id, status, state_json, created_at, now),
            )
            self._conn.commit()
        return {
            "id": run_id,
            "graphId": graph_id,
            "conversationId": conversation_id,
            "status": status,
            "state": state_record,
            "createdAt": created_at,
            "updatedAt": now,
        }

    def get_graph_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, graph_id, conversation_id, status, state_json, created_at, updated_at FROM graph_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "graphId": row["graph_id"],
            "conversationId": row["conversation_id"],
            "status": row["status"],
            "state": json.loads(row["state_json"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def claim_interrupted_chat_run(
        self, run_id: str, *, workspace_root: str, conversation_id: str, option_id: str | None = None,
    ) -> dict[str, Any] | None:
        # Acquire SQLite's write transaction before inspecting the saved options,
        # including when two StudioStore instances share this database.
        eligible = """id = :run_id AND graph_id = 'wiki_chat' AND status = 'interrupted'
            AND conversation_id = :conversation_id AND json_extract(state_json, '$.workspace_root') = :root
            AND (EXISTS (SELECT 1 FROM conversations WHERE id = :conversation_id AND workspace_root = :root)
                OR (NOT EXISTS (SELECT 1 FROM conversations WHERE id = :conversation_id)
                    AND NOT COALESCE(json_extract(state_json, '$.conversation_has_turns'), 0)
                    AND NOT EXISTS (SELECT 1 FROM graph_runs AS prior WHERE prior.graph_id = 'wiki_chat'
                        AND prior.conversation_id = :conversation_id AND prior.status = 'completed')))"""
        params = dict(run_id=run_id, conversation_id=conversation_id, root=workspace_root,
                      option=option_id, now=time.time())
        with self._lock, self._conn:
            updated = self._conn.execute(
                f"""UPDATE graph_runs SET status = 'resuming', updated_at = :now
                    WHERE {eligible}
                      AND (:option IS NULL OR EXISTS (
                          SELECT 1 FROM json_each(state_json, '$.interrupt.options') AS option
                          WHERE json_extract(CASE WHEN option.type = 'object' THEN option.value END,
                                             '$.id') = :option))""",
                params,
            )
            if updated.rowcount:
                return self.get_graph_run(run_id)
            if option_id is not None and self._conn.execute(
                f"SELECT 1 FROM graph_runs WHERE {eligible}", params,
            ).fetchone():
                raise ValueError("Invalid resume option")
            return None

    def finish_resuming_chat_run(self, record: dict[str, Any], status: str) -> bool:
        with self._lock, self._conn:
            updated = self._conn.execute(
                """UPDATE graph_runs SET status = ?, state_json = ?, updated_at = ?
                   WHERE id = ? AND graph_id = 'wiki_chat' AND status = 'resuming'""",
                (status, json.dumps({**record, "status": status}, ensure_ascii=False), time.time(), record["run_id"]),
            )
            return bool(updated.rowcount)

    def recover_orphaned_resuming_chat_runs(self, *, workspace_root: str) -> int:
        with self._lock, self._conn:
            updated = self._conn.execute(
                """UPDATE graph_runs SET (status, state_json, updated_at) = (
                       SELECT recovered, json_set(state_json, '$.status', recovered,
                                                  '$.resume_recovered', recovered = 'interrupted'), :now
                       FROM (SELECT CASE WHEN EXISTS (SELECT 1 FROM conversations
                           WHERE id = graph_runs.conversation_id AND workspace_root = :root)
                           THEN 'interrupted' ELSE 'cancelled' END AS recovered))
                   WHERE graph_id = 'wiki_chat' AND status = 'resuming'
                     AND json_extract(state_json, '$.workspace_root') = :root""",
                dict(root=workspace_root, now=time.time()),
            )
            return updated.rowcount

    def cancel_interrupted_chat_runs(self, *, workspace_root: str, conversation_id: str) -> int:
        with self._lock, self._conn:
            updated = self._conn.execute(
                """UPDATE graph_runs SET status = 'cancelled',
                       state_json = json_set(state_json, '$.status', 'cancelled'), updated_at = ?
                   WHERE graph_id = 'wiki_chat' AND status IN ('interrupted', 'resuming')
                     AND conversation_id = ? AND json_extract(state_json, '$.workspace_root') = ?""",
                (time.time(), conversation_id, workspace_root),
            )
            return updated.rowcount

    def ingest_sources_for_target(self, target_path: str, *, limit: int = 24) -> list[str]:
        """Find source documents mapped to this page, including older runs."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT json_extract(unit.value, '$.sourcePath') AS source_path
                FROM graph_runs AS run, json_each(run.state_json, '$.unit_mappings') AS unit
                WHERE run.graph_id = 'wiki_ingest'
                  AND json_extract(unit.value, '$.targetPath') = :target
                  AND source_path GLOB 'raw/*'
                UNION
                SELECT source.value AS source_path
                FROM graph_runs AS run, json_each(run.state_json, '$.source_paths') AS source
                WHERE run.graph_id = 'wiki_ingest' AND source.value GLOB 'raw/*'
                  AND NOT EXISTS (SELECT 1 FROM json_each(run.state_json, '$.unit_mappings'))
                  AND (EXISTS (SELECT 1 FROM json_each(run.state_json, '$.written_targets') WHERE value = :target)
                    OR EXISTS (SELECT 1 FROM json_each(run.state_json, '$.draft_manifest') WHERE key = :target))
                ORDER BY source_path LIMIT :limit
                """,
                {"target": target_path, "limit": limit},
            ).fetchall()
        return [row["source_path"] for row in rows]

    def ingest_targets_for_sources(
        self, source_paths: list[str], *, exclude_target: str = "", limit: int = 8,
    ) -> list[str]:
        """Find other wiki pages mapped from any of the given raw source paths in certified runs."""
        sources = sorted({p for p in source_paths if isinstance(p, str) and p.startswith("raw/")})[:24]
        if not sources:
            return []
        placeholders = ",".join("?" for _ in sources)
        params: list[Any] = [
            *sources, exclude_target,
            *sources, exclude_target,
            *sources, exclude_target,
            max(1, int(limit)),
        ]
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT target_path FROM (
                    SELECT json_extract(unit.value, '$.targetPath') AS target_path
                    FROM graph_runs AS run, json_each(run.state_json, '$.unit_mappings') AS unit
                    WHERE run.graph_id = 'wiki_ingest'
                      AND run.status = 'certified'
                      AND json_extract(unit.value, '$.sourcePath') IN ({placeholders})
                      AND target_path GLOB 'wiki/*'
                      AND target_path NOT GLOB 'wiki/_meta/*'
                      AND target_path != ?
                    UNION
                    SELECT target.value AS target_path
                    FROM graph_runs AS run, json_each(run.state_json, '$.written_targets') AS target
                    WHERE run.graph_id = 'wiki_ingest'
                      AND run.status = 'certified'
                      AND NOT EXISTS (SELECT 1 FROM json_each(run.state_json, '$.unit_mappings'))
                      AND EXISTS (
                          SELECT 1 FROM json_each(run.state_json, '$.source_paths') AS src
                          WHERE src.value IN ({placeholders})
                      )
                      AND target_path GLOB 'wiki/*'
                      AND target_path NOT GLOB 'wiki/_meta/*'
                      AND target_path != ?
                    UNION
                    SELECT dm.key AS target_path
                    FROM graph_runs AS run, json_each(run.state_json, '$.draft_manifest') AS dm
                    WHERE run.graph_id = 'wiki_ingest'
                      AND run.status = 'certified'
                      AND NOT EXISTS (SELECT 1 FROM json_each(run.state_json, '$.unit_mappings'))
                      AND EXISTS (
                          SELECT 1 FROM json_each(run.state_json, '$.source_paths') AS src
                          WHERE src.value IN ({placeholders})
                      )
                      AND target_path GLOB 'wiki/*'
                      AND target_path NOT GLOB 'wiki/_meta/*'
                      AND target_path != ?
                )
                ORDER BY target_path LIMIT ?
                """,
                params,
            ).fetchall()
        return [row["target_path"] for row in rows if row["target_path"]]

    def certified_ingest_runs(self, relative: str) -> Iterator[dict[str, Any]]:
        """Stream matching runs newest first, including history before a failed retry."""
        with self._lock:
            cursor = self._conn.execute(
                """
                SELECT id FROM graph_runs
                WHERE graph_id = 'wiki_ingest' AND status = 'certified'
                  AND EXISTS (SELECT 1 FROM json_each(state_json, '$.source_hashes') WHERE key = ?)
                ORDER BY updated_at DESC, rowid DESC
                """,
                (relative,),
            )
        try:
            while True:
                with self._lock:
                    row = cursor.fetchone()
                if row is None:
                    break
                run = self.get_graph_run(row["id"])
                if run and run["status"] == "certified":
                    yield run
        finally:
            with self._lock:
                cursor.close()

    def latest_ingest_runs(self, paths: list[str] | None = None) -> Iterator[dict[str, Any]]:
        """Return only the latest relevant attempt per source, grouping shared runs.

        An incremental no-op has no source_hashes and cannot supersede the
        original receipt. A later failed or interrupted attempt does supersede it.
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                WITH ranked AS (
                    SELECT run.rowid AS run_row, source.key AS path,
                           row_number() OVER (
                               PARTITION BY source.key ORDER BY run.updated_at DESC, run.rowid DESC
                           ) AS position
                    FROM graph_runs AS run, json_each(run.state_json, '$.source_hashes') AS source
                    WHERE run.graph_id = 'wiki_ingest'
                      AND run.status IN ('certified', 'failed', 'interrupted')
                      AND (:paths IS NULL OR source.key IN (SELECT value FROM json_each(:paths)))
                ), latest AS (
                    SELECT run_row, json_group_array(path) AS paths
                    FROM ranked WHERE position = 1 GROUP BY run_row
                )
                SELECT run.id, run.status, run.state_json, latest.paths
                FROM latest JOIN graph_runs AS run ON run.rowid = latest.run_row
                """,
                {"paths": None if paths is None else json.dumps(paths, ensure_ascii=False)},
            )
        try:
            while True:
                with self._lock:
                    row = cursor.fetchone()
                if row is None:
                    break
                yield {"id": row["id"], "status": row["status"], "state": json.loads(row["state_json"]),
                       "paths": json.loads(row["paths"])}
        finally:
            with self._lock:
                cursor.close()

    def list_graph_runs(self, *, graph_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if graph_id is not None:
                rows = self._conn.execute(
                    "SELECT id, graph_id, conversation_id, status, state_json, created_at, updated_at FROM graph_runs WHERE graph_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (graph_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, graph_id, conversation_id, status, state_json, created_at, updated_at FROM graph_runs ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [
            {
                "id": row["id"],
                "graphId": row["graph_id"],
                "conversationId": row["conversation_id"],
                "status": row["status"],
                "state": json.loads(row["state_json"]),
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    @contextmanager
    def _tracker_write(self) -> Iterator[None]:
        if self.read_only_workspace:
            raise ValueError("Tracker writes require a writable wiki workspace")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def _tracker_config_row(self, root: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM tracker_config WHERE workspace_root = ?", (root,)
        ).fetchone()

    @staticmethod
    def _tracker_config_view(row: sqlite3.Row | None) -> dict[str, Any]:
        config = {
            key: json.loads(row[f"{key}_json"] if row else default)
            for key, default in _TRACKER_CONFIG_JSON.items()
        }
        config.update(
            stalled_weeks=row["stalled_weeks"] if row else 2,
            drop_weeks=row["drop_weeks"] if row else 1,
            auto_sync_on_ingest=bool(row and row["auto_sync_on_ingest"]),
        )
        return config

    def tracker_config(self, root: str) -> dict[str, Any]:
        with self._lock:
            return self._tracker_config_view(self._tracker_config_row(str(root)))

    def tracker_revision(self, root: str) -> int:
        with self._lock:
            row = self._tracker_config_row(str(root))
            return row["revision"] if row else 0

    def _ensure_tracker_config(self, root: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO tracker_config(workspace_root, updated_at) VALUES (?, ?)",
            (root, time.time()),
        )

    def save_tracker_config(self, root: str, patch: dict[str, Any]) -> dict[str, Any]:
        root = str(root)
        _validate_tracker_config(patch)
        with self._tracker_write():
            self._ensure_tracker_config(root)
            existing = self._tracker_config_view(self._tracker_config_row(root))
            changed = {key for key, value in patch.items() if value != existing[key]}
            reproject = bool({"source_folders", "subject_keywords", "department_aliases"} & changed)
            values = {
                (f"{key}_json" if key in _TRACKER_CONFIG_JSON else key):
                (json.dumps(value, ensure_ascii=False) if key in _TRACKER_CONFIG_JSON else value)
                for key, value in patch.items()
            }
            values["updated_at"] = time.time()
            assignments = ", ".join(f"{key} = ?" for key in values)
            self._conn.execute(
                f"UPDATE tracker_config SET {assignments} WHERE workspace_root = ?",
                (*values.values(), root),
            )
            if changed:
                self._bump_tracker_revision(root, sync=reproject)
            if {"department_aliases", "source_folders"} & changed:
                effective_aliases = patch.get("department_aliases", existing["department_aliases"])
                effective_folders = patch.get("source_folders", existing["source_folders"])
                sources = self._conn.execute(
                    "SELECT * FROM tracker_processed_sources WHERE workspace_root = ?", (root,)
                ).fetchall()
                self._conn.executemany(
                    "UPDATE tracker_processed_sources SET department = ? WHERE workspace_root = ? AND source_path = ?",
                    ((tracker_department_hint(
                        source["source_path"],
                        source["subject"],
                        source["sender"],
                        "" if (source["raw_department"] == "미분류" or is_generic_folder_name(source["raw_department"]))
                        else source["raw_department"],
                        effective_aliases,
                        source_folders=effective_folders,
                    ), root, source["source_path"]) for source in sources),
                )
            if reproject:
                self._project_tracker(root)
        return {**existing, **patch}

    def refresh_tracker_source_departments(
        self,
        root: str,
        updates: dict[str, tuple[str, str]],
        *,
        reproject: bool = True,
    ) -> dict[str, Any]:
        """Update stored source departments without LLM re-extraction and reproject affected items."""
        root = str(root)
        if not updates:
            return {"updatedSources": 0, "updatedPaths": []}
        with self._tracker_write():
            existing_rows = {
                row["source_path"]: (row["department"], row["raw_department"])
                for row in self._conn.execute(
                    "SELECT source_path, department, raw_department FROM tracker_processed_sources WHERE workspace_root = ?",
                    (root,),
                ).fetchall()
            }
            source_params: list[tuple[str, str, str, str]] = []
            obs_params: list[tuple[str, str, str]] = []
            updated_paths: list[str] = []
            for path, (department, raw_department) in updates.items():
                current = existing_rows.get(path)
                if current is None or current == (department, raw_department):
                    continue
                source_params.append((department, raw_department, root, path))
                obs_params.append((department, root, path))
                updated_paths.append(path)
            if not source_params:
                return {"updatedSources": 0, "updatedPaths": []}
            self._conn.executemany(
                """UPDATE tracker_processed_sources
                   SET department = ?, raw_department = ?
                   WHERE workspace_root = ? AND source_path = ?""",
                source_params,
            )
            self._conn.executemany(
                """UPDATE tracker_observations
                   SET department = ?
                   WHERE workspace_root = ? AND source_path = ? AND raw_department = ''""",
                obs_params,
            )
            self._bump_tracker_revision(root, sync=True, dirty=not reproject)
            if reproject:
                self._project_tracker(root)
        return {"updatedSources": len(updated_paths), "updatedPaths": sorted(updated_paths)}

    def _tracker_source_row(self, root: str, source_path: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM tracker_processed_sources WHERE workspace_root = ? AND source_path = ?",
            (root, source_path),
        ).fetchone()

    def tracker_sync_source(self, root: str, source_path: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._tracker_source_row(str(root), source_path)
            return dict(row) if row else None

    def tracker_snapshot(self, root: str) -> dict[str, Any]:
        """Read one consistent ledger snapshot, even across distinct store connections."""
        root = str(root)
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            row = self._tracker_config_row(root)
            config = self._tracker_config_view(row)
            items = self._conn.execute(
                "SELECT * FROM tracker_items WHERE workspace_root = ? ORDER BY created_at, id", (root,)
            ).fetchall()
            sources = self._conn.execute(
                """SELECT * FROM tracker_processed_sources WHERE workspace_root = ?
                   ORDER BY received_at, source_path""",
                (root,),
            ).fetchall()
            mentions = self._conn.execute(
                """SELECT m.*, s.received_at FROM tracker_mentions m
                   JOIN tracker_processed_sources s USING (workspace_root, source_path)
                   WHERE m.workspace_root = ?
                   ORDER BY m.report_date, s.received_at, m.source_path, m.source_position""",
                (root,),
            ).fetchall()
            coverage = self._conn.execute(
                """SELECT DISTINCT o.source_path, o.raw_department, o.report_week, s.department
                   FROM tracker_observations o
                   JOIN tracker_processed_sources s USING (workspace_root, source_path)
                   WHERE o.workspace_root = ? AND o.source_sha256 = s.sha256 AND s.excluded = 0""",
                (root,),
            ).fetchall()
        aliases = config["department_aliases"]
        return {
            "config": config,
            "revision": row["revision"] if row else 0,
            "sync_revision": row["sync_revision"] if row else 0,
            "projection_dirty": bool(row and row["projection_dirty"]),
            "items": [dict(item) for item in items],
            "sources": [dict(source) for source in sources],
            "mentions": [dict(mention) for mention in mentions],
            "coverage": [
                {
                    "source_path": entry["source_path"],
                    "department": normalize_tracker_department(entry["raw_department"], aliases)
                    if entry["raw_department"] else entry["department"],
                    "report_week": entry["report_week"],
                } for entry in coverage
            ],
        }

    def _migrate_tracker_schema(self) -> None:
        """Import the 1x ledger once, preserving its existing item IDs and edits."""
        additions = {
            "tracker_config": {
                "sync_revision": "INTEGER NOT NULL DEFAULT 0",
                "projection_dirty": "INTEGER NOT NULL DEFAULT 0",
            },
            "tracker_processed_sources": {
                "raw_department": "TEXT NOT NULL DEFAULT ''",
                "conversation_id": "TEXT NOT NULL DEFAULT ''",
                "skipped_count": "INTEGER NOT NULL DEFAULT 0",
                "warnings_json": "TEXT NOT NULL DEFAULT '[]'",
            },
            "tracker_mentions": {
                "observation_id": "TEXT NOT NULL DEFAULT ''",
                "department": "TEXT NOT NULL DEFAULT ''",
                "raw_department": "TEXT NOT NULL DEFAULT ''",
                "line_start": "INTEGER NOT NULL DEFAULT 0",
                "conversation_id": "TEXT NOT NULL DEFAULT ''",
            },
        }
        legacy = False
        for table, columns in additions.items():
            present = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in columns.items():
                if name not in present:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    legacy = legacy or table == "tracker_config"
        if not legacy:
            return
        self._conn.execute("UPDATE tracker_processed_sources SET raw_department = department")
        self._conn.execute(
            """INSERT INTO tracker_extraction_cache(workspace_root, source_path, sha256, skipped_count, warnings_json)
               SELECT workspace_root, source_path, sha256, 0, '[]' FROM tracker_processed_sources WHERE sha256 <> ''"""
        )
        self._conn.execute(
            """INSERT INTO tracker_observations
               SELECT m.id, m.workspace_root, m.source_path, m.source_sha256, m.source_position,
                      s.department, '', COALESCE(i.title, target.title), m.owner, m.analysis_status,
                      m.summary, m.next_action, m.due_date, m.evidence_quote, 0, '',
                      m.report_week, m.report_date, s.received_at
               FROM tracker_mentions m
               JOIN tracker_processed_sources s USING (workspace_root, source_path)
               JOIN tracker_items target ON target.id = m.item_id
               LEFT JOIN tracker_items i ON i.id = m.origin_item_id"""
        )
        self._conn.execute(
            """INSERT INTO tracker_observation_items
               SELECT id, workspace_root, origin_item_id FROM tracker_mentions"""
        )
        self._conn.execute(
            """INSERT INTO tracker_overrides
               (workspace_root, item_id, manual_status, pinned, note, owner_override, due_date_override,
                title_override, department_override, merged_into, deleted_at)
               SELECT i.workspace_root, i.id, i.manual_status, i.pinned, i.note, i.owner_override,
                      i.due_date_override, i.title,
                      CASE WHEN EXISTS (SELECT 1 FROM tracker_observations o
                                        JOIN tracker_observation_items identity USING (observation_id)
                                        WHERE identity.item_id = i.id AND o.department <> i.department)
                           THEN i.department ELSE NULL END,
                      i.merged_into, i.deleted_at
               FROM tracker_items i"""
        )
        self._conn.execute(
            """INSERT OR IGNORE INTO tracker_config(workspace_root, updated_at)
               SELECT DISTINCT workspace_root, ? FROM tracker_processed_sources""", (time.time(),)
        )
        self._conn.execute("UPDATE tracker_config SET projection_dirty = 1")

    def _tracker_item_rows(self, root: str) -> dict[str, dict[str, Any]]:
        return {row["id"]: dict(row) for row in self._conn.execute(
            "SELECT * FROM tracker_items WHERE workspace_root = ? ORDER BY created_at, id", (root,)
        )}

    @staticmethod
    def _tracker_item_signatures(item: dict[str, Any]) -> set[str]:
        return {item["signature"], *json.loads(item["aliases_json"])}

    def _tracker_override(self, root: str, item_id: str, patch: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO tracker_overrides(workspace_root, item_id) VALUES (?, ?)", (root, item_id)
        )
        if patch:
            assignments = ", ".join(f"{field} = ?" for field in patch)
            self._conn.execute(
                f"UPDATE tracker_overrides SET {assignments} WHERE workspace_root = ? AND item_id = ?",
                (*patch.values(), root, item_id),
            )

    def _upsert_tracker_source(
        self, root: str, source: dict[str, Any], *, excluded: bool, processed_at: float | None,
    ) -> None:
        self._conn.execute(
            """INSERT INTO tracker_processed_sources
               (workspace_root, source_path, sha256, report_week, report_date, department,
                received_at, subject, sender, excluded, processed_at,
                raw_department, conversation_id, skipped_count, warnings_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(workspace_root,source_path) DO UPDATE SET
                   sha256 = excluded.sha256, report_week = excluded.report_week,
                   report_date = excluded.report_date, department = excluded.department,
                   received_at = excluded.received_at, subject = excluded.subject,
                   sender = excluded.sender, excluded = excluded.excluded,
                   processed_at = excluded.processed_at, raw_department = excluded.raw_department,
                   conversation_id = excluded.conversation_id, skipped_count = excluded.skipped_count,
                   warnings_json = excluded.warnings_json""",
            (root, *(source[key] for key in _TRACKER_SOURCE_FIELDS), excluded, processed_at,
             source.get("raw_department", source["department"]), source.get("conversation_id", ""),
             source.get("skipped_count", 0), source.get("warnings_json", "[]")),
        )

    def tracker_cached_extraction(self, root: str, source_path: str, sha256: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """SELECT skipped_count, warnings_json FROM tracker_extraction_cache
                   WHERE workspace_root = ? AND source_path = ? AND sha256 = ?""",
                (str(root), source_path, sha256),
            ).fetchone()
            return dict(row) if row is not None else None

    def tracker_cached_observations(
        self, root: str, sha256: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        """Read a same-byte extraction so a duplicate report can bind its own metadata."""
        root = str(root)
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            cached = self._conn.execute(
                """SELECT cache.* FROM tracker_extraction_cache cache
                   LEFT JOIN tracker_processed_sources source USING (workspace_root, source_path, sha256)
                   WHERE cache.workspace_root = ? AND cache.sha256 = ?
                   ORDER BY source.processed_at DESC, cache.source_path LIMIT 1""",
                (root, sha256),
            ).fetchone()
            if cached is None:
                return None
            fields = ", ".join(_TRACKER_OBSERVATION_FIELDS)
            observations = self._conn.execute(
                f"""SELECT {fields} FROM tracker_observations
                    WHERE workspace_root = ? AND source_path = ? AND source_sha256 = ?
                    ORDER BY source_position""",
                (root, cached["source_path"], sha256),
            ).fetchall()
        return [dict(observation) for observation in observations], {
            "skipped_count": cached["skipped_count"], "warnings_json": cached["warnings_json"],
        }

    def replace_tracker_source(
        self,
        root: str,
        source: dict[str, Any],
        observations: Iterable[dict[str, Any]] | None,
        *,
        expected_source: dict[str, Any] | None | object = _UNSET,
        expected_revision: int | None = None,
        reproject: bool = True,
    ) -> bool:
        """Publish one hash's immutable facts after checking the discovery snapshot."""
        root = str(root)
        source_path = source["source_path"]
        with self._tracker_write():
            previous = self._tracker_source_row(root, source_path)
            if previous and previous["excluded"]:
                return False
            if expected_source is not _UNSET and expected_source != (dict(previous) if previous else None):
                return False
            config = self._tracker_config_row(root)
            if expected_revision is not None and expected_revision != (config["sync_revision"] if config else 0):
                return False
            if observations is None:
                cached = self.tracker_cached_extraction(root, source_path, source["sha256"])
                if cached is None:
                    return False
                source = {**source, **cached}
            else:
                self._write_tracker_observations(root, source, observations)
            self._upsert_tracker_source(root, source, excluded=False, processed_at=time.time())
            self._bump_tracker_revision(root, dirty=True)
            if reproject:
                self._project_tracker(root)
            return True

    def _write_tracker_observations(
        self, root: str, source: dict[str, Any], observations: Iterable[dict[str, Any]],
    ) -> None:
        path, sha = source["source_path"], source["sha256"]
        previous = self._conn.execute(
            """SELECT o.evidence_quote, o.title, o.line_start, identity.item_id
               FROM tracker_observations o
               JOIN tracker_observation_items identity ON identity.observation_id = o.observation_id
               JOIN tracker_processed_sources s ON s.workspace_root = o.workspace_root AND s.source_path = o.source_path
               WHERE o.workspace_root = ? AND o.source_path = ? AND o.source_sha256 = s.sha256""",
            (root, path),
        ).fetchall()
        by_quote = defaultdict(set)
        by_title = defaultdict(set)
        by_line = defaultdict(list)
        for row in previous:
            by_quote[row["evidence_quote"]].add(row["item_id"])
            by_title[_tracker_signature("", row["title"])].add(row["item_id"])
            if row["line_start"]:
                by_line[row["line_start"]].append(row)
        active_ids = set()
        rows = []
        identities = []
        for position, row in enumerate(observations):
            quote = row["evidence_quote"]
            if not isinstance(quote, str) or not quote.strip() or row["analysis_status"] not in _TRACKER_STATUSES:
                raise ValueError("Invalid tracker observation")
            values = (
                root, path, sha, position,
                *(row.get(key, source["department"] if key == "department" else 0 if key == "line_start" else "")
                  for key in _TRACKER_OBSERVATION_FIELDS),
                source.get("conversation_id", ""), source["report_week"], source["report_date"], source["received_at"],
            )
            observation_id = hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
            active_ids.add(observation_id)
            rows.append((observation_id, *values))
            title_ids = by_title[_tracker_signature("", row["title"])]
            quote_ids = by_quote[quote]
            if len(quote_ids) == 1:
                previous_ids = quote_ids
            elif len(title_ids) == 1:
                previous_ids = title_ids
            else:
                previous_ids = title_ids & quote_ids
            if not previous_ids:
                previous_ids = {
                    entry["item_id"] for entry in by_line.get(row.get("line_start"), ())
                    if tracker_text_similarity(entry["title"], row["title"]) >= .86
                }
            if len(previous_ids) == 1:
                identities.append((observation_id, root, next(iter(previous_ids))))
        self._conn.executemany(
            f"""INSERT OR IGNORE INTO tracker_observations
                (observation_id, workspace_root, source_path, source_sha256, source_position,
                 {", ".join(_TRACKER_OBSERVATION_FIELDS)}, conversation_id, report_week, report_date, received_at)
                VALUES ({", ".join("?" for _ in range(19))})""",
            rows,
        )
        self._conn.executemany(
            "INSERT OR IGNORE INTO tracker_observation_items(observation_id, workspace_root, item_id) VALUES (?,?,?)",
            identities,
        )
        obsolete = self._conn.execute(
            """SELECT observation_id FROM tracker_observations
               WHERE workspace_root = ? AND source_path = ? AND source_sha256 = ?""",
            (root, path, sha),
        ).fetchall()
        self._conn.executemany(
            "DELETE FROM tracker_observations WHERE observation_id = ?",
            ((row["observation_id"],) for row in obsolete if row["observation_id"] not in active_ids),
        )
        self._conn.execute(
            """INSERT OR REPLACE INTO tracker_extraction_cache
               (workspace_root, source_path, sha256, skipped_count, warnings_json) VALUES (?, ?, ?, ?, ?)""",
            (root, path, sha, source.get("skipped_count", 0), source.get("warnings_json", "[]")),
        )

    def _tracker_observation_rows(self, root: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute(
            """SELECT o.*, s.department AS source_department, s.raw_department AS source_raw_department,
                      s.subject AS source_subject, identity.item_id AS previous_item
               FROM tracker_observations o
               JOIN tracker_processed_sources s USING (workspace_root, source_path)
               LEFT JOIN tracker_observation_items identity USING (observation_id)
               WHERE o.workspace_root = ? AND o.source_sha256 = s.sha256 AND s.excluded = 0
               ORDER BY o.report_date, o.received_at, o.source_path, o.source_position""",
            (root,),
        )]

    @staticmethod
    def _tracker_merge_target(overrides: dict[str, dict[str, Any]], item_id: str) -> str:
        while overrides.get(item_id, {}).get("merged_into"):
            item_id = overrides[item_id]["merged_into"]
        return item_id

    def _tracker_projection_input(self, root: str) -> tuple:
        config = self._tracker_config_view(self._tracker_config_row(root))
        aliases = config["department_aliases"]
        overrides = {row["item_id"]: dict(row) for row in self._conn.execute(
            "SELECT * FROM tracker_overrides WHERE workspace_root = ?", (root,)
        )}
        suppressed = {row["signature"]: row["item_id"] for row in self._conn.execute(
            "SELECT * FROM tracker_suppressed_signatures WHERE workspace_root = ?", (root,)
        )}
        protected = {*overrides, *(row["merged_into"] for row in overrides.values() if row["merged_into"]),
                     *suppressed.values()}
        observations = self._tracker_observation_rows(root)
        if config["source_folders"]:
            folders = tuple(folder.rstrip("/") + "/" for folder in config["source_folders"])
            observations = [row for row in observations if row["source_path"].startswith(folders)]
        if config["subject_keywords"]:
            keywords = tuple(keyword.casefold() for keyword in config["subject_keywords"])
            observations = [row for row in observations
                            if any(keyword in row["source_subject"].casefold() for keyword in keywords)]
        for order, row in enumerate(observations):
            raw_dept = row["raw_department"]
            row["department"] = normalize_tracker_department(raw_dept, aliases) if raw_dept else row["source_department"]
            row["order"] = order
            row["signature"] = _tracker_signature(row["department"], row["title"])
            row["raw_signature"] = _tracker_signature(
                raw_dept or row["source_raw_department"] or row["source_department"], row["title"]
            )
            suppressed_item = suppressed.get(row["signature"]) or suppressed.get(row["raw_signature"])
            row["suppressed_item"] = suppressed_item
            item_id = suppressed_item or row["previous_item"]
            if item_id in protected:
                row["protected_id"] = self._tracker_merge_target(overrides, item_id)
        decisions = {(row["previous_id"], row["current_id"]): bool(row["linked"]) for row in self._conn.execute(
            "SELECT * FROM tracker_match_decisions WHERE workspace_root = ?", (root,)
        )}
        return observations, overrides, suppressed, decisions

    def get_tracker_title_vectors(
        self, root: str, model_key: str, title_hashes: list[str],
    ) -> dict[str, tuple[float, ...]]:
        if not title_hashes or not model_key:
            return {}
        root = str(root)
        found: dict[str, tuple[float, ...]] = {}
        with self._lock:
            for start in range(0, len(title_hashes), 400):
                chunk = title_hashes[start:start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""SELECT title_hash, vector_json FROM tracker_title_vectors
                        WHERE workspace_root = ? AND model_key = ? AND title_hash IN ({placeholders})""",
                    (root, model_key, *chunk),
                ).fetchall()
                for row in rows:
                    try:
                        parsed = json.loads(row["vector_json"])
                        if isinstance(parsed, list) and parsed:
                            found[row["title_hash"]] = tuple(float(v) for v in parsed)
                    except (TypeError, ValueError):
                        continue
        return found

    def put_tracker_title_vectors(
        self, root: str, model_key: str, vectors: dict[str, tuple[float, ...]],
    ) -> None:
        if not vectors or not model_key or self.read_only_workspace:
            return
        root = str(root)
        now = time.time()
        rows = [
            (root, model_key, title_hash, json.dumps(list(vec), separators=(",", ":")), now)
            for title_hash, vec in vectors.items()
            if vec
        ]
        if not rows:
            return
        with self._tracker_write():
            self._conn.executemany(
                """INSERT INTO tracker_title_vectors (workspace_root, model_key, title_hash, vector_json, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(workspace_root, model_key, title_hash)
                   DO UPDATE SET vector_json = excluded.vector_json, updated_at = excluded.updated_at""",
                rows,
            )

    def reproject_tracker(self, root: str, *, llm=None, cancel_check=None) -> None:
        """Plan optional sync-time tie-breaks outside the ledger's write lock."""
        root = str(root)
        if llm is None or (cancel_check and cancel_check()):
            with self._tracker_write():
                self._project_tracker(root)
            return
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            revision = self.tracker_revision(root)
            observations, _, _, decisions = self._tracker_projection_input(root)
        titles = list(dict.fromkeys(row["title"] for row in observations))
        vectors = tracker_title_vectors(Path(root), titles, cancel_check, store=self)
        _, pairs, _ = cluster_tracker_observations(observations, decisions, vectors, collect_pairs=True)
        picked = resolve_tracker_pairs(llm, pairs, cancel_check)
        with self._tracker_write():
            if self.tracker_revision(root) == revision:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO tracker_match_decisions VALUES (?, ?, ?, ?)",
                    ((root, *pair["edge"], picked[pair["pair_id"]])
                     for pair in pairs if pair["pair_id"] in picked),
                )
                self._project_tracker(root, vectors)
            else:
                # A concurrent edit has changed the local projection inputs.
                self._project_tracker(root)

    def _project_tracker(self, root: str, vectors: dict | None = None) -> None:
        observations, overrides, suppressed, decisions = self._tracker_projection_input(root)
        items = self._tracker_item_rows(root)
        groups, _, semantic_links = cluster_tracker_observations(observations, decisions, vectors or {})
        self._conn.executemany(
            "INSERT OR IGNORE INTO tracker_match_decisions VALUES (?, ?, ?, 1)",
            ((root, *edge) for edge in semantic_links),
        )
        projections = defaultdict(list)
        suppressed_ids = set(suppressed.values())
        used = set()
        memberships = []
        now = time.time()
        for group in groups:
            anchor = next((row["protected_id"] for row in group if row.get("protected_id")), "")
            preferred = next((row["previous_item"] for row in group
                              if row["previous_item"] and row["previous_item"] not in used), "")
            origin = anchor or preferred
            if not origin:
                seed = group[0]["observation_id"]
                origin = f"act_{seed[:24]}"
                if origin in used:
                    origin = f"act_{seed}"
            used.add(origin)
            target = self._tracker_merge_target(overrides, origin)
            for row in group:
                row_origin = row["previous_item"] or origin
                if self._tracker_merge_target(overrides, row_origin) != target:
                    row_origin = origin
                row["origin_item_id"] = row_origin
                memberships.append((row["observation_id"], root, row_origin))
            if target not in items and target in suppressed_ids:
                continue
            projections[target].extend(group)
        self._conn.execute("DELETE FROM tracker_mentions WHERE workspace_root = ?", (root,))
        self._conn.executemany(
            """INSERT INTO tracker_observation_items VALUES (?, ?, ?)
               ON CONFLICT(observation_id) DO UPDATE SET item_id = excluded.item_id
               WHERE item_id <> excluded.item_id""",
            memberships,
        )
        projected_mentions = []
        for item_id, rows in projections.items():
            rows.sort(key=lambda row: row["order"])
            item = items.get(item_id, {})
            override = overrides.get(item_id, {})
            first, latest = rows[0], rows[-1]
            title = override.get("title_override") or first["title"]
            department = override.get("department_override") or latest["department"]
            owner_override = override.get("owner_override")
            due_date_override = override.get("due_date_override")
            owner = owner_override if owner_override is not None else next(
                (row["owner"] for row in reversed(rows) if row["owner"]), ""
            )
            due_date = due_date_override if due_date_override is not None else next(
                (row["due_date"] for row in reversed(rows) if row["due_date"]), ""
            )
            signature = _tracker_signature(department, title)
            signatures = {row[key] for row in rows for key in ("signature", "raw_signature")}
            if item:
                signatures.update(self._tracker_item_signatures(item))
            aliases = json.dumps(sorted(signatures - {signature}), ensure_ascii=False)
            self._save_tracker_item({
                "id": item_id, "workspace_root": root, "department": department, "title": title,
                "signature": signature, "aliases_json": aliases, "owner": owner, "due_date": due_date,
                "first_seen_week": first["report_week"], "last_seen_week": latest["report_week"],
                "analysis_status": latest["analysis_status"], "latest_next_action": latest["next_action"],
                "manual_status": override.get("manual_status"), "pinned": override.get("pinned", 0),
                "note": override.get("note", ""), "owner_override": owner_override,
                "due_date_override": due_date_override, "merged_into": None, "deleted_at": override.get("deleted_at"),
                "created_at": item.get("created_at", now), "updated_at": now,
            })
            if override.get("deleted_at") is not None:
                self._suppress_tracker_signatures(root, item_id, {signature, *signatures})
            for row in rows:
                projected_mentions.append((
                    row["observation_id"], item_id, row["origin_item_id"], root, row["report_week"],
                    row["report_date"], row["source_path"], row["source_sha256"], row["source_position"],
                    row["analysis_status"], row["summary"], row["next_action"], row["owner"], row["due_date"],
                    row["evidence_quote"], row["observation_id"], row["department"], row["raw_department"],
                    row["line_start"], row["conversation_id"],
                ))
        self._conn.executemany(
            """INSERT INTO tracker_mentions
               (id, item_id, origin_item_id, workspace_root, report_week, report_date,
                source_path, source_sha256, source_position, analysis_status, summary,
                next_action, owner, due_date, evidence_quote, observation_id,
                department, raw_department, line_start, conversation_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            projected_mentions,
        )
        for item_id, override in overrides.items():
            if item_id in items and item_id not in projections:
                self._conn.execute(
                    "UPDATE tracker_items SET merged_into = ?, deleted_at = ? WHERE id = ?",
                    (override["merged_into"], override["deleted_at"], item_id),
                )
        self._conn.executemany(
            "DELETE FROM tracker_items WHERE id = ?",
            ((item_id,) for item_id in items if item_id not in projections and item_id not in overrides),
        )
        self._bump_tracker_revision(root, dirty=False)

    def _save_tracker_item(self, item: dict[str, Any]) -> None:
        columns = ", ".join(item)
        parameters = ", ".join("?" for _ in item)
        changes = ", ".join(f"{field} = excluded.{field}" for field in item if field != "id")
        self._conn.execute(
            f"""INSERT INTO tracker_items ({columns}) VALUES ({parameters})
                ON CONFLICT(id) DO UPDATE SET {changes}""",
            tuple(item.values()),
        )

    def _tracker_item(self, root: str, item_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM tracker_items WHERE workspace_root = ? AND id = ?", (root, item_id)
        ).fetchone()
        if row is None or row["merged_into"]:
            raise KeyError(f"Tracker item not found: {item_id}")
        return dict(row)

    def update_tracker_item(self, root: str, item_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        root = str(root)
        _validate_tracker_item(patch)
        with self._tracker_write():
            item = self._tracker_item(root, item_id)
            values = {key: value.strip() if isinstance(value, str) else value for key, value in patch.items()}
            manual_fields = {"owner", "due_date", "title", "department"}
            self._tracker_override(root, item_id, {
                f"{key}_override" if key in manual_fields else key: value for key, value in values.items()
            })
            # The item may be temporarily absent from observations due to an exclusion.
            if values:
                changes = ", ".join(f"{field} = ?" for field in values)
                self._conn.execute(f"UPDATE tracker_items SET {changes} WHERE id = ?", (*values.values(), item_id))
            if item["deleted_at"] is not None:
                self._suppress_tracker_signatures(root, item_id, self._tracker_item_signatures(item) | {
                    _tracker_signature(values.get("department", item["department"]), values.get("title", item["title"])),
                })
            self._project_tracker(root)
            return self._tracker_item(root, item_id)

    def _suppress_tracker_signatures(self, root: str, item_id: str, signatures: set[str]) -> None:
        now = time.time()
        self._conn.executemany(
            """INSERT OR IGNORE INTO tracker_suppressed_signatures
               (workspace_root, signature, item_id, created_at) VALUES (?, ?, ?, ?)""",
            ((root, signature, item_id, now) for signature in signatures),
        )

    def delete_tracker_item(
        self, root: str, item_id: str, *, restore: bool = False, hard: bool = False,
    ) -> dict[str, Any]:
        root = str(root)
        if type(restore) is not bool or type(hard) is not bool or (restore and hard):
            raise ValueError("Choose either tracker item restore or hard delete")
        with self._tracker_write():
            item = self._tracker_item(root, item_id)
            if restore:
                self._conn.execute(
                    "DELETE FROM tracker_suppressed_signatures WHERE workspace_root = ? AND item_id = ?", (root, item_id)
                )
            else:
                self._suppress_tracker_signatures(root, item_id, self._tracker_item_signatures(item))
            if hard:
                overrides = {row["item_id"]: dict(row) for row in self._conn.execute(
                    "SELECT * FROM tracker_overrides WHERE workspace_root = ?", (root,)
                )}
                descendants = {item_id, *(candidate for candidate in overrides
                                if self._tracker_merge_target(overrides, candidate) == item_id)}
                self._conn.executemany("DELETE FROM tracker_items WHERE id = ?", ((value,) for value in descendants))
                self._conn.executemany(
                    "DELETE FROM tracker_overrides WHERE workspace_root = ? AND item_id = ?",
                    ((root, value) for value in descendants),
                )
            else:
                self._tracker_override(root, item_id, {"deleted_at": None if restore else item["deleted_at"] or time.time()})
            self._project_tracker(root)
            return {"id": item_id, "hard": True} if hard else self._tracker_item(root, item_id)

    def merge_tracker_items(self, root: str, target_id: str, source_ids: list[str]) -> dict[str, Any]:
        root = str(root)
        if not _tracker_strings(source_ids) or not source_ids or target_id in source_ids:
            raise ValueError("Choose a target task and one or more different tasks to merge")
        with self._tracker_write():
            target = self._tracker_item(root, target_id)
            sources = [self._tracker_item(root, item_id) for item_id in dict.fromkeys(source_ids)]
            if any(item["deleted_at"] is not None for item in [target, *sources]):
                raise ValueError("Restore deleted tracker items before merging")
            for source in sources:
                self._tracker_override(root, source["id"], {"merged_into": target_id})
            self._project_tracker(root)
            return self._tracker_item(root, target_id)

    def set_tracker_source_excluded(
        self, root: str, source_path: str, excluded: bool, *, source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        root = str(root)
        if type(excluded) is not bool:
            raise ValueError("excluded must be a boolean")
        with self._tracker_write():
            previous = self._tracker_source_row(root, source_path)
            if previous is None:
                if not excluded or source is None or source["source_path"] != source_path:
                    raise KeyError(f"Tracker source not found: {source_path}")
                self._upsert_tracker_source(root, {**source, "sha256": ""}, excluded=True, processed_at=None)
            elif bool(previous["excluded"]) == excluded:
                return dict(previous)
            else:
                self._conn.execute(
                    "UPDATE tracker_processed_sources SET excluded = ? WHERE workspace_root = ? AND source_path = ?",
                    (excluded, root, source_path),
                )
            self._bump_tracker_revision(root, sync=True)
            self._project_tracker(root)
            return dict(self._tracker_source_row(root, source_path))

    def _bump_tracker_revision(self, root: str, *, sync: bool = False, dirty: bool | None = None) -> None:
        self._ensure_tracker_config(root)
        self._conn.execute(
            """UPDATE tracker_config SET revision = revision + 1, updated_at = ?,
                   sync_revision = sync_revision + ?, projection_dirty = COALESCE(?, projection_dirty)
               WHERE workspace_root = ?""",
            (time.time(), sync, dirty, root),
        )

    def purge_tracker(
        self, root: str, *, date_from: str = "", date_to: str = "", reset_all: bool = False, source_path: str = "",
    ) -> dict[str, int]:
        root = str(root)
        if type(reset_all) is not bool:
            raise ValueError("resetAll must be a boolean")
        if (date_from != "" and not _tracker_date(date_from)) or (date_to != "" and not _tracker_date(date_to)):
            raise ValueError("Tracker purge dates must use YYYY-MM-DD")
        if date_from and date_to and date_to < date_from:
            raise ValueError("Tracker purge end date precedes its start date")
        if sum((reset_all, bool(date_from or date_to), bool(source_path))) != 1:
            raise ValueError("Choose a source, a date range or reset all tracker data")
        with self._tracker_write():
            self._bump_tracker_revision(root, sync=True)
            if reset_all:
                mentions = self._conn.execute("DELETE FROM tracker_mentions WHERE workspace_root = ?", (root,)).rowcount
                sources = self._conn.execute(
                    "DELETE FROM tracker_processed_sources WHERE workspace_root = ?", (root,)
                ).rowcount
                for table in ("items", "observations", "extraction_cache", "overrides", "suppressed_signatures", "title_vectors"):
                    self._conn.execute(f"DELETE FROM tracker_{table} WHERE workspace_root = ?", (root,))
                self._bump_tracker_revision(root, dirty=False)
                return {"sources": sources, "mentions": mentions}
            if source_path:
                criteria, args = "workspace_root = ? AND source_path = ?", (root, source_path)
            else:
                criteria = "workspace_root = ? AND (? = '' OR report_date >= ?) AND (? = '' OR report_date <= ?)"
                args = (root, date_from, date_from, date_to, date_to)
            paths = self._conn.execute(
                f"SELECT source_path FROM tracker_processed_sources WHERE {criteria}", args
            ).fetchall()
            keys = [(root, row["source_path"]) for row in paths]
            self._conn.executemany(
                "DELETE FROM tracker_observations WHERE workspace_root = ? AND source_path = ?", keys
            )
            self._conn.executemany(
                "DELETE FROM tracker_extraction_cache WHERE workspace_root = ? AND source_path = ?", keys
            )
            mentions = self._conn.execute(f"DELETE FROM tracker_mentions WHERE {criteria}", args).rowcount
            sources = self._conn.execute(
                f"DELETE FROM tracker_processed_sources WHERE {criteria} AND excluded = 0", args
            ).rowcount
            sources += self._conn.execute(
                f"""UPDATE tracker_processed_sources
                    SET sha256 = '', processed_at = NULL, skipped_count = 0, warnings_json = '[]'
                    WHERE {criteria} AND excluded = 1 AND sha256 <> ''""", args,
            ).rowcount
            self._project_tracker(root)
        return {"sources": sources, "mentions": mentions}

    def close(self) -> None:
        with self._lock:
            self._conn.close()
