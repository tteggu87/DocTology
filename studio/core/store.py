"""SQLite persistence for Studio v2 conversations, receipts, and graph runs."""
from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid


_MAX_SAFE_TIMING_INT = (1 << 53) - 1
_CHAT_TOOLS = ("filter_meta", "grep_literal", "peek_outline", "read_lines", "traverse_links")
_DRILLDOWN_KINDS = ("identifier", "unread_doc", "truncated_section", "expand_scope")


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
        for check_path in (candidate.parent, candidate):
            if check_path.is_symlink():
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
                """
            )
            self._conn.commit()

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

    def close(self) -> None:
        with self._lock:
            self._conn.close()
