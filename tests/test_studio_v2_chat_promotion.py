"""Studio v2 promotion and chat stream contracts using the HTTP handler in memory."""
from __future__ import annotations

import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from studio.api.documents import _promote_conversation_to_raw
from studio.api.server import StudioServerApp, _make_handler
from studio.core.llm import CallableLLMClient


class StudioChatPromotionTests(unittest.TestCase):
    conversation_id = "conv_promote1"

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.app = StudioServerApp(
            workspace_root=self.root, mode="wiki",
            llm=CallableLLMClient(lambda _: "HBM4 packaging warpage is caused by heat [S1]."),
        )
        self.addCleanup(self.app.close)
        self.handler_class = _make_handler(self.app)

    def post(self, path: str, body: dict) -> tuple[int, bytes, bytes]:
        payload = json.dumps(body).encode("utf-8")
        request = (
            f"POST {path} HTTP/1.1\r\n"
            "Host: 127.0.0.1:8000\r\n"
            "Connection: close\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"X-Studio-Token: {self.app.token}\r\n\r\n"
        ).encode("ascii") + payload
        handler = self.handler_class.__new__(self.handler_class)
        handler.server = SimpleNamespace(server_port=8000)
        handler.rfile, handler.wfile = BytesIO(request), BytesIO()
        handler.handle_one_request()
        headers, _, response = handler.wfile.getvalue().partition(b"\r\n\r\n")
        return int(headers.split(b" ", 2)[1]), headers, response

    def append_turn(self, question: str, answer: str, *, source: str, conversation_id: str | None = None) -> list[str]:
        saved = self.app.store.append_turn_atomic(
            conversation_id=conversation_id or self.conversation_id,
            workspace_root=str(self.root),
            user_content=question,
            assistant_content=answer,
            receipts=[{"path": source, "sha256": "0123456789abcdef"}],
            warnings=[],
            run_record={"status": "completed"},
        )
        return [saved["userMessageId"], saved["assistantMessageId"]]

    def promote(self, **body) -> tuple[int, dict]:
        status, _, response = self.post(f"/api/v2/conversations/{self.conversation_id}/promote", body)
        return status, json.loads(response)

    def test_legacy_promote_omitted_and_null_keep_filename_content_and_response_shape(self) -> None:
        self.append_turn("Initial question", "Initial answer", source="wiki/initial.md")
        self.append_turn("Next question", "Next answer", source="wiki/next.md")
        for body in ({}, {"messageIds": None}):
            with self.subTest(body=body):
                status, result = self.promote(**body)
                self.assertEqual(status, 201)
                self.assertEqual(
                    set(result) - {"rawIndexRefresh", "vectorRefresh"},
                    {"path", "sha256", "bytes", "conversationId"},
                )
                self.assertEqual(result["conversationId"], self.conversation_id)
                self.assertRegex(result["path"], r"^raw/chat-notes/\d{4}-\d{2}-\d{2}-initial-question-promote1\.md$")
                saved = (self.root / result["path"]).read_text(encoding="utf-8")
                self.assertRegex(saved, r"^# Initial question\n\n- 출처 대화: `conv_promote1`\n- 저장 시각 \(UTC\): [^\n]+\n\n")
                self.assertIn(
                    "## 질문\n\nInitial question\n\n## 답변\n\nInitial answer\n\n"
                    "### 검증된 인용\n- `wiki/initial.md` (`0123456789ab`)\n\n"
                    "## 질문\n\nNext question\n\n## 답변\n\nNext answer\n\n"
                    "### 검증된 인용\n- `wiki/next.md` (`0123456789ab`)\n",
                    saved,
                )
                self.assertNotIn("포함 범위", saved)

    def test_partial_promote_retains_chronology_and_selected_receipts(self) -> None:
        self.append_turn("Initial question", "Initial answer", source="wiki/initial.md")
        question_title = "Selected question " * 10
        ids = self.append_turn(f"\n \n{question_title}\nMore question", "Selected answer", source="wiki/selected.md")
        status, result = self.promote(messageIds=[ids[1], ids[0], ids[1]])
        self.assertEqual(status, 201)
        self.assertEqual(result["selectedMessageCount"], 2)
        self.assertEqual(result["totalMessageCount"], 4)
        self.assertIs(result["partial"], True)
        path = self.root / result["path"]
        saved = path.read_text(encoding="utf-8")
        self.assertEqual(saved.splitlines()[0], f"# {question_title[:120]}")
        self.assertIn("- 포함 범위: 선택된 2개 메시지 (전체 4개 중)", saved)
        self.assertIn("## 질문", saved)
        self.assertIn("## 답변", saved)
        self.assertLess(saved.index("## 질문"), saved.index("## 답변"))
        self.assertEqual(saved.count("Selected answer"), 1)
        self.assertIn("- `wiki/selected.md` (`0123456789ab`)", saved)
        self.assertNotIn("Initial", saved)
        self.assertNotIn("wiki/initial.md", saved)
        self.assertEqual(result["sha256"], "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())

    def test_selected_filename_isolated_for_equal_titles_and_stable_for_same_ids(self) -> None:
        first = self.append_turn("Same title", "First answer", source="wiki/first.md")
        second = self.append_turn("Same title", "Second answer", source="wiki/second.md")
        status, first_result = self.promote(messageIds=first)
        self.assertEqual(status, 201)
        status, second_result = self.promote(messageIds=second)
        self.assertEqual(status, 201)
        status, retried = self.promote(messageIds=[first[1], first[0], first[0]])
        self.assertEqual(status, 201)
        self.assertEqual(retried["path"], first_result["path"])
        self.assertNotEqual(first_result["path"], second_result["path"])
        for result, answer in ((first_result, "First answer"), (second_result, "Second answer")):
            self.assertRegex(result["path"], r"-same-title-promote1-[0-9a-f]{12}\.md$")
            self.assertIn(answer, (self.root / result["path"]).read_text(encoding="utf-8"))

        status, selected_all = self.promote(messageIds=second + first, title="Picked title")
        self.assertEqual(status, 201)
        self.assertEqual(selected_all["selectedMessageCount"], 4)
        self.assertEqual(selected_all["totalMessageCount"], 4)
        self.assertIs(selected_all["partial"], False)
        self.assertRegex(selected_all["path"], r"-picked-title-promote1-[0-9a-f]{12}\.md$")
        saved = (self.root / selected_all["path"]).read_text(encoding="utf-8")
        self.assertTrue(saved.startswith("# Picked title\n"))
        self.assertNotIn("포함 범위", saved)

    def test_selected_title_falls_back_to_first_message_then_conversation(self) -> None:
        ids = self.append_turn("Session title", "\n First answer line\nMore answer", source="wiki/answer.md")
        status, result = self.promote(messageIds=[ids[1]])
        self.assertEqual(status, 201)
        saved = (self.root / result["path"]).read_text(encoding="utf-8")
        self.assertTrue(saved.startswith("# First answer line\n"))

        conv = self.app.store.get_conversation(self.conversation_id)
        conv["messages"][1]["content"] = " \n\t"
        result = _promote_conversation_to_raw(self.app, conv, message_ids=[ids[1]])
        saved = (self.root / result["path"]).read_text(encoding="utf-8")
        self.assertTrue(saved.startswith("# Session title\n"))

    def test_invalid_message_ids_return_400_without_saving_any_files(self) -> None:
        ids = self.append_turn("Question", "Answer", source="wiki/current.md")
        foreign_ids = self.append_turn("Different question", "Different answer", source="wiki/other.md",
                                       conversation_id="conv_other")
        for invalid in ("msg_example", 42, {}, [], [None], [ids[0], False], [""], ["missing"], [ids[0], foreign_ids[0]]):
            with self.subTest(messageIds=invalid):
                status, result = self.promote(messageIds=invalid)
                self.assertEqual(status, 400)
                self.assertIn("messageIds", result["error"])
        self.assertFalse((self.root / "raw" / "chat-notes").exists())

    def test_stream_done_returns_persisted_turn_ids_and_carryover(self) -> None:
        (self.root / "wiki" / "hbm4.md").write_text(
            "# HBM4 packaging\n\nHBM4 packaging warpage is caused by heat.\n", encoding="utf-8",
        )
        self.append_turn("HBM4 packaging warpage 원인이 뭐야?", "Heat.", source="wiki/hbm4.md")
        status, headers, data = self.post("/api/v2/chat/stream", {
            "query": "그 원인은?", "conversationId": self.conversation_id, "searchMode": "fast",
        })
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: text/event-stream", headers)
        event, payload = data.strip().split(b"\n\n")[-1].split(b"\n", 1)
        self.assertEqual(event, b"event: done")
        done = json.loads(payload.removeprefix(b"data: "))
        messages = self.app.store.get_conversation(self.conversation_id)["messages"]
        self.assertEqual([msg["role"] for msg in messages[-2:]], ["user", "assistant"])
        self.assertEqual(done["userMessageId"], messages[-2]["id"])
        self.assertEqual(done["assistantMessageId"], messages[-1]["id"])
        self.assertIs(done["retrievalUsage"]["followupCarryover"], True)
        self.assertIs(messages[-1]["retrievalUsage"]["followupCarryover"], True)
        status, promoted = self.promote(messageIds=[done["userMessageId"], done["assistantMessageId"]])
        self.assertEqual(status, 201)
        self.assertEqual(promoted["selectedMessageCount"], 2)


if __name__ == "__main__":
    unittest.main()
