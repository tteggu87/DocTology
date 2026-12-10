"""Studio v2 graph asset, focus paths, layout and interaction contract."""

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


ROOT = Path(__file__).resolve().parents[1]


class TestStudioV2GraphFrontend(unittest.TestCase):
    def test_served_module_and_strict_csp(self):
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
            with urlopen(f"http://127.0.0.1:{server.server_port}/graph.js", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get_content_type(), "application/javascript")
                directives = {d.strip() for d in resp.headers["Content-Security-Policy"].split(";")}
                self.assertIn("script-src 'self'", directives)
                self.assertIn("style-src 'self'", directives)
                source = resp.read().decode("utf-8")
            for token in ("innerHTML", "outerHTML", "Math.random", ".style.", 'setAttribute("style"'):
                self.assertNotIn(token, source)
            for token in ("export function computeCitationFocus", "export function renderKnowledgeGraph",
                          "readPaths", "kg-zoom-controls", "kg-viewport", "kg-edges", "kg-nodes", "kg-labels"):
                self.assertIn(token, source)

    def test_graph_module_in_node(self):
        result = subprocess.run(
            ["node", "--input-type=module"], input=NODE_CHECK, cwd=ROOT, text=True,
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


# Exercise the public renderer, including native EventTarget/AbortSignal listener cleanup.
NODE_CHECK = r"""
import assert from "node:assert/strict";
import { computeCitationFocus, renderKnowledgeGraph } from "./studio/web/graph.js";

const ns = (...ids) => ids.map(id => ({ id }));
const edge = (source, target) => ({ source, target });
const nodes = ns("a", "b", "c", "d", "e", "island");
const edges = [edge("a","b"), edge("b","d"), edge("a","c"), edge("c","e"), edge("e","d"), edge("d","absent")];
const focus = computeCitationFocus(nodes, edges, ["d", "a", "island", "absent"]);
assert.deepEqual(focus.cited, new Set(["a", "d", "island"]));
assert.deepEqual(focus.focusNodes, new Set(["a", "b", "d", "island"]));
assert.deepEqual(focus.focusEdges, new Set(["a\0b", "b\0d"]));
assert.deepEqual(computeCitationFocus(nodes, edges, ["a"]).focusNodes, new Set(["a","b","c"]));

class Element extends EventTarget {
  children = [];
  attrs = new Map();
  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  getAttribute(k) { return this.attrs.get(k) ?? null; }
  appendChild(el) { this.children.push(el); return el; }
  append(...els) { this.children.push(...els); }
  prepend(el) { this.children.unshift(el); }
  replaceChildren() { this.children = []; }
  contains(el) { return this === el || this.children.some(child => child.contains(el)); }
  closest() { return null; }
  getScreenCTM() { return { inverse: () => ({}) }; }
  setPointerCapture(id) { this.capture = id; }
  hasPointerCapture(id) { return this.capture === id; }
  releasePointerCapture() { this.capture = null; }
}
globalThis.DOMPoint = class {
  constructor(x, y) { Object.assign(this, { x, y }); }
  matrixTransform() { return this; }
};
globalThis.document = {
  activeElement: null, createElementNS: () => new Element(), createElement: () => new Element(),
};
function fire(el, type, props = {}) {
  el.dispatchEvent(Object.assign(new Event(type, { cancelable: true }), props));
}
const container = new Element();
function render(options = {}, renderer = renderKnowledgeGraph) {
  renderer(container, {nodes, edges, focusOnly: false, ...options});
  const [svg] = container.children;
  const viewport = svg.children[0], overlay = svg.children.at(-1);
  const [wires, circles, labels] = viewport.children;
  assert.deepEqual(viewport.children.map(g => g.getAttribute("class")), ["kg-edges","kg-nodes","kg-labels"]);
  const buttons = overlay.children[0].children;
  const byId = new Map(circles.children.map(node => [node.getAttribute("data-node-id"), node]));
  const coords = new Map([...byId].map(([id, node]) => {
    const dot = node.children.find(c => c.getAttribute("class") === "kg-dot");
    return [id, [Number(dot.getAttribute("cx")), Number(dot.getAttribute("cy"))]];
  }));
  return { svg, viewport, wires, labels, buttons, byId, coords };
}
const selected = [];
const options = { citedPaths: ["a", "d"], readPaths: ["a", "c"], activePath: "c", onSelectNode: id => selected.push(id) };
const view = render(options);
assert.equal(view.wires.children.filter(line => line.getAttribute("class").includes("kg-edge-focus")).length, 2);
assert.match(view.byId.get("a").getAttribute("class"), /kg-node-cited/);
assert.doesNotMatch(view.byId.get("a").getAttribute("class"), /kg-node-read/);
const read = view.byId.get("c");
assert.match(read.getAttribute("class"), /kg-node-read selected/);
assert.equal(read.getAttribute("tabindex"), "0");
assert.equal(read.getAttribute("role"), "button");
fire(read, "keydown", { key: "Enter" });
fire(read, "keydown", { key: " " });
fire(read, "click");
assert.deepEqual(selected, ["c", "c", "c"]);
assert.ok(view.buttons.every(b => b.getAttribute("aria-label")));
for (const [x,y] of view.coords.values()) assert.ok(x > 0 && x < 330 && y > 0 && y < 330);
assert.equal(new Set([...view.coords.values()].map(String)).size, nodes.length);

const transform = v => v.viewport.getAttribute("transform");
fire(view.svg, "wheel", {clientX: 25, clientY: 30, deltaY: -10000});
assert.match(transform(view), /scale\(2\.6\)$/);
fire(view.svg, "wheel", {clientX: 25, clientY: 30, deltaY: 10000});
assert.match(transform(view), /scale\(0\.55\)$/);
fire(view.buttons[1], "click");
fire(view.svg, "pointerdown", {button: 0, pointerId: 9, clientX: 10, clientY: 8});
fire(view.svg, "pointermove", {pointerId: 9, clientX: 27, clientY: 5});
assert.equal(transform(view), "translate(17 -3) scale(1)");
fire(view.buttons[2], "click");
const again = render({ ...options, focusOnly: true, citedPaths: nodes.map(n => n.id), activePath: "b",
  nodes: [...nodes].reverse(), edges: [...edges].reverse().map(e => edge(e.target, e.source)) });
assert.deepEqual(again.coords, view.coords);
assert.equal(transform(again), transform(view));
assert.equal(view.svg.capture, null);
fire(read, "click");
assert.equal(selected.length, 3);
fire(again.buttons[1], "click");
assert.equal(transform(again), "translate(0 0) scale(1)");

// A fresh module has an empty cache. Reordered input still yields identical coordinates.
const fresh = await import("./studio/web/graph.js?cold");
assert.deepEqual(render({nodes: [...nodes].reverse(), edges: [...edges].reverse()}, fresh.renderKnowledgeGraph).coords, view.coords);
const focused = render({ ...options, focusOnly: true });
assert.deepEqual(new Set(focused.byId.keys()), new Set(["a","b","d"]));
const many = Array.from({ length: 100 }, (_, i) => ({ id: String(i).padStart(3, "0") }));
const hubs = many.slice(0, 12).map(n => edge(n.id, "098"));
const capped = render({ nodes: many, edges: [...hubs, edge("099","097"), edge("097","096")],
  citedPaths: ["099","096"], readPaths: ["095"] });
assert.equal(capped.byId.size, 80);
for (const id of ["099","098","097","096","095"]) assert.ok(capped.byId.has(id));
"""


if __name__ == "__main__":
    unittest.main()
