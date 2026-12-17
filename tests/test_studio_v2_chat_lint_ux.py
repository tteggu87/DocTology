"""Contracts for the Studio chat and lint workbench served to browsers."""
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


ROOT = Path(__file__).resolve().parents[1]


class TestChatLintWorkbench(unittest.TestCase):
    def test_served_assets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "wiki").mkdir()
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
            try:
                with create_server(app, port=0) as server:
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        base = f"http://127.0.0.1:{server.server_port}"
                        with urlopen(base, timeout=5) as response:
                            html = response.read().decode()
                            policy = {p.strip() for p in response.headers["Content-Security-Policy"].split(";")}
                        with urlopen(base + "/app.js", timeout=5) as response:
                            js = response.read().decode()
                    finally:
                        server.shutdown()
                        thread.join()
            finally:
                app.close()
        self.assertTrue({"style-src 'self'", "script-src 'self'"} <= policy)
        self.assertNotRegex(html.lower(), r"\s(?:style|onclick)\s*=")
        self.assertNotRegex(js, r"""innerHTML|outerHTML|\.style\b|setAttribute\(\s*['"]style['"]""")
        for marker in ("toggle-left-panel-btn", "toggle-right-panel-btn", "lint-stepper", "lint-score-meter", "lint-filter-bar"):
            self.assertIn(f'id="{marker}"', html)
        self.assertIn("/api/v2/lint/run/stream", js)

    def test_client_behaviour(self):
        subprocess.run(["node", "--check", "studio/web/app.js"], cwd=ROOT, check=True)
        result = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=NODE_CHECK,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_chat_turn_promotion_in_node(self):
        result = subprocess.run(
            ["node", "tests/studio_chat_promotion_frontend.mjs"], cwd=ROOT,
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


NODE_CHECK = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import * as markdown from "./studio/web/markdown.js";

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tag = tag;
    this.children = [];
    this.className = "";
    this.dataset = {};
    this.classList = {
      contains: c => this.className.split(" ").includes(c),
      add: c => { this.className += " " + c; },
    };
  }
  append(...nodes) {
    this.children.push(...nodes);
    for (const node of nodes) if (typeof node === "object") node.parentElement = this;
  }
  appendChild(node) { this.append(node); }
  replaceWith(node) {
    const parent = this.parentElement;
    parent.children.splice(parent.children.indexOf(this), 1, node);
    node.parentElement = parent;
  }
  set textContent(text) { this.children = [text]; }
  get textContent() { return this.children.map(n => n.textContent ?? n).join(""); }
  get firstChild() { return this.children[0]; }
  removeChild(node) { this.children.splice(this.children.indexOf(node), 1); }
  querySelectorAll(selector) {
    const found = [];
    for (const n of this.children.filter(n => n instanceof Element)) {
      if (selector === n.tag || selector === "." + n.className ||
          (selector === "pre > code" && this.tag === "pre" && n.tag === "code")) found.push(n);
      found.push(...n.querySelectorAll(selector));
    }
    return found;
  }
  querySelector(s) { return this.querySelectorAll(s)[0]; }
}
const ids = new Map();
const get = id => {
  if (!ids.has(id)) ids.set(id, new Element("div"));
  return ids.get(id);
};
globalThis.document = {createElement: tag => new Element(tag), createDocumentFragment: () => new Element("fragment"), getElementById: get};
// Run production functions with the real Markdown parser, before browser event registration.
const script = fs.readFileSync("studio/web/app.js", "utf8");
const source = script.split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const {formatAnswerForCopy, enhanceCodeBlocks, runWikiLint, nearChatBottom, setIngestStage} =
  Function("markdown", "createKnowledgeLoom", "createPipelineDeck", "matchMedia", source +
    "\nreturn {formatAnswerForCopy, enhanceCodeBlocks, runWikiLint, nearChatBottom, setIngestStage}")(
    markdown, () => ({}), () => ({}), () => ({}));

const html = fs.readFileSync("studio/web/index.html", "utf8");
const layout = get("ingest-layout");
const idle = ["raw-source-card", "deck-header", "ingest-command-deck", "ingest-loom-stage", "review-card", "ingest-result-card"];
const active = ["deck-header", "review-card", "ingest-command-deck", "ingest-loom-stage", "ingest-result-card", "raw-source-card"];
const order = idle.map(id => html.indexOf('"' + id + '"'));
assert.ok(order.every((v, i) => v >= 0 && (!i || v > order[i - 1])));
layout.dataset.stage = "idle";
layout.children = idle.map(get);
layout.insertBefore = (node, anchor) => {
  layout.removeChild(node);
  layout.children.splice(anchor ? layout.children.indexOf(anchor) : layout.children.length, 0, node);
  if (document.activeElement === node) document.activeElement = null;
};
layout.prepend = node => layout.insertBefore(node, layout.firstChild);
layout.append = node => layout.insertBefore(node, null);
layout.contains = node => layout.children.includes(node);
const raw = get("raw-source-card");
let selections = 0;
raw.addEventListener("change", () => selections++);
raw.focus = () => { document.activeElement = raw; };
raw.focus();
for (const [stage, ids] of [["active", active], ["active", active], ["idle", idle]]) {
  setIngestStage(stage);
  assert.equal(layout.dataset.stage, stage);
  assert.equal(layout.children.length, ids.length);
  ids.forEach((id, index) => assert.equal(layout.children[index], get(id)));
  assert.equal(document.activeElement, raw);
  raw.dispatchEvent(new Event("change"));
}
assert.equal(selections, 3);
document.activeElement = null;

const dialog = get("llm-settings-dialog");
const headerClose = get("llm-close-btn");
const save = get("llm-save-btn");
let closes = 0;
dialog.close = () => { closes++; };
Function("$", script.slice(script.indexOf('$("llm-close-btn").addEventListener'),
                           script.indexOf('$("llm-settings-dialog").addEventListener("close"')))(get);
for (const saving of [true, false]) {
  save.disabled = saving;
  headerClose.dispatchEvent(new Event("click"));
  assert.equal(closes, saving ? 0 : 1);
  assert.equal(dialog.dispatchEvent(new Event("cancel", {cancelable:true})), !saving);
}
const receipts = [{path:"wiki/A.md"}, {path:"wiki/B note.md"}, {path:"wiki/B note.md"}];
const body = "[기존](wiki/A.md#intro) and " + String.fromCharCode(96) + "[code](wiki/B%20note.md)" + String.fromCharCode(96);
assert.equal(formatAnswerForCopy(body, receipts), body + "\n\n### 참고 출처\n\n1. [wiki/B note.md](<wiki/B%20note.md>)");
assert.equal(formatAnswerForCopy("[[wiki/A#intro|A]]", receipts.slice(0, 1)), "[[wiki/A#intro|A]]");
assert.equal(formatAnswerForCopy(body, []), body);
assert.equal(nearChatBottom({scrollHeight:600,clientHeight:200,scrollTop:310}), false);
assert.equal(nearChatBottom({scrollHeight:600,clientHeight:200,scrollTop:311}), true);

const codeSource = "~~~python\n  print('<tag>')  \n~~~";
const dom = markdown.renderMarkdownDom(codeSource);
enhanceCodeBlocks(dom, codeSource);
enhanceCodeBlocks(dom, codeSource);
assert.equal(dom.querySelectorAll(".code-block-bar").length, 1);
assert.equal(dom.querySelector("span").textContent, "python");
let copied;
Object.defineProperty(navigator, "clipboard", {value: {writeText: async s => { copied = s; }}});
const button = dom.querySelector("button");
button.dispatchEvent(new Event("click"));
await new Promise(resolve => setImmediate(resolve));
assert.equal(copied, "  print('<tag>')  ");
assert.equal(button.textContent, "✓ 복사됨");

const nodes = ["scan_pages","check_links_and_structure","check_raw_sources","summarize_report"];
const rows = nodes.map(node => {
  const row = new Element("li");
  row.dataset.node = node;
  row.append(new Element("span"));
  get("lint-stepper").append(row);
  return row;
});
const report = {healthScore:80, checkedPages:6, counts:{error:1, warning:1, info:0}, issues:[]};
let controller;
globalThis.fetch = async (url, options) => {
  assert.equal(url, "/api/v2/lint/run/stream");
  assert.equal(options.method, "POST");
  assert.ok("X-Studio-Token" in options.headers);
  assert.ok("expectedRoot" in JSON.parse(options.body));
  return new Response(new ReadableStream({start(c) { controller = c; }}));
};
const run = runWikiLint();
const send = async (type, payload) => {
  const data = new TextEncoder().encode("event: " + type + "\r\ndata: " + JSON.stringify(payload) + "\r\n\r\n");
  controller.enqueue(data.slice(0, 3));
  controller.enqueue(data.slice(3));
  await new Promise(resolve => setImmediate(resolve));
};
assert.deepEqual(rows.map(r=>r.dataset.status), ["running","pending","pending","pending"]);
for (const [i,node] of nodes.entries()) {
  await send("node_start", {node});
  assert.equal(rows[i].dataset.status, "running");
  await send("node_end", {node, durationMs:12, pageCount:6, brokenLinks:2, orphans:0, issueCount:3, healthScore:80});
  assert.equal(rows[i].dataset.status, "done");
}
await send("done", report);
await run;
assert.equal(rows[1].textContent, "깨진 링크 2 · 고아 0 · 12ms");
assert.equal(get("lint-score-meter").value, 80);
assert.equal(get("lint-score-card").className, "score-warn");

for (const status of [404,405,403]) {
  const calls = [];
  globalThis.fetch = async url => {
    calls.push(url);
    return calls.length === 1 ? new Response("{}", {status}) : Response.json(report);
  };
  if (status === 403) {
    await assert.rejects(runWikiLint(), /403/);
    assert.deepEqual(calls, ["/api/v2/lint/run/stream"]);
    assert.equal(rows[0].dataset.status, "failed");
  } else {
    await runWikiLint();
    assert.deepEqual(calls, ["/api/v2/lint/run/stream","/api/v2/lint/run"]);
    assert.ok(rows.every(row => row.dataset.status === "done"));
    assert.equal(rows[0].textContent, "문서 6개");
  }
}
const legacyResponses = [
  new Response("{}", {status: 404}),
  new Response("Unsupported method", {status: 501, headers: {"Content-Type": "text/html"}}),
  Response.json(report),
];
globalThis.fetch = async () => legacyResponses.shift();
await runWikiLint();
assert.equal(legacyResponses.length, 0);
assert.equal(get("lint-score-meter").value, 80);
"""
