"""Tests for Studio v2 Phase 3 Web UI static assets and file explorer/inspector endpoints."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


class TestStudioV2WebUi(unittest.TestCase):
    def test_document_page_and_filter_reach_beyond_500(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wiki = root / "wiki"
        wiki.mkdir()
        for i in range(500):
            (wiki / f"{i:03d}.md").touch()
        (wiki / "Z노트.md").touch()
        (wiki / ".hidden.md").touch()
        app = StudioServerApp(workspace_root=root, llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(app.close)
        server = create_server(app)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/api/v2/files"

        def page(params=""):
            with urlopen(url + params, timeout=5) as response:
                return json.load(response)

        first = page()
        self.assertEqual(len(first["files"]), 500)
        self.assertEqual(first["total"], 501)
        self.assertEqual(first["nextOffset"], 500)
        last = page("?offset=500")
        self.assertEqual([item["path"] for item in last["files"]], ["wiki/Z노트.md"])
        self.assertIsNone(last["nextOffset"])
        match = page("?q=" + quote("z노트"))
        self.assertEqual((match["matched"], match["total"]), (1, 501))
        self.assertEqual(match["files"], last["files"])
        self.assertEqual(page("?q=wiki&limit=2&offset=2")["nextOffset"], 4)
        for params in ("?limit=501", "?offset=-1", "?limit=bad"):
            with self.assertRaises(HTTPError) as error:
                page(params)
            with error.exception as response:
                self.assertEqual(response.code, 400)

    def test_chat_and_board_options_and_paged_filter(self) -> None:
        script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
class Element extends EventTarget {
  children = []; classList = { toggle() {} }; value = "";
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.append(node); }
  get firstChild() { return this.children[0]; }
  removeChild(node) { this.children.splice(this.children.indexOf(node), 1); }
  querySelector() { return null; }
}
const elements = new Map();
const get = id => {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
};
globalThis.document = { getElementById: get, createElement: () => new Element() };
globalThis.matchMedia = () => ({});
const source = fs.readFileSync("studio/web/app.js", "utf8").split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const app = Function("markdown", "createKnowledgeLoom", "createPipelineDeck", source +
  "\nrunIngest = (options, card) => ({options, card});" +
  "\nreturn {state, startIngest, buildFromChatSource, refreshFiles, ingestLabel, clampPanelWidth}")({}, () => ({}), () => ({}));
assert.equal(app.clampPanelWidth("left", 100, 1280, 320, 2), 180);
assert.equal(app.clampPanelWidth("left", 500, 1280, 320, 2), 420);
assert.equal(app.clampPanelWidth("right", 700, 1280, 230, 2), 640);
assert.equal(app.clampPanelWidth("right", 500, 920, 210, 2), 338);
assert.equal(app.clampPanelWidth("left", "bad", 1280, 320, 2), null);
assert.equal(app.ingestLabel({status:"certified"}), "Studio 검증 완료");
assert.match(app.ingestLabel({status:"certified", quarantined_targets:[{}]}), /부분 반영/);
app.state.selectedRaw.add("raw/selected.md");
get("ingest-parallelism-select").value = "4";
get("autonomous-ingest-checkbox").checked = true;
get("require-review-checkbox").checked = true;
get("incremental-ingest-checkbox").checked = false;
const options = {sourcePaths:["raw/selected.md"], parallelism:4, requireReview:true, autonomous:false, incremental:false};
assert.deepEqual(app.startIngest().options, options);
assert.deepEqual(app.buildFromChatSource("raw/chat.md", "card"),
  {options:{...options, sourcePaths:["raw/chat.md"]}, card:"card"});
get("require-review-checkbox").checked = false;
get("incremental-ingest-checkbox").checked = true;
assert.equal(app.buildFromChatSource("raw/chat.md").options.autonomous, true);
assert.equal(app.buildFromChatSource("raw/chat.md").options.incremental, true);
let url;
globalThis.fetch = async path => {
  url = new URL(path, "http://localhost");
  const filtered = url.searchParams.has("q");
  return {ok:true, json:async () => ({files:[{path:"wiki/end.md"}], total:501, matched:filtered ? 1 : 501,
    limit:500, offset:Number(url.searchParams.get("offset")), nextOffset:null})};
};
await app.refreshFiles(500);
assert.equal(url.searchParams.get("offset"), "500");
assert.equal(get("file-count").textContent, "501");
assert.equal(get("file-range").textContent, "501–501 / 501");
assert.equal(get("files-prev").disabled, false);
assert.equal(get("files-next").disabled, true);
get("file-filter").value = "end";
await app.refreshFiles();
assert.equal(url.searchParams.get("q"), "end");
assert.equal(get("file-count").textContent, "1/501");
assert.equal(get("file-pager").hidden, true);
"""
        subprocess.run(["node", "--input-type=module"], cwd=Path(__file__).resolve().parents[1],
                       text=True, input=script, check=True, timeout=15)

    def test_running_server_keeps_matching_scripts_across_checkout_update(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        web = root / "web"
        web.mkdir()
        app = StudioServerApp(workspace_root=root, mode="project", llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(app.close)

        def start():
            with patch("studio.api.server._WEB_DIR", web):
                server = create_server(app)
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            self.addCleanup(server.server_close)
            self.addCleanup(worker.join)
            self.addCleanup(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}"

        (web / "index.html").write_bytes(b"old HTML")
        (web / "app.js").write_bytes(b"old script")
        old = start()
        (web / "index.html").write_bytes(b"new HTML")
        (web / "app.js").write_bytes(b"new script")
        (web / "lint_actions.js").write_bytes(b"new actions")
        new = start()
        for base, path, expected in [(old, "/", b"old HTML"), (old, "/app.js", b"old script"),
                                     (new, "/", b"new HTML"), (new, "/app.js", b"new script"),
                                     (new, "/lint_actions.js", b"new actions")]:
            with urlopen(base + path, timeout=5) as response:
                self.assertEqual(response.read(), expected)
        with self.assertRaises(HTTPError) as failure:
            urlopen(old + "/lint_actions.js", timeout=5)
        with failure.exception as response:
            self.assertEqual(response.code, 404)

    def test_static_ui_assets_csp_and_no_xss_sinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            llm = CallableLLMClient(lambda _req: "ok")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                for path, expected_ctype in (
                    ("/", "text/html"),
                    ("/styles.css", "text/css"),
                    ("/app.js", "application/javascript"),
                    ("/chat.js", "application/javascript"),
                    ("/ingest.js", "application/javascript"),
                    ("/intake.js", "application/javascript"),
                    ("/outlook.js", "application/javascript"),
                    ("/reader.js", "application/javascript"),
                    ("/layout_resize.js", "application/javascript"),
                    ("/lint_actions.js", "application/javascript"),
                ):
                    with urlopen(f"{base}{path}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ctype, resp.headers.get("Content-Type", ""))
                        csp = resp.headers.get("Content-Security-Policy", "")
                        self.assertIn("script-src 'self'", csp)
                        self.assertIn("style-src 'self'", csp)
                        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                        body = resp.read().decode("utf-8")
                        if path == "/":
                            self.assertIn("DocTology Studio", body)
                            self.assertIn('src="/app.js"', body)
                            self.assertNotIn("onclick=", body)
                            self.assertIn(">위키 파일 추가</button>", body)
                            for control in ("stop-ingest-btn", "continue-ingest-btn", "lint-select-btn",
                                            "resize-left-handle", "resize-right-handle"):
                                self.assertEqual(body.count(f'id="{control}"'), 1)
                        elif path.endswith(".js"):
                            self.assertNotIn("innerHTML", body)
                            self.assertNotIn("outerHTML", body)
                            if path == "/app.js":
                                for mod in ("/chat.js", "/ingest.js", "/intake.js", "/outlook.js", "/reader.js", "/layout_resize.js"):
                                    self.assertIn(f'from "{mod}"', body)
                                self.assertNotIn('from "/lint_actions.js"', body)
                                self.assertIn('import("/lint_actions.js")', body)
                            elif path == "/chat.js":
                                self.assertIn("/api/v2/chat/stream", body)
                            elif path == "/ingest.js":
                                self.assertIn("/api/v2/ingest/start", body)
                                self.assertIn("/api/v2/ingest/resume", body)
                                self.assertIn("/api/v2/ingest/cancel", body)
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_files_list_and_read_inspector_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki" / "concepts").mkdir(parents=True)
            (root / "raw").mkdir()
            (root / "state").mkdir()
            (root / "wiki" / "concepts" / "guide.md").write_text("# 가이드\n\n본문입니다.\n", encoding="utf-8")
            (root / "raw" / "source.md").write_text("# 원본\n\n원문 내용\n", encoding="utf-8")
            (root / "state" / "internal.md").write_text("# 내부\n", encoding="utf-8")

            llm = CallableLLMClient(lambda _req: "ok")
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(f"{base}/api/v2/files") as resp:
                    self.assertEqual(resp.status, 200)
                    files = json.loads(resp.read().decode("utf-8"))["files"]
                paths = {f["path"]: f["group"] for f in files}
                self.assertEqual(paths.get("wiki/concepts/guide.md"), "wiki")
                self.assertEqual(paths.get("raw/source.md"), "raw")
                self.assertNotIn("state/internal.md", paths)

                # Read valid file
                with urlopen(f"{base}/api/v2/files/read?path={quote('wiki/concepts/guide.md')}") as resp:
                    self.assertEqual(resp.status, 200)
                    doc = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(doc["path"], "wiki/concepts/guide.md")
                self.assertIn("본문입니다.", doc["content"])
                self.assertTrue(doc["sha256"])

                # Path traversal must be rejected (400)
                try:
                    with urlopen(f"{base}/api/v2/files/read?path={quote('../etc/passwd')}"):
                        self.fail("Expected HTTPError for traversal path")
                except HTTPError as err:
                    try:
                        self.assertEqual(err.code, 400)
                    finally:
                        err.close()
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_default_json_body_limit_allows_above_200kb_and_caps_at_5mb(self) -> None:
        from urllib.request import Request
        from studio.api.server import _DEFAULT_JSON_BODY_LIMIT

        self.assertEqual(_DEFAULT_JSON_BODY_LIMIT, 5 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _req: "ok"))
            self.addCleanup(app.close)
            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_port}"

            # > 200KB JSON body should now pass the JSON body size guard (no 400 "size out of range")
            payload = json.dumps({"padding": "a" * 300_000, "expectedRoot": str(app.workspace_root)}).encode("utf-8")
            req = Request(
                f"{base}/api/v2/lint/run",
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Studio-Token": app.token,
                },
            )
            with urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)

            # > 5MB JSON body must still be rejected with 400
            import http.client

            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            self.addCleanup(conn.close)
            conn.request(
                "POST",
                "/api/v2/lint/run",
                body=b"",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(_DEFAULT_JSON_BODY_LIMIT + 1),
                    "X-Studio-Token": app.token,
                },
            )
            resp_over = conn.getresponse()
            self.assertEqual(resp_over.status, 400)

    def test_split_es_module_wiring_dom_ids_and_no_bare_moved_calls(self) -> None:
        import re

        web_dir = Path(__file__).resolve().parent.parent / "studio" / "web"
        app_src = (web_dir / "app.js").read_text(encoding="utf-8")
        html_src = (web_dir / "index.html").read_text(encoding="utf-8")
        html_ids = set(re.findall(r'\bid="([^"]+)"', html_src))

        controllers = (
            ("reader.js", "createReaderController"),
            ("outlook.js", "createOutlookController"),
            ("intake.js", "createIntakeController"),
            ("chat.js", "createChatController"),
            ("ingest.js", "createIngestController"),
            ("layout_resize.js", "setupPanelResizers"),
        )
        moved_fns: dict[str, str] = {}
        for filename, factory in controllers:
            src = (web_dir / filename).read_text(encoding="utf-8")
            # 1. Verify all $("...") IDs exist in index.html
            missing_ids = sorted(set(re.findall(r'\$\(\s*["\']([^"\']+)["\']\s*\)', src)) - html_ids)
            self.assertEqual(missing_ids, [], f"{filename} references missing DOM IDs: {missing_ids}")

            # 2. Verify destructured factory params match the exact keys passed in app.js
            sig = re.search(rf"export function {factory}\s*\(\s*\{{([\s\S]*?)\}}\s*\)", src)
            self.assertIsNotNone(sig, f"Missing factory signature {factory} in {filename}")
            req_keys = [
                re.split(r"[:=]", re.sub(r"//.*", "", part).strip())[0].strip()
                for part in sig.group(1).split(",")
                if re.sub(r"//.*", "", part).strip()
            ]
            call_idx = app_src.find(f"{factory}(")
            self.assertNotEqual(call_idx, -1, f"{factory} not called in app.js")
            brace_start = app_src.index("{", call_idx)
            depth = 0
            brace_end = brace_start
            for i in range(brace_start, len(app_src)):
                if app_src[i] == "{":
                    depth += 1
                elif app_src[i] == "}":
                    depth -= 1
                    if depth == 0:
                        brace_end = i
                        break
            obj_body = app_src[brace_start + 1 : brace_end]
            passed_keys: set[str] = set()
            d = 0
            for raw_line in obj_body.splitlines():
                line = re.sub(r"//.*", "", raw_line)
                if d == 0:
                    m_key = re.match(r"^\s*(?:get\s+|set\s+)?([A-Za-z_$][\w$]*)\s*(?::|,|\(|$)", line)
                    if m_key:
                        passed_keys.add(m_key.group(1))
                    if ":" not in line and "(" not in line:
                        for tok in line.split(","):
                            t = tok.strip()
                            if re.fullmatch(r"[A-Za-z_$][\w$]*", t):
                                passed_keys.add(t)
                for ch in line:
                    if ch in "{([":
                        d += 1
                    elif ch in "})]":
                        d -= 1
            self.assertEqual(sorted(set(req_keys) - passed_keys), [], f"{filename} missing deps in app.js")
            self.assertEqual(sorted(passed_keys - set(req_keys)), [], f"{filename} extra unused deps in app.js")

            for fn_name in re.findall(r"(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*\(", src):
                if fn_name != factory:
                    moved_fns[fn_name] = filename

        # 3. Verify app.js DOM IDs and zero bare calls to functions moved into controllers
        missing_app_ids = sorted(set(re.findall(r'\$\(\s*["\']([^"\']+)["\']\s*\)', app_src)) - html_ids)
        self.assertEqual(missing_app_ids, [], f"app.js references missing DOM IDs: {missing_app_ids}")
        app_declared = set(re.findall(r"(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*\(", app_src))
        bare_hits: list[str] = []
        for fn_name, mod_name in moved_fns.items():
            if fn_name in app_declared:
                continue
            pat = re.compile(rf"(?<![.\w$]){re.escape(fn_name)}\s*\(")
            for lineno, line in enumerate(app_src.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith(("//", "*")):
                    continue
                if pat.search(line):
                    bare_hits.append(f"app.js:{lineno} -> {fn_name}() moved to {mod_name}")
        self.assertEqual(bare_hits, [], f"Bare calls to moved controller functions: {bare_hits}")
        self.assertIn("intakeController.setIntakeBusy(false);", app_src)


if __name__ == "__main__":
    unittest.main()
