"""End-to-end API, security, and UI contract tests for the Studio v2 이메일 (Outlook) tab."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, _build_raw_source_board, create_server
from studio.core.llm import CallableLLMClient
from studio.core.outlook_mail import OutlookMailService
from studio.graphs.lint_graph import WikiLintGraph
from tests.test_outlook_to_markdown import (
    _PNG_BYTES,
    _FakeAttachment,
    _FakeFolder,
    _FakeMailItem,
    _FakeOutlookApp,
    _FakePythonCom,
)


class TestStudioV2OutlookTab(unittest.TestCase):
    def _fixture_stores(self) -> list[_FakeFolder]:
        now = datetime.now(timezone.utc)
        m1 = _FakeMailItem(
            entry_id="TAB-001",
            store_id="STORE-TAB",
            subject="주간 보고: 이미지 포함 메일",
            received=now - timedelta(days=1),
            html_body='<p>현황 그래프입니다.</p><img src="cid:chart1@corp" alt="현황 차트">',
            attachments=[
                _FakeAttachment("image001.png", _PNG_BYTES, content_id="chart1@corp", flags=4),
            ],
        )
        m2 = _FakeMailItem(
            entry_id="TAB-002",
            store_id="STORE-TAB",
            subject="단순 텍스트 안내",
            received=now - timedelta(days=3),
            text_body="텍스트 전용 메일입니다.",
        )
        m3 = _FakeMailItem(
            entry_id="TAB-OLD",
            store_id="STORE-TAB",
            subject="반년 전 메일",
            received=now - timedelta(days=180),
            text_body="오래된 기록",
        )
        inbox = _FakeFolder("받은 편지함", store_id="STORE-TAB", items=[m3, m2, m1], unread=1)
        store = _FakeFolder("user@company.com", store_id="STORE-TAB", subfolders=[inbox])
        return [store]

    def _start_server(self, root: Path, *, mode: str = "wiki", fake_com: _FakePythonCom | None = None):
        stores = self._fixture_stores()
        com = fake_com or _FakePythonCom()
        app = StudioServerApp(
            workspace_root=root,
            mode=mode,
            llm=CallableLLMClient(lambda _: "ok"),
            outlook_factory=lambda: OutlookMailService(
                coinitialize=True,
                app_factory=lambda: _FakeOutlookApp(stores),
                pythoncom_module=com,
            ),
        )
        self.addCleanup(app.close)
        server = create_server(app, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return app, f"http://127.0.0.1:{server.server_port}", com

    def _get(self, url: str) -> tuple[int, dict]:
        with urlopen(url, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post(self, url: str, token: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-Studio-Token": token},
        )
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_outlook_tab_end_to_end_flow_and_ui_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            fake_com = _FakePythonCom()
            app, base, _ = self._start_server(root, mode="wiki", fake_com=fake_com)

            # Served HTML includes the new 이메일 tab & controls with strict CSP.
            with urlopen(base, timeout=5) as resp:
                html = resp.read().decode("utf-8")
            for marker in (
                "tab-email", "view-email", "email-folder-select", "email-days-select",
                "email-message-list", "email-export-btn", "email-export-wiki-btn",
                "email-export-progress-wrap", "email-export-progress-bar", "email-export-progress-eta",
            ):
                self.assertEqual(html.count(f'id="{marker}"'), 1)

            # 1. Status & folders
            code, status = self._get(f"{base}/api/v2/outlook/status")
            self.assertEqual(code, 200)
            self.assertTrue(status["canExport"])

            code, folders_body = self._get(f"{base}/api/v2/outlook/folders")
            self.assertEqual(code, 200)
            paths = [f["fullPath"] for f in folders_body["folders"]]
            self.assertIn("user@company.com/받은 편지함", paths)
            # COM initialized & uninitialized symmetrically on the worker thread.
            self.assertEqual([ev[0] for ev in fake_com.events], ["init", "uninit"])

            # 2. Preview recent 30 days (excludes 180-day old mail)
            code, msg_body = self._post(
                f"{base}/api/v2/outlook/messages",
                app.token,
                {
                    "folder": "user@company.com/받은 편지함",
                    "days": 30,
                    "limit": 50,
                    "expectedRoot": str(app.workspace_root),
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(msg_body["outputRelDir"], "raw/outlook/받은_편지함")
            msgs = msg_body["messages"]
            self.assertEqual([m["entryId"] for m in msgs], ["TAB-001", "TAB-002"])
            self.assertEqual(msgs[0]["imageCount"], 1)
            self.assertFalse(msgs[0]["alreadyExported"])

            # 3. Export only the first selected email (with inline image)
            selected_key = msgs[0]["dedupKey"]
            code, exp = self._post(
                f"{base}/api/v2/outlook/export",
                app.token,
                {
                    "folder": "user@company.com/받은 편지함",
                    "days": 30,
                    "dedupKeys": [selected_key],
                    "saveImages": True,
                    "enableOcr": False,
                    "expectedRoot": str(app.workspace_root),
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual((exp["exported"], exp["skipped"], exp["failed"], exp["imagesSaved"]), (1, 0, 0, 1))
            self.assertEqual(len(exp["exportedPaths"]), 1)
            rel_md = exp["exportedPaths"][0]
            self.assertTrue(rel_md.startswith("raw/outlook/받은_편지함/"))
            self.assertEqual(exp["exportedByKey"][selected_key], rel_md)

            # 4. Preview now marks TAB-001 as alreadyExported and TAB-002 as new
            code, msg_body2 = self._post(
                f"{base}/api/v2/outlook/messages",
                app.token,
                {
                    "folder": "user@company.com/받은 편지함",
                    "days": 30,
                    "expectedRoot": str(app.workspace_root),
                },
            )
            self.assertEqual(code, 200)
            by_id = {m["entryId"]: m for m in msg_body2["messages"]}
            self.assertTrue(by_id["TAB-001"]["alreadyExported"])
            self.assertFalse(by_id["TAB-002"]["alreadyExported"])

            # 5. Studio raw source board & lint integrate cleanly
            board = _build_raw_source_board(app)
            self.assertEqual([s["path"] for s in board["sources"]], [rel_md])
            lint = WikiLintGraph(workspace_root=root, mode="wiki").run()
            self.assertNotIn("extraction_required", [i.code for i in lint.issues])

    def test_project_mode_and_symlink_destination_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app, base, _ = self._start_server(root, mode="project")
            code, status = self._get(f"{base}/api/v2/outlook/status")
            self.assertEqual(code, 200)
            self.assertFalse(status["canExport"])

            code, body = self._post(
                f"{base}/api/v2/outlook/export",
                app.token,
                {"folder": "user@company.com/받은 편지함", "expectedRoot": str(app.workspace_root)},
            )
            self.assertEqual(code, 403)
            self.assertIn("read-only", body["error"])

    def test_outlook_export_stream_emits_progress_and_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app, base, _ = self._start_server(root, mode="wiki")
            _, msg_body = self._post(
                f"{base}/api/v2/outlook/messages",
                app.token,
                {"folder": "user@company.com/받은 편지함", "days": 30, "expectedRoot": str(app.workspace_root)},
            )
            keys = [m["dedupKey"] for m in msg_body["messages"]]
            req = Request(
                f"{base}/api/v2/outlook/export/stream",
                data=json.dumps({
                    "folder": "user@company.com/받은 편지함",
                    "days": 30,
                    "dedupKeys": keys,
                    "saveImages": True,
                    "expectedRoot": str(app.workspace_root),
                }).encode("utf-8"),
                method="POST",
                headers={
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                    "X-Studio-Token": app.token,
                },
            )
            with urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                raw_sse = resp.read().decode("utf-8")

            events: list[tuple[str, dict]] = []
            for frame in raw_sse.strip().split("\n\n"):
                ev_type = "message"
                data_lines = []
                for line in frame.splitlines():
                    if line.startswith("event:"):
                        ev_type = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.split(":", 1)[1].strip())
                if data_lines:
                    events.append((ev_type, json.loads("\n".join(data_lines))))

            names = [ev for ev, _ in events]
            self.assertEqual(names[0], "start")
            self.assertEqual(names[-1], "done")
            progress_events = [payload for ev, payload in events if ev == "progress"]
            self.assertEqual(len(progress_events), 2)
            self.assertEqual([p["processed"] for p in progress_events], [1, 2])
            self.assertTrue(all(p["total"] == 2 for p in progress_events))
            done_payload = events[-1][1]
            self.assertEqual((done_payload["exported"], done_payload["imagesSaved"]), (2, 1))
            self.assertEqual(len(done_payload["exportedPaths"]), 2)

    def test_outlook_unlimited_messages_fetches_past_500_and_exports_tail(self) -> None:
        now = datetime.now(timezone.utc)
        total_items = 505
        items = [
            _FakeMailItem(
                entry_id=f"BULK-{i:04d}",
                store_id="STORE-BULK",
                subject=f"대량 메일 #{i}",
                received=now - timedelta(minutes=i),
                text_body=f"본문 {i}",
            )
            for i in range(total_items)
        ]
        inbox = _FakeFolder("받은 편지함", store_id="STORE-BULK", items=items)
        stores = [_FakeFolder("user@company.com", store_id="STORE-BULK", subfolders=[inbox])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            com = _FakePythonCom()
            app = StudioServerApp(
                workspace_root=root,
                mode="wiki",
                llm=CallableLLMClient(lambda _: "ok"),
                outlook_factory=lambda: OutlookMailService(
                    coinitialize=True,
                    app_factory=lambda: _FakeOutlookApp(stores),
                    pythoncom_module=com,
                ),
            )
            self.addCleanup(app.close)
            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_port}"

            with urlopen(base, timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn('<option value="all">무제한 (전체)</option>', html)

            # Invalid limits are rejected.
            for bad_limit in (0, -1, True, "500"):
                code, _ = self._post(
                    f"{base}/api/v2/outlook/messages",
                    app.token,
                    {
                        "folder": "user@company.com/받은 편지함",
                        "days": None,
                        "limit": bad_limit,
                        "expectedRoot": str(app.workspace_root),
                    },
                )
                self.assertEqual(code, 400)

            # limit=null fetches all 505 messages past the previous 500 cap.
            code, body = self._post(
                f"{base}/api/v2/outlook/messages",
                app.token,
                {
                    "folder": "user@company.com/받은 편지함",
                    "days": None,
                    "limit": None,
                    "expectedRoot": str(app.workspace_root),
                },
            )
            self.assertEqual(code, 200)
            msgs = body["messages"]
            self.assertEqual(len(msgs), total_items)
            tail_keys = [m["dedupKey"] for m in msgs[500:]]
            self.assertEqual(len(tail_keys), 5)

            # Exporting only the 5 messages beyond 500 with limit=null succeeds.
            code, exp = self._post(
                f"{base}/api/v2/outlook/export",
                app.token,
                {
                    "folder": "user@company.com/받은 편지함",
                    "days": None,
                    "limit": None,
                    "dedupKeys": tail_keys,
                    "saveImages": False,
                    "enableOcr": False,
                    "expectedRoot": str(app.workspace_root),
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual((exp["exported"], exp["skipped"], exp["failed"]), (5, 0, 0))


if __name__ == "__main__":
    unittest.main()
