"""HTTP contracts for workspace uploads, draft review and Studio v2 diagnostics."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, create_server
from studio.core import kordoc, local_ocr
from studio.core.gates import file_digest
from studio.core.llm import CallableLLMClient, OpenAICompatibleClient


class TestStudioPowerups(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = (Path(tmp) / "vault").resolve()
        self.root.mkdir()
        self.outside = Path(tmp) / "outside"
        self.outside.mkdir()

    def serve(self, *, mode="wiki", llm=None):
        self.app = StudioServerApp(workspace_root=self.root, mode=mode,
                                   llm=llm or CallableLLMClient(lambda req: "# Draft"))
        self.addCleanup(self.app.close)
        self.server = create_server(self.app)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, route, data=None, *, token=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            body = json.dumps(data, ensure_ascii=False).encode() if isinstance(data, dict) else data
            conn.request("GET" if data is None else "POST", "/api/v2/" + route, body=body,
                         headers={"X-Studio-Token": self.app.token if token is None else token, **(headers or {})})
            resp = conn.getresponse()
            return resp.status, json.load(resp)
        finally:
            conn.close()

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_record(self, rid, state, graph="wiki_ingest", status="interrupted"):
        self.app.store.save_graph_run(run_id=rid, graph_id=graph, status=status, state_record=state)

    def test_delete_checks_token_root_and_removes_messages_atomically(self):
        self.serve()
        store = self.app.store
        store.append_turn_atomic(conversation_id="c", workspace_root=str(self.root), user_content="hello",
                                 assistant_content="world", receipts=[], warnings=[], run_record={})
        store.create_conversation(str(self.root), conversation_id="other")
        route = "conversations/c/delete"
        self.assertEqual(self.request(route, {}, token="wrong")[0], 403)
        self.assertEqual(self.request(route, {"expectedRoot": "wrong"})[0], 409)
        store._conn.execute("CREATE TRIGGER keep_conv BEFORE DELETE ON conversations "
                            "BEGIN SELECT RAISE(ABORT,'blocked'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            store.delete_conversation("c")
        self.assertEqual(len(store.get_conversation("c")["messages"]), 2)
        store._conn.execute("DROP TRIGGER keep_conv")
        self.assertEqual(self.request(route, b""), (200, {"deleted": True, "id": "c"}))
        self.assertEqual(self.request(route, {}), (404, {"error": "Conversation not found"}))
        self.assertEqual(store._conn.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        self.assertEqual([c["id"] for c in self.request("conversations")[1]["conversations"]], ["other"])

    def test_preview_bounds_diff_and_mirrored_fallback(self):
        self.serve()
        self.write("wiki/entry.md", "# Entry\nold\n")
        prefix = "state/studio_ingest/sample"
        draft = self.write(f"{prefix}/merged/entry.md", "# Entry\nnew\n")
        long = self.write(f"{prefix}/merged/long.md", "line\n" * 8000)
        manifest = {"wiki/entry.md": str(draft), **{f"wiki/new{i}.md": str(long) for i in range(42)}}
        self.run_record("sample", {"draft_manifest": manifest})
        route = "ingest/runs/sample/drafts"
        code, preview = self.request(route)
        self.assertEqual((code, preview["runId"], preview["status"]), (200, "sample", "interrupted"))
        self.assertEqual(len(preview["drafts"]), 40)
        self.assertEqual(preview["drafts"][0], {
            "targetPath": "wiki/entry.md", "exists": True, "currentContent": "# Entry\nold\n",
            "draftContent": "# Entry\nnew\n", "diffLines": [
                "--- current/wiki/entry.md", "+++ draft/wiki/entry.md", "@@ -1,2 +1,2 @@", " # Entry", "-old", "+new"
            ]})
        new = preview["drafts"][1]
        self.assertFalse(new["exists"])
        self.assertEqual((new["currentContent"], len(new["draftContent"]), len(new["diffLines"])), ("", 24_000, 400))
        self.write("state/studio_ingest/fallback/drafts/wiki/new.md", "new\n")
        self.run_record("fallback", {})
        self.assertEqual(self.request("ingest/runs/fallback/drafts")[1]["drafts"][0]["targetPath"], "wiki/new.md")
        self.run_record("wrong", {}, graph="wiki_chat")
        for rid in ("wrong", "missing"):
            self.assertEqual(self.request(f"ingest/runs/{rid}/drafts")[0], 404)

    def test_preview_confines_run_draft_and_live_target_independently(self):
        self.serve()
        secret = self.outside / "secret.md"
        secret.write_text("private", encoding="utf-8")
        safe = self.write("state/studio_ingest/check/real.md", "# valid")
        (safe.parent / "escape.md").symlink_to(secret)
        (self.root / "wiki").mkdir()
        (self.root / "wiki/linked").symlink_to(self.outside, target_is_directory=True)
        other_run = self.write("state/studio_ingest/other/foreign.md", "private")
        manifest = {"wiki/ok.md": str(safe), "wiki/1.md": str(secret), "wiki/2.md": str(other_run),
                    "wiki/3.md": str(safe.parent / "escape.md"), "../outside/secret.md": str(safe),
                    str(secret): str(safe), "wiki/linked/secret.md": str(safe), r"..\secret.md": str(safe)}
        self.run_record("check", {"draft_manifest": manifest})
        drafts = self.request("ingest/runs/check/drafts")[1]["drafts"]
        self.assertEqual([d["targetPath"] for d in drafts], ["wiki/ok.md"])
        (safe.parent.parent / "linked").symlink_to(self.outside, target_is_directory=True)
        self.run_record("linked", {"draft_manifest": {"wiki/leak.md": str(secret)}})
        self.assertEqual(self.request("ingest/runs/linked/drafts")[1]["drafts"], [])

    def test_live_ingest_emits_progress_and_full_checkpoint_before_approval(self):
        release = threading.Event()
        def draft(_req):
            if not release.wait(6):
                raise RuntimeError("First SSE frame was buffered")
            return json.dumps({"action": "project", "target_path": "wiki/page.md", "markdown": "# Proposed"})
        self.serve(llm=CallableLLMClient(draft))
        self.addCleanup(release.set)
        self.write("raw/note.md", "# Source\n\nEvidence.\n")
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/v2/ingest/start/stream",
                     body=json.dumps({"sourcePaths": ["raw/note.md"], "requireReview": True, "model": "test"}),
                     headers={"X-Studio-Token": self.app.token})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        for header, value in (("Content-Type", "text/event-stream; charset=utf-8"),
                              ("Cache-Control", "no-store"), ("Connection", "close"),
                              ("X-Content-Type-Options", "nosniff")):
            self.assertEqual(resp.getheader(header), value)
        first = resp.readline()
        self.assertEqual(first, b"event: node_start\n")
        release.set()
        frames = (first + resp.read()).decode().strip().split("\n\n")
        events = []
        for frame in frames:
            name, payload = frame.split("\n", 1)
            events.append((name.removeprefix("event: "), json.loads(payload.removeprefix("data: "))))
        self.assertEqual(events[0][1]["node"], "preflight_and_plan")
        for kind in ("node_end", "unit_drafted", "interrupted"):
            self.assertIn(kind, [name for name, _ in events])
        drafted_index = next(i for i, (name, _) in enumerate(events) if name == "unit_drafted")
        reconcile_index = next(i for i, (name, data) in enumerate(events)
                               if name == "node_start" and data["node"] == "reconcile_conflicts")
        self.assertLess(drafted_index, reconcile_index)
        kind, record = events[-1]
        self.assertEqual((kind, record["status"], record["model"]), ("done", "interrupted", "test"))
        rid = record["run_id"]
        self.assertEqual(record, self.request(f"ingest/runs/{rid}")[1]["state"])
        self.assertFalse((self.root / "wiki/page.md").exists())
        review = self.request(f"ingest/runs/{rid}/drafts")[1]["drafts"]
        self.assertEqual(review[0]["draftContent"], "# Proposed\n")
        # Recover the real graph's hashed merged draft if the manifest is missing.
        self.run_record(rid, {**record, "draft_manifest": {}})
        self.assertEqual(review, self.request(f"ingest/runs/{rid}/drafts")[1]["drafts"])

    def test_ingest_stream_fails_with_error_and_final_checkpoint(self):
        def fail(_req):
            raise ValueError("draft unavailable")
        self.serve(llm=CallableLLMClient(fail))
        self.write("raw/source.md", "# A\n")
        route = "ingest/start/stream"
        for paths in ([], {}, [""], ["../outside/missing.md"]):
            self.assertEqual(self.request(route, {"sourcePaths": paths})[0], 400)
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/v2/" + route, body=json.dumps({"sourcePaths": ["raw/source.md"]}),
                     headers={"X-Studio-Token": self.app.token})
        data = conn.getresponse().read().decode()
        self.assertIn("event: error\n", data)
        state = json.loads(data.split("event: done\ndata: ")[1])
        self.assertEqual(state["status"], "failed")
        self.assertIn("draft unavailable", str(state["gate_errors"]))

    def test_parallel_upload_unique_names_exact_bytes_and_request_limits(self):
        self.serve()
        route = "files/upload"
        name = "한글.markdown"
        self.write("raw/inbox/" + name, "# existing")
        contents = ["# 새 문서 " + str(i) for i in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda s: self.request(route, {"name": name, "content": s}), contents))
        paths = set()
        for (code, response), content in zip(results, contents):
            self.assertEqual(code, 201)
            dest = self.root / response["path"]
            paths.add(dest.name)
            self.assertEqual(dest.read_bytes(), content.encode())
            self.assertEqual((response["sha256"], response["size"]), (file_digest(dest), len(content.encode())))
        self.assertEqual(paths, {f"한글-{i}.markdown" for i in range(2, 6)})
        self.assertEqual((self.root / "raw/inbox" / name).read_text(), "# existing")
        large = {"name": "big.md", "content": "é" * 1_000_000}
        self.assertEqual(self.request(route, large)[0], 201)
        large["content"] += "a"
        self.assertEqual(self.request(route, large)[0], 400)
        self.assertEqual(self.request(route, b"", headers={"Content-Length": "2100001"})[0], 400)
        self.assertEqual(self.request("conversations/x/delete", b"", headers={"Content-Length": str(5 * 1024 * 1024 + 1)})[0], 400)

    def test_upload_rejects_unsafe_names_and_symlink_directories(self):
        self.serve()
        route = "files/upload"
        for name in (None, "", "..", "../out.md", "/out.md", r"sub\out.md", "sub/out.md", "C:out.md",
                     "x.exe", "file.md.exe", "a\x00.md", "NUL.md"):
            with self.subTest(name=name):
                self.assertEqual(self.request(route, {"name": name, "content": "text"})[0], 400)
        self.assertEqual(self.request(route, {"name": "x.md", "content": 12})[0], 400)
        upload = {"name": "file.md", "content": "body"}
        self.assertEqual(self.request(route, upload, token="")[0], 403)
        self.assertEqual(self.request(route, {**upload, "expectedRoot": "wrong"})[0], 409)
        raw = self.root / "raw"
        raw.symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(self.request(route, upload)[0], 400)
        raw.unlink()
        raw.mkdir()
        (raw / "inbox").symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(self.request(route, upload)[0], 400)
        self.assertEqual(list(self.outside.iterdir()), [])
        (raw / "inbox").unlink()
        (raw / "inbox").mkdir()
        (raw / "inbox/file.md").symlink_to(self.outside / "file.md")
        self.assertEqual(self.request(route, upload)[1]["path"], "raw/inbox/file-2.md")
        self.assertFalse((self.outside / "file.md").exists())

    def test_project_mode_forbids_upload_and_ingest_stream(self):
        self.serve(mode="project")
        self.assertEqual(self.request("files/upload", {"name": "note.md", "content": "note"})[0], 403)
        self.assertEqual(self.request("ingest/start/stream", {"sourcePaths": ["raw/note.md"]})[0], 403)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_document_relations_titles_direction_raw_provenance_and_cap(self):
        self.serve()
        self.write("raw/origin.md", "# Origin\n")
        self.write("raw/mapped.md", "# Mapped\n")
        target = self.write("wiki/page.md", "# Page\n\n[origin](../raw/origin.md)\n")
        for i in range(28):
            self.write(f"wiki/from{i:02}.md", f"# From {i}\n\n[page](page.md)\n")
        self.run_record("run", {"unit_mappings": [
            {"sourcePath": "raw/mapped.md", "targetPath": "wiki/page.md"},
            {"sourcePath": "raw/irrelevant.md", "targetPath": "wiki/other.md"},
        ]})
        self.run_record("older", {"source_paths": ["raw/older.md"], "written_targets": ["wiki/page.md"]})
        status, doc = self.request("files/read?path=wiki/page.md")
        self.assertEqual(status, 200)
        self.assertEqual(doc["content"], target.read_text())
        self.assertEqual(doc["totalChars"], len(doc["content"]))
        self.assertEqual(doc["sha256"], file_digest(target).removeprefix("sha256:"))
        self.assertFalse(doc["truncated"])
        rel = doc["relations"]
        origin = {"path": "raw/origin.md", "title": "Origin"}
        self.assertEqual(rel["outgoing"], [origin])
        self.assertEqual(rel["rawSources"], [
            {"path": "raw/mapped.md", "title": "Mapped"}, {"path": "raw/older.md", "title": "older"}, origin
        ])
        self.assertEqual(rel["incoming"], [
            {
                "path": f"wiki/from{i:02}.md",
                "title": f"From {i}",
                "snippet": "[page](page.md)",
                "offset": len(f"# From {i}\n\n"),
                "line": 3,
            }
            for i in range(24)
        ])
        self.assertEqual(rel["suggested"], [])

    def test_document_relations_backlink_snippets_and_zero_llm_suggested_candidates(self):
        self.serve()
        self.write("raw/spec.md", "# Spec\n\nHBM4 thermal budget details.\n")
        self.write("wiki/sources/target.md", "# HBM4 Thermal Budget\n\nCore thermal notes.\n")
        self.write(
            "wiki/sources/linker.md",
            "# Linker\n\nSee [[target]] for thermal limits.\n",
        )
        self.write("wiki/sources/sibling.md", "# Shared Source Sibling\n\nDerived from same spec.\n")
        self.write("wiki/sources/lexical.md", "# HBM4 Thermal Guide\n\nHBM4 thermal budget checklist.\n")
        self.write("wiki/outlook/mail-note.md", "# HBM4 Thermal Budget Mail\n\nHBM4 thermal budget in email.\n")
        self.write("wiki/_meta/index.md", "# HBM4 Thermal Budget Index\n\nMeta index.\n")
        self.write("wiki/sources/failed-sibling.md", "# Failed Sibling\n\nUnrelated failed ingest.\n")
        self.run_record("run-shared", {"unit_mappings": [
            {"sourcePath": "raw/spec.md", "targetPath": "wiki/sources/target.md"},
            {"sourcePath": "raw/spec.md", "targetPath": "wiki/sources/sibling.md"},
        ]}, status="certified")
        self.run_record("run-failed", {"unit_mappings": [
            {"sourcePath": "raw/spec.md", "targetPath": "wiki/sources/target.md"},
            {"sourcePath": "raw/spec.md", "targetPath": "wiki/sources/failed-sibling.md"},
        ]}, status="failed")

        status, doc = self.request("files/read?path=wiki/sources/target.md")
        self.assertEqual(status, 200)
        rel = doc["relations"]
        self.assertEqual(rel["incoming"], [{
            "path": "wiki/sources/linker.md",
            "title": "Linker",
            "snippet": "See [[target]] for thermal limits.",
            "offset": len("# Linker\n\n"),
            "line": 3,
        }])
        suggested_paths = [item["path"] for item in rel["suggested"]]
        self.assertEqual(suggested_paths[0], "wiki/sources/sibling.md")
        self.assertEqual(rel["suggested"][0]["reason"], "같은 원문 공유")
        self.assertIn("wiki/sources/lexical.md", suggested_paths)
        self.assertNotIn("wiki/sources/failed-sibling.md", suggested_paths)
        self.assertNotIn("wiki/sources/linker.md", suggested_paths)
        self.assertNotIn("wiki/outlook/mail-note.md", suggested_paths)
        self.assertNotIn("wiki/_meta/index.md", suggested_paths)
        self.assertLessEqual(len(rel["suggested"]), 3)

        raw_status, raw_doc = self.request("files/read?path=raw/spec.md")
        self.assertEqual(raw_status, 200)
        self.assertEqual(raw_doc["relations"]["suggested"], [])

    def test_document_relations_bidirectional_links_fenced_code_and_raw_starvation(self):
        self.serve()
        self.write("wiki/sources/alpha.md", "# Alpha Core\n\nMutual link to [[beta]].\n")
        self.write(
            "wiki/sources/beta.md",
            "# Beta Core\r\n```md\r\nSee [[alpha]] in fenced code.\r\n```\r\nReal link to [[alpha]] here.\r\n",
        )
        for i in range(55):
            self.write(f"raw/noise-{i:02}.md", f"# Quantum Lattice Spec {i}\n\nquantum lattice calibration details.\n")
        self.write("wiki/sources/quantum-target.md", "# Quantum Lattice Calibration\n\nPrimary calibration notes.\n")
        self.write("wiki/sources/quantum-peer.md", "# Quantum Lattice Reference\n\nQuantum lattice calibration checklist.\n")

        status_a, doc_a = self.request("files/relations?path=wiki/sources/alpha.md")
        status_b, doc_b = self.request("files/relations?path=wiki/sources/beta.md")
        self.assertEqual((status_a, status_b), (200, 200))
        rel_a, rel_b = doc_a["relations"], doc_b["relations"]
        self.assertEqual([item["path"] for item in rel_a["outgoing"]], ["wiki/sources/beta.md"])
        self.assertEqual([item["path"] for item in rel_b["outgoing"]], ["wiki/sources/alpha.md"])
        self.assertEqual(rel_a["incoming"][0]["path"], "wiki/sources/beta.md")
        self.assertEqual(rel_a["incoming"][0]["line"], 5)
        self.assertIn("Real link to [[alpha]] here.", rel_a["incoming"][0]["snippet"])
        self.assertNotIn("fenced code", rel_a["incoming"][0]["snippet"])
        self.assertEqual(rel_b["incoming"][0]["path"], "wiki/sources/alpha.md")
        self.assertEqual(rel_b["incoming"][0]["line"], 3)

        status_q, doc_q = self.request("files/relations?path=wiki/sources/quantum-target.md")
        self.assertEqual(status_q, 200)
        suggested_paths = [item["path"] for item in doc_q["relations"]["suggested"]]
        self.assertIn("wiki/sources/quantum-peer.md", suggested_paths)

    def test_document_relations_project_mode_skips_wiki_ingest_queries(self):
        self.serve(mode="project")
        self.write("docs/target.md", "# Target\n\nProject guide.\n")
        self.write("docs/caller.md", "# Caller\n\nSee [target](target.md).\n")
        with (patch.object(self.app.store, "ingest_sources_for_target") as src_mock,
              patch.object(self.app.store, "ingest_targets_for_sources") as tgt_mock):
            status, body = self.request("files/relations?path=docs/target.md")
        self.assertEqual(status, 200)
        src_mock.assert_not_called()
        tgt_mock.assert_not_called()
        self.assertEqual(body["relations"]["incoming"][0]["path"], "docs/caller.md")
        self.assertEqual(body["relations"]["suggested"], [])

    def test_startup_session_does_not_probe_engines_or_expose_provider_details(self):
        self.serve(llm=OpenAICompatibleClient("https://example.org/company", api_key="test-secret"))
        with (patch.object(kordoc, "engine_identity") as parser,
              patch.object(local_ocr, "ocr_identity") as ocr,
              patch.object(self.app.llm, "public_config") as config):
            code, session = self.request("session")
            self.assertEqual(code, 200)
            self.assertEqual(session, {
                "token": self.app.token,
                "startup": {"mode": "wiki", "workspaceRoot": str(self.root),
                            "graphs": self.request("graphs")[1]["graphs"]},
            })
            for probe in (parser, ocr, config):
                probe.assert_not_called()

    def test_project_session_cannot_enable_ingest(self):
        self.serve(mode="project")
        code, session = self.request("session")
        self.assertEqual(code, 200)
        self.assertEqual(session["startup"]["mode"], "project")
        self.assertNotIn("wiki_ingest", {g["id"] for g in session["startup"]["graphs"]})

    def test_health_reports_configuration_without_revealing_credentials(self):
        client = OpenAICompatibleClient("https://user:password@example.org/private-secret?key=query-secret#hidden",
                                        api_key="api-secret", default_model="model-a")
        self.serve(llm=client)
        code, health = self.request("health")
        self.assertEqual(code, 200)
        self.assertEqual(health, {
            "status": "ok", "mode": "wiki", "workspaceRoot": str(self.root), "tokenRequired": True,
            "extraction": {"kordoc": kordoc.engine_identity(), "ocr": local_ocr.ocr_identity()},
            "rerank": self.app.retrieval.rerank,
            "llm": {"provider": "openai-compatible", "defaultModel": "model-a", "baseUrl": "https://example.org",
                    "configured": True, "defaultReasoningEffort": "", "hasApiKey": True}})
        self.app.llm = OpenAICompatibleClient("https://api.openai.com/v1", default_model="model-a")
        self.assertFalse(self.request("health")[1]["llm"]["configured"])
        self.app.llm = OpenAICompatibleClient("http://localhost:11434/v1", default_model="local")
        self.assertTrue(self.request("health")[1]["llm"]["configured"])
        self.app.llm = CallableLLMClient(lambda req: "text", model="offline")
        self.assertEqual(self.request("health")[1]["llm"],
                         {"provider": "callable", "defaultModel": "offline", "baseUrl": "", "configured": True,
                          "defaultReasoningEffort": "", "hasApiKey": False})
        self.app.llm = object()
        self.assertFalse(self.request("health")[1]["llm"]["configured"])
