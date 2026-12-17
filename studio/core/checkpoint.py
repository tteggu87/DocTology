"""Lightweight stdlib-SQLite LangGraph checkpointer for Studio v2.

Provides persistent LangGraph checkpoints (`state/studio_checkpoints.sqlite`) in
`wiki` mode without requiring `langgraph-checkpoint-sqlite`, and falls back to
`InMemorySaver` in read-only `project` mode so zero files are written to disk.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    WRITES_IDX_MAP,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from langgraph.checkpoint.memory import InMemorySaver

_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT NOT NULL,
    checkpoint BLOB NOT NULL,
    metadata_type TEXT NOT NULL,
    metadata BLOB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT NOT NULL,
    value BLOB NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
"""


_SPECIAL_WRITE_INDICES = {"__no_writes__": min(WRITES_IDX_MAP.values(), default=0) - 1, **WRITES_IDX_MAP}


class StudioSqliteSaver(BaseCheckpointSaver):
    """Thread-safe SQLite implementation of LangGraph BaseCheckpointSaver."""

    def __init__(self, db_path: Path | str) -> None:
        super().__init__()
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            with self._conn:
                for channel, idx in _SPECIAL_WRITE_INDICES.items():
                    self._conn.execute(
                        """INSERT OR REPLACE INTO checkpoint_writes
                           (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value, task_path)
                           SELECT thread_id, checkpoint_ns, checkpoint_id, task_id, ?, channel, type, value, task_path
                           FROM checkpoint_writes AS legacy
                           WHERE idx >= 0 AND channel = ? AND NOT EXISTS (
                               SELECT 1 FROM checkpoint_writes AS current
                               WHERE (current.thread_id, current.checkpoint_ns, current.checkpoint_id,
                                      current.task_id, current.idx) =
                                     (legacy.thread_id, legacy.checkpoint_ns, legacy.checkpoint_id, legacy.task_id, ?))
                           ORDER BY idx""",
                        (idx, channel, idx),
                    )
                    self._conn.execute("DELETE FROM checkpoint_writes WHERE idx >= 0 AND channel = ?", (channel,))

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def _load_writes(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[tuple[str, str, Any]]:
        rows = self._conn.execute(
            """
            SELECT task_id, channel, type, value
            FROM checkpoint_writes
            WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?
            ORDER BY task_id, idx
            """,
            (thread_id, checkpoint_ns, checkpoint_id),
        ).fetchall()
        writes: list[tuple[str, str, Any]] = []
        for row in rows:
            val = self.serde.loads_typed((row["type"], row["value"]))
            writes.append((row["task_id"], row["channel"], val))
        return writes

    def _row_to_tuple(self, row: sqlite3.Row) -> CheckpointTuple:
        thread_id = row["thread_id"]
        checkpoint_ns = row["checkpoint_ns"]
        checkpoint_id = row["checkpoint_id"]
        parent_id = row["parent_checkpoint_id"]
        checkpoint = self.serde.loads_typed((row["type"], row["checkpoint"]))
        metadata = self.serde.loads_typed((row["metadata_type"], row["metadata"]))
        pending_writes = self._load_writes(thread_id, checkpoint_ns, checkpoint_id)
        config: RunnableConfig = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }
        parent_config: RunnableConfig | None = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": parent_id,
                }
            }
            if parent_id
            else None
        )
        return CheckpointTuple(
            config=config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending_writes,
        )

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        configurable = config.get("configurable", {})
        thread_id = str(configurable.get("thread_id", ""))
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        checkpoint_id = get_checkpoint_id(config)
        with self._lock:
            if checkpoint_id:
                row = self._conn.execute(
                    """
                    SELECT * FROM checkpoints
                    WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?
                    """,
                    (thread_id, checkpoint_ns, checkpoint_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM checkpoints
                    WHERE thread_id = ? AND checkpoint_ns = ?
                    ORDER BY checkpoint_id DESC
                    LIMIT 1
                    """,
                    (thread_id, checkpoint_ns),
                ).fetchone()
            return self._row_to_tuple(row) if row is not None else None

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        clauses: list[str] = []
        params: list[Any] = []
        if config:
            configurable = config.get("configurable", {})
            if "thread_id" in configurable:
                clauses.append("thread_id = ?")
                params.append(str(configurable["thread_id"]))
            if "checkpoint_ns" in configurable:
                clauses.append("checkpoint_ns = ?")
                params.append(str(configurable["checkpoint_ns"]))
            cid = get_checkpoint_id(config)
            if cid:
                clauses.append("checkpoint_id = ?")
                params.append(cid)
        if before:
            before_id = get_checkpoint_id(before)
            if before_id:
                clauses.append("checkpoint_id < ?")
                params.append(before_id)

        sql = "SELECT * FROM checkpoints"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY checkpoint_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            tuples = [self._row_to_tuple(row) for row in rows]

        for item in tuples:
            if filter:
                meta = item.metadata or {}
                if not all(meta.get(k) == v for k, v in filter.items()):
                    continue
            yield item

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        configurable = config.get("configurable", {})
        thread_id = str(configurable["thread_id"])
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        checkpoint_id = str(checkpoint["id"])
        parent_id = configurable.get("checkpoint_id")

        ckpt_type, ckpt_blob = self.serde.dumps_typed(checkpoint)
        meta_type, meta_blob = self.serde.dumps_typed(get_checkpoint_metadata(config, metadata))

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata_type, metadata)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread_id,
                        checkpoint_ns,
                        checkpoint_id,
                        str(parent_id) if parent_id else None,
                        ckpt_type,
                        ckpt_blob,
                        meta_type,
                        meta_blob,
                    ),
                )
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        configurable = config.get("configurable", {})
        thread_id = str(configurable["thread_id"])
        checkpoint_ns = str(configurable.get("checkpoint_ns", ""))
        checkpoint_id = str(configurable["checkpoint_id"])

        regular, special = [], []
        for idx, (channel, value) in enumerate(writes):
            write_idx = _SPECIAL_WRITE_INDICES.get(channel, idx)
            val_type, val_blob = self.serde.dumps_typed(value)
            (special if write_idx < 0 else regular).append(
                (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_blob, task_path)
            )
        with self._lock:
            with self._conn:
                for action, rows in (("IGNORE", regular), ("REPLACE", special)):
                    self._conn.executemany(
                        f"""
                        INSERT OR {action} INTO checkpoint_writes
                        (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value, task_path)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = ?", (thread_id,))
                self._conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,))


def create_checkpointer(workspace_root: Path, *, mode: str = "wiki") -> BaseCheckpointSaver:
    """Create a persistent SQLite checkpointer in wiki mode or read-only InMemorySaver in project mode."""
    if mode != "wiki":
        return InMemorySaver()
    db_path = Path(workspace_root).resolve() / "state" / "studio_checkpoints.sqlite"
    return StudioSqliteSaver(db_path)
