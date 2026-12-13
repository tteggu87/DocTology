"""Exercise ONNX profile UI intent and wire payloads without storing user settings."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
const source = fs.readFileSync("studio/web/app.js", "utf8").split("/* ---------- Event Listeners")[0]
  .replace(/^import .*;$/gm, "");
class Control {
  type = "text";
  value = "";
  defaultValue = "";
  children = [];
  dataset = {};
  get valueAsNumber() { return Number(this.value); }
  setAttribute() {}
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
}
globalThis.Option = class { constructor(text, value) { this.text = text; this.value = value; } };
const nodes = new Map();
function get(id) {
  if (!nodes.has(id)) nodes.set(id, new Control());
  return nodes.get(id);
}
const field = key => get("onnx-" + key);
for (const key of ["max-seq-input", "batch-size-input", "output-index-input", "pad-token-input"]) field(key).type = "number";
const app = Function("document", "markdown", "createKnowledgeLoom", "createPipelineDeck", "matchMedia",
  source + `
    showToast = () => {};
    refreshOnnxStatus = async () => {};
    let confirm = false;
    confirmOnnx = async () => confirm;
    return { state, saveOnnxConfig, selectOnnxProfile, updateOnnxControls, selectOnnxModel,
      render(config) { renderOnnxConfig(config); updateOnnxControls(); },
      agree(value) { confirm = value; }, renderRetrievalStatusBadge };
  `)({getElementById: get, createElement: () => new Control()}, {}, () => ({}), () => ({}), () => ({}));
app.state.workspaceRoot = "/work";
app.state.token = "test";
const settings = {modelPath:"C:\\models\\first.onnx", tokenizerPath:"C:\\models\\tokenizer.json",
  maxSequenceLength:512, pooling:"cls", batchSize:4, outputIndex:0, queryPrefix:"", documentPrefix:"", padTokenId:0};
const first = {...settings, name:"기본"};
const second = {...settings, modelPath:"C:\\models\\other.onnx", name:"다른 모델"};
const configured = {...settings, status:{available:true}, profiles:[first,second], disabled:false, activeProfile:first.name, configured:true};
let reply = configured;
const sent = [];
globalThis.fetch = async (url, request) => {
  assert.equal(url, "/api/v2/onnx/config");
  assert.equal(request.headers["X-Studio-Token"], "test");
  sent.push(JSON.parse(request.body));
  return Response.json(reply);
};
"""

class ModelProfilesUiTests(unittest.TestCase):
    def run_js(self, statements):
        result = subprocess.run(["node", "--input-type=module"], input=HARNESS + statements,
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_named_save_and_save_only_keep_the_workspace_guard(self):
        self.run_js(r"""
app.render(configured);
assert.equal(field("profiles").hidden, false);
assert.equal(field("save-only-btn").disabled, true);
field("profile-name").value = "  보조  ";
app.updateOnnxControls();
assert.equal(field("save-only-btn").disabled, false);
assert.equal(field("reindex-btn").disabled, true);
assert.match(field("draft-status").textContent, /적용되지/);
reply = {...configured,profiles:[first, second, {...settings, name:"보조"}]};
await app.saveOnnxConfig(false, true);
assert.deepEqual(sent.pop(), {...settings, expectedRoot:"/work", profileName:"보조", saveOnly:true});
assert.equal(field("profile-select").value, "보조");
assert.equal(field("profile-name").value, first.name);
field("profile-name").value = "신규";
await app.saveOnnxConfig(false);
assert.deepEqual(sent.pop(), {...settings, expectedRoot:"/work", profileName:"신규"});
field("profile-name").value = "A".repeat(65);
await assert.rejects(() => app.saveOnnxConfig(false), /64/);
field("profile-name").value = first.name.normalize("NFD");
await app.saveOnnxConfig(false); // declined overwrite, including equivalent Unicode spelling
assert.equal(sent.length, 0);
""")

    def test_switch_stale_disable_delete_and_clear_are_distinct(self):
        self.run_js(r"""
app.render(configured);
field("profile-select").value = second.name;
reply = {...configured,...second,activeProfile:second.name,status:{available:false,state:"stale"}};
await app.selectOnnxProfile("activate");
assert.deepEqual(sent.pop(), {activateProfile:second.name, expectedRoot:"/work"});
assert.match(field("action-status").textContent, /재임베딩/);
assert.equal(field("model-path").value, second.modelPath);
reply = {...reply,disabled:true,status:{available:false,state:"disabled"}};
await app.selectOnnxProfile("toggle");
app.updateOnnxControls();
assert.deepEqual(sent.pop(), {disabled:true, expectedRoot:"/work"});
assert.equal(field("reindex-btn").disabled, true);
assert.equal(field("toggle-btn").textContent, "임베딩 켜기");
app.renderRetrievalStatusBadge({onnx:reply.status,sqlite:{fts:true},vectorCoverage:{state:"off"}});
assert.match(get("retrieval-badge").textContent, /임베딩 꺼짐/);
await app.selectOnnxProfile("delete");
assert.equal(sent.length, 0);
app.agree(true);
await app.selectOnnxProfile("delete");
assert.deepEqual(sent.pop(), {deleteProfile:second.name, expectedRoot:"/work"});
await app.saveOnnxConfig(true);
assert.deepEqual(sent.pop(), {clear:true, expectedRoot:"/work"});
""")

    def test_legacy_servers_hide_presets_and_accept_direct_settings(self):
        self.run_js(r"""
reply = {...settings,status:{available:true},configured:true};
app.render(reply);
assert.equal(field("profiles").hidden, true);
assert.equal(field("profile-editor").hidden, true);
await app.saveOnnxConfig(false);
assert.deepEqual(sent.pop(), {...settings, expectedRoot:"/work"});
""")
