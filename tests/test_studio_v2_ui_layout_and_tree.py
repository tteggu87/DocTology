"""Regression checks for Studio's explorer, chat scope and layout without a browser."""
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "studio" / "web"

NODE_HARNESS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import {createReaderController} from "./studio/web/reader.js";

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tagName = tag;
  }
  children = [];
  attributes = new Map();
  dataset = {};
  className = "";
  value = "";
  isConnected = true;
  ownText = "";
  classList = {
    contains: name => this.className.split(/\s+/).includes(name),
    toggle: (name, on) => {
      const names = new Set(this.className.split(/\s+/).filter(Boolean));
      if (on ?? !names.has(name)) names.add(name);
      else names.delete(name);
      this.className = [...names].join(" ");
    },
    remove: name => this.classList.toggle(name, false),
  };
  setAttribute(name, value) { this.attributes.set(name, value); }
  getAttribute(name) { return this.attributes.get(name); }
  get textContent() { return this.ownText + this.children.map(child => child.textContent).join(""); }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  append(...nodes) {
    for (const node of nodes) { node.parentElement = this; this.children.push(node); }
  }
  appendChild(node) { this.append(node); }
  get firstChild() { return this.children[0]; }
  removeChild(child) {
    child.isConnected = false;
    this.children.splice(this.children.indexOf(child), 1);
  }
  replaceChildren(...nodes) { this.textContent = ""; this.append(...nodes); }
  querySelector(tag) { return this.children.find(child => child.tagName === tag) ?? null; }
}

const nodes = new Map();
const get = id => {
  if (!nodes.has(id)) nodes.set(id, new Element("div"));
  return nodes.get(id);
};
const body = new Element("body");
get("toast").className = "toast hidden";
body.append(get("toast"));
const storage = new Map();
const document = {body, getElementById: get, createElement: tag => new Element(tag), querySelector: () => null};
const source = fs.readFileSync("studio/web/app.js", "utf8")
  .split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const init = () => vm.runInNewContext(source + `
  ({state, element, actionButton, refreshFiles, renderFileList, toggleSourceScope,
    loadSavedSourceScope, syncSourceScopeChips, formatSourceScopeLabel, appendUsageBar,
    setOpenDocument: callback => { openDocument = callback; }})
`, {
  document, markdown: {}, createKnowledgeLoom: () => ({}), createPipelineDeck: () => ({}),
  matchMedia: () => ({}), URLSearchParams, fetch: path => fetch(new URL(path, process.argv[2])),
  setTimeout: () => 0, clearTimeout: () => {},
  localStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value)},
});
const app = init();
"""

TREE_CHECK = r"""
const [wikiFile, wikiNote, email, lesson] = [
  "wiki/outlook/inbox/weekly.md", "wiki/start.md",
  "raw/outlook/inbox/message.md", "raw/교육자료/1주차/수업.md",
];
const opened = [];
app.setOpenDocument(path => opened.push(path));
app.state.activeDocPath = wikiFile;
await app.refreshFiles();
const list = get("file-list");
function folders(parent) {
  return parent.children.map(row => row.firstChild).filter(el => el.tagName === "details");
}
function summary(folder) {
  const node = folder.firstChild;
  assert.equal(node.tagName, "summary");
  assert.equal(node.firstChild.className, "count");
  return [node.ownText, Number(node.firstChild.textContent)];
}
function describe(parent) {
  assert.equal(parent.tagName, parent === list ? "div" : "ul");
  return parent.children.map(row => {
    assert.equal(row.tagName, "li");
    const node = row.firstChild;
    if (node.tagName === "details") {
      assert.equal(node.className, parent === list ? "folder-group folder-root" : "folder-group folder-sub");
      return [...summary(node), describe(node.children[1])];
    }
    assert.equal(node.tagName, "button");
    assert.ok(node.classList.contains("file-leaf-btn"));
    assert.equal(node.firstChild.textContent, node.title.split("/").at(-1));
    return node.title;
  });
}
assert.equal(get("file-count").textContent, "4");
const roots = describe(list);
assert.equal(roots.length, 2);
assert.deepEqual(roots[0], ["위키 (wiki)", 2, [["outlook", 1, [["inbox", 1, [wikiFile]]]], wikiNote]]);
assert.deepEqual(roots[1].slice(0, 2), ["원문 (raw)", 2]);
assert.deepEqual(Object.fromEntries(roots[1][2].map(([label, count, entries]) => [label, [count, entries]])), {
  outlook: [1, [["inbox", 1, [email]]]],
  "교육자료": [1, [["1주차", 1, [lesson]]]],
});
const wikiOutlook = () => folders(folders(list)[0].children[1])[0];
const inbox = folders(wikiOutlook().children[1])[0];
const leaf = inbox.children[1].firstChild.firstChild;
assert.ok(leaf.classList.contains("active"));
leaf.dispatchEvent(new Event("click"));
assert.deepEqual(opened, [wikiFile]);

wikiOutlook().open = false;
wikiOutlook().dispatchEvent(new Event("toggle"));
app.renderFileList();
assert.equal(wikiOutlook().open, false);
wikiOutlook().open = true;
wikiOutlook().dispatchEvent(new Event("toggle"));
wikiOutlook().open = false;
get("file-filter").value = "weekly";
// Native details queues its toggle event, which can arrive after the filter input changes.
wikiOutlook().dispatchEvent(new Event("toggle"));
await app.refreshFiles();
assert.equal(get("file-count").textContent, "1/4");
assert.equal(wikiOutlook().open, true);
get("file-filter").value = "";
await app.refreshFiles();
assert.equal(wikiOutlook().open, false);
assert.equal(get("file-count").textContent, "4");
"""

SCOPE_CHECK = r"""
const key = "doctology.v2.chatScope";
const all = {general:true, email:true, wiki:true, raw:true};
const expected = {general:false, email:true, wiki:true, raw:false};
const scopeOf = instance => ({...instance.state.sourceScope});
const chip = name => get(`scope-${name}-btn`);
function assertChips(scope) {
  for (const [name, on] of Object.entries(scope)) {
    assert.equal(chip(name).getAttribute("aria-pressed"), String(on));
    assert.equal(chip(name).classList.contains("active"), on);
  }
}
function assertProtection() {
  assert.match(get("toast").textContent, /최소 1개 이상/);
  assert.ok(!get("toast").classList.contains("hidden"));
}
app.syncSourceScopeChips();
assertChips(all);
app.toggleSourceScope("general");
app.toggleSourceScope("email");
assert.deepEqual(scopeOf(app), {...all, general:false});
assertChips(scopeOf(app));
assertProtection();

get("toast").textContent = "";
app.toggleSourceScope("raw");
app.toggleSourceScope("wiki");
assert.deepEqual(scopeOf(app), expected);
assert.deepEqual(JSON.parse(storage.get(key)), expected);
assertChips(expected);
assertProtection();

const reloaded = init();
reloaded.loadSavedSourceScope();
reloaded.syncSourceScopeChips();
assert.deepEqual(scopeOf(reloaded), expected);
assertChips(expected);
assert.equal(app.formatSourceScopeLabel(expected), "근거 범위 · 이메일 / 위키");
assert.equal(app.formatSourceScopeLabel({email:false}), "근거 범위 · 일반 자료 / 위키+원문");
for (const scope of [all, undefined]) assert.equal(app.formatSourceScopeLabel(scope), "");
for (const invalid of ['invalid JSON', '{"general":false,"email":false}', '{"wiki":false,"raw":false}']) {
  storage.set(key, invalid);
  const clean = init();
  clean.loadSavedSourceScope();
  assert.deepEqual(scopeOf(clean), all);
}
const answer = new Element("article");
app.appendUsageBar(answer, {sourceScope: expected});
assert.equal(answer.firstChild.className, "usage-bar");
assert.equal(answer.firstChild.firstChild.textContent, "근거 범위 · 이메일 / 위키");
"""

RECEIPTS_CHECK = r"""
const disclosure = get("uncited-disclosure");
disclosure.append(new Element("summary"), new Element("ul"));
const state = {isStreaming: false};
const calls = [];
const reader = createReaderController({$: get, state, markdown: {}, element: app.element,
  actionButton: app.actionButton, renderGraphPanel() {}, openDocumentProxy: (...args) => calls.push(args)});
const receipt = {
  title: "지원금 표", path: "wiki/outlook/inbox/weekly.md", heading: "지원금",
  sha256: "123456789abc", evidenceId: "verified", claim: "부산 지원금은 200만원",
  tableCells: [{row:3, column:2, header:"지원금", value:"200"}], excerpt: "| 부산 | 200 |",
};
reader.renderReceiptsInspector([receipt], [receipt.path, "raw/uncited.md"], true);
const card = get("receipt-list").firstChild.firstChild;
assert.equal(card.className, "reference-card");
assert.deepEqual(card.children.map(el => el.className), [
  "reference-number", "reference-title", "reference-path", "reference-status",
  "reference-excerpt", "reference-path", "reference-excerpt",
]);
assert.deepEqual(card.children.map(el => el.textContent), [
  "[1]", "지원금 표", receipt.path + " · 지원금", "발췌 위치 확인 · SHA-256 123456789abc",
  receipt.claim, "추출 표 3행 2열 · 지원금 200", receipt.excerpt,
]);
assert.deepEqual(state.citedPaths, [receipt.path]);
assert.equal(get("reference-count").textContent, "1");
assert.equal(disclosure.querySelector("ul").firstChild.firstChild.textContent, "raw/uncited.md");
card.dispatchEvent(new Event("click"));
assert.deepEqual(calls, [[receipt.path, receipt.heading, receipt.sha256, receipt.excerpt, false, receipt]]);
"""

RELATIONS_CHECK = r"""
const state = {isStreaming: false};
const calls = [];
const reader = createReaderController({$: get, state, markdown: {}, element: app.element,
  actionButton: app.actionButton, renderGraphPanel() {}, openDocumentProxy: (...args) => calls.push(args)});
const container = get("doc-relations");
reader.renderRelations({
  outgoing: [{path: "wiki/out.md", title: "Outgoing"}],
  incoming: Array.from({length: 6}, (_, idx) => ({
    path: `wiki/in-${idx}.md`,
    title: `In ${idx}`,
    snippet: idx === 0 ? "See [[target]] for limits" : "",
    offset: idx === 0 ? 18 : 0,
    line: idx === 0 ? 3 : 0,
  })),
  suggested: [
    {path: "wiki/sib.md", title: "Sibling", reason: "같은 원문 공유", snippet: "Shared spec notes"},
  ],
});
assert.equal(container.classList.contains("hidden"), false);
assert.equal(container.children.length, 3);
const incomingRow = container.children[1];
assert.equal(incomingRow.children[0].textContent, "이 문서를 참조 (6)");
const incomingList = incomingRow.children[1];
assert.equal(incomingList.tagName, "ul");
assert.equal(incomingList.children.length, 6);
assert.equal(incomingList.children[0].tagName, "li");
assert.equal(incomingList.children[0].children[1].className, "relation-snippet");
assert.equal(incomingList.children[0].children[1].textContent, "See [[target]] for limits");
incomingList.children[0].children[0].dispatchEvent(new Event("click"));
incomingList.children[1].children[0].dispatchEvent(new Event("click"));
const suggestedRow = container.children[2];
assert.equal(suggestedRow.children[0].textContent, "관련 후보 (미연결)");
const suggestedEntry = suggestedRow.children[1].children[0];
assert.equal(suggestedEntry.children[1].className, "relation-reason");
assert.equal(suggestedEntry.children[1].textContent, "같은 원문 공유");
assert.equal(suggestedEntry.children[2].className, "relation-snippet");
suggestedEntry.children[0].dispatchEvent(new Event("click"));
assert.deepEqual(calls, [
  ["wiki/in-0.md", "", "", "See [[target]] for limits", false, {offset: 18, line: 3}],
  ["wiki/in-1.md", "", "", "", false, null],
  ["wiki/sib.md", "", "", "Shared spec notes"],
]);
"""


class StudioV2UILayoutAndTreeTests(unittest.TestCase):
    def run_node(self, check, *args):
        result = subprocess.run(
            ["node", "--input-type=module", "-", *args], cwd=ROOT, input=NODE_HARNESS + check,
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wiki_explorer_nested_tree_and_folder_filter(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for relative in (
            "wiki/outlook/inbox/weekly.md", "wiki/start.md",
            "raw/outlook/inbox/message.md", "raw/교육자료/1주차/수업.md",
            "docs/host.md", "README.md",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Fixture\n", encoding="utf-8")
        app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(app.close)
        server = self.enterContext(create_server(app, port=0))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.run_node(TREE_CHECK, f"http://127.0.0.1:{server.server_port}")

    def test_scope_protects_axes_persists_and_labels_saved_answer(self):
        self.run_node(SCOPE_CHECK)

    def test_scope_is_hidden_until_startup_confirms_wiki_mode(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'<div\b[^>]*\bid="chat-scope-bar"[^>]*\shidden\s*>')

    def test_receipt_card_has_separate_number_and_evidence_items(self):
        self.run_node(RECEIPTS_CHECK)

    def test_reader_relations_renders_backlink_snippets_count_and_suggested_candidates(self):
        self.run_node(RELATIONS_CHECK)

    def test_styles_pin_receipt_columns_and_set_responsive_chat_widths(self):
        css = (WEB / "styles.css").read_text(encoding="utf-8")

        def rule(selector):
            match = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^{}]*)\}", css)
            self.assertIsNotNone(match, selector)
            return re.sub(r"\s+", "", match[1])

        self.assertIn("grid-template-columns:3chminmax(0,1fr);", rule(".workbench .reference-card"))
        self.assertIn("grid-column:1;", rule(".reference-number"))
        self.assertIn("grid-row:1;", rule(".reference-number"))
        self.assertIn("grid-column:2;", rule(".reference-card > :not(.reference-number)"))
        self.assertIn("min-width:0;", rule(".reference-card > :not(.reference-number)"))
        self.assertIn("overflow-wrap:anywhere;", rule(".reference-excerpt"))
        self.assertIn("padding-inline-start:7px;", rule(".folder-files"))
        self.assertIn("border-left:1pxsolidvar(--wire);", rule(".folder-files"))
        self.assertIn("margin:0auto;", rule(".msg"))
        self.assertIn("margin:0auto20px;", rule(".chat-composer"))
        self.assertIn("max-width:min(100%,960px);", rule(".msg, .msg-body"))
        for collapsed, width in (
            (".workbench:is(.left-collapsed, .right-collapsed)", 1180),
            (".workbench.left-collapsed.right-collapsed", 1440),
        ):
            self.assertIn(f"max-width:min(100%,{width}px);", rule(f"{collapsed} :is(.msg,.msg-body)"))
            self.assertIn(f",{width}px);", rule(f"{collapsed} :is(.chat-composer, .chat-promote-bar)"))
        self.assertIn(",960px);", rule(".chat-composer, .chat-promote-bar"))

    def test_knowledge_graph_tier_is_collapsible_and_expands_citations_space(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        css = (WEB / "styles.css").read_text(encoding="utf-8")
        js = (WEB / "app.js").read_text(encoding="utf-8")

        self.assertRegex(
            html,
            r'<button\b[^>]*\bid="graph-collapse-btn"[^>]*\baria-expanded="true"[^>]*\baria-controls="graph-frame"',
        )
        self.assertIn('id="graph-frame"', html)
        self.assertIn('id="graph-title-copy"', html)

        match = re.search(
            r"(?m)^#inspector-graph-view\.active\.graph-collapsed\s*\{([^{}]*)\}",
            css,
        )
        self.assertIsNotNone(match)
        self.assertIn("grid-template-rows:autominmax(0,1fr);", re.sub(r"\s+", "", match[1]))

        self.assertIn('LAYOUT_STORAGE_PREFIX + "graph-collapsed"', js)
        self.assertIn('if ($("inspector-graph-view").classList.contains("graph-collapsed")) return;', js)
        self.assertIn('$("graph-collapse-btn").addEventListener("click", toggleGraphCollapsed);', js)
        self.assertIn('$("graph-title-copy").addEventListener("click", toggleGraphCollapsed);', js)
