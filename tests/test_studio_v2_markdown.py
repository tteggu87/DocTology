"""Exercise the served Studio Markdown module and its DOM output."""

from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


ROOT = Path(__file__).resolve().parents[1]


class TestStudioV2Markdown(unittest.TestCase):
    def test_served_renderer_obeys_csp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
            self.addCleanup(app.close)
            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            with urlopen(f"http://127.0.0.1:{server.server_port}/markdown.js", timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "application/javascript")
                csp = {d.strip() for d in response.headers["Content-Security-Policy"].split(";")}
                self.assertTrue({"default-src 'self'", "script-src 'self'", "style-src 'self'"} <= csp)
                source = response.read().decode("utf-8")
        self.assertEqual(source, (ROOT / "studio/web/markdown.js").read_text(encoding="utf-8"))
        self.assertNotRegex(source, r"innerHTML|outerHTML|\.style\b|setAttribute\(\s*['\"]style['\"]")

    def test_rendered_dom(self):
        result = subprocess.run(
            ["node", "--input-type=module"], input=NODE_CHECK, cwd=ROOT,
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


NODE_CHECK = r"""
import assert from "node:assert/strict";
import { headingSlug, renderMarkdownDom } from "./studio/web/markdown.js";

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.localName = tag;
    this.nodes = [];
    this.dataset = {};
    this.attrs = {};
  }
  get children() { return this.nodes.filter(n => n instanceof Element); }
  get textContent() { return this.nodes.map(n => n.textContent ?? n).join(""); }
  set textContent(text) { this.nodes = [text]; }
  append(...nodes) { this.nodes.push(...nodes); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  add(tag) { const child = new Element(tag); this.append(child); return child; }
  createTHead() { return this.add("thead"); }
  createTBody() { return this.add("tbody"); }
  insertRow() { return this.add("tr"); }
}
globalThis.document = {
  createElement: tag => new Element(tag),
  createDocumentFragment: () => new Element("#document-fragment"),
};

const [wrap, after] = renderMarkdownDom([
  "| A\\|B | Middle | `C|D` |", "| :--- | :---: | ---: |",
  "| x\\|y | `x|y` | 12 |", "| short | row |",
  "", "After",
].join("\n")).children;
assert.equal(wrap.className, "md-table-wrap");
assert.deepEqual(wrap.attrs, {role: "region", "aria-label": "표", tabindex: "0"});
const [head, body] = wrap.children[0].children;
const headers = head.children[0].children;
const cells = body.children[0].children;
const values = elements => elements.map(el => el.textContent);
assert.deepEqual(values(headers), ["A|B", "Middle", "C|D"]);
assert.ok(headers.every(el => el.localName === "th" && el.attrs.scope === "col"));
for (const row of [headers, cells]) {
  assert.deepEqual(row.map(el => el.className), ["md-align-left", "md-align-center", "md-align-right"]);
}
assert.deepEqual(values(cells), ["x|y", "x|y", "12"]);
assert.equal(cells[1].children[0].localName, "code");
assert.deepEqual(values(body.children[1].children), ["short", "row", ""]);
assert.equal(after.textContent, "After");
assert.equal(renderMarkdownDom("A | B\n--- | --- | ---").children[0].localName, "p");

const calls = [];
const citation = {path: "wiki/a.md", sha256: "abc"};
const ctx = {
  knownPaths: new Set([citation.path, "wiki/b.md"]),
  citations: [citation, {...citation, sha256: "second"}],
  sourcePath: "wiki/home.md",
  onOpenPath: (...args) => calls.push(args),
};
const [links] = renderMarkdownDom(
  "**[Title](wiki/a.md)** [[a#첫 절|Alias]] [2] [B](b.md) [9]", ctx
).children;
const [bold, wiki, numeric, uncited] = links.children;
assert.equal(bold.localName, "strong");
const [link] = bold.children;
for (const [button, caption] of [[link, "Title"], [wiki, "Alias"]]) {
  assert.equal(button.localName, "button");
  assert.equal(button.className, "md-inline-link md-inline-cited");
  assert.equal(button.textContent, caption + "[1]");
  assert.equal(button.children[0].localName, "span");
  assert.equal(button.children[0].className, "md-inline-cite-num");
}
assert.equal(numeric.className, "md-cite-num");
assert.equal(uncited.className, "md-inline-link");
assert.equal(uncited.children.length, 0);
for (const btn of [link, wiki, numeric, uncited]) btn.dispatchEvent(new Event("click"));
assert.deepEqual(calls, [
  ["wiki/a.md", "", "abc"], ["wiki/a.md", "첫 절", "abc"],
  ["wiki/a.md", "", "second"], ["wiki/b.md", ""],
]);

const selected = [];
const source = {path: "wiki/b.md", heading: "발송 일정", anchor: "발송 일정", title: "AB-123 일정", sha256: "xyz"};
const chipContext = {...ctx, sourcePath: "", citations: [citation, source], onOpenCitation: item => selected.push(item)};
const [chips] = renderMarkdownDom(
  "[출처](<wiki/b.md#발송 일정>) [AB-123 일정](<wiki/b.md#발송 일정>) [출처](<wiki/b.md#다른 절>)",
  chipContext,
).children;
const [chip, titled, unverified] = chips.children;
assert.equal(chip.localName, "button");
assert.equal(chip.className, "md-cite-num");
assert.equal(chip.textContent, "2");
assert.equal(chip.title, "AB-123 일정 (wiki/b.md)");
assert.equal(chip.attrs["aria-label"], chip.title);
assert.equal(chip.dataset.anchor, source.heading);
assert.equal(titled.className, "md-inline-link md-inline-cited");
assert.equal(titled.textContent, "AB-123 일정[2]");
assert.equal(unverified.className, "md-inline-link");
chip.dispatchEvent(new Event("click"));
titled.dispatchEvent(new Event("click"));
assert.deepEqual(selected, [source, source]);
const [fallbackParagraph] = renderMarkdownDom("[출처](<wiki/b.md#발송 일정>)", {
  ...chipContext, onOpenCitation: undefined,
}).children;
fallbackParagraph.children[0].dispatchEvent(new Event("click"));
assert.deepEqual(calls.at(-1), [source.path, source.heading, source.sha256]);

const [format] = renderMarkdownDom("~~**bold *`a*|b`***~~ and `**literal**`").children;
const [del, literal] = format.children;
const [strong] = del.children;
const [em] = strong.children;
assert.deepEqual([del.localName, strong.localName, em.localName, em.children[0].localName],
                 ["del", "strong", "em", "code"]);
assert.equal(em.textContent, "a*|b");
assert.equal(literal.textContent, "**literal**");
assert.equal(literal.children.length, 0);

assert.equal(headingSlug(" ! 한글 / ＳＴＵＤＩＯ_２! "), "한글-studio-2");
const [h2, h6, quote, outside, secondQuote] = renderMarkdownDom(
  "# 한글 [Title](wiki/a.md)!\n###### **끝**\n> one\n> *two*\noutside\n> three", ctx
).children;
assert.deepEqual([h2.localName, h2.dataset.headingSlug, h6.localName, h6.dataset.headingSlug],
                 ["h2", "한글-title", "h6", "끝"]);
assert.equal(quote.localName, "blockquote");
assert.deepEqual(quote.children.map(el => el.localName), ["p", "p"]);
assert.deepEqual(values(quote.children), ["one", "two"]);
assert.equal(quote.children[1].children[0].localName, "em");
assert.equal(outside.textContent, "outside");
assert.equal(secondQuote.localName, "blockquote");

for (const path of ["javascript:bad", "data:text/plain,x", "https://example.com", "//example.com"]) {
  const [p] = renderMarkdownDom("[link](" + path + ") [[ " + path + "|wiki]] [1] <img>", {
    knownPaths: new Set([path]), citations: [{path}],
  }).children;
  assert.equal(p.children.length, 0);
  assert.equal(p.textContent, "link wiki [1] <img>");
}

const [imgPara] = renderMarkdownDom(
  "![아키텍처](assets/diagram.png) ![외부](https://evil.example/x.png) ![탈출](../../../etc/a.png)",
  { sourcePath: "raw/outlook/inbox/mail.md" },
).children;
assert.equal(imgPara.children.length, 1);
assert.equal(imgPara.children[0].localName, "img");
assert.equal(imgPara.children[0].className, "md-image");
assert.equal(imgPara.children[0].attrs.src, "/api/v2/files/raw?path=raw%2Foutlook%2Finbox%2Fassets%2Fdiagram.png");
assert.equal(imgPara.children[0].attrs.alt, "아키텍처");
"""
