"""Search details belong to one assistant message, including when no citations survive."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio.core.store import StudioStore


class ReadHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = self.root / "state/studio.db"

    def open_store(self):
        store = StudioStore(self.db, workspace_root=self.root)
        self.addCleanup(store.close)
        return store

    def turn(self, store, run_id, path, conversation="thread"):
        return store.append_turn_atomic(
            conversation_id=conversation, workspace_root=str(self.root),
            user_content="동일한 질문", assistant_content="같은 답변", receipts=[],
            warnings=["인용 위치를 찾을 수 없습니다."],
            run_record={
                "run_id": run_id, "graph_id": "wiki_chat", "status": "completed",
                "read_receipts": [{"path": path, "excerpt": "hidden text"}, {"path": path}],
                "candidate_paths": ["raw/not-read.md"],
                "invalidated_citations": [{"path": "raw/invented.md"}],
                "retrieval_usage": {
                    "scanLimited": True, "scanLimit": 400, "scanCount": 399, "scanTotal": 1100,
                    "readCalls": 1, "onnxUsed": True, "lanes": {"onnx": 1, "private": 5},
                    "candidateSources": {"raw/not-read.md": ["scan"]},
                    "evidenceCheck": {"citationStatus": "invalid", "excerpt": "hidden text"},
                },
            },
        )

    def test_uncited_reads_reopen_by_assistant_id_and_stay_out_of_model_context(self):
        store = self.open_store()
        with patch("studio.core.store.time.time", return_value=100):
            a = self.turn(store, "a", "raw/예산.xlsx.extracted.md")
            self.turn(store, "b", "raw/다른 문서.md", "other")
            c = self.turn(store, "c", "raw/변경.md")
        store.close()
        reopened = self.open_store()
        messages = {m["id"]: m for m in reopened.get_conversation("thread")["messages"]}
        self.assertEqual(len(messages), 4)
        for ids, path in ((a, "raw/예산.xlsx.extracted.md"), (c, "raw/변경.md")):
            user = messages[ids["userMessageId"]]
            self.assertNotIn("readPaths", user)
            self.assertNotIn("retrievalUsage", user)
            answer = messages[ids["assistantMessageId"]]
            self.assertEqual(answer["receipts"], [])
            self.assertEqual(answer["readPaths"], [path])
            self.assertEqual(answer["retrievalUsage"], {
                "scanLimited": True, "scanLimit": 400, "scanCount": 399, "scanTotal": 1100,
                "readCalls": 1, "onnxUsed": True, "lanes": {"onnx": 1},
            })
        self.assertNotIn("raw/", str(reopened.chat_context("thread", str(self.root))))
        self.assertTrue(reopened.delete_conversation("thread"))
        self.assertEqual(reopened._conn.execute("SELECT count(*) FROM message_retrieval").fetchone()[0], 1)
        self.assertEqual(reopened.get_conversation("other")["messages"][1]["readPaths"], ["raw/다른 문서.md"])

    def test_old_database_does_not_guess_message_links(self):
        store = self.open_store()
        self.turn(store, "old", "raw/older.md")
        store._conn.execute("DROP TABLE message_retrieval")
        store.close()
        reopened = self.open_store()
        self.turn(reopened, "new", "raw/new.md")
        old, new = [m for m in reopened.get_conversation("thread")["messages"] if m["role"] == "assistant"]
        self.assertNotIn("readPaths", old)
        self.assertNotIn("retrievalUsage", old)
        self.assertEqual(new["readPaths"], ["raw/new.md"])

    def test_retrieval_projection_rolls_back_with_turn(self):
        store = self.open_store()
        store._conn.execute("CREATE TRIGGER block_run BEFORE INSERT ON graph_runs "
                            "BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.turn(store, "a", "raw/note.md")
        self.assertIsNone(store.get_conversation("thread"))
        self.assertEqual(store._conn.execute("SELECT count(*) FROM message_retrieval").fetchone()[0], 0)
