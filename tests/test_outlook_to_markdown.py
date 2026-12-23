"""Tests for scripts/outlook_to_markdown.py and Studio v2 raw/assets integration."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone, tzinfo
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import quote
from urllib.request import urlopen

from scripts import outlook_to_markdown as outlook
from scripts.outlook_to_markdown import (
    AttachmentData,
    EmailMessage,
    OL_ATTACH_BY_VALUE,
    OL_CLASS_MAIL,
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_FLAGS,
    OutlookMailService,
    export_messages_to_raw,
    sanitize_filename,
)
from studio.api.server import StudioServerApp, _build_raw_source_board, create_server
from studio.core.llm import CallableLLMClient
from studio.core import outlook_mail
from studio.core.units import split_source_units
from studio.graphs.lint_graph import WikiLintGraph


_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 2048
_TINY_PIXEL = b"\x89PNG\r\n\x1a\n" + b"0" * 32


class _FakePropertyAccessor:
    def __init__(self, props: dict[str, object]) -> None:
        self._props = props

    def GetProperty(self, tag: str) -> object:
        if tag not in self._props:
            raise KeyError(tag)
        return self._props[tag]


class _FakeAttachment:
    def __init__(
        self,
        filename: str,
        data: bytes,
        *,
        content_id: str = "",
        flags: int = 0,
        attach_type: int = OL_ATTACH_BY_VALUE,
    ) -> None:
        self.FileName = filename
        self.DisplayName = filename
        self.Size = len(data)
        self.Type = attach_type
        self._data = data
        props: dict[str, object] = {}
        if content_id:
            props[PR_ATTACH_CONTENT_ID] = content_id
        if flags:
            props[PR_ATTACH_FLAGS] = flags
        self.PropertyAccessor = _FakePropertyAccessor(props)

    def SaveAsFile(self, dest: str) -> None:
        Path(dest).write_bytes(self._data)


class _FakeExchangeUser:
    def __init__(self, smtp: str) -> None:
        self.PrimarySmtpAddress = smtp


class _FakeSender:
    def __init__(self, smtp: str) -> None:
        self._smtp = smtp

    def GetExchangeUser(self) -> _FakeExchangeUser:
        return _FakeExchangeUser(self._smtp)


class _FakeMailItem:
    def __init__(
        self,
        *,
        entry_id: str,
        store_id: str,
        subject: str,
        received: datetime,
        html_body: str = "",
        text_body: str = "",
        attachments: list[_FakeAttachment] | None = None,
        item_class: int = OL_CLASS_MAIL,
        sender_name: str = "홍길동",
        sender_email: str = "/O=EXCHANGELABS/OU=EXCHANGE/CN=HONG",
        sender_type: str = "EX",
        smtp_email: str = "hong@example.com",
        internet_message_id: str = "",
    ) -> None:
        self.Class = item_class
        self.EntryID = entry_id
        self.StoreID = store_id
        self.Subject = subject
        self.ReceivedTime = received
        self.HTMLBody = html_body
        self.Body = text_body
        self.Attachments = attachments or []
        self.SenderName = sender_name
        self.SenderEmailAddress = sender_email
        self.SenderEmailType = sender_type
        self.Sender = _FakeSender(smtp_email) if sender_type == "EX" else None
        self.To = "team@example.com"
        self.CC = "lead@example.com"
        self.ConversationID = "CONV-001"
        self.ConversationTopic = subject
        if internet_message_id:
            self.PropertyAccessor = _FakePropertyAccessor({
                outlook.PR_INTERNET_MESSAGE_ID: internet_message_id,
            })


class _FakeItems(list):
    @property
    def Count(self) -> int:
        return len(self)

    def Sort(self, prop: str, descending: bool = False) -> None:
        if prop == "[ReceivedTime]":
            self.sort(key=lambda m: m.ReceivedTime, reverse=descending)


class _FakeFolder:
    def __init__(
        self,
        name: str,
        *,
        store_id: str = "STORE-1",
        items: list[object] | None = None,
        subfolders: list["_FakeFolder"] | None = None,
        unread: int = 0,
    ) -> None:
        self.Name = name
        self.EntryID = f"FOLDER-{name}"
        self.StoreID = store_id
        self.Items = _FakeItems(items or [])
        self.Folders = subfolders or []
        self.UnReadItemCount = unread


class _FakeNamespace:
    def __init__(self, stores: list[_FakeFolder]) -> None:
        self.Folders = stores


class _FakeOutlookApp:
    def __init__(self, stores: list[_FakeFolder]) -> None:
        self._ns = _FakeNamespace(stores)

    def GetNamespace(self, kind: str) -> _FakeNamespace:
        assert kind == "MAPI"
        return self._ns


class _FakePythonCom:
    def __init__(self) -> None:
        self.events: list[tuple[str, int]] = []

    def CoInitialize(self) -> None:
        self.events.append(("init", threading.get_ident()))

    def CoUninitialize(self) -> None:
        self.events.append(("uninit", threading.get_ident()))


_EXPECTED_TABLE_COLUMNS = (
    "EntryID",
    "Subject",
    "SenderName",
    "http://schemas.microsoft.com/mapi/proptag/0x0E060040",
    "MessageClass",
    "http://schemas.microsoft.com/mapi/proptag/0x0E1B000B",
    "http://schemas.microsoft.com/mapi/proptag/0x5D01001F",
    "http://schemas.microsoft.com/mapi/proptag/0x0C1F001F",
    "http://schemas.microsoft.com/mapi/proptag/0x0C1E001F",
    "http://schemas.microsoft.com/mapi/proptag/0x1035001F",
)


class _FakeTableRow:
    def __init__(self, values: tuple) -> None:
        self._values = values

    def GetValues(self) -> tuple:
        return self._values


class _FakeTable:
    """Independent COM Table double exposing GetNextRow() -> Row.GetValues()."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = iter(rows)
        self._remaining = len(rows)
        self.Columns = Mock()
        self.Sort = Mock()

    @property
    def EndOfTable(self) -> bool:
        return self._remaining == 0

    def GetNextRow(self) -> _FakeTableRow:
        self._remaining -= 1
        return _FakeTableRow(next(self._rows))


class _ColumnMajorArrayTable:
    """Independent COM Table double exposing column-major 2D SAFEARRAY GetArray() only."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = list(rows)
        self._offset = 0
        self.Columns = Mock()
        self.Sort = Mock()
        self.array_calls: list[int] = []

    @property
    def EndOfTable(self) -> bool:
        return self._offset >= len(self._rows)

    def GetArray(self, count: int) -> tuple:
        self.array_calls.append(count)
        chunk = self._rows[self._offset : self._offset + count]
        self._offset += len(chunk)
        if not chunk:
            return ()
        ncols = len(chunk[0])
        return tuple(tuple(row[c] for row in chunk) for c in range(ncols))


class TestOutlookToMarkdown(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "raw" / "mail"
        self.index = self.out / ".outlook_export_index.json"

    def test_fallback_void_tags_empty_conversion_and_table_cells(self) -> None:
        html = (
            '<head><meta charset="utf-8"><link rel="stylesheet"><title>secret</title></head>'
            '<body><input><area><base><col><embed><param><source><track><wbr>'
            '<p>계약 내용<br>마감일</p><hr><img src="cid:a"></body>'
        )
        image = AttachmentData("사진.png", "a", content_bytes=_PNG_BYTES)
        msgs = [
            EmailMessage("1", "A", "folder|name", "first", sender_name="a|b", to="x|y",
                         cc="c|d", body_html=html, attachments=[image]),
            EmailMessage("2", "A", "folder", "second", body_html="<head><meta></head>",
                         body_text="일반 텍스트 복원"),
        ]
        with patch.dict(sys.modules, {"html2text": None}):
            result = export_messages_to_raw(msgs, self.out)
        first, second = [Path(path).read_text(encoding="utf-8") for path in result.exported_files]
        for expected in ("계약 내용", "마감일", "](assets/", r"a\|b", r"x\|y", r"c\|d", r"folder\|name"):
            self.assertIn(expected, first)
        self.assertNotIn("secret", first)
        self.assertIn("일반 텍스트 복원", second)

    def test_store_scoped_recovery_and_legacy_entry_fallback(self) -> None:
        a, b, c = [EmailMessage("SAME", store, "folder", "note") for store in "ABC"]
        self.assertEqual(export_messages_to_raw([a, b, a], self.out, dry_run=True).exported, 2)
        self.assertFalse(self.out.exists())
        self.assertEqual(export_messages_to_raw([a], self.out).exported, 1)
        old = json.loads(self.index.read_text())
        old["entries"]["SAME"] = old["entries"][a.dedup_key]
        self.index.write_text(json.dumps(old))
        self.assertEqual(export_messages_to_raw([a, b], self.out).exported, 1)
        self.index.unlink()
        result = export_messages_to_raw([a, b, c], self.out)
        self.assertEqual((result.exported, result.skipped), (1, 2))
        self.assertEqual(set(json.loads(self.index.read_text())["entries"]), {a.dedup_key, b.dedup_key, c.dedup_key})
        (self.out / "legacy.md").write_text('---\noutlook_entry_id: "OLD"\n---\nbody\n')
        legacy = EmailMessage("OLD", "D", "folder", "legacy")
        self.assertEqual(export_messages_to_raw([legacy], self.out).skipped, 1)

    def test_stream_detaches_images_and_isolates_mail_errors(self) -> None:
        now = datetime.now(timezone.utc)

        class Broken:
            Class = OL_CLASS_MAIL
            ReceivedTime = now
            EntryID = "bad"

            @property
            def HTMLBody(self):
                raise RuntimeError("HTMLBody unavailable")

        image = _FakeAttachment("inline.jpg", _PNG_BYTES)
        good = _FakeMailItem(entry_id="good", store_id="S", subject="ok", received=now, attachments=[image])
        folder = _FakeFolder("root", items=[good, Broken()])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([folder])) as service:
            iterator = service.iter_messages("root")
            msg = next(iterator)
            self.assertEqual(service.fetch_errors, [])
            self.assertEqual(list(iterator), [])
            self.assertIn("HTMLBody unavailable", service.fetch_errors[0]["error"])
        image._data = b"changed"
        self.assertEqual(msg.attachments[0].read_bytes(), _PNG_BYTES)
        self.assertFalse(hasattr(msg.attachments[0], "_saver"))
        service = OutlookMailService(app_factory=lambda: _FakeOutlookApp([folder]))
        output = io.StringIO()
        with patch.object(outlook, "OutlookMailService", return_value=service), redirect_stdout(output), \
                patch.object(image, "SaveAsFile", side_effect=AssertionError("unexpected save")) as save:
            code = outlook.main(["export", "--folder", "root", "--out", str(self.out), "--all", "--no-images", "--json"])
        save.assert_not_called()
        report = json.loads(output.getvalue())
        self.assertEqual((code, report["scanned"], report["exported"], report["failed"]), (1, 2, 1, 1))
        self.assertIn("HTMLBody", report["errors"][0]["error"])
        self.assertEqual(report["errors"][0]["entryId"], "bad")

    def test_com_owner_and_balanced_initialization_on_failures(self) -> None:
        com = _FakePythonCom()
        svc = OutlookMailService(coinitialize=True, app_factory=lambda: _FakeOutlookApp([]), pythoncom_module=com)
        svc.list_folders()
        errors = []

        def wrong_thread():
            for action in (svc.list_folders, svc.close):
                try:
                    action()
                except RuntimeError as exc:
                    errors.append(str(exc))

        thread = threading.Thread(target=wrong_thread)
        thread.start()
        thread.join()
        self.assertEqual(len(errors), 2)
        svc.close()
        svc.close()
        self.assertEqual([name for name, _ in com.events], ["init", "uninit"])

        class ComEx(_FakePythonCom):
            COINIT_APARTMENTTHREADED = 2

            def CoInitializeEx(self, mode):
                self.events.append(("ex", mode))
                raise RuntimeError("changed mode")

        ex = ComEx()
        svc = OutlookMailService(coinitialize=True, app_factory=lambda: None, pythoncom_module=ex)
        with self.assertRaisesRegex(RuntimeError, "changed mode"):
            svc.list_folders()
        svc.close()
        self.assertEqual(ex.events, [("ex", 2)])
        com.events.clear()
        with self.assertRaisesRegex(RuntimeError, "connect"):
            with OutlookMailService(coinitialize=True, app_factory=lambda: None, pythoncom_module=com):
                self.fail("namespace creation should fail")
        self.assertEqual([name for name, _ in com.events], ["init", "uninit"])

    def test_fold_and_undated_mail_with_unsorted_items(self) -> None:
        class FoldZone(tzinfo):
            def utcoffset(self, dt):
                return timedelta(hours=-5 if dt.fold else -4)

        dt = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=FoldZone())
        self.assertEqual(outlook._normalize_dt(dt), datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc))
        now = datetime.now(timezone.utc)
        mails = [_FakeMailItem(entry_id=str(i), store_id="s", subject="s", received=t)
                 for i, t in enumerate([now - timedelta(days=12), None, now])]
        root = _FakeFolder("root", items=mails)
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc, \
                patch.object(root.Items, "Sort", side_effect=RuntimeError("unsupported")):
            for bounds, expected in [({}, ["0", "1", "2"]), ({"since_days": 7}, ["2"]),
                                     ({"since": now}, ["2"]), ({"until": now}, ["0", "2"])]:
                self.assertEqual([m.entry_id for m in svc.fetch_messages("root", **bounds)], expected)

    def test_asset_names_formats_and_bmp_metadata(self) -> None:
        attachments = [AttachmentData(f"도표 100% #(1) [note].{ext}", content_bytes=_PNG_BYTES)
                       for ext in ("PNG", "JPG", "JPEG", "GIF", "WEBP", "BMP")]
        attachments.append(AttachmentData("summary.pdf", size=4096))
        attachments[0].content_id = "<img@local>"
        html = '<img data-src="thumb" src="cid:img%40local" alt="[도표]">'
        result = export_messages_to_raw(
            [EmailMessage("a", "s", "f", "test", body_html=html, attachments=attachments)], self.out)
        text = Path(result.exported_files[0]).read_text(encoding="utf-8")
        self.assertEqual(result.images_saved, 6)
        self.assertIn("![_도표_](assets/", text)
        self.assertIn("## 첨부 파일", text)
        self.assertIn("summary.pdf", text)
        for image in (self.out / "assets").iterdir():
            self.assertRegex(image.name, r"^[\w-]+\.(png|jpg|jpeg|gif|webp|bmp)$")
            self.assertIn(f"](assets/{image.name})", text)

    def test_batch_index_and_utf8_byte_limit(self) -> None:
        big = EmailMessage("big", "s", "f", "too large", body_text="한" * 670_000,
                           attachments=[AttachmentData("img.png", content_bytes=_PNG_BYTES)])
        a, b = [EmailMessage(key, "s", "f", key) for key in "ab"]
        with patch.object(outlook, "_save_export_index", wraps=outlook._save_export_index) as save:
            result = export_messages_to_raw([a, big, b], self.out)
        self.assertEqual((result.exported, result.failed, result.images_saved, save.call_count), (2, 1, 0, 1))
        self.assertIn("2,000,000", result.errors[0]["error"])
        self.assertFalse((self.out / "assets").exists())
        self.assertEqual(set(json.loads(self.index.read_text())["entries"]), {a.dedup_key, b.dedup_key})
        self.assertEqual(len(list(self.out.glob("*.md"))), 2)

    def test_locked_index_is_distinct_from_failed_mail_and_can_recover(self) -> None:
        msg = EmailMessage("x", "s", "f", "mail")
        with patch.object(outlook, "_save_export_index", side_effect=PermissionError("locked")):
            result = export_messages_to_raw([msg], self.out)
        self.assertEqual((result.exported, result.failed, result.index_error), (1, 0, "locked"))
        self.assertEqual(export_messages_to_raw([msg], self.out).skipped, 1)
        self.assertIn(msg.dedup_key, json.loads(self.index.read_text())["entries"])
        other = EmailMessage("y", "s", "f", "other")
        with patch.object(outlook.os, "replace", side_effect=PermissionError("locked")):
            self.assertEqual(export_messages_to_raw([other], self.out).failed, 1)
        self.assertEqual(list(self.out.glob("*.tmp")), [])
        self.assertEqual(export_messages_to_raw([other], self.out).exported, 1)

    def test_large_export_checkpoints_committed_mail_every_100_saves(self) -> None:
        messages = [EmailMessage(str(i), "store", "folder", f"Mail {i}") for i in range(201)]
        snapshots = []

        def observe(progress):
            if progress["status"] == "exported" and progress["exported"] in (100, 200):
                snapshots.append(set(json.loads(self.index.read_text())["entries"]))

        with patch.object(outlook, "_save_export_index", wraps=outlook._save_export_index) as save:
            result = export_messages_to_raw([messages[0], *messages], self.out, on_progress=observe)
        self.assertEqual((result.exported, result.skipped, save.call_count), (201, 1, 3))
        self.assertEqual(snapshots, [{msg.dedup_key for msg in messages[:n]} for n in (100, 200)])
        self.assertEqual(len(json.loads(self.index.read_text())["entries"]), 201)

        with patch.object(outlook, "_save_export_index") as save:
            result = export_messages_to_raw(messages, self.out / "dry-run", dry_run=True)
        self.assertEqual(result.exported, 201)
        save.assert_not_called()

    def test_bad_index_basenames_and_windows_reparse_point(self) -> None:
        self.out.mkdir(parents=True)
        outside = self.out.parent / "elsewhere.md"
        outside.touch()
        (self.out / "folder.md").mkdir()
        msg = EmailMessage("a", "s", "f", "mail")
        for bad in ("../elsewhere.md", str(outside), r"..\elsewhere.md", "folder.md", "CON.md", "file:alt.md"):
            self.index.write_text(json.dumps({"entries": {msg.dedup_key: bad}}))
            self.assertEqual(export_messages_to_raw([msg], self.out, dry_run=True).exported, 1)
        with patch.object(Path, "lstat") as check:
            check.return_value.st_mode = stat.S_IFDIR
            check.return_value.st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
            with self.assertRaisesRegex(ValueError, "Linked"):
                outlook._check_output_path(self.out, directory=True)

    def test_linked_destinations_and_index_targets_rejected(self) -> None:
        self.out.parent.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        msg = EmailMessage("k", "s", "f", "note", attachments=[AttachmentData("a.png", content_bytes=_PNG_BYTES)])
        try:
            self.out.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaisesRegex(ValueError, "Linked"):
            export_messages_to_raw([msg], self.out)
        with self.assertRaisesRegex(ValueError, "Linked"):
            export_messages_to_raw([msg], self.out / "child")
        self.out.unlink()
        self.out.mkdir()
        assets = self.out / "assets"
        assets.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Linked"):
            export_messages_to_raw([msg], self.out)
        assets.unlink()
        outside_file = outside / "other.md"
        outside_file.write_text("original")
        self.index.symlink_to(outside_file)
        with self.assertRaisesRegex(ValueError, "Linked"):
            export_messages_to_raw([msg], self.out)
        self.index.unlink()
        (self.out / "link.md").symlink_to(outside_file)
        self.index.write_text(json.dumps({"entries": {msg.dedup_key: "link.md"}}))
        md = Path(export_messages_to_raw([msg], self.out, dry_run=True).exported_files[0])
        md.symlink_to(outside_file)
        self.assertEqual(export_messages_to_raw([msg], self.out).failed, 1)
        md.unlink()
        assets.mkdir()
        (assets / (md.name.split("_")[1] + "_01_a.png")).symlink_to(outside_file)
        self.assertEqual(export_messages_to_raw([msg], self.out).failed, 1)
        self.assertEqual(outside_file.read_text(), "original")
        self.assertEqual(list(outside.iterdir()), [outside_file])

    def _build_fixture_stores(self) -> list[_FakeFolder]:
        now = datetime.now(timezone.utc)
        m1 = _FakeMailItem(
            entry_id="ENTRY-001",
            store_id="STORE-A",
            subject="Q4 아키텍처 점검: 설계안 공유",
            received=now - timedelta(days=1),
            html_body=(
                "<html><body>"
                "<p>안녕하세요. 아래 다이어그램을 확인해 주세요.</p>"
                '<p><img src="cid:img001@outlook.local" alt="아키텍처 다이어그램"></p>'
                '<p><img src="cid:pixel@tracker" alt="pixel"></p>'
                "</body></html>"
            ),
            attachments=[
                _FakeAttachment("image001.png", _PNG_BYTES, content_id="img001@outlook.local", flags=4),
                _FakeAttachment("pixel.png", _TINY_PIXEL, content_id="pixel@tracker", flags=4),
                _FakeAttachment("extra_chart.jpg", _PNG_BYTES),
                _FakeAttachment("spec.pdf", b"%PDF-1.4\n..."),
            ],
        )
        m2 = _FakeMailItem(
            entry_id="ENTRY-002",
            store_id="STORE-A",
            subject="동명 이미지 테스트",
            received=now - timedelta(days=2),
            html_body='<p>두 번째 메일</p><img src="cid:img001@outlook.local" alt="두 번째 그림">',
            attachments=[
                _FakeAttachment("image001.png", _PNG_BYTES + b"X", content_id="img001@outlook.local", flags=4),
            ],
        )
        old_mail = _FakeMailItem(
            entry_id="ENTRY-OLD",
            store_id="STORE-A",
            subject="작년 회의록",
            received=now - timedelta(days=120),
            text_body="오래된 메일 본문입니다.",
        )
        meeting_invite = _FakeMailItem(
            entry_id="MEET-1",
            store_id="STORE-A",
            subject="일정 초대",
            received=now - timedelta(hours=2),
            item_class=53,  # olMeetingRequest, not olMail
        )
        inbox = _FakeFolder("받은 편지함", store_id="STORE-A", items=[old_mail, m2, m1, meeting_invite], unread=2)
        project = _FakeFolder("프로젝트", store_id="STORE-A", items=[], unread=0)
        inbox.Folders.append(project)
        store = _FakeFolder("user@company.com", store_id="STORE-A", subfolders=[inbox])
        return [store]

    def test_folders_period_filtering_and_worker_thread_com(self) -> None:
        stores = self._build_fixture_stores()
        fake_com = _FakePythonCom()

        # Worker thread should automatically CoInitialize & CoUninitialize.
        thread_result: dict[str, object] = {}

        def worker() -> None:
            with OutlookMailService(
                app_factory=lambda: _FakeOutlookApp(stores),
                pythoncom_module=fake_com,
            ) as svc:
                thread_result["folders"] = svc.list_folders()
                thread_result["recent"] = svc.fetch_messages("user@company.com/받은 편지함", since_days=7)
                thread_result["all"] = svc.fetch_messages("user@company.com/받은 편지함")

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual([ev[0] for ev in fake_com.events], ["init", "uninit"])
        self.assertEqual(fake_com.events[0][1], fake_com.events[1][1])

        folders = thread_result["folders"]
        paths = [(f.store_name, f.full_path, f.item_count) for f in folders]
        self.assertIn(("user@company.com", "user@company.com/받은 편지함", 4), paths)
        self.assertIn(("user@company.com", "user@company.com/받은 편지함/프로젝트", 0), paths)

        recent = thread_result["recent"]
        all_msgs = thread_result["all"]
        self.assertEqual([m.entry_id for m in recent], ["ENTRY-001", "ENTRY-002"])
        self.assertEqual([m.entry_id for m in all_msgs], ["ENTRY-001", "ENTRY-002", "ENTRY-OLD"])
        # Exchange EX address resolved to SMTP
        self.assertEqual(recent[0].sender_email, "hong@example.com")

    def test_export_cid_rewrite_dedup_ocr_and_studio_v2_compatibility(self) -> None:
        stores = self._build_fixture_stores()
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp(stores)) as svc:
            messages = svc.fetch_messages("user@company.com/받은 편지함", since_days=7)

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "wiki").mkdir()
            (workspace / "wiki" / "index.md").write_text("# Index\n", encoding="utf-8")
            out_dir = workspace / "raw" / "outlook" / "inbox"

            first = export_messages_to_raw(
                messages,
                out_dir,
                save_images=True,
                min_image_bytes=1024,
                enable_ocr=True,
                ocr_fn=lambda p: f"OCR:{p.name}",
            )
            self.assertEqual((first.scanned, first.exported, first.skipped, first.failed), (2, 2, 0, 0))
            # m1: image001.png + extra_chart.jpg (pixel.png skipped); m2: image001.png => 3 images total
            self.assertEqual(first.images_saved, 3)

            asset_files = sorted(p.name for p in (out_dir / "assets").glob("*"))
            self.assertEqual(len(asset_files), 3)

            md_files = sorted(out_dir.glob("*.md"))
            self.assertEqual(len(md_files), 2)
            md_text = "\n".join(p.read_text(encoding="utf-8") for p in md_files)
            self.assertNotIn("cid:img001@outlook.local", md_text)
            self.assertIn("](assets/", md_text)
            self.assertIn("## 이미지 추출 텍스트", md_text)
            self.assertIn("OCR:", md_text)
            self.assertIn("## 첨부 이미지", md_text)
            self.assertIn("## 첨부 파일", md_text)
            self.assertIn("spec.pdf", md_text)

            # Re-run skips identical EntryIDs cleanly.
            second = export_messages_to_raw(messages, out_dir, save_images=True)
            self.assertEqual((second.exported, second.skipped, second.failed), (0, 2, 0))

            # Even if index JSON is deleted, frontmatter fallback still skips already-exported EntryIDs.
            (out_dir / ".outlook_export_index.json").unlink()
            third = export_messages_to_raw(messages, out_dir, save_images=True)
            self.assertEqual((third.exported, third.skipped, third.failed), (0, 2, 0))

            # Studio v2 unit splitter recognizes exported Markdown cleanly.
            for md_file in md_files:
                units = split_source_units(workspace, md_file.relative_to(workspace).as_posix())
                self.assertEqual(len(units), 1)
                self.assertEqual((units[0].start_byte, units[0].end_byte), (0, md_file.stat().st_size))

            # Studio v2 Lint must NOT flag raw/outlook/inbox/assets/*.png as extraction_required errors.
            lint = WikiLintGraph(workspace_root=workspace, mode="wiki").run()
            codes = [issue.code for issue in lint.issues]
            self.assertNotIn("extraction_required", codes)

            # Studio v2 raw source board lists only the 2 .md files and serves assets inline via /api/v2/files/raw.
            app = StudioServerApp(workspace_root=workspace, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
            self.addCleanup(app.close)
            board = _build_raw_source_board(app)
            self.assertEqual(len(board["sources"]), 2)
            self.assertTrue(all(item["path"].endswith(".md") for item in board["sources"]))

            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)

            img_rel = f"raw/outlook/inbox/assets/{asset_files[0]}"
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/v2/files/raw?path={quote(img_rel)}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("image/", resp.headers.get("Content-Type", ""))
                self.assertTrue(resp.read().startswith(b"\x89PNG"))

    def test_mail_folder_counts_batch_and_fallback(self):
        inbox = _FakeFolder("Inbox")

        class FastFolder:
            Name = "Fast"
            DefaultItemType = 0
            PropertyAccessor = Mock(GetProperties=Mock(return_value=(31, 4)))

            @property
            def Items(self):
                raise AssertionError("Items should not be read")

        fast = FastFolder()
        calendar = _FakeFolder("Calendar")
        calendar.DefaultItemType = 1
        slow = _FakeFolder("Slow", items=[object()], unread=1)
        slow.PropertyAccessor = Mock(GetProperties=Mock(return_value=(True, -2147221233)))
        root = _FakeFolder("Store", subfolders=[calendar, inbox, fast, slow])
        root.DefaultItemType = 1
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc:
            folders = [folder.to_dict() for folder in svc.list_folders()]
        self.assertEqual([(f["name"], f["itemCount"], f["unreadCount"], f["depth"]) for f in folders],
                         [("Inbox", 0, 0, 1), ("Fast", 31, 4, 1), ("Slow", 1, 1, 1)])
        fast.PropertyAccessor.GetProperties.assert_called_once_with([
            outlook_mail.PR_CONTENT_COUNT, outlook_mail.PR_CONTENT_UNREAD,
        ])

    def test_sender_item_properties_and_exchange_cache(self):
        now = datetime.now(timezone.utc)
        messages = [_FakeMailItem(entry_id=str(i), store_id="S", subject="mail", received=now) for i in range(4)]
        messages[0].Sender = Mock(GetExchangeUser=Mock(side_effect=AssertionError("GAL accessed")))
        messages[0].PropertyAccessor = _FakePropertyAccessor({
            "http://schemas.microsoft.com/mapi/proptag/0x5D01001F": "direct@x",
        })
        # Delegate / SentRepresenting SMTP (0x5D02001F) must NOT overwrite the actual sender's address.
        messages[1].PropertyAccessor = _FakePropertyAccessor({
            "http://schemas.microsoft.com/mapi/proptag/0x5D01001F": -2147221233,
            "http://schemas.microsoft.com/mapi/proptag/0x5D02001F": "delegate-mailbox@x",
        })
        messages[1].SenderEmailAddress = "/O=EXCHANGELABS/CN=DELEGATE"
        messages[1].Sender = Mock(GetExchangeUser=Mock(return_value=_FakeExchangeUser("actual-sender@x")))
        for item in messages[2:]:
            item.SenderEmailAddress = "/O=EXCHANGELABS/CN=OTHER"
        sender = Mock(GetExchangeUser=Mock(return_value=_FakeExchangeUser("gal@x")))
        messages[2].Sender = messages[3].Sender = sender
        folder = _FakeFolder("Mail", items=messages)
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([folder])) as svc:
            rows = svc.list_message_previews("Mail")
            self.assertEqual([m["senderEmail"] for m in rows], ["direct@x", "actual-sender@x", "gal@x", "gal@x"])
            messages[0].Sender.GetExchangeUser.assert_not_called()
            self.assertEqual(svc._ex_smtp_cache[messages[3].SenderEmailAddress], "gal@x")
            list(svc.iter_messages("Mail", save_images=False))
        sender.GetExchangeUser.assert_called_once_with()
        messages[0].Sender.GetExchangeUser.assert_called_once_with()

        sender.GetExchangeUser.side_effect = RuntimeError("offline")
        sender.PropertyAccessor = _FakePropertyAccessor({})
        cache = {}
        self.assertEqual(outlook_mail._resolve_sender_email(messages[2], cache), messages[2].SenderEmailAddress)
        self.assertEqual(outlook_mail._resolve_sender_email(messages[3], cache), messages[3].SenderEmailAddress)
        self.assertEqual(sender.GetExchangeUser.call_count, 2)

    def test_table_preview_exact_boundaries_and_provider_fallbacks(self):
        since = datetime(2026, 3, 8, 1, 30, tzinfo=timezone(timedelta(hours=-8)))
        until = datetime(2026, 3, 8, 3, 30, tzinfo=timezone(timedelta(hours=-7)))

        def row(entry, received, cls="IPM.Note", has_attach=True, msgid=""):
            return (entry, entry, "홍길동", received, cls, has_attach, "table@x", "raw@x", "EX", msgid)

        rows = [
            row("too-new", until + timedelta(seconds=1)),
            row("upper", until, "ipm.note.SMIME", True),
            row("calendar", until, "IPM.Appointment", True),
            row("lower", since, "", -2147221233),
            row("too-old", since - timedelta(seconds=1)),
        ]
        table = _FakeTable(rows)
        fast = _FakeFolder("Fast")
        del fast.Items
        fast.GetTable = Mock(return_value=table)
        slow = _FakeFolder("Slow", items=[
            _FakeMailItem(entry_id="slow", store_id="STORE-1", subject="slow", received=since,
                          attachments=[_FakeAttachment("a.png", _PNG_BYTES)]),
        ])
        bad_table = _FakeTable(rows)
        bad_table.Columns.Add.side_effect = RuntimeError("column unavailable")
        slow.GetTable = Mock(return_value=bad_table)
        root = _FakeFolder("Account", subfolders=[fast, slow])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc:
            with patch.object(outlook_mail, "_load_export_index", return_value={}) as load_index:
                result = svc.list_multi_folder_previews(
                    ["Account/Fast", "Account/Slow"], since=since, until=until,
                    existing_dir_resolver=lambda path: (self.out, "raw/" + path),
                )
                load_index.assert_called_once()
            self.assertEqual(svc.last_preview_meta["mode"], "mixed")
            self.assertGreaterEqual(svc.last_preview_meta["durationMs"], 0)
            fast.GetTable.assert_called_once_with()
            table.Columns.RemoveAll.assert_called_once()
            self.assertEqual(table.Columns.Add.call_args_list, [call(name) for name in _EXPECTED_TABLE_COLUMNS])
            table.Sort.assert_called_once_with("http://schemas.microsoft.com/mapi/proptag/0x0E060040", True)
            self.assertEqual([msg["entryId"] for msg in result], ["upper", "lower", "slow"])
            self.assertEqual(result[0]["senderEmail"], "table@x")
            self.assertEqual(result[0]["outputRelDir"], "raw/Account/Fast")
            self.assertTrue(result[0]["hasAttachments"])
            self.assertFalse(result[1]["hasAttachments"])
            self.assertFalse(result[0]["attachmentDetailsAvailable"])
            self.assertTrue(result[2]["attachmentDetailsAvailable"])
            self.assertEqual(result[2]["imageCount"], 1)

            # Column-major GetArray() fallback works for 1, 10 (square), and 11 rows.
            for count in (1, 10, 11):
                col_rows = [
                    row(f"cm-{i}", until - timedelta(minutes=i), "IPM.Note", i % 2 == 0)
                    for i in range(count)
                ]
                col_table = _ColumnMajorArrayTable(col_rows)
                fast.GetTable = Mock(return_value=col_table)
                got = svc.list_message_previews("Account/Fast", limit=20)
                self.assertEqual([msg["entryId"] for msg in got], [f"cm-{i}" for i in range(count)])
                self.assertEqual(svc.last_preview_meta["mode"], "table")

    def test_index_opens_only_unindexed_markdown_and_recovers_replaced_files(self):
        self.out.mkdir(parents=True)
        keyed = EmailMessage("indexed", "S", "folder", "indexed")
        orphan = EmailMessage("orphan", "S", "folder", "orphan")
        replaced = EmailMessage("replaced", "S", "folder", "replaced")
        for msg in (keyed, orphan):
            (self.out / f"{msg.entry_id}.md").write_text(f"---\noutlook_dedup_key: {msg.dedup_key}\n---\nbody")
        outlook_mail._save_export_index(self.index, {keyed.dedup_key: "indexed.md"})
        opened = []
        original_open = Path.open

        def track(path, *args, **kwargs):
            opened.append(path.name)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", track):
            index = outlook_mail._load_export_index(self.index, self.out)
        self.assertEqual(index, {keyed.dedup_key: "indexed.md", orphan.dedup_key: "orphan.md"})
        self.assertEqual(opened, [self.index.name, "orphan.md"])

        # Replacing an already-indexed filename with a different document invalidates its stamp and recovers the new key.
        (self.out / "indexed.md").write_text(
            f"---\noutlook_dedup_key: {replaced.dedup_key}\n---\nreplaced body with longer content"
        )
        refreshed = outlook_mail._load_export_index(self.index, self.out)
        self.assertNotIn(keyed.dedup_key, refreshed)
        self.assertEqual(refreshed[replaced.dedup_key], "indexed.md")
        self.assertEqual(refreshed[orphan.dedup_key], "orphan.md")

    def test_extraction_skips_tiny_images_reuses_temp_and_preserves_plain_body(self):
        now = datetime.now(timezone.utc)
        tiny = _FakeAttachment("tiny.png", _TINY_PIXEL)
        tiny.SaveAsFile = Mock(side_effect=AssertionError("tiny image saved"))
        big = _FakeAttachment("big.png", _PNG_BYTES)
        paths = []
        save = big.SaveAsFile
        big.SaveAsFile = lambda path: (paths.append(Path(path)), save(path))

        class HtmlOnly(_FakeMailItem):
            def __getattribute__(self, name):
                if name == "Body":
                    raise AssertionError("plain Body should not be read")
                return super().__getattribute__(name)

        rich = HtmlOnly(entry_id="rich", store_id="S", subject="rich", received=now,
                        html_body="<p>body</p>", attachments=[tiny, big, big])
        plain = _FakeMailItem(entry_id="plain", store_id="S", subject="plain", received=now,
                              html_body="<head><meta><link></head><style>.secret{}</style><p>&nbsp;</p>",
                              text_body="plain fallback", attachments=[big])
        folder = _FakeFolder("Mail", items=[rich, plain])
        factory = tempfile.TemporaryDirectory
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([folder])) as svc, \
                patch.object(outlook_mail.tempfile, "TemporaryDirectory", wraps=factory) as temp:
            result = export_messages_to_raw(svc.iter_messages("Mail"), self.out)
        temp.assert_called_once_with(prefix="outlook_att_")
        tiny.SaveAsFile.assert_not_called()
        self.assertEqual((result.exported, result.images_saved), (2, 3))
        self.assertEqual([path.name for path in paths], ["att_1.png", "att_2.png", "att_0.png"])
        self.assertEqual(len({path.parent for path in paths}), 1)
        self.assertFalse(paths[0].parent.exists())
        self.assertIn("plain fallback", Path(result.exported_files[1]).read_text())

    def test_direct_refs_and_scan_skips_before_extraction(self):
        now = datetime.now(timezone.utc)
        saved = _FakeMailItem(entry_id="saved", store_id="S", subject="saved", received=now)
        fresh = _FakeMailItem(entry_id="fresh", store_id="S", subject="fresh", received=now)
        folder = _FakeFolder("Mail", items=[saved, fresh])
        app = _FakeOutlookApp([folder])
        refs = [
            {"folderPath": "Mail", "entryId": "saved", "storeId": "S"},
            {"folderPath": "Mail", "entryId": "fresh", "storeId": ""},
        ]
        app._ns.GetItemFromID = Mock(return_value=fresh)
        skip = {"legacy:saved"}
        with OutlookMailService(app_factory=lambda: app) as svc:
            with patch.object(svc, "resolve_folder", side_effect=AssertionError("scan called")):
                direct = list(svc.iter_messages_by_refs(refs, skip_dedup_keys=skip))
            self.assertEqual([msg.entry_id for msg in direct], ["fresh"])
            app._ns.GetItemFromID.assert_called_once_with("fresh")
            with patch.object(svc, "_extract_mail_item", wraps=svc._extract_mail_item) as extract:
                scanned = list(svc.iter_messages("Mail", skip_dedup_keys=skip))
            self.assertEqual([msg.entry_id for msg in scanned], ["fresh"])
            extract.assert_called_once()
            self.assertIs(extract.call_args.args[0], fresh)
            # GetItemFromID raising NotImplementedError must propagate to trigger caller fallback.
            app._ns.GetItemFromID = Mock(side_effect=NotImplementedError("unsupported"))
            with self.assertRaises(NotImplementedError):
                list(svc.iter_messages_by_refs([refs[1]]))

    def test_sanitize_filename_windows_safety(self) -> None:
        self.assertTrue(sanitize_filename("CON.md").startswith("_"))
        self.assertNotIn(":", sanitize_filename("Re: [공유] A/B*C?"))

    def test_reparse_point_allows_onedrive_cloud_tag_but_rejects_symlink_and_junction(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        # OneDrive Cloud Files reparse tag (IO_REPARSE_TAG_CLOUD = 0x9000001A) is not a symlink or junction.
        with patch.object(Path, "lstat") as check:
            check.return_value.st_mode = stat.S_IFDIR
            check.return_value.st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            check.return_value.st_reparse_tag = 0x9000001A
            self.assertTrue(outlook._check_output_path(self.out, directory=True))
        for tag in (0xA000000C, 0xA0000003):
            with self.subTest(tag=hex(tag)), patch.object(Path, "lstat") as check:
                check.return_value.st_mode = stat.S_IFDIR
                check.return_value.st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
                check.return_value.st_reparse_tag = tag
                with self.assertRaisesRegex(ValueError, "Linked"):
                    outlook._check_output_path(self.out, directory=True)

    def test_outlook_availability_reports_frozen_missing_and_dll_import_errors(self) -> None:
        with patch.object(outlook.sys, "platform", "win32"), \
                patch.object(outlook.sys, "frozen", True, create=True), \
                patch.object(outlook.importlib.util, "find_spec", return_value=None):
            status = outlook.outlook_availability()
        self.assertFalse(status["available"])
        self.assertFalse(status["pywin32"])
        self.assertIn("데스크톱 설치본", status["reason"])

        def _fail_pythoncom(name: str):
            if name == "pythoncom":
                raise OSError("DLL load failed while importing pythoncom")
            return object()

        with patch.object(outlook.sys, "platform", "win32"), \
                patch.object(outlook.importlib.util, "find_spec", return_value=object()), \
                patch.object(outlook.importlib, "import_module", side_effect=_fail_pythoncom):
            status = outlook.outlook_availability()
        self.assertFalse(status["available"])
        self.assertIn("DLL load failed", status["reason"])

    def test_ensure_connected_falls_back_to_dynamic_dispatch_and_surfaces_com_error(self) -> None:
        fake_app = _FakeOutlookApp([_FakeFolder("Mail")])
        fake_pythoncom = Mock()
        fake_pythoncom.COINIT_APARTMENTTHREADED = 2
        fake_dynamic = Mock()
        fake_dynamic.Dispatch = Mock(return_value=fake_app)
        fake_client = Mock()
        fake_client.Dispatch = Mock(side_effect=AttributeError("gen_py cache broken"))
        fake_client.dynamic = fake_dynamic
        fake_win32com = Mock()
        fake_win32com.client = fake_client

        fake_modules = {
            "pythoncom": fake_pythoncom,
            "win32com": fake_win32com,
            "win32com.client": fake_client,
            "win32com.client.dynamic": fake_dynamic,
        }
        with patch.object(outlook.sys, "platform", "win32"), patch.dict(sys.modules, fake_modules):
            with OutlookMailService(coinitialize=True) as svc:
                folders = svc.list_folders()
        self.assertEqual(len(folders), 1)
        fake_dynamic.Dispatch.assert_called_once_with("Outlook.Application")
        fake_pythoncom.CoUninitialize.assert_called_once()

        fake_dynamic.Dispatch.side_effect = RuntimeError("dynamic failed")
        fake_client.Dispatch.side_effect = RuntimeError("CO_E_SERVER_EXEC_FAILURE")
        with patch.object(outlook.sys, "platform", "win32"), patch.dict(sys.modules, fake_modules):
            with self.assertRaisesRegex(RuntimeError, r"Failed to connect.*CO_E_SERVER_EXEC_FAILURE"):
                with OutlookMailService(coinitialize=True):
                    pass

    def test_message_id_and_legacy_meta_dedup_across_stores_and_distinct_msgs(self) -> None:
        ts = datetime(2026, 4, 15, 9, 30, 12, tzinfo=timezone.utc)
        first = EmailMessage(
            entry_id="E-1", store_id="S-1", folder_path="Inbox", subject="분기 실적 공유",
            sender_name="홍길동", sender_email="hong@example.com", received_at=ts,
            body_text="본문 1", internet_message_id="<MSG-001@Example.COM>",
        )
        moved_copy = EmailMessage(
            entry_id="E-2", store_id="S-ARCHIVE", folder_path="Archive", subject="분기 실적 공유",
            sender_name="홍길동", sender_email="hong@example.com", received_at=ts,
            body_text="본문 1", internet_message_id="msg-001@example.com",
        )
        distinct_same_sec = EmailMessage(
            entry_id="E-3", store_id="S-1", folder_path="Inbox", subject="분기 실적 공유",
            sender_name="홍길동", sender_email="hong@example.com", received_at=ts,
            body_text="다른 메일", internet_message_id="<MSG-002@example.com>",
        )

        # Same Message-ID (case/angle-bracket normalized) skips; distinct Message-ID in same second exports.
        res1 = export_messages_to_raw([first, moved_copy, distinct_same_sec], self.out)
        self.assertEqual((res1.exported, res1.skipped, res1.failed), (2, 1, 0))
        self.assertIn('internet_message_id: "<MSG-001@Example.COM>"', Path(res1.exported_files[0]).read_text(encoding="utf-8"))

        # Workspace-wide index merges across subdirectories and pre-skips in iter_messages before COM extraction.
        ws_root = self.out / "ws_outlook"
        inbox_dir = ws_root / "inbox"
        export_messages_to_raw([first], inbox_dir)
        ws_idx = outlook.load_workspace_outlook_index(ws_root)
        self.assertIn(first.message_id_key, ws_idx)

        dup_item = _FakeMailItem(
            entry_id="E-99", store_id="S-PST", subject="분기 실적 공유", received=ts,
            internet_message_id="msg-001@example.com",
        )
        fresh_item = _FakeMailItem(
            entry_id="E-100", store_id="S-PST", subject="새 메일", received=ts,
            internet_message_id="<MSG-NEW@example.com>",
        )
        folder = _FakeFolder("Archive", store_id="S-PST", items=[dup_item, fresh_item])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([folder])) as svc:
            with patch.object(svc, "_extract_mail_item", wraps=svc._extract_mail_item) as extract:
                got = list(svc.iter_messages("Archive", skip_dedup_keys=set(ws_idx)))
        self.assertEqual([m.entry_id for m in got], ["E-100"])
        extract.assert_called_once()
        self.assertIs(extract.call_args.args[0], fresh_item)

        # Deleting the exported file clears its msgid key from the index, allowing re-export.
        for md in inbox_dir.glob("*.md"):
            md.unlink()
        self.assertEqual(outlook.load_workspace_outlook_index(ws_root), {})

        # Legacy v1 index + frontmatter without internet_message_id falls back to meta fingerprint.
        legacy_dir = self.out / "legacy_v1"
        legacy_dir.mkdir(parents=True)
        legacy_msg = EmailMessage(
            entry_id="OLD-1", store_id="S-OLD", folder_path="Inbox", subject="레거시 안내",
            sender_name="김철수", sender_email="kim@example.com", received_at=ts, body_text="내용",
        )
        legacy_md = legacy_dir / "2026-04-15_legacy.md"
        legacy_md.write_text(
            "---\n"
            'source: "outlook"\n'
            f'outlook_entry_id: "{legacy_msg.entry_id}"\n'
            f'outlook_dedup_key: "{legacy_msg.dedup_key}"\n'
            'subject: "레거시 안내"\n'
            'from: "김철수 <kim@example.com>"\n'
            f'received_at: "{ts.isoformat()}"\n'
            "---\nbody\n",
            encoding="utf-8",
        )
        stamp = outlook._file_stamp(legacy_md)
        (legacy_dir / outlook._INDEX_FILENAME).write_text(
            json.dumps({"version": 1, "entries": {legacy_msg.dedup_key: legacy_md.name}, "stamps": {legacy_md.name: stamp}}),
            encoding="utf-8",
        )
        moved_legacy = EmailMessage(
            entry_id="NEW-2", store_id="S-NEW", folder_path="Archive", subject="레거시 안내",
            sender_name="김철수", sender_email="kim@example.com", received_at=ts,
            body_text="내용", internet_message_id="<NOW-HAS-ID@example.com>",
        )
        res_legacy = export_messages_to_raw([moved_legacy], legacy_dir)
        self.assertEqual((res_legacy.exported, res_legacy.skipped), (0, 1))

    def test_cancel_check_stops_mid_batch_and_persists_exported_index(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        msgs = [
            EmailMessage(
                entry_id=f"C-{i}", store_id="S-1", folder_path="Inbox", subject=f"메일 {i}",
                sender_name="홍길동", sender_email="hong@example.com",
                received_at=ts + timedelta(minutes=i), body_text=f"본문 {i}",
                internet_message_id=f"<CANCEL-{i}@example.com>",
            )
            for i in range(5)
        ]
        cancelled = False

        def on_progress(info: dict) -> None:
            nonlocal cancelled
            if info["exported"] >= 2:
                cancelled = True

        res = export_messages_to_raw(msgs, self.out, on_progress=on_progress, cancel_check=lambda: cancelled)
        self.assertTrue(res.cancelled)
        self.assertEqual(res.exported, 2)
        self.assertEqual(len(list(self.out.glob("*.md"))), 2)

        # Resuming the same batch skips the 2 already-saved emails and exports only the remaining 3.
        res2 = export_messages_to_raw(msgs, self.out)
        self.assertFalse(res2.cancelled)
        self.assertEqual((res2.exported, res2.skipped), (3, 2))

    def test_extract_mail_item_uses_get_properties_batch_with_oversized_field_fallback(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        att_props = Mock()
        att_props.GetProperties = Mock(return_value=("cid-chart@x", "", 4))
        att_props.GetProperty = Mock(side_effect=AssertionError("GetProperty should not be called when GetProperties succeeds"))
        att = _FakeAttachment("chart.png", _PNG_BYTES)
        att.PropertyAccessor = att_props

        item = _FakeMailItem(
            entry_id="BATCH-1",
            store_id="STORE-B",
            subject="fallback-subj",
            html_body='<p>Report</p><img src="cid:cid-chart@x">',
            received=ts,
            attachments=[att],
        )
        item.To = "huge-list@company.com"
        item.CC = "lead@company.com"
        # Simulate MAPI_E_NOT_ENOUGH_MEMORY (-2147024882) on PR_DISPLAY_TO only.
        item_props = Mock()
        item_props.GetProperties = Mock(return_value=(
            "주간 보고", "김팀장", "EX", "/O=CORP/CN=KIM", "kim@company.com",
            -2147024882, "lead@company.com", "주간", "<BATCH-1@company.com>", True,
        ))
        item_props.GetProperty = Mock(side_effect=AssertionError("GetProperty should not be called"))
        item.PropertyAccessor = item_props

        inbox = _FakeFolder("Inbox", store_id="STORE-B", items=[item])
        root = _FakeFolder("Mail", store_id="STORE-B", subfolders=[inbox])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc:
            msgs = list(svc.iter_messages("Mail/Inbox"))
        self.assertEqual(len(msgs), 1)
        msg = msgs[0]
        self.assertEqual(msg.subject, "주간 보고")
        self.assertEqual(msg.sender_name, "김팀장")
        self.assertEqual(msg.sender_email, "kim@company.com")
        self.assertEqual(msg.to, "huge-list@company.com")
        self.assertEqual(msg.cc, "lead@company.com")
        self.assertEqual(msg.internet_message_id, "<BATCH-1@company.com>")
        self.assertEqual(msg.attachments[0].content_id, "cid-chart@x")
        self.assertTrue(msg.attachments[0].is_inline)
        item_props.GetProperties.assert_called_once()
        att_props.GetProperties.assert_called_once()

    def test_resolve_sender_email_checks_cache_before_com_and_caches_pr_sender_smtp(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        cache: dict[str, str] = {}
        first = _FakeMailItem(
            entry_id="EX-1", store_id="S-1", subject="a", received=ts, sender_email="/O=CORP/CN=USER1",
        )
        first.SenderEmailType = "EX"
        first.PropertyAccessor = Mock()
        first.PropertyAccessor.GetProperty = Mock(return_value="user1@corp.com")
        self.assertEqual(outlook_mail._resolve_sender_email(first, cache), "user1@corp.com")
        self.assertEqual(cache["/O=CORP/CN=USER1"], "user1@corp.com")
        first.PropertyAccessor.GetProperty.assert_called_once()

        # Second item with same EX DN must hit cache with 0 COM calls.
        second = _FakeMailItem(
            entry_id="EX-2", store_id="S-1", subject="b", received=ts, sender_email="/O=CORP/CN=USER1",
        )
        second.SenderEmailType = "EX"
        second.PropertyAccessor = Mock()
        second.PropertyAccessor.GetProperty = Mock(side_effect=AssertionError("COM should not be called on cache hit"))
        self.assertEqual(outlook_mail._resolve_sender_email(second, cache), "user1@corp.com")

    def test_iter_messages_uses_mapi_table_prefilter_to_skip_without_opening_items(self) -> None:
        since = datetime(2026, 4, 10, 0, 0, 0, tzinfo=timezone.utc)
        t_new = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        t_skip = datetime(2026, 4, 14, 10, 0, 0, tzinfo=timezone.utc)
        t_old = datetime(2026, 4, 1, 10, 0, 0, tzinfo=timezone.utc)

        def row(entry_id: str, dt: datetime, msgid: str = "") -> tuple:
            return (entry_id, f"Subj {entry_id}", "Sender", dt, "IPM.Note", False, "s@x.com", "s@x.com", "SMTP", msgid)

        table = _FakeTable([
            row("E-NEW", t_new, "<NEW@x.com>"),
            row("E-SKIP", t_skip, "<SKIP@x.com>"),
            row("E-OLD", t_old, "<OLD@x.com>"),
        ])
        new_item = _FakeMailItem(entry_id="E-NEW", store_id="ST-1", subject="Subj E-NEW", received=t_new, text_body="hello")
        skip_item = _FakeMailItem(entry_id="E-SKIP", store_id="ST-1", subject="Subj E-SKIP", received=t_skip, text_body="skip")
        inbox = _FakeFolder("Inbox", store_id="ST-1", items=[new_item, skip_item])
        inbox.GetTable = Mock(return_value=table)
        root = _FakeFolder("Mail", store_id="ST-1", subfolders=[inbox])
        app = _FakeOutlookApp([root])
        ns = app.GetNamespace("MAPI")
        opened: list[str] = []
        by_id = {"E-NEW": new_item, "E-SKIP": skip_item}

        def tracking_get(entry_id: str, _store_id: str = ""):
            opened.append(entry_id)
            return by_id[entry_id]

        ns.GetItemFromID = tracking_get
        skip_key = outlook_mail._dedup_key_for("ST-1", "E-SKIP")
        skipped_ids: list[str] = []
        with OutlookMailService(app_factory=lambda: app) as svc:
            msgs = list(svc.iter_messages(
                "Mail/Inbox", since=since, skip_dedup_keys={skip_key},
                on_skip=lambda eid, _sid: skipped_ids.append(eid),
            ))
        self.assertEqual([m.entry_id for m in msgs], ["E-NEW"])
        self.assertEqual(skipped_ids, ["E-SKIP"])
        # Only E-NEW was opened via GetItemFromID; E-SKIP and E-OLD never opened a MailItem!
        self.assertEqual(opened, ["E-NEW"])

    def test_direct_asset_staging_single_write_and_cleanup_on_error(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        assets_dir = self.out / "assets"
        ok_item = _FakeMailItem(
            entry_id="STG-1", store_id="S-1", subject="Good", received=ts,
            html_body='<p>Hi</p><img src="cid:img1@x">',
            attachments=[
                _FakeAttachment("tiny.png", b"\x89PNG" + b"0" * 10, content_id="tiny@x"),
                _FakeAttachment("pic.png", _PNG_BYTES, content_id="img1@x"),
            ],
        )
        # Second email exceeds MAX_MARKDOWN_BYTES so it fails after staging; its .tmp must be cleaned up.
        bad_item = _FakeMailItem(
            entry_id="STG-2", store_id="S-1", subject="TooBig", received=ts,
            text_body="X" * (outlook_mail.MAX_MARKDOWN_BYTES + 100),
            attachments=[_FakeAttachment("orphan.png", _PNG_BYTES)],
        )
        inbox = _FakeFolder("Inbox", store_id="S-1", items=[ok_item, bad_item])
        root = _FakeFolder("Mail", store_id="S-1", subfolders=[inbox])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc:
            msgs = list(svc.iter_messages("Mail/Inbox", min_image_bytes=100, asset_staging_dir=assets_dir))
            self.assertEqual(len(msgs), 2)
            # Staged directly on disk without loading bytes into RAM.
            self.assertIsNone(msgs[0].attachments[0].content_bytes)
            self.assertIsNotNone(msgs[0].attachments[0].staged_path)
            self.assertTrue(msgs[0].attachments[0].staged_path.exists())
            res = export_messages_to_raw(msgs, self.out, min_image_bytes=100, workers=2)
        self.assertEqual((res.exported, res.failed, res.images_saved), (1, 1, 1))
        # No leftover .outlook-att-*.tmp files after commit and failure cleanup.
        self.assertEqual(list(assets_dir.glob(".outlook-*")), [])
        self.assertEqual(len(list(assets_dir.glob("*.png"))), 1)

    def test_incremental_stamps_avoid_restatting_unchanged_files(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        first = EmailMessage(
            entry_id="INC-1", store_id="S-1", folder_path="Inbox", subject="First",
            received_at=ts, body_text="one",
        )
        second = EmailMessage(
            entry_id="INC-2", store_id="S-1", folder_path="Inbox", subject="Second",
            received_at=ts + timedelta(minutes=1), body_text="two",
        )
        export_messages_to_raw([first], self.out)
        index, stamps = outlook_mail.load_destination_index_with_stamps(self.out)
        first_name = index[first.dedup_key]
        self.assertIn(first_name, stamps)

        stat_targets: list[str] = []
        real_stamp = outlook_mail._file_stamp

        def tracking_stamp(path: Path) -> list[int] | None:
            stat_targets.append(path.name)
            return real_stamp(path)

        with patch.object(outlook_mail, "_file_stamp", side_effect=tracking_stamp):
            res = export_messages_to_raw([second], self.out, existing_index=index, existing_stamps=stamps)
        self.assertEqual(res.exported, 1)
        # First file was already in stamps so _file_stamp must NOT be called on it again.
        self.assertNotIn(first_name, stat_targets)
        self.assertIn(index[second.dedup_key], stat_targets)

    def test_parallel_workers_dedup_in_flight_and_preserve_order(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
        msgs = [
            EmailMessage(
                entry_id=f"P-{i}", store_id="S-1", folder_path="Inbox", subject=f"Same Subject",
                sender_email="a@corp.com", received_at=ts, body_text=f"body-{i}",
                internet_message_id=f"<P-{i}@corp.com>",
            )
            for i in range(6)
        ]
        # Duplicate of P-0 in the same batch must be skipped via in_flight_keys / existing.
        dup = EmailMessage(
            entry_id="P-0-DUP", store_id="S-2", folder_path="Inbox", subject="Same Subject",
            sender_email="a@corp.com", received_at=ts, body_text="body-dup",
            internet_message_id="<P-0@corp.com>",
        )
        res = export_messages_to_raw([*msgs, dup], self.out, workers=4)
        self.assertEqual((res.exported, res.skipped, res.failed), (6, 1, 0))
        # Deterministic input ordering preserved despite 4 parallel workers.
        bodies = [Path(p).read_text(encoding="utf-8") for p in res.exported_files]
        for idx, text in enumerate(bodies):
            self.assertIn(f"body-{idx}", text)

    def test_extract_mail_item_skips_attachments_com_when_pr_hasattach_false_and_no_cid(self) -> None:
        ts = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)

        class _NoAttachAccessItem(_FakeMailItem):
            @property
            def Attachments(self):
                raise AssertionError("Attachments COM should not be accessed when PR_HASATTACH=False and no cid:")

            @Attachments.setter
            def Attachments(self, value) -> None:
                self._attachments = value

        plain_item = _NoAttachAccessItem(
            entry_id="NOATT-1", store_id="S-1", subject="Plain", received=ts,
            html_body="<p>본문만 있는 메일</p>",
        )
        plain_item.PropertyAccessor = Mock()
        plain_item.PropertyAccessor.GetProperties = Mock(return_value=(
            "Plain", "Sender", "SMTP", "a@corp.com", "", "b@corp.com", "", "Plain", "<NOATT-1@corp.com>", False,
        ))

        # Hidden inline cid: image must still inspect Attachments even when PR_HASATTACH is False.
        cid_att = _FakeAttachment("inline.png", _PNG_BYTES, content_id="hidden1@corp")
        cid_item = _FakeMailItem(
            entry_id="CID-1", store_id="S-1", subject="HiddenInline", received=ts,
            html_body='<p>See <img src="cid:hidden1@corp"></p>',
            attachments=[cid_att],
        )
        cid_item.PropertyAccessor = Mock()
        cid_item.PropertyAccessor.GetProperties = Mock(return_value=(
            "HiddenInline", "Sender", "SMTP", "a@corp.com", "", "b@corp.com", "", "HiddenInline", "<CID-1@corp.com>", False,
        ))

        inbox = _FakeFolder("Inbox", store_id="S-1", items=[plain_item, cid_item])
        root = _FakeFolder("Mail", store_id="S-1", subfolders=[inbox])
        with OutlookMailService(app_factory=lambda: _FakeOutlookApp([root])) as svc:
            msgs = list(svc.iter_messages("Mail/Inbox"))
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].attachments, [])
        self.assertEqual(len(msgs[1].attachments), 1)
        self.assertEqual(msgs[1].attachments[0].content_id, "hidden1@corp")

    def test_html_to_markdown_strips_outlook_mso_bloat_and_preserves_non_mso_content(self) -> None:
        html = (
            "<html><head><style>.MsoNormal{margin:0;}</style>"
            "<!--[if gte mso 9]><xml><o:OfficeDocumentSettings>bloat</o:OfficeDocumentSettings></xml><![endif]-->"
            "</head><body>"
            "<!--[if gte mso 15]><p>MSO-ONLY-NOISE</p><![endif]-->"
            "<!--[if !mso]><!--><p>뉴스레터 핵심 본문</p><!--<![endif]-->"
            "<p>실제 보고 내용</p>"
            "</body></html>"
        )
        md = outlook_mail.html_to_markdown(html)
        self.assertNotIn("MsoNormal", md)
        self.assertNotIn("MSO-ONLY-NOISE", md)
        self.assertIn("뉴스레터 핵심 본문", md)
        self.assertIn("실제 보고 내용", md)


    def test_sender_department_gal_lookup_and_cache(self) -> None:
        now = datetime.now(timezone.utc)
        ex_item_1 = _FakeMailItem(entry_id="d1", store_id="S", subject="보고 1", received=now,
                                  sender_email="/O=CORP/CN=QUALITY")
        ex_item_2 = _FakeMailItem(entry_id="d2", store_id="S", subject="보고 2", received=now,
                                  sender_email="/O=CORP/CN=QUALITY")
        ex_user = _FakeExchangeUser("q@corp.com")
        ex_user.Department = "품질보증팀"
        shared_sender = Mock(GetExchangeUser=Mock(return_value=ex_user), PropertyAccessor=_FakePropertyAccessor({}))
        ex_item_1.Sender = ex_item_2.Sender = shared_sender

        prop_item = _FakeMailItem(entry_id="d3", store_id="S", subject="보고 3", received=now,
                                  sender_email="/O=CORP/CN=PROD")
        empty_user = _FakeExchangeUser("p@corp.com")
        empty_user.Department = ""
        prop_sender = Mock(
            GetExchangeUser=Mock(return_value=empty_user),
            PropertyAccessor=_FakePropertyAccessor({outlook_mail.PR_DEPARTMENT_NAME: "생산기술팀"}),
        )
        prop_item.Sender = prop_sender

        ext_item = _FakeMailItem(entry_id="d4", store_id="S", subject="외부", received=now,
                                 sender_type="SMTP", sender_email="vendor@other.com")
        ext_item.Sender = Mock(GetExchangeUser=Mock(side_effect=AssertionError("SMTP sender must not query GAL")))

        folder = _FakeFolder("Inbox", items=[ex_item_1, ex_item_2, prop_item, ext_item])
        smtp_cache: dict[str, str] = {}
        dept_cache: dict[str, str] = {}
        with OutlookMailService(
            app_factory=lambda: _FakeOutlookApp([folder]),
            ex_smtp_cache=smtp_cache,
            ex_dept_cache=dept_cache,
        ) as svc:
            msgs = list(svc.iter_messages("Inbox", save_images=False))
        by_id = {m.entry_id: m for m in msgs}
        self.assertEqual(by_id["d1"].sender_department, "품질보증팀")
        self.assertEqual(by_id["d2"].sender_department, "품질보증팀")
        self.assertEqual(by_id["d3"].sender_department, "생산기술팀")
        self.assertEqual(by_id["d4"].sender_department, "")
        shared_sender.GetExchangeUser.assert_called_once_with()
        ext_item.Sender.GetExchangeUser.assert_not_called()
        result = export_messages_to_raw([by_id["d1"], by_id["d4"]], self.out)
        md_q = Path(result.exported_files[0]).read_text(encoding="utf-8")
        md_ext = Path(result.exported_files[1]).read_text(encoding="utf-8")
        self.assertIn('sender_department: "품질보증팀"', md_q)
        self.assertNotIn("sender_department:", md_ext)

    def test_table_preview_sanitizes_exchange_dn_and_reuses_smtp_cache(self) -> None:
        now = datetime.now(timezone.utc)
        dn_cached = "/O=CORP/CN=KNOWN"
        dn_unknown = "/O=CORP/CN=UNKNOWN"

        class _TableFolder(_FakeFolder):
            def GetTable(self):
                rows = [
                    ("e1", "Known", "김철수", now, "IPM.Note", False, "", dn_cached, "EX", ""),
                    ("e2", "Unknown", "이영희", now, "IPM.Note", False, "", dn_unknown, "EX", ""),
                ]
                tbl = Mock()
                tbl.Columns = Mock()
                tbl.Sort = Mock()
                idx = {"i": 0}
                def _next():
                    i = idx["i"]
                    idx["i"] += 1
                    row = Mock()
                    row.GetValues = Mock(return_value=rows[i])
                    return row
                type(tbl).EndOfTable = property(lambda _self: idx["i"] >= len(rows))
                tbl.GetNextRow = _next
                return tbl

        folder = _TableFolder("Inbox", store_id="S")
        with OutlookMailService(
            app_factory=lambda: _FakeOutlookApp([folder]),
            ex_smtp_cache={dn_cached: "kim@corp.com"},
        ) as svc:
            previews = svc.list_message_previews("Inbox")
        by_id = {p["entryId"]: p for p in previews}
        self.assertEqual(by_id["e1"]["senderEmail"], "kim@corp.com")
        self.assertEqual(by_id["e2"]["senderEmail"], "")

    def test_save_document_attachments_and_oversized_skip(self) -> None:
        msg = EmailMessage(
            "doc1", "S", "Inbox", "첨부 테스트",
            attachments=[
                AttachmentData("report.txt", size=12, content_bytes=b"hello world!"),
                AttachmentData("huge.pdf", size=30_000_000, content_bytes=b""),
            ],
        )
        msg.attachments[1].oversized = True
        called = []
        result = export_messages_to_raw(
            [msg], self.out,
            save_attachments=True,
            extract_attachments=True,
            attachment_extractor=lambda path, rel: (called.append(rel), f"# Extracted {path.name}")[1],
            dest_rel_dir="raw/outlook/inbox",
        )
        self.assertEqual(result.attachments_saved, 1)
        saved_md = Path(result.exported_files[0]).read_text(encoding="utf-8")
        self.assertIn("](attachments/", saved_md)
        self.assertIn(".extracted.md)", saved_md)
        self.assertIn("25MB 초과 미저장", saved_md)
        self.assertEqual(len(called), 1)
        self.assertTrue(called[0].startswith("raw/outlook/inbox/attachments/"))


if __name__ == "__main__":
    unittest.main()
