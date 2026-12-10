"""Tests for Studio v2 Batch 2 migration: Raw Source Work Board, Promote Chat to raw/, Diagnostics UI."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


def _make_ingest_llm() -> CallableLLMClient:
    def _respond(_req) -> str:
        return json.dumps(
            {
                "pages": [
                    {
                        "path": "wiki/concepts/alpha-note.md",
                        "title": "알파 노트",
                        "summary": "원본 알파 메모에서 추출한 핵심 요약.",
                        "content": (
                            "# 알파 노트\n\n"
                            "## 핵심 요약\n\n"
                            "원본 [알파 메모](../../raw/alpha.md)에서 정리한 핵심 개념입니다.\n"
                        ),
                    }
                ],
                "log_entry": "알파 메모를 위키 개념 페이지로 반영함",
            },
            ensure_ascii=False,
        )

    return CallableLLMClient(_respond)


def _post_json(url: str, payload: dict, token: str) -> tuple[int, dict]:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-Studio-Token": token},
    )
    try:
        with urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        try:
            body = json.loads(err.read().decode("utf-8"))
            return err.code, body
        finally:
            err.close()


class TestStudioV2Batch2(unittest.TestCase):
    def test_raw_source_board_lifecycle_and_promote_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir(parents=True)
            (root / "wiki").mkdir(parents=True)
            (root / "wiki" / "index.md").write_text("# Index\n\n## Concepts\n", encoding="utf-8")
            (root / "wiki" / "log.md").write_text("# Log\n", encoding="utf-8")
            raw_file = root / "raw" / "alpha.md"
            raw_file.write_text("# 알파 메모\n\n초기 원천 내용입니다.\n", encoding="utf-8")

            app = StudioServerApp(workspace_root=root, mode="wiki", llm=_make_ingest_llm())
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            resolved_root = str(root.resolve())
            try:
                with urlopen(f"{base}/api/v2/session") as resp:
                    token = json.loads(resp.read().decode("utf-8"))["token"]

                # 1. Initial state: raw/alpha.md is 'new'
                with urlopen(f"{base}/api/v2/ingest/sources") as resp:
                    self.assertEqual(resp.status, 200)
                    board = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(board["summary"]["total"], 1)
                self.assertEqual(board["summary"]["certified"], 0)
                self.assertEqual(board["summary"]["needsAttention"], 1)
                self.assertEqual(board["summary"]["progressPct"], 0)
                self.assertEqual(board["sources"][0]["path"], "raw/alpha.md")
                self.assertEqual(board["sources"][0]["status"], "new")

                # 2. Start ingest with requireReview=True -> interrupted -> 'needs_review'
                code, run = _post_json(
                    f"{base}/api/v2/ingest/start",
                    {
                        "sourcePaths": ["raw/alpha.md"],
                        "requireReview": True,
                        "expectedRoot": resolved_root,
                    },
                    token,
                )
                self.assertEqual(code, 202)
                self.assertEqual(run["status"], "interrupted")
                run_id = run["run_id"]

                with urlopen(f"{base}/api/v2/ingest/sources") as resp:
                    board = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(board["sources"][0]["status"], "needs_review")
                self.assertEqual(board["summary"]["certified"], 0)

                # 3. Approve resume -> certified -> 'certified' & 100% progress
                code, resumed = _post_json(
                    f"{base}/api/v2/ingest/resume",
                    {
                        "runId": run_id,
                        "decision": "approve",
                        "expectedRoot": resolved_root,
                    },
                    token,
                )
                self.assertEqual(code, 200)
                self.assertEqual(resumed["status"], "certified")

                with urlopen(f"{base}/api/v2/ingest/sources") as resp:
                    board = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(board["sources"][0]["status"], "certified")
                self.assertEqual(board["summary"]["certified"], 1)
                self.assertEqual(board["summary"]["needsAttention"], 0)
                self.assertEqual(board["summary"]["progressPct"], 100)

                # 4. Mutate raw/alpha.md -> 'changed'
                raw_file.write_text("# 알파 메모\n\n수정된 최신 원천 내용입니다.\n", encoding="utf-8")
                with urlopen(f"{base}/api/v2/ingest/sources") as resp:
                    board = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(board["sources"][0]["status"], "changed")
                self.assertEqual(board["summary"]["needsAttention"], 1)
                self.assertEqual(board["summary"]["progressPct"], 0)

                # 5. Promote saved conversation to raw/chat-notes/
                saved_turn = app.store.append_turn_atomic(
                    conversation_id="conv_batch2test",
                    workspace_root=resolved_root,
                    user_content="알파 개념 핵심만 정리해줘",
                    assistant_content="알파 개념은 원천 기반 위키 정리 대상입니다.",
                    receipts=[{"path": "wiki/concepts/alpha-note.md", "sha256": "abc123def456"}],
                    warnings=[],
                    run_record={"runId": "run_chat_1", "graphName": "wiki_chat", "status": "completed"},
                )
                conv_id = saved_turn["conversationId"]

                code, promoted = _post_json(
                    f"{base}/api/v2/conversations/{conv_id}/promote",
                    {"title": "Alpha Summary Note", "expectedRoot": resolved_root},
                    token,
                )
                self.assertEqual(code, 201)
                self.assertTrue(promoted["path"].startswith("raw/chat-notes/"))
                self.assertTrue(promoted["path"].endswith(".md"))
                promoted_file = root / promoted["path"]
                self.assertTrue(promoted_file.is_file())
                promoted_text = promoted_file.read_text(encoding="utf-8")
                self.assertIn("# Alpha Summary Note", promoted_text)
                self.assertIn("알파 개념 핵심만 정리해줘", promoted_text)
                self.assertIn("wiki/concepts/alpha-note.md", promoted_text)

                # Promoted file appears as 'new' in raw source board
                with urlopen(f"{base}/api/v2/ingest/sources") as resp:
                    board = json.loads(resp.read().decode("utf-8"))
                by_path = {s["path"]: s for s in board["sources"]}
                self.assertIn(promoted["path"], by_path)
                self.assertEqual(by_path[promoted["path"]]["status"], "new")

                # 6. Error handling: 404 unknown conversation & 409 expectedRoot mismatch
                code, _ = _post_json(
                    f"{base}/api/v2/conversations/conv_missing/promote",
                    {"expectedRoot": resolved_root},
                    token,
                )
                self.assertEqual(code, 404)

                code, _ = _post_json(
                    f"{base}/api/v2/conversations/{conv_id}/promote",
                    {"expectedRoot": "/tmp/wrong-root-path"},
                    token,
                )
                self.assertEqual(code, 409)

                # 7. UI elements & strict zero innerHTML check
                with urlopen(f"{base}/") as resp:
                    html = resp.read().decode("utf-8")
                for marker in ("copy-diag-btn", "promote-chat-btn", "refresh-board-btn", "board-progress-fill"):
                    self.assertIn(marker, html)

                with urlopen(f"{base}/app.js") as resp:
                    app_js = resp.read().decode("utf-8")
                self.assertNotIn("innerHTML", app_js)
                self.assertNotIn("outerHTML", app_js)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_promote_disabled_in_project_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

            app = StudioServerApp(workspace_root=root, mode="project", llm=CallableLLMClient(lambda _r: "ok"))
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            resolved_root = str(root.resolve())
            try:
                with urlopen(f"{base}/api/v2/session") as resp:
                    token = json.loads(resp.read().decode("utf-8"))["token"]
                app.store.append_turn_atomic(
                    conversation_id="conv_proj1",
                    workspace_root=resolved_root,
                    user_content="테스트 질문",
                    assistant_content="테스트 응답",
                    receipts=[],
                    warnings=[],
                    run_record={"runId": "run_proj_1", "graphName": "wiki_chat", "status": "completed"},
                )
                code, err = _post_json(
                    f"{base}/api/v2/conversations/conv_proj1/promote",
                    {"expectedRoot": resolved_root},
                    token,
                )
                self.assertEqual(code, 403)
                self.assertIn("disabled", err.get("error", "").lower())
                self.assertFalse((root / "raw" / "chat-notes").exists())
            finally:
                server.shutdown()
                server.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
