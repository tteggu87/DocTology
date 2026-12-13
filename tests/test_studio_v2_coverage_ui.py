"""Check document coverage independently from chunk counts and per-answer usage."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

NODE = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
class Element {
  constructor(tag) { this.tag = tag; }
  children = [];
  text = "";
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return [this.text, ...this.children.map(n => n.textContent)].join(" ").trim(); }
}
const nodes = new Map();
function get(id) {
  if (!nodes.has(id)) nodes.set(id, new Element(id));
  return nodes.get(id);
}
const source = fs.readFileSync("studio/web/app.js", "utf8").split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const app = Function("document", "markdown", "createKnowledgeLoom", "createPipelineDeck", "matchMedia",
  source + "\nreturn {state, renderRetrievalStatusBadge, renderDiagnostics};")(
    {getElementById: get, createElement: tag => new Element(tag)}, {}, () => ({}), () => ({}), () => ({}));
const coverage = {
  state: "current", eligible: 103, indexed: 103, excluded: 4, missing: 0,
  wiki: {eligible: 14, indexed: 14}, raw: {eligible: 89, indexed: 89},
  exclusions: {metadata: 2, instructions: 1, other: 1},
  primaryVectors: 11, additionalVectors: 92, passageVectors: 37, totalVectors: 140,
};
const status = {
  inventoryDocs: 107, vectorCoverage: coverage, lanes: {scan: true},
  sqlite: {state: "current", fts: true},
  onnx: {available: true, modelPath: "/sensitive/model.onnx", vectorsRows: 11,
         passages: {state: "indexed", windows: 5}},
  searchProfile: {label: "한국어·연결 탐색", id: "ko_graph", source: "validated", rerank: false}
};
const badge = get("retrieval-badge");
const diagnostics = get("status-details");
function render(data) {
  app.state.mode = "wiki";
  app.state.retrievalStatus = data;
  app.renderRetrievalStatusBadge(data);
  app.renderDiagnostics();
  return diagnostics.textContent;
}
function meter() {
  return diagnostics.children.flatMap(node => node.children).find(node => node.tag === "progress");
}
"""


class CoverageRendererTests(unittest.TestCase):
    def run_node(self, checks):
        result = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=NODE + checks,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_document_totals_are_distinct_from_model_rows(self):
        self.run_node(r"""
const text = render(status);
assert.match(text, /ONNX 의미 검색 · SQLite FTS · 본문 스캔/);
assert.match(text, /한국어·연결 탐색 · ko_graph · 검증 후 적용/);
assert.match(text, /리랭커 꺼짐/);
assert.match(text, /벡터 색인 범위 최신 103\/103/);
assert.match(text, /위키 14\/14 원문 89\/89/);
assert.match(text, /탐색 문서 107개 색인 제외 4개 · 메타 문서 2개 · 작업 지침 1개 · 빈 문서 등 1개/);
assert.match(text, /저장 벡터 140 기본 위키 11 원문·추가 위키 92 긴 문서 추가 구간 37/);
assert.match(text, /긴 문서 검색 사용 중 · 추가 구간 37개/);
assert.match(badge.textContent, /벡터 103\/103/);
assert.doesNotMatch(text + badge.title, /sensitive|11\/107/);
assert.deepEqual([meter().value, meter().max], [103, 103]);
""")

    def test_partial_stale_and_missing_never_claim_full_coverage(self):
        self.run_node(r"""
const partial = {...coverage, state:"partial", indexed:14, missing:89, raw:{eligible:89, indexed:0}};
const text = render({...status, vectorCoverage:partial});
assert.match(badge.className, /warn/);
assert.match(badge.textContent, /14\/103/);
assert.match(text, /원문 0\/89.*89개에 벡터가 없습니다/);
assert.deepEqual([meter().value, meter().max], [14, 103]);
assert.match(render({...status, vectorCoverage:{...coverage, state:"stale"}}), /갱신 필요/);
assert.doesNotMatch(badge.textContent, /준비|103\/103/);
assert.equal(meter(), undefined);
assert.match(render({...status, vectorCoverage:{state:"off", eligible:0, indexed:0}}), /대상 없음/);
assert.equal(meter(), undefined);
assert.doesNotMatch(render({...status, vectorCoverage:{state:"unavailable"}}), /NaN|undefined|0\/0/);
assert.equal(meter(), undefined);
""")

    def test_legacy_server_omitted_fields_are_unknown(self):
        self.run_node(r"""
render(status);
const old = {inventoryDocs:107, onnx:{available:true, vectorsRows:11}, sqlite:{fts:true}};
const text = render(old);
assert.match(text, /리랭커 확인되지 않음/);
assert.match(text, /색인 범위를 제공하지 않습니다/);
assert.doesNotMatch(text + badge.title, /103\/103|11\/107|ko_graph|켜짐|꺼짐/);
assert.equal(meter(), undefined);
assert.match(render({...status, searchProfile:{source:"session", id:"ko_precision", rerank:true}}),
             /ko_precision · 이번 실행만 리랭커 켜짐/);
render(null);
assert.doesNotMatch(badge.title, /색인 문서/);
""")


if __name__ == "__main__":
    unittest.main()
