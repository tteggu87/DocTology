"""HTTP asset contract and model selection behavior for the Studio ONNX dialog."""
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


ROOT = Path(__file__).resolve().parents[1]


class TestOnnxSettingsUI(unittest.TestCase):
    def test_served_modal_and_policy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "wiki").mkdir()
        app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(app.close)
        server = self.enterContext(create_server(app, port=0))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base, timeout=5) as response:
            html = response.read().decode()
            directives = {d.strip() for d in response.headers["Content-Security-Policy"].split(";")}
        self.assertTrue({"style-src 'self'", "script-src 'self'"} <= directives)
        self.assertNotRegex(html.lower(), r"\s(?:style|onclick)\s*=")
        for suffix in ("settings-btn", "settings-dialog", "folder-input", "pick-folder-btn",
                       "scan-folder-btn", "model-list", "save-btn", "reindex-btn", "clear-btn",
                       "passages-input", "passages-status", "passages-help",
                       "reindex-progress-wrap", "reindex-progress", "reindex-progress-meta"):
            self.assertEqual(html.count(f'id="onnx-{suffix}"'), 1)
        self.assertRegex(html, r'<input type="checkbox" id="onnx-passages-input"[^>]*aria-describedby="onnx-passages-help onnx-passages-status"')
        self.assertIn("시간과 저장 공간", html)
        self.assertRegex(html, r'id="onnx-batch-size-input"[^>]*min="1"[^>]*max="128"')
        with urlopen(base + "/api/v2/onnx/reindex/status", timeout=5) as response:
            import json as _json
            progress = _json.loads(response.read().decode())
        self.assertEqual(progress["running"], False)
        self.assertEqual(progress["stage"], "idle")
        with urlopen(base + "/app.js", timeout=5) as response:
            js = response.read().decode()
        for route in ("onnx/config", "onnx/scan-folder", "onnx/reindex", "onnx/reindex/status", "folders/pick"):
            self.assertIn(f'"/api/v2/{route}"', js)
        self.assertNotRegex(js, r"""innerHTML|outerHTML|\.style\b|setAttribute\(\s*["']style["']""")

    def test_selection_and_config_payload(self):
        subprocess.run(["node", "--check", "studio/web/app.js"], cwd=ROOT, check=True)
        result = subprocess.run(["node", "--input-type=module"], input=NODE_CHECK, text=True,
                                cwd=ROOT, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


NODE_CHECK = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
const source = fs.readFileSync("studio/web/app.js", "utf8").split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
const nodes = new Map();
function node() {
  return {
    value: "", defaultValue: "", type: "text", children: [], dataset: {},
    get valueAsNumber() { return Number(this.value); },
    setAttribute() {}, append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
  };
}
function get(id) {
  if (!nodes.has(id)) nodes.set(id, node());
  return nodes.get(id);
}
const app = Function("document", "markdown", "createKnowledgeLoom", "createPipelineDeck", "matchMedia",
  source + `
    showToast = () => {};
    refreshOnnxStatus = async () => {};
    return {formatOnnxSize, selectOnnxModel, readOnnxFields, apiPost, state, renderOnnxConfig,
      updateOnnxControls, reindexOnnx, formatOnnxReindexProgress, choose(value) { pendingPassages = value; }};
  `)(
    {getElementById: get, createElement: node}, {}, () => ({}), () => ({}), () => ({}));
for (const suffix of ["max-seq-input", "batch-size-input", "output-index-input", "pad-token-input"])
  get("onnx-" + suffix).type = "number";
get("onnx-batch-size-input").value = "8";
get("onnx-output-index-input").value = "1";
const model = {
  modelPath: "/models/e5/model.onnx", tokenizerPath: "/models/e5/tokenizer.json",
  suggestedPooling: "attention_mask_mean", suggestedMaxSequenceLength: 512,
  suggestedQueryPrefix: "query: ", suggestedDocumentPrefix: "passage: ", suggestedPadTokenId: 0,
};
app.selectOnnxModel(model);
const payload = app.readOnnxFields();
assert.deepEqual(payload, {
  modelPath: model.modelPath, tokenizerPath: model.tokenizerPath,
  pooling: "attention_mask_mean", maxSequenceLength: 512, batchSize: 8, outputIndex: 1,
  queryPrefix: "query: ", documentPrefix: "passage: ", padTokenId: 0,
});
app.selectOnnxModel({...model, suggestedPooling: "cls", suggestedPadTokenId: null, suggestedQueryPrefix: ""});
assert.equal(app.readOnnxFields().pooling, "cls");
assert.equal(app.readOnnxFields().padTokenId, null);
assert.equal(app.readOnnxFields().queryPrefix, "");
assert.equal(app.formatOnnxSize(568123456), "542 MB");
app.state.workspaceRoot = "/vault";
app.state.token = "session";
globalThis.fetch = async (url, options) => {
  assert.equal(url, "/api/v2/onnx/config");
  assert.equal(options.headers["X-Studio-Token"], "session");
  assert.deepEqual(JSON.parse(options.body), {...payload, expectedRoot: "/vault"});
  return Response.json({});
};
await app.apiPost("/api/v2/onnx/config", payload);

app.renderOnnxConfig({...payload, configured: true, sqliteConfigured: false, status: {}});
app.updateOnnxControls();
assert.match(get("onnx-draft-status").textContent, /자동으로 준비/);
app.renderOnnxConfig({...payload, configured: true, sqliteConfigured: true, status: {state:"empty"}});
assert.match(get("onnx-status-summary").children[0].children[0].textContent, /문서 추가 대기/);
const render = passages => app.renderOnnxConfig({...payload, configured: true, status: {passages}});
const option = get("onnx-passages-input");
const label = get("onnx-passages-status");
render({state: "indexed", windows: 1082});
assert.equal(option.checked, true);
assert.match(label.textContent, /1,082개/);
render({state: "stale"});
assert.equal(option.checked, true);
assert.equal(label.textContent, "갱신 필요");
render({state: "off"});
assert.equal(option.checked, false);
assert.equal(label.textContent, "꺼짐");
app.choose(true);
render({state: "off"});
assert.equal(option.checked, true); // Saving the model must not discard the pending index choice.
assert.equal("passages" in app.readOnnxFields(), false);
app.updateOnnxControls();
assert.equal(get("onnx-reindex-btn").disabled, false);
get("onnx-batch-size-input").value = "7";
app.updateOnnxControls();
assert.equal(get("onnx-reindex-btn").disabled, true);
get("onnx-batch-size-input").value = "8";
const sent = [];
globalThis.fetch = async (url, options) => {
  assert.equal(url, "/api/v2/onnx/reindex");
  sent.push(JSON.parse(options.body));
  return Response.json({status: "ready", vectors: 2, passages: {windows: 7}});
};
await app.reindexOnnx();
assert.match(get("onnx-action-status").textContent, /추가 구간 7개/);
await app.reindexOnnx();
app.choose(false);
await app.reindexOnnx();
assert.deepEqual(sent, [
  {expectedRoot: "/vault", passages: true}, {expectedRoot: "/vault"},
  {expectedRoot: "/vault", passages: false},
]);
assert.equal(app.formatOnnxReindexProgress({running: false}), null);
const prog = app.formatOnnxReindexProgress({
  running: true, stage: "primary", stageIndex: 1, stageTotal: 3,
  label: "기본 위키 벡터 생성 중", completed: 50, total: 200, percent: 25, elapsedMs: 5000,
});
assert.equal(prog.status, "기본 위키 벡터 생성 중 (50 / 200)");
assert.equal(prog.determinate, true);
assert.equal(prog.value, 50);
assert.equal(prog.max, 200);
assert.match(prog.meta, /1\/3 단계 · 25% · 경과 5초 · 남은 약 15초/);
"""
