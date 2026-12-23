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

from studio.api.routes_outlook import handle_outlook_post
from studio.api.routes_settings import handle_settings_get
from studio.api.server import StudioServerApp, _build_raw_source_board, create_server
from studio.core.llm import CallableLLMClient
from studio.core.onnx_config import queue_onnx_refresh, rebuild_onnx_vectors
from studio.core.outlook_mail import OutlookMailService
from studio.core.retrieval import WikiBootstrapBinding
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

    def _local_outlook_app(self, root: Path, *, selection_size: int) -> tuple[StudioServerApp, dict]:
        (root / "wiki").mkdir(exist_ok=True)
        folder = "Account/Inbox"
        now = datetime.now(timezone.utc)
        messages = [
            _FakeMailItem(entry_id=str(i), store_id="store", subject=f"Mail {i}", received=now)
            for i in range(selection_size)
        ]
        inbox = _FakeFolder("Inbox", store_id="store", items=messages)
        outlook = _FakeOutlookApp([_FakeFolder("Account", store_id="store", subfolders=[inbox])])
        app = StudioServerApp(
            workspace_root=root,
            llm=CallableLLMClient(lambda _: "ok"),
            outlook_factory=lambda: OutlookMailService(
                coinitialize=True, app_factory=lambda: outlook, pythoncom_module=_FakePythonCom(),
            ),
        )
        self.addCleanup(app.close)
        return app, {
            "items": [{"entryId": msg.EntryID, "storeId": "store", "folderPath": folder} for msg in messages],
            "saveImages": False,
        }

    def _local_outlook_post(self, app: StudioServerApp, route: str, payload: dict):
        handler = Mock()
        handler._read_json_body.return_value = payload
        handler._send_sse_event.return_value = True
        self.assertTrue(handle_outlook_post(handler, app, route))
        return handler

    def _local_onnx_status(self, app: StudioServerApp) -> dict:
        handler = Mock()
        self.assertTrue(handle_settings_get(handler, app, "/api/v2/onnx/reindex/status"))
        return handler._send_json.call_args.args[0]

    def test_skip_refresh_defers_both_export_routes_and_cancel_indexes_saved_mail(self):
        for route in ("/api/v2/outlook/export", "/api/v2/outlook/export/stream"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                app, selection = self._local_outlook_app(root, selection_size=1)
                invalid = self._local_outlook_post(app, route, {**selection, "skipRefresh": "true"})
                self.assertEqual(invalid._send_json.call_args.kwargs["code"], 400)
                result = self._local_outlook_post(app, route, {**selection, "skipRefresh": True})
                if route.endswith("/stream"):
                    events = [item.args for item in result._send_sse_event.call_args_list]
                    self.assertEqual([event for event, _ in events], ["start", "progress", "done"])
                    saved = events[-1][1]
                else:
                    saved = result._send_json.call_args.args[0]
                self.assertEqual(saved["exported"], 1)
                self.assertNotIn("rawIndexRefresh", saved)
                cancel = self._local_outlook_post(app, "/api/v2/outlook/export/cancel", {})
                indexed = cancel._send_json.call_args.args[0]
                self.assertFalse(indexed["cancelling"])
                self.assertEqual(indexed["rawIndexRefresh"]["status"], "refreshed")

    def test_final_duplicate_only_chunk_indexes_deferred_bulk_in_background(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, selection = self._local_outlook_app(root, selection_size=51)
        (root / "state/wiki_index.sqlite").touch()
        release = threading.Event()
        entered = threading.Event()
        worker_done = threading.Event()
        manual_entered = threading.Event()
        workers = []

        def vector_refresh(_root, *, on_progress, background):
            self.assertTrue(background)
            workers.append(threading.current_thread())
            on_progress(completed=1, total=51)
            entered.set()
            release.wait(5)
            worker_done.set()
            return {"status": "ready"}

        def manual_reindex(*args, **kwargs):
            self.assertTrue(worker_done.is_set())
            manual_entered.set()
            return {"status": "ready"}

        with patch.object(WikiBootstrapBinding, "is_semantic_configured", return_value=True), \
                patch("studio.api.server.refresh_extra", side_effect=vector_refresh) as refresh, \
                patch("studio.core.onnx_config._rebuild_onnx_vectors", side_effect=manual_reindex):
            self._local_outlook_post(app, "/api/v2/outlook/export/stream", {**selection, "skipRefresh": True})
            refresh.assert_not_called()
            self.assertFalse((root / "state/raw_index.sqlite").exists())

            result = self._local_outlook_post(app, "/api/v2/outlook/export", {
                **selection, "items": selection["items"][:1], "skipRefresh": False,
            })._send_json.call_args.args[0]
            self.assertEqual((result["exported"], result["skipped"]), (0, 1))
            self.assertEqual(result["rawIndexRefresh"]["status"], "refreshed")
            self.assertEqual(result["rawIndexRefresh"]["documents"], 51)
            self.assertEqual(result["vectorRefresh"], {"status": "queued", "background": True})
            self.assertTrue(entered.wait(3))
            status = self._local_onnx_status(app)
            self.assertEqual((status["running"], status["stage"], status["completed"], status["total"]),
                             (True, "extra", 1, 51))
            self.assertTrue(workers[0].daemon)

            manual = threading.Thread(target=rebuild_onnx_vectors, args=(root,), daemon=True)
            manual.start()
            try:
                self.assertFalse(manual_entered.wait(0.05))
            finally:
                release.set()
                manual.join(3)
                workers[0].join(3)
            self.assertTrue(manual_entered.is_set())
            status = self._local_onnx_status(app)
            self.assertEqual((status["running"], status["stage"], status["completed"]), (False, "done", 51))

    def test_cancelled_intermediate_chunk_indexes_earlier_writes_even_when_no_new_mail(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, selection = self._local_outlook_app(root, selection_size=1)
        payload = {**selection, "skipRefresh": True}
        self._local_outlook_post(app, "/api/v2/outlook/export", payload)

        handler = Mock()
        handler._read_json_body.return_value = payload

        def send(event, _data):
            if event == "start":
                self.assertTrue(app.cancel_outlook_export())
            return True

        handler._send_sse_event.side_effect = send
        self.assertTrue(handle_outlook_post(handler, app, "/api/v2/outlook/export/stream"))
        events = [item.args for item in handler._send_sse_event.call_args_list]
        self.assertEqual([event for event, _ in events], ["start", "phase", "done"])
        result = events[-1][1]
        self.assertEqual((result["cancelled"], result["exported"]), (True, 0))
        self.assertEqual(result["rawIndexRefresh"]["documents"], 1)

    def test_unwritten_intermediate_done_finalizes_search_index(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, selection = self._local_outlook_app(root, selection_size=1)
        handler = Mock()
        handler._read_json_body.return_value = {**selection, "skipRefresh": True}
        handler._send_sse_event.side_effect = lambda event, _data: event != "done"

        self.assertTrue(handle_outlook_post(handler, app, "/api/v2/outlook/export/stream"))
        self.assertTrue((root / "state/raw_index.sqlite").is_file())
        self.assertEqual(app.take_idle_outlook_refresh(), 0)

    def test_cancel_and_deferred_refresh_are_isolated_between_outlook_batches(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, selection = self._local_outlook_app(root, selection_size=3)
        export = "/api/v2/outlook/export"
        cancel = "/api/v2/outlook/export/cancel"

        for batch_id, item in zip(("batch-a", "batch-b"), selection["items"]):
            result = self._local_outlook_post(app, export, {
                **selection, "items": [item], "batchId": batch_id, "skipRefresh": True,
            })._send_json.call_args.args[0]
            self.assertEqual(result["exported"], 1)

        active_b = app.begin_outlook_export("batch-b")
        response = self._local_outlook_post(app, cancel, {
            "batchId": "batch-a", "finalizeOnly": True,
        })._send_json.call_args.args[0]
        self.assertFalse(response["cancelling"])
        self.assertFalse(active_b.is_set())
        self.assertEqual(response["rawIndexRefresh"]["documents"], 2)
        self.assertFalse(app.has_deferred_outlook_refresh("batch-a"))
        self.assertTrue(app.has_deferred_outlook_refresh("batch-b"))

        legacy_cancel = self._local_outlook_post(app, cancel, {})._send_json.call_args.args[0]
        self.assertFalse(legacy_cancel["cancelling"])
        self.assertFalse(active_b.is_set())
        app.end_outlook_export(active_b, batch_id="batch-b", skip_refresh=True)

        tail = {**selection, "items": selection["items"][2:], "skipRefresh": False}
        with patch.object(app, "create_outlook_service", side_effect=AssertionError("batch already cancelled")):
            late_a = self._local_outlook_post(app, export, {
                **tail, "batchId": "batch-a",
            })._send_json.call_args.args[0]
        self.assertEqual((late_a["cancelled"], late_a["exported"]), (True, 0))

        final_b = self._local_outlook_post(app, export, {
            **tail, "batchId": "batch-b",
        })._send_json.call_args.args[0]
        self.assertEqual((final_b["cancelled"], final_b["exported"]), (False, 1))
        self.assertEqual(final_b["rawIndexRefresh"]["documents"], 3)

        active_b = app.begin_outlook_export("batch-b")
        with patch.object(app, "_outlook_lock", object()):
            matching = self._local_outlook_post(app, cancel, {"batchId": "batch-b"})._send_json.call_args.args[0]
        self.assertTrue(matching["cancelling"])
        self.assertTrue(active_b.is_set())
        app.end_outlook_export(active_b, batch_id="batch-b")

    def test_duplicate_only_new_batch_restores_fts_after_an_interrupted_export(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, selection = self._local_outlook_app(root, selection_size=1)
        route = "/api/v2/outlook/export"
        self._local_outlook_post(first, route, {**selection, "batchId": "interrupted", "skipRefresh": True})
        self.assertFalse((root / "state/raw_index.sqlite").exists())

        restarted, _ = self._local_outlook_app(root, selection_size=1)
        result = self._local_outlook_post(restarted, route, {
            **selection, "batchId": "retry", "skipRefresh": False,
        })._send_json.call_args.args[0]
        self.assertEqual((result["exported"], result["skipped"]), (0, 1))
        self.assertEqual(result["rawIndexRefresh"]["documents"], 1)
        self.assertNotIn("vectorRefresh", result)

    def test_background_status_stays_running_when_another_refresh_is_pending(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, _ = self._local_outlook_app(root, selection_size=0)
        started, release = threading.Event(), threading.Event()
        handoff, proceed = threading.Event(), threading.Event()
        threads = []

        class PausedWriter:
            attempts = 0

            def __enter__(self):
                self.attempts += 1
                if self.attempts == 2:
                    handoff.set()
                    proceed.wait(3)

            def __exit__(self, *_args):
                pass

        def first(_progress):
            threads.append(threading.current_thread())
            started.set()
            release.wait(3)
            return {"status": "ready"}

        with patch("studio.core.onnx_config._reindex_writer", return_value=PausedWriter()):
            queue_onnx_refresh(root, first)
            try:
                self.assertTrue(started.wait(2))
                queue_onnx_refresh(root, lambda _progress: {"status": "ready"})
                release.set()
                self.assertTrue(handoff.wait(2))
                status = self._local_onnx_status(app)
                self.assertEqual((status["running"], status["stage"]), (True, "queued"))
            finally:
                release.set()
                proceed.set()
                if threads:
                    threads[0].join(3)
        self.assertFalse(self._local_onnx_status(app)["running"])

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

    def test_cross_folder_duplicate_email_skipped_in_preview_and_export(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        inbox_copy = _FakeMailItem(
            entry_id="INBOX-DUP",
            store_id="STORE-A",
            subject="공통 공지 메일",
            received=now - timedelta(hours=2),
            text_body="같은 공지 내용",
            internet_message_id="<NOTICE-42@company.com>",
        )
        project_copy = _FakeMailItem(
            entry_id="PROJ-DUP",
            store_id="STORE-B",
            subject="공통 공지 메일",
            received=now - timedelta(hours=2),
            text_body="같은 공지 내용",
            internet_message_id="<notice-42@company.com>",
        )
        project_unique = _FakeMailItem(
            entry_id="PROJ-ONLY",
            store_id="STORE-B",
            subject="프로젝트 전용 보고",
            received=now - timedelta(hours=1),
            text_body="프로젝트 고유 내용",
            internet_message_id="<PROJ-99@company.com>",
        )
        inbox = _FakeFolder("받은 편지함", store_id="STORE-A", items=[inbox_copy])
        project = _FakeFolder("프로젝트", store_id="STORE-B", items=[project_copy, project_unique])
        store = _FakeFolder("user@company.com", store_id="STORE-A", subfolders=[inbox, project])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            app, base, _ = self._start_server(root, mode="wiki", outlook_app=_FakeOutlookApp([store]))

            # 1) Export Inbox first.
            code, res1 = self._post(f"{base}/api/v2/outlook/export", app.token, {
                "folder": "user@company.com/받은 편지함",
                "days": 7,
                "saveImages": False,
                "expectedRoot": str(app.workspace_root),
            })
            self.assertEqual(code, 200)
            self.assertEqual((res1["exported"], res1["skipped"], res1["failed"]), (1, 0, 0))

            # 2) Previewing Project marks the duplicate copy as alreadyExported from Inbox.
            code, prev = self._post(f"{base}/api/v2/outlook/messages", app.token, {
                "folder": "user@company.com/프로젝트",
                "days": 7,
                "expectedRoot": str(app.workspace_root),
            })
            self.assertEqual(code, 200)
            by_id = {m["entryId"]: m for m in prev["messages"]}
            self.assertTrue(by_id["PROJ-DUP"]["alreadyExported"])
            self.assertFalse(by_id["PROJ-ONLY"]["alreadyExported"])

            # 3) Exporting Project skips the duplicate and saves only the unique message.
            code, res2 = self._post(f"{base}/api/v2/outlook/export", app.token, {
                "folder": "user@company.com/프로젝트",
                "days": 7,
                "saveImages": False,
                "expectedRoot": str(app.workspace_root),
            })
            self.assertEqual(code, 200)
            self.assertEqual((res2["exported"], res2["skipped"], res2["failed"]), (1, 1, 0))

        # 4) Single multi-folder batch also skips in-batch cross-folder duplicates cleanly.
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            (root2 / "wiki").mkdir()
            (root2 / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            app2, base2, _ = self._start_server(root2, mode="wiki", outlook_app=_FakeOutlookApp([store]))

            code, batch = self._post(f"{base2}/api/v2/outlook/export", app2.token, {
                "folders": ["user@company.com/받은 편지함", "user@company.com/프로젝트"],
                "days": 7,
                "saveImages": False,
                "expectedRoot": str(app2.workspace_root),
            })
            self.assertEqual(code, 200)
            self.assertEqual((batch["exported"], batch["skipped"], batch["failed"]), (2, 1, 0))
            md_files = list((root2 / "raw" / "outlook").rglob("*.md"))
            self.assertEqual(len(md_files), 2)

    def test_outlook_export_cancel_endpoint_stops_stream_and_preserves_saved_files(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        import time

        class _SlowCancelMailItem(_FakeMailItem):
            @property
            def HTMLBody(self) -> str:
                time.sleep(0.04)
                return self._html_body

            @HTMLBody.setter
            def HTMLBody(self, value: str) -> None:
                self._html_body = value

        items = [
            _SlowCancelMailItem(
                entry_id=f"CAN-{i}",
                store_id="STORE-CAN",
                subject=f"대량 메일 {i}",
                received=now - timedelta(minutes=i),
                text_body=f"본문 {i}",
                internet_message_id=f"<CAN-{i}@company.com>",
            )
            for i in range(6)
        ]
        inbox = _FakeFolder("받은 편지함", store_id="STORE-CAN", items=items)
        store = _FakeFolder("user@company.com", store_id="STORE-CAN", subfolders=[inbox])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            app, base, _ = self._start_server(root, mode="wiki", outlook_app=_FakeOutlookApp([store]))

            # Cancel when idle returns ok=True, cancelling=False.
            code, idle = self._post(f"{base}/api/v2/outlook/export/cancel", app.token, {})
            self.assertEqual(code, 200)
            self.assertEqual(idle, {"ok": True, "cancelling": False})

            # Start streaming export and cancel as soon as first progress arrives.
            req = Request(
                f"{base}/api/v2/outlook/export/stream",
                data=json.dumps({
                    "folder": "user@company.com/받은 편지함",
                    "days": 7,
                    "saveImages": False,
                    "expectedRoot": str(app.workspace_root),
                }).encode("utf-8"),
                method="POST",
                headers={
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                    "X-Studio-Token": app.token,
                },
            )
            done_payload = None
            cancelled_called = False
            with urlopen(req, timeout=10) as resp:
                event_type = ""
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if line.startswith("event:"):
                        event_type = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line.split(":", 1)[1].strip())
                        if event_type == "progress" and not cancelled_called and data.get("exported", 0) >= 1:
                            cancelled_called = True
                            c_code, c_body = self._post(f"{base}/api/v2/outlook/export/cancel", app.token, {})
                            self.assertEqual(c_code, 200)
                            self.assertTrue(c_body["cancelling"])
                        elif event_type == "done":
                            done_payload = data
                            break

            self.assertIsNotNone(done_payload)
            self.assertTrue(done_payload["cancelled"])
            self.assertGreaterEqual(done_payload["exported"], 1)
            self.assertLess(done_payload["exported"], 6)
            saved_count = done_payload["exported"]

            # Re-running export skips already-saved messages and finishes the rest.
            code, res2 = self._post(f"{base}/api/v2/outlook/export", app.token, {
                "folder": "user@company.com/받은 편지함",
                "days": 7,
                "saveImages": False,
                "expectedRoot": str(app.workspace_root),
            })
            self.assertEqual(code, 200)
            self.assertFalse(res2["cancelled"])
            self.assertEqual((res2["exported"], res2["skipped"]), (6 - saved_count, saved_count))

    def test_chunked_batch_reuses_workspace_index_and_shares_ex_smtp_cache(self) -> None:
        now = datetime.now(timezone.utc)
        items = []
        from studio.core.outlook_mail import PR_INTERNET_MESSAGE_ID, PR_SENDER_SMTP_ADDRESS

        smtp_calls = 0
        for idx in range(4):
            item = _FakeMailItem(
                entry_id=f"CHK-{idx}",
                store_id="STORE-CHK",
                subject=f"청크 메일 {idx}",
                sender_email="/O=CORP/CN=SHARED-SENDER",
                received=now - timedelta(minutes=idx),
                text_body=f"청크 본문 {idx}",
                internet_message_id=f"<CHK-{idx}@company.com>",
            )
            item.SenderEmailType = "EX"

            def _make_getter(i: int):
                def _get(tag: str):
                    nonlocal smtp_calls
                    if tag == PR_SENDER_SMTP_ADDRESS:
                        smtp_calls += 1
                        return "shared@company.com"
                    if tag == PR_INTERNET_MESSAGE_ID:
                        return f"<CHK-{i}@company.com>"
                    raise KeyError(tag)
                return _get

            accessor = Mock(spec=["GetProperty"])
            accessor.GetProperty = Mock(side_effect=_make_getter(idx))
            item.PropertyAccessor = accessor
            items.append(item)
        inbox = _FakeFolder("받은 편지함", store_id="STORE-CHK", items=items)
        store = _FakeFolder("user@company.com", store_id="STORE-CHK", subfolders=[inbox])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            app, base, _ = self._start_server(root, mode="wiki", outlook_app=_FakeOutlookApp([store]))

            refs = [
                {
                    "entryId": f"CHK-{idx}",
                    "storeId": "STORE-CHK",
                    "folderPath": "user@company.com/받은 편지함",
                    "dedupKey": f"sha256:{idx:064x}",
                }
                for idx in range(4)
            ]
            from studio.api import routes_outlook as routes_mod

            real_loader = routes_mod.load_workspace_outlook_indexes
            with patch.object(routes_mod, "load_workspace_outlook_indexes", side_effect=real_loader) as spy_loader:
                code1, res1 = self._post(f"{base}/api/v2/outlook/export", app.token, {
                    "items": refs[:2],
                    "saveImages": False,
                    "skipRefresh": True,
                    "batchId": "batch-chunk-cache-1",
                    "expectedRoot": str(app.workspace_root),
                })
                code2, res2 = self._post(f"{base}/api/v2/outlook/export", app.token, {
                    "items": refs[2:],
                    "saveImages": False,
                    "skipRefresh": False,
                    "batchId": "batch-chunk-cache-1",
                    "expectedRoot": str(app.workspace_root),
                })
            self.assertEqual((code1, code2), (200, 200))
            self.assertEqual((res1["exported"], res2["exported"]), (2, 2))
            # Workspace index scanned only once across both 500-style chunks of the same batchId.
            spy_loader.assert_called_once()
            # Batch cache cleared after final chunk.
            self.assertNotIn("batch-chunk-cache-1", app._outlook_batch_indexes)
            # EX SMTP cache shared across both chunks -> PR_SENDER_SMTP_ADDRESS queried only on first item!
            self.assertEqual(app._outlook_ex_smtp_cache.get("/O=CORP/CN=SHARED-SENDER"), "shared@company.com")
            self.assertEqual(smtp_calls, 1)

    def test_custom_date_range_validation_and_attachment_extraction_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            now = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
            in_range = _FakeMailItem(
                entry_id="r1", store_id="S-1", subject="In Range", received=now,
                text_body="본문",
            )
            in_range.Attachments = [_FakeAttachment("note.csv", b"col1,col2\nval1,val2\n")]
            out_of_range = _FakeMailItem(
                entry_id="r2", store_id="S-1", subject="Too Old",
                received=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            )
            inbox = _FakeFolder("Inbox", store_id="S-1", items=[in_range, out_of_range])
            fake_root = _FakeFolder("me@co.com", store_id="S-1", subfolders=[inbox])
            app, base, _ = self._start_server(root, mode="wiki", outlook_app=_FakeOutlookApp([fake_root]))
            try:
                # Reject days + since combined and since > until.
                code_both, _ = self._post(f"{base}/api/v2/outlook/messages", app.token, {
                    "folders": ["me@co.com/Inbox"], "days": 7, "since": "2026-12-01",
                })
                code_inv, _ = self._post(f"{base}/api/v2/outlook/messages", app.token, {
                    "folders": ["me@co.com/Inbox"], "days": None, "since": "2026-12-20", "until": "2026-12-10",
                })
                self.assertEqual((code_both, code_inv), (400, 400))

                code_ok, preview = self._post(f"{base}/api/v2/outlook/messages", app.token, {
                    "folders": ["me@co.com/Inbox"], "days": None,
                    "since": "2026-12-01", "until": "2026-12-31",
                })
                self.assertEqual(code_ok, 200)
                self.assertEqual([m["entryId"] for m in preview["messages"]], ["r1"])

                code_exp, exported = self._post(f"{base}/api/v2/outlook/export", app.token, {
                    "items": [{"entryId": "r1", "storeId": "S-1", "folderPath": "me@co.com/Inbox"}],
                    "saveImages": False,
                    "saveAttachments": True,
                    "extractAttachments": True,
                    "expectedRoot": str(app.workspace_root),
                })
                self.assertEqual(code_exp, 200)
                self.assertEqual(exported["attachmentsSaved"], 1)
                att_dir = app.workspace_root / "raw" / "outlook" / "Inbox" / "attachments"
                self.assertTrue(att_dir.is_dir())
                csv_files = list(att_dir.glob("*.csv"))
                extracted_files = list(att_dir.glob("*.extracted.md"))
                self.assertEqual(len(csv_files), 1)
                self.assertEqual(len(extracted_files), 1)
                self.assertIn("val1", extracted_files[0].read_text(encoding="utf-8"))
                self.assertIn("raw/outlook/Inbox/attachments/", extracted_files[0].read_text(encoding="utf-8"))
            finally:
                pass


if __name__ == "__main__":
    unittest.main()
