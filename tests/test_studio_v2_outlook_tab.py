"""End-to-end API, security, and UI contract tests for the Studio v2 이메일 (Outlook) tab."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch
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
    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_outlook_frontend_controller_and_csp(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(["node", "tests/studio_outlook_frontend.mjs"], cwd=root, check=True)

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

    def _start_server(
        self, root: Path, *, mode: str = "wiki", fake_com: _FakePythonCom | None = None, outlook_app=None,
    ):
        stores = self._fixture_stores()
        com = fake_com or _FakePythonCom()
        app = StudioServerApp(
            workspace_root=root,
            mode=mode,
            llm=CallableLLMClient(lambda _: "ok"),
            outlook_factory=lambda: OutlookMailService(
                coinitialize=True,
                app_factory=lambda: outlook_app if outlook_app is not None else _FakeOutlookApp(stores),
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
                "tab-email", "view-email", "email-folder-list", "email-folder-search", "email-days-select",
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

    def test_multi_folder_preview_and_direct_stream_with_prechecked_skip(self):
        now = datetime.now(timezone.utc)
        old = _FakeMailItem(entry_id="A", store_id="S", subject="first", received=now - timedelta(days=1))
        newest = _FakeMailItem(entry_id="B", store_id="S", subject="newest", received=now)
        other = _FakeMailItem(entry_id="C", store_id="S", subject="other", received=now - timedelta(minutes=30))
        child = _FakeFolder("Child", store_id="S", items=[newest])
        inbox = _FakeFolder("Inbox", store_id="S", items=[old], subfolders=[child])
        sent = _FakeFolder("Sent", store_id="S", items=[other])
        outlook_app = _FakeOutlookApp([_FakeFolder("Account", store_id="S", subfolders=[inbox, sent])])
        by_id = {msg.EntryID: msg for msg in (old, newest, other)}
        lookup = Mock(side_effect=lambda entry, store: by_id[entry])
        outlook_app._ns.GetItemFromID = lookup

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "wiki").mkdir()
        app, base, _ = self._start_server(root, outlook_app=outlook_app)
        folder_body = {
            "folders": ["Account/Inbox/Child", "Account/Inbox", "account/INBOX", "Account/Sent"],
            "limit": 2, "subfolders": True, "expectedRoot": str(root),
        }
        code, preview = self._post(f"{base}/api/v2/outlook/messages", app.token, folder_body)
        self.assertEqual(code, 200)
        self.assertEqual(preview["folders"], ["Account/Inbox", "Account/Sent"])
        self.assertEqual(preview["outputRelDir"], "raw/outlook")
        self.assertEqual(preview["outputRelDirs"]["Account/Inbox/Child"], "raw/outlook/Inbox_Child")
        self.assertEqual([msg["entryId"] for msg in preview["messages"]], ["B", "C"])
        self.assertEqual(preview["timings"]["mode"], "items")
        items = [{key: msg[key] for key in ("entryId", "storeId", "folderPath", "dedupKey")}
                 for msg in preview["messages"]]

        with patch("studio.api.routes_outlook._refresh_after_intake") as refresh:
            code, saved = self._post(f"{base}/api/v2/outlook/export", app.token,
                                     {"items": items[:1], "expectedRoot": str(root)})
            self.assertEqual(code, 200)
            self.assertTrue(saved["exportedPaths"][0].startswith("raw/outlook/Inbox_Child/"))
        refresh.assert_called_once()
        lookup.assert_called_once_with("B", "S")
        lookup.reset_mock()

        req = Request(
            f"{base}/api/v2/outlook/export/stream",
            data=json.dumps({**folder_body, "items": items}).encode(),
            headers={"X-Studio-Token": app.token, "Content-Type": "application/json"},
        )
        with patch("studio.api.routes_outlook._refresh_after_intake") as refresh, \
                patch.object(app, "invalidate_raw_board_cache", wraps=app.invalidate_raw_board_cache) as invalidate, \
                patch.object(OutlookMailService, "iter_messages", side_effect=AssertionError("unexpected scan")), \
                urlopen(req, timeout=10) as resp:
            frames = [frame.splitlines() for frame in resp.read().decode().strip().split("\n\n")]
        events = [(frame[0].split(": ", 1)[1], json.loads(frame[1].split(": ", 1)[1])) for frame in frames]
        self.assertEqual([name for name, _ in events], ["start", "progress", "progress", "phase", "done"])
        self.assertEqual([(event["processed"], event["skipped"], event["exported"]) for _, event in events[1:3]],
                         [(1, 1, 0), (2, 1, 1)])
        result = events[-1][1]
        self.assertEqual((result["scanned"], result["skipped"], result["exported"]), (2, 1, 1))
        self.assertTrue(result["exportedByKey"][items[1]["dedupKey"]].startswith("raw/outlook/Sent/"))
        lookup.assert_has_calls([call("C", "S")])
        self.assertEqual(lookup.call_count, 1)
        refresh.assert_called_once()
        invalidate.assert_called_once()

    def test_refs_fall_back_to_folder_scans_and_legacy_skip_preserves_destination(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "wiki").mkdir()
        app, base, _ = self._start_server(root)
        folder = "user@company.com/받은 편지함"
        code, saved = self._post(f"{base}/api/v2/outlook/export", app.token, {
            "items": [{"entryId": "TAB-001", "storeId": "STORE-TAB", "folderPath": folder}],
            "folder": folder, "targetSubdir": "custom", "expectedRoot": str(root),
        })
        self.assertEqual(code, 200)
        self.assertEqual(saved["exported"], 1)
        self.assertTrue(saved["exportedPaths"][0].startswith("raw/outlook/custom/"))

        with patch.object(OutlookMailService, "_extract_mail_item", side_effect=AssertionError("already exported")):
            code, saved = self._post(f"{base}/api/v2/outlook/export", app.token, {
                "folder": folder, "dedupKeys": ["TAB-001"], "targetSubdir": "custom", "expectedRoot": str(root),
            })
        self.assertEqual(code, 200)
        self.assertEqual((saved["scanned"], saved["skipped"], saved["failed"]), (1, 1, 0))

        for suffix, payload in [
            ("messages", {"folder": folder, "folders": []}),
            ("messages", {"folders": [folder, "Other"], "targetSubdir": "custom"}),
            ("export", {"items": [{"entryId": "A", "storeId": 1, "folderPath": folder}]}),
            ("export", {"items": [{"entryId": "A", "storeId": "", "folderPath": folder}] * 2001}),
        ]:
            with self.subTest(suffix=suffix):
                code, _ = self._post(f"{base}/api/v2/outlook/{suffix}", app.token,
                                     {**payload, "expectedRoot": str(root)})
                self.assertEqual(code, 400)

    def test_direct_not_implemented_fallback_and_legacy_parent_subdir_compatibility(self):
        now = datetime.now(timezone.utc)
        first = _FakeMailItem(entry_id="M1", store_id="S", subject="first", received=now)
        second = _FakeMailItem(entry_id="M2", store_id="S", subject="second", received=now - timedelta(minutes=5))
        child_msg = _FakeMailItem(entry_id="C1", store_id="S", subject="legacy-child", received=now - timedelta(minutes=10))
        child = _FakeFolder("Child", store_id="S", items=[child_msg])
        inbox = _FakeFolder("Inbox", store_id="S", items=[first, second], subfolders=[child])
        outlook_app = _FakeOutlookApp([_FakeFolder("Account", store_id="S", subfolders=[inbox])])
        # 1st ref succeeds via GetItemFromID, 2nd raises NotImplementedError -> only M2 falls back to folder scan.
        outlook_app._ns.GetItemFromID = Mock(side_effect=[first, NotImplementedError("provider rejects item")])

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "wiki").mkdir()
        app, base, _ = self._start_server(root, outlook_app=outlook_app)

        code, saved = self._post(f"{base}/api/v2/outlook/export", app.token, {
            "items": [
                {"entryId": "M1", "storeId": "S", "folderPath": "Account/Inbox"},
                {"entryId": "M2", "storeId": "S", "folderPath": "Account/Inbox"},
            ],
            "expectedRoot": str(root),
        })
        self.assertEqual(code, 200)
        self.assertEqual((saved["exported"], saved["failed"]), (2, 0))

        # Legacy single-folder export with subfolders=True writes child mail into parent dir (raw/outlook/Inbox/).
        outlook_app._ns.GetItemFromID = None
        code, legacy = self._post(f"{base}/api/v2/outlook/export", app.token, {
            "folder": "Account/Inbox",
            "subfolders": True,
            "dedupKeys": ["C1"],
            "expectedRoot": str(root),
        })
        self.assertEqual(code, 200)
        self.assertEqual(legacy["exported"], 1)
        self.assertTrue(legacy["exportedPaths"][0].startswith("raw/outlook/Inbox/"))

        # Multi-folder preview and export recognize the legacy parent export and do not duplicate it into Inbox_Child/.
        code, preview = self._post(f"{base}/api/v2/outlook/messages", app.token, {
            "folders": ["Account/Inbox"],
            "subfolders": True,
            "expectedRoot": str(root),
        })
        self.assertEqual(code, 200)
        child_preview = next(m for m in preview["messages"] if m["entryId"] == "C1")
        self.assertTrue(child_preview["alreadyExported"])
        self.assertEqual(child_preview["outputRelDir"], "raw/outlook/Inbox")

        code, reexport = self._post(f"{base}/api/v2/outlook/export", app.token, {
            "items": [{"entryId": "C1", "storeId": "S", "folderPath": "Account/Inbox/Child"}],
            "expectedRoot": str(root),
        })
        self.assertEqual(code, 200)
        self.assertEqual((reexport["exported"], reexport["skipped"]), (0, 1))
        self.assertFalse((root / "raw" / "outlook" / "Inbox_Child").exists())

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
