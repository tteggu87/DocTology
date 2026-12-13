"""Exercise the Loom through its static route and public controller API."""
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


ROOT = Path(__file__).resolve().parents[1]
LOOM = ROOT / "studio/web/loom.js"


class TestStudioV2LoomFrontend(unittest.TestCase):
    def test_static_canvas_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
            self.addCleanup(app.close)
            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/loom.js", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("javascript", response.headers["Content-Type"])
                    directives = {d.strip() for d in response.headers["Content-Security-Policy"].split(";")}
                    self.assertIn("script-src 'self'", directives)
                    self.assertIn("style-src 'self'", directives)
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(response.read(), LOOM.read_bytes())
            finally:
                server.shutdown()

    def test_no_unsafe_dom_or_nondeterministic_drawing(self):
        code = LOOM.read_text(encoding="utf-8")
        for needle in ("innerHTML", "outerHTML", "Math.random", ".style.", ".style[", ".cssText"):
            self.assertNotIn(needle, code)
        self.assertNotRegex(code, r"""(?i)(?:setAttribute\(\s*["']style["']|\bstyle\s*=)""")

    def test_esm_controller_and_canvas(self):
        result = subprocess.run(
            ["node", "--input-type=module"],
            input=JS_TEST, cwd=ROOT, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


JS_TEST = r"""
import assert from 'node:assert/strict';
import {createKnowledgeLoom} from './studio/web/loom.js';

class Events {
  listeners = new Map();
  addEventListener(type, fn) { this.listeners.set(type, fn); }
  removeEventListener(type, fn) { assert.equal(this.listeners.get(type), fn); this.listeners.delete(type); }
  emit(type, data = {}) { this.listeners.get(type)?.(data); }
}
const noop = () => {};
function drawing() {
  const labels = [], curves = [];
  return {
    labels, curves,
    measureText: s => ({width: Array.from(s).length * 7}),
    fillText: (s, x, y) => labels.push({s, x, y}),
    bezierCurveTo: (...pts) => curves.push(pts),
    drawImage() { labels.length = 0; curves.length = 0; },
    createLinearGradient: () => ({addColorStop: noop}),
    fillRect: noop, setTransform: noop, beginPath: noop, moveTo: noop, lineTo: noop,
    setLineDash: noop, stroke: noop, fill: noop, arc: noop, roundRect: noop,
  };
}
class Element extends Events {
  children = []; attrs = new Map(); textContent = ''; width = 300; height = 150;
  box = {width: 800, height: 360, left: 0, top: 0}; context = drawing();
  classList = new Set();
  constructor() {
    super(); this.classList.remove = this.classList.delete.bind(this.classList);
    this.classList.toggle = (key, on) => on ? this.classList.add(key) : this.classList.delete(key);
  }
  append(...items) { for (const item of items) { this.children.push(item); item.parent = this; } }
  remove() { this.parent.children = this.parent.children.filter(item => item !== this); }
  setAttribute(k, v) { this.attrs.set(k, v); }
  getBoundingClientRect() { return this.box; }
  getContext() { return this.context; }
}
const win = new Events(), media = new Events(), frames = new Map();
let id = 0, ms = 0, resize, disconnected = 0;
Object.assign(win, {
  devicePixelRatio: 2, matchMedia: () => media,
  requestAnimationFrame: fn => { frames.set(++id, fn); return id; },
  cancelAnimationFrame: key => frames.delete(key),
  ResizeObserver: class {
    constructor(fn) { resize = fn; } observe() {} disconnect() { disconnected++; }
  },
});
const doc = {defaultView: win, createElement: () => new Element()};
function frame() {
  const queue = [...frames.values()];
  frames.clear(); ms += 1000 / 60;
  for (const fn of queue) fn(ms);
}
const a = 'raw/notes/a.md', b = 'raw/notes/b.md', c = 'raw/books/c.md';
const p = 'wiki/topic.md', q = 'wiki/other.md', meta = 'wiki/_meta/ingest_reports/123.md';
const mappings = [
  {unitId: 'A', sourcePath: a, targetPath: p},
  {unitId: 'B', sourcePath: b, targetPath: p},
  {unitId: 'C', sourcePath: b, targetPath: q},
];
const conflicts = [{targetPath: p, sources: [a, b]}];
const diffSummary = [{targetPath:p, addedLines:8, removedLines:2}];
const quarantined = [{targetPath:q, unitIds:['C']}];
const metaUpdates = ['wiki/_meta/index.md', 'wiki/_meta/log.md', meta];
const picked = [];
for (const mode of ['full', 'mini']) {
  media.matches = mode === 'mini';
  const host = new Element(); host.ownerDocument = doc;
  const loom = createKnowledgeLoom(host, {mode, onSelectPath:path => picked.push(path)});
  const [hud, canvas] = host.children, [phase, counts, modeTag] = hud.children;
  const {labels, curves} = canvas.context;
  const find = s => { const pos = labels.find(label => label.s === s); assert.ok(pos, 'missing ' + s); return pos; };
  const eventAt = (type, s) => { const {x, y} = find(s); canvas.emit(type, {clientX:x + 1, clientY:y}); };
  if (mode === 'mini') { canvas.box = {width:390, height:195, top:0, left:0}; resize(); }
  loom.reset({sourcePaths:[a,b,c], autonomous:true, incremental:true});
  loom.ingestEvent('node_end', {node:'preflight_and_plan', sourcePaths:[a,b], skippedSources:[c]});
  loom.ingestEvent('node_end', {node:'plan_units', unitCountsBySource:{[a]:1, [b]:2}});
  for (const row of mappings) loom.ingestEvent('unit_drafted', row);
  loom.ingestEvent('unit_drafted', mappings[0]);
  frame();
  assert.equal(modeTag.textContent, '무인 자율');
  assert.match(counts.textContent, /원문 3 · 스킵 1 · 작성 3/);
  find('SKIP'); assert.equal(curves.length, 3);
  assert.equal(frames.size, media.matches ? 0 : 1);
  if (!media.matches) {
    const first = curves[0].at(-2); frame(); assert.ok(curves[0].at(-2) > first);
  }
  loom.ingestEvent('node_end', {node:'reconcile_conflicts', conflicts, conflictCount:1});
  loom.ingestEvent('single_writer_apply', {writtenTargets:[p,q], diffSummary});
  loom.ingestEvent('node_end', {node:'repair_node', repairedTargets:[q], attempt:1});
  loom.ingestEvent('quarantined', {targets:quarantined});
  loom.ingestEvent('certified', {writtenTargets:[p], quarantinedTargets:quarantined, diffSummary, metaUpdates});
  loom.ingestEvent('node_start', {node:'refresh_retrieval'});
  frame();
  assert.ok(phase.textContent.startsWith('검색 색인 갱신'));
  assert.equal(counts.hidden, mode === 'mini');
  assert.match(counts.textContent, /병합 1 · 수선 1 · 격리 1 · 검증 1/);
  find('+8/-2'); find('격리');
  eventAt('pointermove', 'a.md'); frame(); find(a); assert.ok(canvas.classList.has('is-hovering'));
  eventAt('click', 'a.md'); assert.equal(picked.at(-1), a);
  canvas.emit('pointerleave'); frame();
  eventAt('click', 'topic.md'); assert.equal(picked.at(-1), p);
  eventAt('click', '감사 리포트'); assert.equal(picked.at(-1), meta);

  const raw = Array.from({length:40}, (_, i) => 'raw/folder' + (i % 4) + '/file' + i + '.md');
  loom.reset({sourcePaths:raw}); frame(); find('folder0/'); find('10');
  loom.ingestEvent('unit_drafted', {unitId:'recent', sourcePath:raw[0], targetPath:p}); frame();
  find('file0.md');
  eventAt('click', 'folder1/'); frame(); find('file1.md');
  eventAt('click', 'file1.md'); assert.equal(picked.at(-1), raw[1]);

  loom.hydrateRun({state:{
    source_paths:[a,b], skipped_sources:[c], planned_units:mappings,
    unit_mappings:[...mappings.slice(0,2), {...mappings[2], status:'omitted', targetPath:''}],
    conflicts, written_targets:[p], quarantined_targets:quarantined, diff_summary:diffSummary,
    repair_attempts:1, meta_updates:metaUpdates, status:'certified',
  }}); frame();
  assert.equal(frames.size, 0); assert.ok(phase.textContent.startsWith('Studio 검증 완료'));
  assert.match(counts.textContent, /작성 3 · 병합 1 · 수선 1 · 격리 1 · 검증 1/);
  find('SKIP'); find('+8/-2'); find('격리'); assert.equal(curves.length, 3);
  eventAt('click', 'other.md'); assert.equal(picked.at(-1), q);
  canvas.box.width -= 20; resize(); frame(); assert.equal(canvas.width, canvas.box.width * 2);
  media.matches = !media.matches; media.emit('change'); frame();
  loom.reset(); assert.equal(frames.size, 1);
  loom.destroy(); loom.destroy(); loom.ingestEvent('certified'); resize();
  assert.equal(host.children.length, 0); assert.equal(frames.size, 0); assert.equal(canvas.listeners.size, 0);
  assert.equal(media.listeners.size, 0); assert.equal(win.listeners.size, 0);
}
assert.equal(disconnected, 2);
"""
