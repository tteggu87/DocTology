"""Exercise the legacy document caches with Windows creation-time semantics."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runtime import wiki_dashboard_documents as documents
from runtime import wiki_dashboard_index as index


class DocumentFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="문서 색인 "))).resolve()
        (self.root / "wiki").mkdir()
        self.page = self.root / "wiki" / "a.md"
        self.page.write_bytes(b"# alpha")
        self.enterContext(patch.object(index, "_WINDOWS", True))
        self.enterContext(patch.object(documents, "_WINDOWS", True))

    @contextmanager
    def restored_edit(self, path, data):
        # Exercise real writes and utime on Windows. Simulate the unchanged
        # creation time elsewhere so POSIX ctime cannot hide a missing digest.
        before = path.stat()
        self.assertEqual(before.st_size, len(data))
        with path.open("r+b") as handle:
            handle.write(data)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))
        if os.name == "nt":
            yield
        else:
            real_stat = Path.stat

            def frozen(file, *args, **kwargs):
                return before if file == path else real_stat(file, *args, **kwargs)

            with patch.object(Path, "stat", frozen):
                yield

    def test_legacy_fts_stamp_upgrades_in_place_then_detects_content_changes(self):
        engine = index.StudioIndex(self.root)
        inventory = {"wiki/a.md": self.page}
        with patch.object(index, "_WINDOWS", False):
            engine.ensure(inventory)
            legacy = json.loads(engine._stamp(self.page))
            with patch.object(Path, "open", side_effect=AssertionError("unchanged POSIX document reopened")):
                engine.ensure(inventory)
        self.assertEqual(len(legacy), 5)
        engine.ensure(inventory)
        with closing(sqlite3.connect(engine.path)) as conn:
            stored = json.loads(conn.execute("SELECT stamp FROM documents").fetchone()[0])
        self.assertEqual(stored, [*legacy, hashlib.sha256(b"# alpha").hexdigest()])
        with self.restored_edit(self.page, b"# bravo"):
            self.assertEqual(engine.search(["bravo"], inventory, lambda: None)["paths"], ["wiki/a.md"])
            self.assertEqual(engine.search(["alpha"], inventory, lambda: None)["paths"], [])

    def test_skip_oversize_non_files_and_outside_paths_before_digest_reads(self):
        engine = index.StudioIndex(self.root)
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "outside.md"
        outside.write_bytes(b"outside")
        large = self.root / "wiki/large.md"
        large.write_bytes(b"x" * (engine.MAX_FILE_BYTES + 1))
        folder = self.root / "wiki"
        with patch.object(Path, "open", side_effect=AssertionError("unsafe document opened")):
            result = engine.ensure({"wiki/outside.md": outside, "wiki/large.md": large, "wiki/bad.md": folder})
            self.assertEqual(result["pages"], 0)
            for path in (folder, outside):
                with self.assertRaises(ValueError):
                    documents._content_stamp(self.root, path)

    def test_snapshot_graph_and_run_memo_include_content_without_shifting_fields(self):
        catalog = documents.DocumentCatalog(None, None)
        with patch.object(documents, "_WINDOWS", False):
            original = catalog._view_stamp(self.root, self.page)
        self.assertEqual(len(original), 7)
        self.assertEqual(catalog._view_stamp(self.root, self.page)[:-1], original)
        before = catalog.signature(self.root, "project")
        self.assertEqual(catalog.snapshot(self.root, "project")["graph"]["nodes"][0]["title"], "alpha")
        with self.restored_edit(self.page, b"# bravo"):
            self.assertNotEqual(catalog.signature(self.root, "project"), before)
            self.assertEqual(catalog.snapshot(self.root, "project")["graph"]["nodes"][0]["title"], "bravo")
        record = self.root / "run.json"
        record.write_bytes(b'{"v":1}')
        self.assertEqual(catalog._run_record(self.root, record)[0], {"v": 1})
        with self.restored_edit(record, b'{"v":2}'):
            self.assertEqual(catalog._run_record(self.root, record)[0], {"v": 2})

    def test_receipt_cache_rechecks_contents_even_when_timestamps_match(self):
        workflow = SimpleNamespace(frontmatter_from_text=lambda _: {"raw_path": "raw/s.md", "status": "applied"},
                                   WorkflowError=ValueError)
        catalog = documents.DocumentCatalog(workflow, None)
        report = self.root / "wiki/_meta/ingest_reports/ingest-01.md"
        report.parent.mkdir(parents=True)
        report.write_bytes(b"wiki/a.md")
        inventory = {name: self.root / name for name in ("wiki/a.md", "wiki/b.md", "raw/s.md")}
        self.assertEqual(catalog.receipt_source_map(self.root, inventory), {"wiki/a.md": {"raw/s.md"}})
        with self.restored_edit(report, b"wiki/b.md"):
            self.assertEqual(catalog.receipt_source_map(self.root, inventory), {"wiki/b.md": {"raw/s.md"}})
