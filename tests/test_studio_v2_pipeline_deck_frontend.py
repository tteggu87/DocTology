"""Exercise the served Command Deck and replay its live/history protocol in Node."""
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from urllib.request import urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


WEB = Path(__file__).resolve().parents[1] / "studio" / "web"


class PipelineDeckTests(unittest.TestCase):
    def test_served_module_and_csp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
            self.addCleanup(app.close)
            server = create_server(app, port=0)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with urlopen(f"http://127.0.0.1:{server.server_port}/pipeline_deck.js") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get_content_type(), "application/javascript")
                csp = set(part.strip() for part in resp.headers["Content-Security-Policy"].split(";"))
                self.assertTrue({"script-src 'self'", "style-src 'self'"} <= csp)
                module = resp.read().decode()
        app_js = (WEB / "app.js").read_text()
        self.assertIn('from "/pipeline_deck.js"', app_js)
        for script in (app_js, module):
            self.assertNotRegex(script, r"(?:inner|outer)HTML|\.style\s*[.\[]|setAttribute\(\s*[\"']style[\"']")
        self.assertNotRegex((WEB / "index.html").read_text(), re.compile(r"\s(?:style|onclick)\s*=", re.I))

    def test_event_replay_and_navigation(self):
        # Keep the test dependency-free. Mock only the DOM operations the deck uses.
        script = r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
const source = readFileSync(process.argv[2]);
const {createPipelineDeck} = await import("data:text/javascript;base64," + source.toString("base64"));
class Element {
  children = []; attrs = {}; dataset = {}; listeners = {}; textContent = "";
  append(...els) { for (const el of els) { el.remove(); el.parent = this; this.children.push(el); } }
  remove() {
    if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
  replaceChildren(...els) { for (const el of [...this.children]) el.remove(); this.append(...els); }
  insertBefore(el, next) {
    el.remove(); const i = this.children.indexOf(next); assert.ok(i >= 0);
    this.children.splice(i, 0, el); el.parent = this;
  }
  get nextSibling() { return this.parent?.children[this.parent.children.indexOf(this) + 1]; }
  getAttribute(k) { return this.attrs[k]; }
  setAttribute(k,v) { this.attrs[k] = v; }
  addEventListener(k,fn) { this.listeners[k] = fn; }
  click() { this.listeners.click?.({}); }
  focus() { document.activeElement = this; }
  flatten() { return [this, ...this.children.flatMap(el => el.flatten())]; }
}
globalThis.document = {createElement: () => new Element(), createElementNS: () => new Element()};
const host = new Element(), opened = [];
let reviews = 0;
const deck = createPipelineDeck(host, {onSelectPath: path => opened.push(path), onOpenReview: () => reviews++});
const all = () => host.flatten();
const stage = k => all().find(el => el.attrs["data-node"] === k);
const withClass = k => all().find(el => el.className === k);
const snap = () => deck.getSnapshot();
const sourcePath = "raw/slides.pptx.extracted.md", skipped = "raw/old.md";
const units = Array.from({length:6}, (_,i) => ({unitId:"u"+i, sourcePath, headingPath:"Slide "+(i+1)}));
const drafts = units.map((u,i) => ({...u, targetPath:"wiki/topic"+i+".md", workerSlot:i+1, durationMs:1400}));
const send = (type, body) => deck.handleEvent(type, {runId:"run-1", ...body});
const node = (type, name, body = {}) => send("node_"+type, {node:name, ...body});
for (const n of [2,4,6]) {
  deck.setIdlePreview({parallelism:n});
  assert.equal(snap().lanes.length, n);
  for (let i=1; i<=n; i++) {
    const worker = "worker-"+i;
    assert.equal(stage(worker).attrs.role, "button");
    assert.equal(stage(worker).attrs.tabindex, "0");
    for (const [from,to] of [["plan_units",worker],[worker,"reconcile_conflicts"]]) {
      assert.match(all().find(el => el.attrs["data-from"] === from && el.attrs["data-to"] === to).attrs.d, / C/);
    }
  }
}
deck.beginRun({sourcePaths:[sourcePath,skipped], parallelism:6});
assert.equal(snap().columns.queued.length, 2);
node("start","preflight_and_plan");
node("end","preflight_and_plan",{sourceCount:2,skippedSources:[skipped]});
node("start","plan_units");
node("end","plan_units",{unitCount:6,units});
assert.equal(snap().columns.queued.length, 7);
units.forEach((u,i) => send("unit_started",{...u,workerSlot:i+1}));
assert.equal(snap().columns.drafting.length, 6);
assert.ok(snap().lanes.every(l => l.status === "running"));
all().find(el => el.dataset.card === "u0").click();
assert.deepEqual(opened,[sourcePath]);
drafts.forEach(d => send("unit_drafted", d));
assert.equal(snap().columns.review.length,6);
assert.deepEqual(snap().convergence,{arrived:6,total:6});
assert.ok(stage("reconcile_conflicts").flatten().some(e => e.textContent === "6/6 합류"));
node("start","reconcile_conflicts");
node("end","reconcile_conflicts",{targetCount:6,conflictCount:1,conflicts:[{targetPath:drafts[0].targetPath}],durationMs:30});
stage("worker-2").listeners.keydown({key:" ",preventDefault(){}});
assert.equal(snap().selected,"worker-2");
assert.deepEqual(snap().columns.review.map(c => c.id),["u1"]);
assert.equal(withClass("node-inspector-bar").hidden,false);
assert.ok(withClass("deck-telemetry").flatten().some(e => e.textContent.includes("Slide 2")));
withClass("deck-filter").click();
assert.equal(document.activeElement,stage("worker-2"));
assert.equal(snap().columns.review.length,6);
node("start","review_gate");
send("interrupted",{interrupt:{reason:"review_required"}});
stage("review_gate").click();
assert.equal(withClass("deck-review").hidden,false);
withClass("deck-review").click();
assert.ok(reviews);
withClass("deck-filter").click();
node("end","review_gate",{decision:"approve"});
node("start","apply_and_gate");
const paths = drafts.map(d=>d.targetPath);
node("end","apply_and_gate",{writtenTargets:paths,status:"certified",repairAttempts:1});
node("start","refresh_retrieval");
node("end","refresh_retrieval",{retrievalRefresh:{status:"refreshed",pages:6}});
const record = {run_id:"run-1",status:"certified",source_paths:[sourcePath],skipped_sources:[skipped],
  planned_units:units,unit_mappings:drafts.map(({workerSlot,durationMs,...rest})=>rest),
  written_targets:paths,review_decision:"approve",current_node:"refresh_retrieval"};
send("done", {run:{state:record}});
assert.ok(snap().columns.final.every(c => c.status === "certified"));
assert.equal(snap().columns.final.length,6);
assert.equal(snap().columns.queued[0].status,"skipped");
assert.equal(snap().stages.reconcile_conflicts.data.durationMs,30);
assert.equal(snap().lanes[2].processed,1);
all().find(el => el.dataset.card === "u0").click();
assert.equal(opened.at(-1),paths[0]);
deck.applyFinalState({...record,quarantined_targets:[{targetPath:paths[4],unitIds:["u4"],errors:["gate"]}],
  written_targets:paths.filter(p=>p!==paths[4]),unit_mappings:[{...units[4],targetPath:"",status:"omitted"}]});
assert.equal(snap().columns.final[0].id,"u4");
assert.equal(snap().columns.final[0].status,"quarantined");
all().find(el => el.dataset.card === "u4").click();
assert.equal(opened.at(-1),sourcePath);
deck.applyFinalState({run_id:"run-2",source_paths:[],skipped_sources:[skipped],status:"certified",current_node:"preflight_and_plan"});
assert.equal(snap().columns.final.length,0);
assert.equal(snap().stages.apply_and_gate.status,"skipped");
deck.applyFinalState(record);
assert.equal(snap().lanes[2].processed,1);
deck.beginRun({sourcePaths:[sourcePath],parallelism:2});
send("unit_started",{...units[0],workerSlot:2});
send("unit_failed",{...units[0],workerSlot:2,error:"worker offline",durationMs:10});
send("error",{errors:["worker offline"]});
assert.equal(snap().columns.final[0].status,"failed");
assert.equal(snap().lanes[1].status,"failed");
assert.equal(snap().convergence.arrived,0);
deck.applyFinalState({run_id:"older",status:"rejected",current_node:"review_gate",
  source_paths:[sourcePath],planned_units:units,unit_mappings:drafts});
assert.ok(snap().columns.final.every(c=>c.status==="rejected"));
deck.applyFinalState({run_id:"cancelled-test",status:"cancelled",current_node:"preflight_and_plan",
  source_paths:[sourcePath],planned_units:units,unit_mappings:drafts.slice(0,2)});
assert.equal(snap().columns.review.length,2);
assert.equal(snap().columns.final.length,4);
assert.ok(snap().columns.final.every(c=>c.status==="stopped"));
assert.ok(snap().lanes.every(l=>l.status!=="running"));
deck.setIdlePreview({selectedSources:Array.from({length:105}, (_,i)=>"raw/"+i+".md"),parallelism:2});
assert.equal(snap().columns.queued.length,105);
assert.equal(all().filter(e=>e.className==="kanban-card").length,60);
assert.ok(all().some(e=>e.textContent==="+45개 더 있음"));
"""
        result = subprocess.run(["node", "--input-type=module", "-", str(WEB / "pipeline_deck.js")],
                                input=script, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr[-4000:])
