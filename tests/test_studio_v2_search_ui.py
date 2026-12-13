"""Run the Studio search status and answer renderers without a browser dependency."""
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
RENDERERS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
class Element {
  children = [];
  text = "";
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return [this.text, ...this.children.map(n => n.textContent)].join(" ").trim(); }
}
const nodes = new Map();
function get(id) {
  if (!nodes.has(id)) nodes.set(id, new Element());
  return nodes.get(id);
}
const source = fs.readFileSync("studio/web/app.js", "utf8").split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const app = Function("document", "markdown", "createKnowledgeLoom", "createPipelineDeck", "matchMedia",
  source + "\nreturn {state, renderRetrievalStatusBadge, renderDiagnostics, appendUsageBar};")(
    {getElementById: get, createElement: () => new Element()}, {}, () => ({}), () => ({}), () => ({}));
const badge = get("retrieval-badge");
const profile = {id:"ko_lexical", label:"한국어·코드 일치", source:"validated", rerank:true};
const status = {
  searchProfile: profile, inventoryDocs: 400, sqlite: {fts: true, state: "current"},
  onnx: {available:true, modelPath:"C:\\private\\model_O4.onnx", vectors:1900},
};
function render(data) {
  app.state.retrievalStatus = data;
  app.renderRetrievalStatusBadge(data);
  app.renderDiagnostics();
  return get("status-details").textContent;
}
function answer(usage) {
  const node = new Element();
  app.appendUsageBar(node, usage);
  return node.textContent;
}
"""


class TestStudioV2SearchUi(unittest.TestCase):
    def run_js(self, checks):
        result = subprocess.run(["node", "--input-type=module"], input=RENDERERS + checks, text=True,
                                cwd=ROOT, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_readiness_and_paired_validation(self):
        self.run_js(r"""
const named = render({...status, onnx:{...status.onnx, activeProfile:"우리 위키", modelPath:"/home/private/models/onnx/selected.onnx"}});
assert.match(named, /우리 위키 · selected.onnx/);
assert.doesNotMatch(named, /private/);
const validation = {queries:17, limit:5, negativeChecks:4, baselineTop1:0, top1:0.75, baselineRecall:0.875, recall:1, falseVerifications:0};
profile.validation = validation;
const details = render(status);
assert.match(badge.textContent, /한국어·코드 일치 · ONNX\+FTS 준비/);
assert.doesNotMatch(badge.textContent + badge.title, /private|사용/);
assert.match(details, /검증 질문 17개 · 이전 → 적용/);
assert.match(details, /상위 5개 재현율 87.5% → 100%/);
assert.match(details, /첫 결과 적중률 0% → 75%/);
assert.match(details, /오인용 통과 검사 4건 중 0건/);
profile.validation = {...validation, negativeChecks:0};
assert.doesNotMatch(render(status), /오인용 통과/);
assert.match(details, /model_O4.onnx/);
assert.match(details, /저장 벡터 1,900/);
assert.doesNotMatch(render({...status, searchProfile:{...profile, validation:null}}), /%|오인용 통과/);
profile.validation = {...validation, baselineTop1:null, recall:2};
assert.doesNotMatch(render(status), /%|오인용 통과/);
profile.validation = {...validation, queries:0};
assert.doesNotMatch(render(status), /%|오인용 통과/);
const fallback = render({...status, onnx:{model:"/private/new.onnx", available:false, state:"stale"},
  searchProfile:{id:"baseline", label:"Sleek 기본", source:"fallback", reason:"재평가 필요", validation}});
assert.match(fallback, /기본값으로 복귀.*재평가 필요.*갱신 필요/);
assert.doesNotMatch(fallback, /%|오인용 통과/);
assert.match(badge.textContent, /ONNX 점검 필요/);
assert.doesNotMatch(badge.title, /private/);
render(null);
assert.doesNotMatch(badge.title, /new.onnx/);
""")

    def test_usage_is_per_answer_and_not_a_citation_claim(self):
        self.run_js(r"""
render(status);
const merged = {lanes:{fts:2, onnx:0}, candidateSources:{"a.md":["sqlite_literal", "onnx_semantic"]}};
assert.match(answer(merged), /ONNX 후보 사용/);
assert.match(answer({lanes:{onnx:1}}), /ONNX 후보 사용/);
const current = answer({searchProfile:profile.id, searchProfileLabel:profile.label,
  onnxUsed:true, lanes:{fts:2, onnx:0}, readCalls:1});
assert.match(current, /한국어·코드 일치.*ONNX 후보 사용.*본문 읽기 1회.*SQLite·FTS 2건 \(100%\)/);
assert.match(current, /인용 여부나 답변 정확도를 나타내지 않습니다/);
assert.match(answer({onnxUsed:false, lanes:{scan:2}}), /ONNX 후보 미사용/);
assert.doesNotMatch(answer({lanes:{fts:1}}), /ONNX|한국어|본문 읽기/);
assert.equal(answer({}), "");
render(null);
assert.match(answer({onnxUsed:true, searchProfile:profile.id, searchProfileLabel:profile.label}),
  /한국어·코드 일치.*ONNX 후보 사용/);
""")
