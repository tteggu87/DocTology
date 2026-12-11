"""Studio v2 bulk intake contracts, exercised through the HTTP server."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


class TestBulkIntake(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = parent / "vault"
        self.folder = parent / "Reading Notes"
        self.root.mkdir()
        self.folder.mkdir()

    def serve(self, mode="wiki"):
        self.app = StudioServerApp(workspace_root=self.root, mode=mode, llm=CallableLLMClient(lambda req: ""))
        self.addCleanup(self.app.close)
        server = create_server(self.app)
        self.port = server.server_port
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def post(self, route, payload, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/api/v2/" + route, body=json.dumps(payload).encode(),
                         headers={"X-Studio-Token": self.app.token, **headers})
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def snapshot(self, **options):
        return self.post("files/import-folder", {"folderPath": str(self.folder), **options})

    def source(self, relative, data=b"source\n"):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_single_extension_tree_exact_bytes_and_default_collision(self):
        self.serve()
        for name in ("note.txt", "data.yaml"):
            payload = {"name": name, "relativePath": "논문\\20\x0726\\" + name, "content": "텍스트\n"}
            data = payload["content"].encode()
            expected = {"path": "raw/inbox/논문/2026/" + name, "size": len(data),
                        "sha256": "sha256:" + hashlib.sha256(data).hexdigest()}
            self.assertEqual(self.post("files/upload", payload), (201, expected))
            self.assertEqual((self.root / expected["path"]).read_bytes(), data)
            self.assertEqual(self.post("files/upload", {**payload, "dedupeByHash": True}),
                             (200, {**expected, "skipped": True}))
            code, second = self.post("files/upload", payload)
            self.assertEqual(code, 201)
            self.assertEqual(Path(second["path"]).stem, Path(name).stem + "-2")

    def test_single_rejects_unsafe_relative_paths_and_intermediate_symlinks(self):
        self.serve()
        (self.root / "raw/inbox").mkdir(parents=True)
        (self.root / "raw/inbox/link").symlink_to(self.folder, target_is_directory=True)
        for rel in ("../a.md", r"dir\..\a.md", "dir//a.md", ".hidden/a.md", "dir/\x00../a.md",
                    "/a.md", "C:/a.md", "dir/b.md", "dir/a.md/", "x/" * 8 + "a.md", "link/sub/a.md"):
            with self.subTest(rel=rel):
                self.assertEqual(self.post("files/upload", {"name": "a.md", "relativePath": rel, "content": ""})[0], 400)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_batch_partial_success_and_collisions(self):
        self.serve()
        item = {"name": "a.json", "relativePath": "notes/a.json", "content": "{}"}
        changed = {**item, "content": "new"}
        code, result = self.post("files/upload-batch", {
            "expectedRoot": str(self.root), "files": [item, item, changed, changed,
                {**item, "name": "bad.exe"}, {**item, "relativePath": "../a.json"},
                {"name": "big.md", "content": "x" * 2_000_001}]})
        self.assertEqual(code, 200)
        self.assertEqual(result["summary"], {"uploaded": 2, "skipped": 2, "failed": 3})
        self.assertEqual([f["path"] for f in result["uploaded"]], ["raw/inbox/notes/a.json", "raw/inbox/notes/a-2.json"])
        for uploaded, skipped, expected in zip(result["uploaded"], result["skipped"], (b"{}", b"new")):
            self.assertEqual((self.root / uploaded["path"]).read_bytes(), expected)
            self.assertEqual(uploaded["size"], len(expected))
            self.assertEqual(skipped, {"path": uploaded["path"], "sha256": uploaded["sha256"], "reason": "duplicate_hash"})
        self.assertEqual(result["failed"][0], {"name": "bad.exe", "error": "Unsupported extension"})
        self.assertEqual([f["name"] for f in result["failed"][1:]], ["a.json", "big.md"])

    def test_batch_bounds_and_concurrent_deduplication(self):
        self.serve()
        route = "files/upload-batch"
        item = {"name": "same.yml", "content": "x: 1"}
        for files in (None, [], [item] * 201, [item, 42]):
            self.assertEqual(self.post(route, {"files": files})[0], 400)
        self.assertEqual(self.post(route, {}, **{"Content-Length": "12000001"})[0], 400)
        self.assertFalse((self.root / "raw").exists())
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.post(route, {"files": [item]}), range(5)))
        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertEqual(sum(r["summary"]["uploaded"] for _, r in results), 1)
        self.assertEqual(sum(r["summary"]["skipped"] for _, r in results), 4)
        self.assertEqual([p.name for p in (self.root / "raw/inbox").iterdir()], ["same.yml"])

    def test_snapshot_preserves_source_tree_bytes_and_filters_entries(self):
        self.serve()
        keep = {"top.md": b"# Top\r\n", "sub/deeper/data.YAML": b"\xef\xbb\xbfk: v\r\n"}
        for name, data in keep.items():
            self.source(name, data)
        for name in (".hidden.md", ".dot/secret.md", "sub/node_modules/a.md", "state/s.md", "no.pdf", "huge.txt"):
            self.source(name, b"x" * 2_000_001 if name == "huge.txt" else b"private")
        (self.folder / "link.md").symlink_to(self.folder / "top.md")
        (self.folder / "linkdir").symlink_to(self.folder / "sub", target_is_directory=True)
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.folder / "pipe.md")
        original = {p: (p.lstat().st_mtime_ns, p.lstat().st_size) for p in self.folder.rglob("*")}
        status, first = self.snapshot(recursive=False)
        self.assertEqual((status, first["summary"], first["truncated"]),
                         (200, {"imported": 1, "skipped": 0, "failed": 0}, False))
        self.assertEqual(first["importRoot"], "raw/imports/reading-notes")
        self.assertEqual(first["imported"][0]["path"], first["importRoot"] + "/top.md")
        status, second = self.snapshot(recursive=True, dedupeByHash=True)
        self.assertEqual((status, second["summary"]), (200, {"imported": 1, "skipped": 1, "failed": 0}))
        target = self.root / first["importRoot"]
        self.assertEqual({p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}, keep)
        third = self.snapshot()[1]
        self.assertEqual(third["summary"], {"imported": 0, "skipped": 2, "failed": 0})
        self.assertTrue(all(f["reason"] == "duplicate_hash" for f in third["skipped"]))
        self.assertEqual({p: (p.lstat().st_mtime_ns, p.lstat().st_size) for p in self.folder.rglob("*")}, original)

    def test_snapshot_limit_and_truncation(self):
        self.serve()
        self.source("a.markdown")
        self.source("ignored.exe")
        first = self.snapshot(maxFiles=0)[1]
        self.assertEqual((first["summary"]["imported"], first["truncated"]), (1, False))
        self.source("b.txt")
        second = self.snapshot(maxFiles="1")[1]
        self.assertEqual((second["summary"]["skipped"], second["truncated"]), (1, True))
        third = self.snapshot(dedupeByHash=False, maxFiles=2)[1]
        self.assertEqual([f["path"].split("/")[-1] for f in third["imported"]], ["a-2.markdown", "b.txt"])
        self.assertFalse(third["truncated"])
        for n in range(499):
            self.source(f"docs/{n}.txt", b"")
        fourth = self.snapshot(maxFiles=999)[1]
        self.assertEqual(fourth["summary"], {"imported": 498, "skipped": 2, "failed": 0})
        self.assertTrue(fourth["truncated"])

    def test_snapshot_rejects_self_missing_and_linked_roots(self):
        self.serve()
        alias = self.folder.parent / "alias"
        alias.symlink_to(self.folder, target_is_directory=True)
        for sub in ("wiki/sub", "state/sub", "raw/imports"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        bad = (str(alias), "relative", self.root.anchor, str(self.root), str(self.root.parent), str(self.root / "wiki/sub"),
               str(self.root / "state"), str(self.root / "state/sub"), str(self.root / "raw/imports"), str(self.folder / "missing"),
               str(self.source("file.txt")))
        for folder in bad:
            with self.subTest(folder=folder):
                self.assertEqual(self.snapshot(folderPath=folder)[0], 400)
        case_alias = self.root / "WIKI/sub"
        if case_alias.exists():
            self.assertEqual(self.snapshot(folderPath=str(case_alias))[0], 400)

    def test_snapshot_rejects_linked_destination_subdirectory(self):
        self.serve()
        self.source("sub/a.md")
        base = self.root / "raw/imports/reading-notes"
        base.mkdir(parents=True)
        (base / "sub").symlink_to(self.folder, target_is_directory=True)
        code, result = self.snapshot()
        self.assertEqual((code, result["summary"]), (200, {"imported": 0, "skipped": 0, "failed": 1}))
        self.assertEqual(result["failed"][0]["name"], "sub/a.md")
        self.assertFalse((self.folder / "a.md").exists())

    def test_trusted_post_and_expected_workspace(self):
        self.serve()
        for route in ("files/upload-batch", "files/import-folder", "folders/pick"):
            self.assertEqual(self.post(route, {}, **{"X-Studio-Token": ""})[0], 403)
            self.assertEqual(self.post(route, {}, Origin="https://example.org")[0], 403)
            self.assertEqual(self.post(route, {"expectedRoot": "/wrong"})[0], 409)

    def test_project_read_only(self):
        self.serve(mode="project")
        for route in ("files/upload", "files/upload-batch", "files/import-folder"):
            self.assertEqual(self.post(route, {})[0], 403)
        self.assertFalse((self.root / "raw").exists())

    def test_picker_selected_cancelled_and_unavailable(self):
        self.serve(mode="project")
        selected = str(self.folder)
        with patch("studio.api.server._pick_native_folder", side_effect=[selected, "", NotImplementedError]) as picker:
            self.assertEqual(self.post("folders/pick", {}), (200, {"cancelled": False, "path": selected}))
            self.assertEqual(self.post("folders/pick", {}), (200, {"cancelled": True, "path": ""}))
            self.assertEqual(self.post("folders/pick", {}), (501, {
                "error": "이 환경에서는 기본 폴더 선택 창을 사용할 수 없습니다. 경로를 직접 입력해 주세요."}))
            self.assertEqual(picker.call_count, 3)
