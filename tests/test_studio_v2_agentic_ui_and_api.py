"""W3-Part1 store and browser contracts for agentic chat."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

from studio.core.store import StudioStore, _usage_summary
from tests.test_studio_v2_chat_dag_trace import TRACE_DOM_SETUP


ROOT = Path(__file__).resolve().parents[1]


class AgenticChatStoreTests(unittest.TestCase):
    def test_usage_summary_whitelists_bounded_display_fields(self):
        private = "private document body or execution target"
        tool = {"tool": "grep_literal", "summary": "s" * 120, "hits": 3, "durationMs": 8, "body": private}
        slot = {"label": "l" * 45, "status": "open", "excerpt": private}
        drilldown = {
            "id": "i" * 40, "kind": "identifier", "label": "d" * 90, "query": private,
            "target": {"path": private},
        }
        usage = {
            "runId": "  " + "r" * 70 + "  ",
            "lane": "investigate",
            "toolsUsed": [None, {**tool, "tool": private}, {**tool, "summary": [private]},
                          {**tool, "hits": True}, {**tool, "hits": -1}, {**tool, "durationMs": 2**53}]
                         + [tool] * 14,
            "notebook": {"slots": [False, {**slot, "status": private}] + [slot] * 5,
                         "cluesCount": 2, "conflictsCount": True, "clues": [private]},
            "mapReduce": {"totalMatched": 30, "selectedDocs": 22, "batches": 6, "docsProcessed": 18,
                          "failedBatches": -1, "mode": "briefing", "notes": private},
            "drillDowns": [{**drilldown, "kind": private}, {**drilldown, "id": 1}] + [drilldown] * 5,
            "timings": {
                "nodes": {"execute_tools": 8, "clarify_scope": 0, "map_reduce": 90, private: 9},
                "channels": {"ppr": {"durationMs": 14, "hits": 2, "target": private}},
            },
            "body": private,
        }
        expected = {
            "runId": "r" * 64,
            "lane": "investigate",
            "toolsUsed": [{"tool": "grep_literal", "summary": "s" * 100, "hits": 3, "durationMs": 8}] * 12,
            "notebook": {"slots": [{"label": "l" * 40, "status": "open"}] * 4, "cluesCount": 2},
            "mapReduce": {"totalMatched": 30, "selectedDocs": 22, "batches": 6, "docsProcessed": 18,
                          "mode": "briefing"},
            "drillDowns": [{"id": "i" * 32, "kind": "identifier", "label": "d" * 80}] * 3,
            "timings": {"nodes": {"execute_tools": 8, "clarify_scope": 0, "map_reduce": 90},
                        "channels": {"ppr": {"durationMs": 14, "hits": 2}}},
        }
        self.assertEqual(_usage_summary(usage), expected)
        self.assertEqual(_usage_summary({
            "runId": [private], "lane": private, "toolsUsed": private, "notebook": private,
            "mapReduce": private, "drillDowns": private,
        }), {})
        self.assertEqual(_usage_summary({"mapReduce": {"mode": private, "failedBatches": 0}}),
                         {"mapReduce": {"failedBatches": 0}})

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "studio.sqlite"
            store = StudioStore(db_path)
            try:
                store.append_turn_atomic(
                    workspace_root="/vault", conversation_id="conv", user_content="question",
                    assistant_content="answer", receipts=[], warnings=[],
                    run_record={"run_id": "run", "read_receipts": [], "retrieval_usage": usage,
                                "drillDownOptions": [drilldown]},
                )
            finally:
                store.close()
            reopened = StudioStore(db_path)
            try:
                self.assertEqual(reopened.get_conversation("conv")["messages"][1]["retrievalUsage"], expected)
                self.assertEqual(reopened.get_graph_run("run")["state"]["drillDownOptions"], [drilldown])
            finally:
                reopened.close()

    def test_claim_and_cancel_interrupted_runs_in_the_matching_scope(self):
        store = StudioStore()
        self.addCleanup(store.close)
        scope = {"workspace_root": "/vault", "conversation_id": "conv"}

        def save(run_id, *, root="/vault", conversation_id="conv", graph_id="wiki_chat", status="interrupted"):
            return store.save_graph_run(run_id=run_id, graph_id=graph_id, conversation_id=conversation_id,
                                        status=status, state_record={"workspace_root": root, "run_id": run_id})

        store.create_conversation("/vault", conversation_id="conv")
        first = save("claim")
        save("abandoned-a")
        save("abandoned-b")
        save("other-graph", graph_id="wiki_ingest")
        save("other-root", root="/different")
        save("other-conversation", conversation_id="different")
        save("completed", status="completed")

        for run_id in ("other-graph", "other-root", "other-conversation", "completed", "missing"):
            with self.subTest(run_id=run_id):
                self.assertIsNone(store.claim_interrupted_chat_run(run_id, **scope))
        claimed = store.claim_interrupted_chat_run("claim", **scope)
        self.assertEqual(claimed["status"], "resuming")
        self.assertEqual(claimed["createdAt"], first["createdAt"])
        self.assertEqual(claimed["state"], first["state"])
        self.assertEqual(store.get_graph_run("claim"), claimed)
        self.assertIsNone(store.claim_interrupted_chat_run("claim", **scope))

        self.assertEqual(store.cancel_interrupted_chat_runs(**scope), 3)
        self.assertEqual(store.cancel_interrupted_chat_runs(**scope), 0)
        for run_id in ("abandoned-a", "abandoned-b"):
            self.assertEqual(store.get_graph_run(run_id)["status"], "cancelled")
            self.assertIsNone(store.claim_interrupted_chat_run(run_id, **scope))
        for run_id in ("other-graph", "other-root", "other-conversation"):
            self.assertEqual(store.get_graph_run(run_id)["status"], "interrupted")
        self.assertEqual(store.get_graph_run("claim")["status"], "cancelled")
        self.assertEqual(store.get_graph_run("completed")["status"], "completed")

    def test_missing_or_foreign_conversation_blocks_legacy_resume_and_drill_down(self):
        from studio.core.llm import CallableLLMClient
        from studio.core.retrieval import UnifiedRetrieval
        from studio.graphs.chat_graph import DrillDownConflict, WikiChatGraph

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = StudioStore()
        self.addCleanup(store.close)
        graph = WikiChatGraph(UnifiedRetrieval(root), CallableLLMClient(lambda _: ""), store=store)
        option = {"id": "dd_1", "kind": "identifier", "query": "ECO-2041", "target": "ECO-2041"}
        scope = {"workspace_root": str(root), "conversation_id": "missing"}
        store.save_graph_run(
            run_id="legacy-prior", graph_id="wiki_chat", status="completed", conversation_id="missing",
            state_record={"workspace_root": str(root), "drillDownOptions": [option]},
        )
        store.save_graph_run(
            run_id="legacy-pending", graph_id="wiki_chat", status="interrupted", conversation_id="missing",
            state_record={"workspace_root": str(root), "interrupt": {"options": [{"id": "all_capped"}]}},
        )
        for workspace in (None, str(root / "foreign")):
            if workspace:
                store.create_conversation(workspace, conversation_id="missing")
            with self.assertRaises(DrillDownConflict):
                graph.validate_drill_down("legacy-prior", "missing", "dd_1")
            self.assertIsNone(store.claim_interrupted_chat_run("legacy-pending", **scope, option_id="all_capped"))
            self.assertEqual(store.get_graph_run("legacy-pending")["status"], "interrupted")

    def test_concurrent_claims_across_sqlite_connections_have_one_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "studio.sqlite"
            stores = [StudioStore(db_path), StudioStore(db_path)]
            try:
                stores[0].save_graph_run(
                    run_id="run", graph_id="wiki_chat", conversation_id="conv",
                    status="interrupted", state_record={"workspace_root": "/vault"},
                )
                ready = threading.Barrier(len(stores), timeout=5)

                def claim(store):
                    ready.wait()
                    return store.claim_interrupted_chat_run(
                        "run", workspace_root="/vault", conversation_id="conv",
                    )

                with ThreadPoolExecutor(max_workers=len(stores)) as executor:
                    successes = [run for run in executor.map(claim, stores) if run]
                self.assertEqual(len(successes), 1)
                self.assertEqual(successes[0]["status"], "resuming")
            finally:
                for store in stores:
                    store.close()


AGENTIC_DOM_TEST = r"""
const requestLog = [];
const responses = [];
const toasts = [];
const selector = element("select");
selector.value = "deep";
byId.set("chat-search-mode-select", selector);
state.token = "test-token";

globalThis.fetch = async (url, options) => {
  requestLog.push({ url, method: options.method, headers: options.headers, body: JSON.parse(options.body) });
  assert.ok(responses.length, `unexpected request to ${url}`);
  const result = responses.shift();
  if (result instanceof Error) throw result;
  return result;
};

const receipt = { path: "wiki/concepts/source.md" };
const readPaths = [receipt.path, "wiki/map-only.md", "wiki/drill-only.md"];
const tool = { tool: "grep_literal", summary: '<img src=x onerror="fail()">', hits: 3, durationMs: 8 };
const notebook = { round: 2, slots: [{ label: "원인", status: "covered" }, { label: "일정", status: "open" }],
  cluesCount: 2, conflictsCount: 1 };
const usage = {
  runId: "run-scope",
  timings: {
    nodes: { plan_followup: 6, execute_tools: 8, clarify_scope: 1, map_reduce: 25 },
    channels: { ppr: { hits: 5, durationMs: 4 } },
  },
  toolsUsed: [tool],
  notebook,
  mapReduce: { totalMatched: 40, selectedDocs: 24, batches: 6, docsProcessed: 22, failedBatches: 1 },
  drillDowns: [
    { id: "first", label: "ECO-2041", kind: "identifier" },
    { id: "second", label: "미열람 자료", kind: "unread_doc" },
    { id: "third", label: "구간", kind: "truncated_section" },
    { id: "fourth", label: "제외", kind: "expand_scope" },
  ],
};

const controller = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, fn, cls) => {
    const button = element("button", label, cls);
    button.addEventListener("click", fn);
    return button;
  },
  copyButton: label => element("button", label),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => ({
    id: "conv-scope", messages: [{
      role: "assistant", content: "집계 답변", receipts: [receipt],
      readPaths, retrievalUsage: usage,
    }],
  }),
  readEvents: response => response.body,
  showToast: (...args) => toasts.push(args),
  reportError: error => assert.fail(error),
  openDocument: () => {},
  citationRow: () => element("div", "출처", "test-citations"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: text => text,
  appendUsageBar: () => {},
  renderGraphPanel: () => {},
  renderReceiptsInspector: () => {},
  updatePromoteButtonVisibility: () => {},
  refreshConversations: async () => {},
  switchTab: () => {},
  destroyMiniLooms: () => {},
  restoreMiniCards: () => {},
  chatLoomCards: new Map(),
  nearChatBottom: () => false,
  reducedMotion: () => true,
});

const event = (eventType, payload) => ({ eventType, payload });
const stream = async function* (...events) { yield* events; };
const chat = byId.get("chat-messages");
const bubble = () => chat.querySelectorAll(".msg-assistant").at(-1);
const trace = () => bubble().querySelector(".chat-dag-trace");
const nodes = () => trace().querySelectorAll(".chat-dag-node").map(el => el.dataset.node);
const click = button => button.listeners.get("click")[0]();
const fast = ["classify_query", "hybrid_retrieve", "read_and_expand", "synthesize_answer", "verify_citations"];
const expanded = [...fast.slice(0, 3), "plan_followup", "execute_tools", "clarify_scope", "map_reduce", ...fast.slice(3)];
const scope = {
  runId: "run-scope", conversationId: "conv-scope", kind: "scope_clarify", totalMatched: 40,
  options: [{ id: "recent_7d", label: "최근 7일", count: 18 }, { id: "cancel", label: "취소" }],
};
let initialBubble, initialTrace, choosing;
responses.push({ ok: true, body: (async function* () {
  assert.deepEqual(nodes(), fast);
  initialBubble = bubble();
  initialTrace = trace();
  yield event("tool_call", { tool: "hybrid_retrieve", channels: usage.timings.channels });
  assert.match(trace().querySelector(".chat-dag-channels").textContent, /이분 그래프 PPR5건4ms/);
  yield event("node_end", { node: "plan_followup", durationMs: 6 });
  yield event("tool_call", { ...tool, tool: "unknown" });
  yield event("tool_call", tool);
  const tools = trace().querySelector(".chat-dag-tools");
  assert.equal(tools.children.length, 1);
  assert.ok(tools.textContent.includes(tool.summary));
  assert.match(tools.textContent, /정밀 검색.*3건 · 8ms/);
  assert.equal(tools.querySelector("img"), null);
  for (const [name, label] of [
    ["filter_meta", "메타 필터"], ["peek_outline", "목차 스캔"],
    ["read_lines", "구간 열람"], ["traverse_links", "링크 추적"],
  ]) {
    yield event("tool_call", { ...tool, tool: name });
    assert.ok(tools.lastElementChild.textContent.startsWith(label));
  }
  yield event("notebook_update", { slots: [{ label: "이전", status: "open" }] });
  yield event("notebook_update", notebook);
  assert.equal(trace().querySelector(".chat-dag-notebook").textContent, "☑ 원인☐ 일정단서 2건⚠ 시점·수치 충돌 1건");
  yield event("interrupted", scope);
  assert.equal(state.activeConversationId, "conv-scope");
  assert.equal(trace().dataset.state, "interrupted");
  assert.deepEqual(nodes(), expanded.filter(node => node !== "map_reduce"));
  const card = bubble().querySelector(".chat-interrupt-card");
  assert.match(card.textContent, /40건.*최근 7일 \(18건\)/);
  const [recent, cancel] = card.querySelectorAll("button");
  choosing = click(recent);
  assert.ok(recent.disabled && cancel.disabled);
  await click(cancel);
  assert.equal(requestLog.length, 1, "resume waits for the original stream to release");
})() });

responses.push({ ok: true, body: (async function* () {
  assert.equal(bubble(), initialBubble);
  assert.equal(trace(), initialTrace);
  assert.equal(trace().dataset.state, "running");
  yield event("map_progress", { runId: scope.runId, completed: 3, total: 6, docsProcessed: 18 });
  const map = trace().querySelector(".chat-dag-mapreduce");
  const bar = map.querySelector("progress");
  assert.ok(bar.classList.contains("chat-dag-progress"));
  assert.equal(bar.attributes.value, "3");
  assert.equal(bar.attributes.max, "6");
  assert.match(map.textContent, /병렬 분석 3\/6 배치 · 18건/);
  assert.deepEqual(nodes(), expanded);
  yield event("tool_call", { tool: "read_document", path: receipt.path });
  yield event("token", { text: "집계 답변" });
  yield event("done", { conversationId: scope.conversationId, verifiedCitations: [receipt], retrievalUsage: usage,
    readPaths: [...readPaths, receipt.path] });
})() });

await controller.sendChatMessage("질문");
await choosing;
assert.deepEqual(toasts, []);
assert.deepEqual(requestLog.map(entry => entry.url), ["/api/v2/chat/stream", "/api/v2/chat/resume"]);
assert.equal(requestLog[0].body.allowInterrupt, true);
assert.equal(requestLog[0].body.searchMode, "deep");
assert.equal(requestLog[1].method, "POST");
assert.deepEqual(requestLog[1].headers, { "Content-Type": "application/json", "X-Studio-Token": state.token });
assert.deepEqual(requestLog[1].body, {
  runId: scope.runId, conversationId: scope.conversationId, optionId: "recent_7d", expectedRoot: state.workspaceRoot,
});
assert.equal(chat.querySelectorAll(".msg-assistant").length, 1);
assert.equal(trace(), initialTrace);
assert.equal(trace().dataset.state, "done");
const shownPaths = () => trace().querySelectorAll(".read-path").map(button => button.textContent);
assert.deepEqual(shownPaths(), readPaths);
assert.equal(bubble().querySelector(".msg-body").textContent, "집계 답변");
assert.equal(bubble().querySelector(".chat-interrupt-card"), null);
assert.equal(state.activeAbort, null);

function checkDrillDowns() {
  const row = bubble().querySelector(".chat-drilldown-row");
  assert.ok(bubble().children.indexOf(row) > bubble().children.indexOf(bubble().querySelector(".test-citations")));
  const chips = row.querySelectorAll(".drilldown-chip");
  assert.deepEqual(chips.map(chip => chip.textContent), ["+ ECO-2041", "+ 미열람 자료", "+ 구간"]);
  return chips;
}
async function checkFollowup(chip, id, query) {
  responses.push({ ok: true, body: stream(event("done", { conversationId: scope.conversationId })) });
  await click(chip);
  const { url, body } = requestLog.at(-1);
  assert.equal(url, "/api/v2/chat/stream");
  assert.equal(body.query, query);
  assert.equal(body.continueFromRunId, scope.runId);
  assert.equal(body.drillDownId, id);
  assert.equal(body.searchMode, "auto");
  assert.equal(body.conversationId, scope.conversationId);
  assert.equal(body.allowInterrupt, true);
}
await checkFollowup(checkDrillDowns()[0], "first", "ECO-2041");

state.conversations = [{ id: scope.conversationId, title: "대화", messageCount: 2 }];
await controller.loadConversation(scope.conversationId);
assert.deepEqual(shownPaths(), readPaths);
assert.deepEqual(nodes(), expanded);
assert.equal(trace().querySelector(".chat-dag-tools").children.length, 1);
assert.match(trace().querySelector(".chat-dag-tools").textContent, /정밀 검색.*3건 · 8ms/);
assert.match(trace().querySelector(".chat-dag-notebook").textContent, /☑ 원인☐ 일정단서 2건⚠ 시점·수치 충돌 1건/);
assert.match(trace().querySelector(".chat-dag-mapreduce").textContent, /병렬 분석 6\/6 배치 · 22건 · 실패 1배치/);
assert.equal(trace().querySelector("progress").attributes.max, "6");
assert.equal(trace().querySelector("progress").attributes.value, "6");
assert.match(trace().querySelector(".chat-dag-channels").textContent, /이분 그래프 PPR/);
await checkFollowup(checkDrillDowns()[1], "second", "미열람 자료");

responses.push({ ok: true, body: stream(event("interrupted", { ...scope, runId: "run-cancel" })) });
await controller.sendChatMessage("취소할 질문");
const cancelCard = bubble().querySelector(".chat-interrupt-card");
const cancelTrace = trace();
assert.equal(cancelTrace.dataset.state, "interrupted");
assert.equal(state.activeAbort, null);
responses.push({ ok: true, body: null });
await click(cancelCard.querySelectorAll("button")[1]);
assert.equal(requestLog.at(-1).url, "/api/v2/chat/resume");
assert.deepEqual(requestLog.at(-1).body, {
  runId: "run-cancel", conversationId: scope.conversationId, optionId: "cancel", expectedRoot: state.workspaceRoot,
});
assert.equal(cancelCard.dataset.state, "cancelled");
assert.match(cancelCard.textContent, /분석을 취소했습니다/);
assert.equal(cancelTrace.dataset.state, "cancelled");
assert.equal(state.activeAbort, null);
assert.deepEqual(toasts, []);
responses.push({ ok: true, body: stream(event("interrupted", { ...scope, runId: "run-retry" })) });
await controller.sendChatMessage("다시 시도");
const retryCard = bubble().querySelector(".chat-interrupt-card");
const buttons = retryCard.querySelectorAll("button");
for (const failure of [new TypeError("network error"), { ok: false, status: 503, json: async () => ({}) },
                       { ok: true, body: (async function* () { throw new TypeError("stream lost"); })() }]) {
  responses.push(failure);
  await click(buttons[0]);
  assert.equal(retryCard.dataset.state, "interrupted");
  assert.equal(trace().dataset.state, "interrupted");
  assert.ok(!retryCard.hidden && buttons.every(button => !button.disabled));
}
responses.push({ ok: true, body: stream(event("done", { readPaths })) });
await click(buttons[0]);
assert.equal(bubble().querySelector(".chat-interrupt-card"), null);
assert.deepEqual(shownPaths(), readPaths);

for (const status of [404, 409]) {
  responses.push({ ok: true, body: stream(event("interrupted", scope)) });
  await controller.sendChatMessage("만료된 분석");
  const expiredCard = bubble().querySelector(".chat-interrupt-card");
  responses.push({ ok: false, status, json: async () => ({}) });
  await click(expiredCard.querySelectorAll("button")[0]);
  assert.equal(expiredCard.dataset.state, "expired");
  assert.match(expiredCard.textContent, /만료되었거나 이미 처리/);
  assert.ok(expiredCard.querySelectorAll("button").every(button => button.disabled));
}
assert.equal(responses.length, 0);
"""


class AgenticChatFrontendTests(unittest.TestCase):
    def test_live_and_saved_agentic_dom_with_resume_cancel_and_drilldowns(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [node, "--input-type=module"], input=TRACE_DOM_SETUP + AGENTIC_DOM_TEST,
            cwd=ROOT, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_studio_web_has_no_inline_dom_sinks_or_event_handlers(self):
        for path in sorted((ROOT / "studio/web").iterdir()):
            with self.subTest(path=path.name):
                self.assertNotRegex(
                    path.read_text(encoding="utf-8"),
                    r"""innerHTML|outerHTML|\.style\s*\.|setAttribute\(\s*['"](?:style|on\w+)['"]"""
                    r"""|<[^>]+\s(?:style|on\w+)\s*=""",
                )


class AgenticChatHttpTests(unittest.TestCase):
    def setUp(self):
        from tests.test_studio_v2_agentic_lanes import RecordingModel, write_bulk_documents

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        write_bulk_documents(self.root, 18)
        self.model = RecordingModel()

    def live_server(self):
        from contextlib import contextmanager

        from studio.api.server import StudioServerApp, create_server

        @contextmanager
        def running():
            app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=self.model)
            server = create_server(app, port=0)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield app, server.server_port
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                app.close()

        return running()

    def post(self, server, route, payload):
        from http.client import HTTPConnection
        import json

        app, port = server
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", route if route.startswith("/") else "/api/v2/chat/" + route, json.dumps({
                "expectedRoot": str(self.root), **payload,
            }), {"Content-Type": "application/json", "X-Studio-Token": app.token})
            response = conn.getresponse()
            body = response.read().decode()
            if response.getheader("Content-Type").startswith("text/event-stream"):
                events = []
                for frame in body.strip().split("\n\n"):
                    name, data = frame.splitlines()
                    events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
                return response.status, events
            return response.status, json.loads(body)
        finally:
            conn.close()

    def pause(self, server, conversation_id, *, first_turn=True):
        status, events = self.post(server, "stream", {
            "query": "전체 요약", "conversationId": conversation_id, "allowInterrupt": True,
        })
        self.assertEqual(status, 200)
        pauses = [data for name, data in events if name == "interrupted"]
        self.assertEqual(len(pauses), 1)
        self.assertEqual(events[-1][0], "interrupted")
        self.assertNotIn("done", [name for name, _ in events])
        pause = pauses[0]
        run = server[0].store.get_graph_run(pause["runId"])
        self.assertEqual(run["status"], "interrupted")
        self.assertEqual(run["state"]["interrupt"], pause)
        if first_turn:
            self.assertIsNone(server[0].store.get_conversation(conversation_id))
        return {"runId": pause["runId"], "conversationId": conversation_id, "optionId": "recent_7d"}

    def test_pause_restart_resume_and_server_owned_drill_down_round_trip(self):
        with self.live_server() as server:
            resume = self.pause(server, "persisted")
        with self.live_server() as server:
            app = server[0]
            status, events = self.post(server, "resume", resume)
            self.assertEqual(status, 200)
            self.assertIn("map_progress", [name for name, _ in events])
            self.assertEqual(events[-1][0], "done")
            done = events[-1][1]
            self.assertEqual(done["runId"], resume["runId"])
            usage = done["retrievalUsage"]
            self.assertEqual(usage["lane"], "map_reduce")
            self.assertEqual(usage["mapReduce"]["selectedDocs"], 7)
            messages = app.store.get_conversation("persisted")["messages"]
            self.assertEqual(len(messages), 2)
            self.assertEqual(done["readPaths"], messages[1]["readPaths"])
            self.assertEqual(len(done["readPaths"]), 7)
            self.assertEqual(app.store.get_graph_run(resume["runId"])["status"], "completed")
            self.assertEqual(self.post(server, "resume", resume)[0], 409)
            drill, *_ = usage["drillDowns"]
            self.assertEqual(set(drill), {"id", "kind", "label"})
            request = {
                "query": "Untrusted client drill query", "conversationId": "persisted",
                "continueFromRunId": done["runId"], "drillDownId": drill["id"],
            }
            self.assertEqual(self.post(server, "stream", {**request, "drillDownId": "unknown"})[0], 400)
            self.assertEqual(self.post(server, "stream", {**request, "conversationId": "other"})[0], 409)
            status, events = self.post(server, "stream", request)
            self.assertEqual(status, 200)
            self.assertEqual(events[-1][0], "done")
            followup = events[-1][1]
            self.assertEqual(followup["retrievalUsage"]["lane"], "drill_down")
            record = app.store.get_graph_run(followup["runId"])["state"]
            self.assertEqual(record["query"], "ECO-2041")
            self.assertTrue(record["read_receipts"])
            messages = app.store.get_conversation("persisted")["messages"]
            self.assertEqual(len(messages), 4)
            self.assertEqual(followup["readPaths"], messages[3]["readPaths"])
            self.assertEqual(followup["readPaths"], list(dict.fromkeys(r["path"] for r in record["read_receipts"])))
            self.assertEqual(messages[1]["retrievalUsage"]["drillDowns"], usage["drillDowns"])
        with self.live_server() as server:
            self.assertEqual(len(server[0].store.get_conversation("persisted")["messages"]), 4)

    def test_bad_requests_invalid_option_cancel_and_abandoned_run(self):
        with self.live_server() as server:
            app = server[0]
            for fields in (
                {"allowInterrupt": "true"}, {"continueFromRunId": "prior"}, {"drillDownId": "dd_1"},
                {"continueFromRunId": 1, "drillDownId": "dd_1"}, {"allowInterrupt": None},
            ):
                self.assertEqual(self.post(server, "stream", {"query": "Capacitor", **fields})[0], 400)
            resume = self.pause(server, "cancelled")
            self.assertEqual(self.post(server, "resume", {**resume, "after": "2026-01-01"})[0], 400)
            self.assertEqual(self.post(server, "resume", {**resume, "optionId": "invented"})[0], 400)
            self.assertEqual(self.post(server, "resume", {**resume, "conversationId": "wrong"})[0], 409)
            self.assertEqual(self.post(server, "resume", {**resume, "runId": "missing"})[0], 404)
            self.assertEqual(self.post(server, "resume", {**resume, "expectedRoot": "/different"})[0], 409)
            self.assertEqual(app.store.get_graph_run(resume["runId"])["status"], "interrupted")
            status, result = self.post(server, "resume", {**resume, "optionId": "cancel"})
            self.assertEqual(status, 200)
            self.assertEqual(result, {"runId": resume["runId"], "conversationId": "cancelled", "status": "cancelled"})
            self.assertIsNone(app.store.get_conversation("cancelled"))
            self.assertEqual(app.store.get_graph_run(resume["runId"])["status"], "cancelled")
            abandoned = self.pause(server, "abandoned")
            status, events = self.post(server, "stream", {"query": "Capacitor", "conversationId": "abandoned"})
            self.assertEqual(status, 200)
            self.assertEqual(events[-1][0], "done")
            self.assertEqual(app.store.get_graph_run(abandoned["runId"])["status"], "cancelled")
            self.assertEqual(self.post(server, "resume", abandoned)[0], 409)

    def test_orphaned_resume_recovers_on_restart_and_invalid_option_never_mutates_claim(self):
        with self.live_server() as server:
            app = server[0]
            self.assertEqual(self.post(server, "stream", {"query": "Capacitor", "conversationId": "existing"})[0], 200)
            existing = self.pause(server, "existing", first_turn=False)
            missing = self.pause(server, "missing")
            for pending in (existing, missing):
                app.store.claim_interrupted_chat_run(
                    pending["runId"], workspace_root=str(self.root), conversation_id=pending["conversationId"],
                    option_id=pending["optionId"],
                )
                self.assertEqual(app.store.get_graph_run(pending["runId"])["status"], "resuming")
            # Advance the durable graph while leaving SQLite in resuming, as
            # when a process exits after graph work but before committing chat history.
            graph = app.registry.get("wiki_chat").runner_factory()
            _, advanced = list(graph.resume_stream(existing["runId"], option_id="recent_7d"))[-1]
            self.assertEqual(len(advanced.candidate_paths), 7)
            self.assertEqual(app.store.get_graph_run(existing["runId"])["status"], "resuming")
        with self.live_server() as server:
            app = server[0]
            before = app.store.get_graph_run(existing["runId"])
            self.assertEqual(before["status"], "interrupted")
            self.assertEqual(app.store.get_graph_run(missing["runId"])["status"], "cancelled")
            self.assertEqual(self.post(server, "resume", {**existing, "optionId": "unlisted"}), (
                400, {"error": "Invalid resume option"},
            ))
            self.assertEqual(app.store.get_graph_run(existing["runId"]), before)
            self.assertEqual(self.post(server, "resume", missing)[0], 409)
            _, events = self.post(server, "resume", {**existing, "optionId": "all_capped"})
            self.assertEqual(events[-1][0], "done")
            self.assertEqual(len(events[-1][1]["readPaths"]), 18)

    def test_delete_invalidates_runs_and_checkpoints_even_for_first_turn(self):
        with self.live_server() as server:
            app = server[0]
            completed = self.post(server, "stream", {
                "query": "전체 요약", "conversationId": "delete",
            })[1][-1][1]
            drill = completed["retrievalUsage"]["drillDowns"][0]["id"]
            interrupted = self.pause(server, "delete", first_turn=False)
            first_turn = self.pause(server, "delete-first")
            for conversation, run_ids in (
                ("delete", [completed["runId"], interrupted["runId"]]),
                ("delete-first", [first_turn["runId"]]),
            ):
                configs = [{"configurable": {"thread_id": run_id}} for run_id in run_ids]
                self.assertTrue(all(app.checkpointer.get_tuple(config) is not None for config in configs))
                self.assertEqual(self.post(server, f"/api/v2/conversations/{conversation}/delete", {})[0], 200)
                self.assertTrue(all(app.checkpointer.get_tuple(config) is None for config in configs))
                for run_id in run_ids:
                    self.assertEqual(app.store.get_graph_run(run_id)["status"], "cancelled")
                self.assertIsNone(app.store.get_conversation(conversation))
            for run in (interrupted, first_turn):
                self.assertEqual(self.post(server, "resume", run)[0], 409)
            self.assertEqual(self.post(server, "stream", {
                "query": "drill", "conversationId": "delete",
                "continueFromRunId": completed["runId"], "drillDownId": drill,
            })[0], 409)
            self.assertIsNone(app.store.get_conversation("delete"))
            self.assertIsNone(app.store.get_conversation("delete-first"))

    def test_deleted_during_resume_never_appends_or_reactivates(self):
        from unittest.mock import patch

        started, release = threading.Event(), threading.Event()
        complete = self.model.complete

        def held_complete(request):
            started.set()
            if not release.wait(4):
                raise RuntimeError("Test timed out waiting to release map workers")
            return complete(request)

        with self.live_server() as server, patch.object(self.model, "complete", side_effect=held_complete):
            resume = self.pause(server, "deleted-during-resume")
            app = server[0]
            with ThreadPoolExecutor() as pool:
                pending = pool.submit(self.post, server, "resume", resume)
                try:
                    self.assertTrue(started.wait(3))
                    self.assertTrue(app.store.delete_conversation(resume["conversationId"]))
                finally:
                    release.set()
                _, events = pending.result(timeout=5)
            self.assertEqual(events[-1][0], "error")
            self.assertNotIn("done", [name for name, _ in events])
            self.assertIsNone(app.store.get_conversation(resume["conversationId"]))
            self.assertEqual(app.store.get_graph_run(resume["runId"])["status"], "cancelled")

    def test_resume_claim_rejects_concurrent_resume(self):
        from unittest.mock import patch

        started, release = threading.Event(), threading.Event()
        complete = self.model.complete

        def held_complete(request):
            started.set()
            if not release.wait(4):
                raise RuntimeError("Test timed out waiting to release map workers")
            return complete(request)

        with self.live_server() as server, patch.object(self.model, "complete", side_effect=held_complete):
            resume = self.pause(server, "concurrent")
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.post, server, "resume", resume)
                try:
                    self.assertTrue(started.wait(3))
                    self.assertEqual(server[0].store.get_graph_run(resume["runId"])["status"], "resuming")
                    self.assertEqual(self.post(server, "resume", resume)[0], 409)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5)[1][-1][0], "done")
            self.assertEqual(len(server[0].store.get_conversation("concurrent")["messages"]), 2)

    def test_resume_error_sets_failed_without_appending_turn(self):
        from unittest.mock import patch

        with self.live_server() as server:
            resume = self.pause(server, "failed")
            with patch.object(self.model, "stream", side_effect=RuntimeError("Reduce failure")):
                status, events = self.post(server, "resume", resume)
            self.assertEqual(status, 200)
            self.assertEqual(events[-1][0], "error")
            self.assertEqual(server[0].store.get_graph_run(resume["runId"])["status"], "failed")
            self.assertIsNone(server[0].store.get_conversation("failed"))

    def test_disconnect_cancels_http_header_and_body_wait_and_releases_worker_and_conversation(self):
        from http.client import HTTPConnection
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import json
        from socket import SHUT_RDWR
        import time

        from studio.core.llm import OpenAICompatibleClient
        from studio.graphs.chat_agent_lanes import _BULK_SEMAPHORE, BULK_WORKER_CONCURRENCY

        for send_headers in (False, True):
            with self.subTest(send_headers=send_headers):
                blocked, release = threading.Event(), threading.Event()

                class Provider(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        if send_headers:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", "100")
                            self.end_headers()
                            self.wfile.write(b'{"choices":')
                            self.wfile.flush()
                        blocked.set()
                        release.wait(8)

                    def log_message(self, *args):
                        pass

                with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
                    worker = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.01})
                    worker.start()
                    self.model = OpenAICompatibleClient(
                        f"http://127.0.0.1:{provider.server_port}/v1", default_model="slow", timeout=10,
                    )
                    try:
                        with self.live_server() as server:
                            app, port = server
                            resume = {**self.pause(server, "disconnected-" + str(send_headers)), "optionId": "recent_7d"}
                            conn = HTTPConnection("127.0.0.1", port, timeout=5)
                            try:
                                conn.request("POST", "/api/v2/chat/resume", json.dumps(resume), {
                                    "Content-Type": "application/json", "X-Studio-Token": app.token,
                                })
                                with conn.getresponse() as response:
                                    self.assertEqual(response.status, 200)
                                    self.assertTrue(blocked.wait(2))
                                    sock = conn.sock or response.fp.raw._sock
                                    sock.shutdown(SHUT_RDWR)
                                    started = time.monotonic()
                            finally:
                                conn.close()
                            lock = app.conversation_lock(resume["conversationId"])
                            self.assertTrue(lock.acquire(timeout=1.5), "Conversation lock was not released by cancellation")
                            lock.release()
                            acquired = 0
                            try:
                                for _ in range(BULK_WORKER_CONCURRENCY):
                                    self.assertTrue(_BULK_SEMAPHORE.acquire(timeout=0.1))
                                    acquired += 1
                            finally:
                                for _ in range(acquired):
                                    _BULK_SEMAPHORE.release()
                            self.assertLess(time.monotonic() - started, 1.5)
                            self.assertEqual(app.store.get_graph_run(resume["runId"])["status"], "cancelled")
                            self.assertIsNone(app.store.get_conversation(resume["conversationId"]))
                    finally:
                        release.set()
                        provider.shutdown()
                        worker.join()


if __name__ == "__main__":
    unittest.main()
