"""Versioned extraction and exact raw/companion pairing across Studio re-imports."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from studio.api.server import StudioServerApp, _build_raw_source_board, _read_document, _upload_batch, create_server
from studio.core import extractors
from studio.core.llm import CallableLLMClient


class TestVersionedIntake(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: ""))
        self.addCleanup(self.app.close)
        self.csv = {"name": "report.csv", "content": "도시,금액\n" + "서울,10\n" * 100}

    def upload(self):
        return _upload_batch(self.root, {"files": [self.csv]})

    def board(self):
        return _build_raw_source_board(self.app)

    def test_late_citation_preview_preserves_crlf_unicode_and_original_metadata(self):
        server = self.enterContext(create_server(self.app))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def get(path, value):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                conn.request("GET", "/api/v2/files/read?" + urlencode({"path": path, "focusOffset": value}))
                response = conn.getresponse()
                return response.status, json.load(response)

        text = "# 자료\r\n" + "단락🚩\r\n" * 6500 + "## 결론\r\n여기입니다.\r\n"
        path = self.root / "wiki/long.md"
        path.parent.mkdir()
        path.write_bytes(text.encode())
        offset = text.index("여기")
        status, doc = get("wiki/long.md", offset)
        self.assertEqual(status, 200)
        self.assertGreater(doc["offset"], 0)
        self.assertEqual(doc["content"], text[doc["offset"]:])
        self.assertTrue(doc["content"].startswith("단락"))
        self.assertEqual(doc["firstLine"], text[:doc["offset"]].count("\r\n") + 1)
        self.assertEqual(doc["content"][offset - doc["offset"]:][:2], "여기")
        for bad in ("-1", "oops", "2000001"):
            self.assertEqual(get("wiki/long.md", bad)[0], 400)
        self.csv["content"] += "공통,10\n" * 4000 + "결론,5000\n"
        record = self.upload()["uploaded"][0]
        content = (self.root / record["path"]).read_text(encoding="utf-8")
        status, reviewed = get(record["path"], content.index("결론"))
        self.assertEqual(status, 200)
        self.assertIn("결론", reviewed["content"])
        self.assertNotIn("original_source:", reviewed["content"])
        self.assertEqual(reviewed["originalFile"]["path"], record["originalPath"])
        self.assertEqual(reviewed["extractionIssues"], [])

    def test_parser_upgrade_refreshes_one_pair_then_dedupes(self):
        first = self.upload()["uploaded"][0]
        original, companion = self.root / first["originalPath"], self.root / first["path"]
        self.assertEqual(first["extractionStatus"], "complete")
        self.assertEqual(first["extractionIssues"], [])
        self.assertEqual(first["sha256"], "sha256:" + hashlib.sha256(companion.read_bytes()).hexdigest())
        before = original.stat()
        with patch.object(extractors, "extraction_identity", return_value="test-new-parser"):
            stale = self.board()["sources"][0]
            self.assertEqual(stale["status"], "needs_review")
            self.assertIn("STALE_EXTRACTION", stale["extractionIssues"])
            with ThreadPoolExecutor(max_workers=3) as pool:
                reports = list(pool.map(lambda _: self.upload(), range(3)))
            uploaded = [f for result in reports for f in result["uploaded"]]
            skipped = [f for result in reports for f in result["skipped"]]
            self.assertEqual((len(uploaded), len(skipped)), (1, 2), reports)
            self.assertTrue(uploaded[0]["reextracted"])
            self.assertNotEqual(uploaded[0]["sha256"], first["sha256"])
            for item in uploaded + skipped:
                self.assertEqual(item["path"], first["path"])
                self.assertEqual(item["extractionVersion"], "test-new-parser")
                self.assertEqual(item["extractionIssues"], [])
            self.assertEqual(self.board()["sources"][0]["status"], "new")
            self.assertEqual(set(original.parent.iterdir()), {original, companion})
            self.assertEqual(original.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(original.read_bytes(), self.csv["content"].encode())
            for path in (first["originalPath"], first["path"]):
                doc = _read_document(self.app, path)
                self.assertEqual(doc["pageMode"], first["pageMode"])
                self.assertEqual(doc["extractionStatus"], "complete")
                self.assertEqual(doc["originalFile"]["originalSha256"], hashlib.sha256(original.read_bytes()).hexdigest())

    def test_identical_incomplete_source_retries_without_duplicate_and_can_recover(self):
        with patch.object(extractors, "_MAX_MARKDOWN_BYTES", 1024):
            entry = self.upload()["uploaded"][0]
            self.assertEqual(entry["extractionStatus"], "partial")
            self.assertTrue(entry["extractionIssues"])
            self.assertEqual(self.board()["sources"][0]["status"], "needs_review")
            duplicate = self.upload()["skipped"][0]
            self.assertEqual(duplicate["extractionIssues"], entry["extractionIssues"])
        fixed = self.upload()["uploaded"][0]
        self.assertEqual(fixed["path"], entry["path"])
        self.assertTrue(fixed["reextracted"])
        self.assertEqual(fixed["extractionIssues"], [])
        self.assertEqual(self.board()["summary"]["total"], 1)
        self.assertEqual(self.board()["sources"][0]["status"], "new")

    def test_stale_but_complete_is_preserved_if_refresh_would_lose_content(self):
        entry = self.upload()["uploaded"][0]
        path = self.root / entry["path"]
        old = path.read_bytes()
        with (patch.object(extractors, "_MAX_MARKDOWN_BYTES", 1024),
              patch.object(extractors, "extraction_identity", return_value="test-new-parser")):
            self.assertIn("preserved", self.upload()["failed"][0]["error"])
        self.assertEqual(path.read_bytes(), old)

    def test_manually_edited_companion_is_preserved_and_reimports_stabilize(self):
        entry = self.upload()["uploaded"][0]
        target = self.root / entry["path"]
        edited = target.read_bytes() + b"\nPersonal notes\n"
        target.write_bytes(edited)
        blocked = self.board()["sources"][0]
        self.assertIn("COMPANION_CHANGED", blocked["extractionIssues"])
        self.assertEqual(blocked["status"], "needs_review")
        fresh = self.upload()["uploaded"][0]
        self.assertNotEqual(fresh["path"], entry["path"])
        self.assertEqual(self.upload()["skipped"][0]["path"], fresh["path"])
        self.assertEqual(target.read_bytes(), edited)
        self.assertEqual(self.board()["summary"]["total"], 2)

    def test_unversioned_truncated_companion_is_retained_but_not_reused(self):
        original = self.root / "raw/inbox/report.csv"
        original.parent.mkdir(parents=True)
        data = self.csv["content"].encode()
        original.write_bytes(data)
        legacy = original.with_name(original.name + ".extracted.md")
        text = ("---\noriginal_source: raw/inbox/report.csv\nsource_format: csv\n"
                f"original_sha256: {hashlib.sha256(data).hexdigest()}\n---\n"
                "[Table truncated after 500 rows.]\n")
        legacy.write_bytes(text.encode())
        self.assertIn("TRUNCATED_TABLE", self.board()["sources"][0]["extractionIssues"])
        updated = self.upload()["uploaded"][0]
        self.assertEqual(updated["originalPath"], "raw/inbox/report-2.csv")
        self.assertEqual(updated["extractionIssues"], [])
        self.assertEqual(self.upload()["skipped"][0]["path"], updated["path"])
        self.assertEqual(legacy.read_bytes(), text.encode())

    def test_concurrent_external_edits_are_preserved(self):
        first = self.upload()["uploaded"][0]
        path = self.root / first["path"]

        def external_edit(snapshot, relative):
            path.write_bytes(b"new edit")
            return extractors.extract_to_markdown(snapshot, relative)

        with (patch.object(extractors, "extraction_identity", return_value="upgraded"),
              patch("studio.api.server.extract_to_markdown", side_effect=external_edit)):
            self.assertIn("changed during extraction", self.upload()["failed"][0]["error"])
        self.assertEqual(path.read_bytes(), b"new edit")
        self.assertEqual(len(list(path.parent.iterdir())), 2)

    def test_changed_original_does_not_retain_certified_status(self):
        entry = self.upload()["uploaded"][0]
        with patch("studio.api.server.source_outcomes") as outcomes:
            outcomes.return_value.get.return_value.status.return_value = "certified"
            self.assertEqual(self.board()["summary"]["certified"], 1)
            (self.root / entry["originalPath"]).write_text("new source")
            self.assertEqual(self.board()["summary"]["certified"], 0)
            self.assertIn("ORIGINAL_CHANGED", self.board()["sources"][0]["extractionIssues"])
            self.assertIn("ORIGINAL_CHANGED", _read_document(self.app, entry["path"])["extractionIssues"])


if __name__ == "__main__":
    unittest.main()
