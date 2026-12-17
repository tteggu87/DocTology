from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from studio.core.llm import CallableLLMClient, LLMMessage, LLMRequest, LLMResponse, OpenAICompatibleClient, _RateLimiter
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore, _usage_summary
from studio.graphs.chat_graph import CancelledError, WikiChatGraph
from studio.graphs.state import ChatState
import threading


class ChatDagTraceBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="doctology_chat_dag_"))
        (self.tmp / "wiki" / "concepts").mkdir(parents=True)
        (self.tmp / "raw").mkdir(parents=True)
        (self.tmp / "wiki" / "concepts" / "dram.md").write_text(
            "# DRAM Architecture\n\nDRAM stores each bit in a capacitor and transistor cell.\n",
            encoding="utf-8",
        )
        (self.tmp / "raw" / "note.md").write_text(
            "# Raw Note\n\nDRAM refresh cycles preserve charge in memory cells.\n",
            encoding="utf-8",
        )
        self.retrieval = UnifiedRetrieval(self.tmp, mode="wiki")
        self.store = StudioStore(workspace_root=self.tmp, read_only_workspace=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_search_populates_channel_timings_without_breaking_equality(self) -> None:
        r1 = self.retrieval.search("DRAM capacitor", limit=5, lexical_only=True)
        r2 = self.retrieval.search("DRAM capacitor", limit=5, lexical_only=True)
        self.assertEqual(r1, r2)
        self.assertEqual(set(r1.channel_timings.keys()), {"onnx", "fts", "scan", "fusion"})
        for key, entry in r1.channel_timings.items():
            self.assertIsInstance(entry["durationMs"], int, msg=key)
            self.assertGreaterEqual(entry["durationMs"], 0, msg=key)
        self.assertFalse(r1.channel_timings["onnx"]["active"])
        self.assertGreaterEqual(r1.channel_timings["scan"]["scanned"], 2)

        # Unconfigured workspace with lexical_only=False must still mark onnx inactive.
        r_unconfigured = self.retrieval.search("DRAM capacitor", limit=5, lexical_only=False)
        self.assertFalse(r_unconfigured.channel_timings["onnx"]["active"])

    def test_chat_graph_emits_node_timings_channel_timings_and_ttft(self) -> None:
        def answer(_req: LLMRequest) -> str:
            return "DRAM stores each bit in a capacitor cell [S1]."

        graph = WikiChatGraph(self.retrieval, CallableLLMClient(answer), store=self.store)
        events = list(graph.run_stream(query="DRAM architecture 설명해줘", conversation_id="conv_trace"))
        by_type = [(ev.event_type, ev.data) for ev, _ in events]
        final_state = events[-1][1]

        node_ends = {data["node"]: data for etype, data in by_type if etype == "node_end"}
        self.assertEqual(
            set(node_ends.keys()),
            {"classify_query", "hybrid_retrieve", "read_and_expand", "synthesize_answer", "verify_citations"},
        )
        for name, data in node_ends.items():
            self.assertIsInstance(data.get("durationMs"), int, msg=name)
            self.assertGreaterEqual(data["durationMs"], 0, msg=name)

        channels = node_ends["hybrid_retrieve"].get("channels") or {}
        self.assertTrue({"inventory", "onnx", "fts", "scan", "fusion"} <= set(channels.keys()))
        for ch_name, ch_data in channels.items():
            self.assertIsInstance(ch_data.get("durationMs"), int, msg=ch_name)

        read_events = [data for etype, data in by_type if etype == "tool_call" and data.get("tool") == "read_document"]
        self.assertGreaterEqual(len(read_events), 1)
        self.assertIsInstance(read_events[0].get("durationMs"), int)
        self.assertEqual(read_events[0].get("index"), 1)
        self.assertGreaterEqual(read_events[0].get("planned", 0), 1)

        llm_statuses = [data for etype, data in by_type if etype == "llm_status"]
        self.assertTrue(any(item.get("phase") == "waiting_first_token" for item in llm_statuses))
        self.assertIsInstance(node_ends["synthesize_answer"].get("ttftMs"), int)
        self.assertIsInstance(node_ends["verify_citations"].get("totalMs"), int)

        timings = final_state.retrieval_usage.get("timings") or {}
        self.assertIn("totalMs", timings)
        self.assertIn("ttftMs", timings)
        self.assertEqual(len(timings.get("nodes") or {}), 5)
        self.assertTrue({"inventory", "onnx", "fts", "scan", "fusion"} <= set((timings.get("channels") or {}).keys()))

        saved = self.store.append_turn_atomic(
            conversation_id="conv_trace",
            workspace_root=str(self.tmp),
            user_content="DRAM이 뭐야?",
            assistant_content=final_state.draft_answer,
            receipts=final_state.verified_citations,
            warnings=final_state.warnings,
            run_record=final_state.to_record(),
        )
        conv = self.store.get_conversation(saved["conversationId"])
        assert conv is not None
        assistant_msg = conv["messages"][-1]
        persisted_timings = assistant_msg["retrievalUsage"].get("timings") or {}
        self.assertEqual(set(persisted_timings["nodes"].keys()), set(timings["nodes"].keys()))
        self.assertEqual(set(persisted_timings["channels"].keys()), set(timings["channels"].keys()))

    def test_usage_summary_sanitizes_timings(self) -> None:
        cleaned = _usage_summary(
            {
                "timings": {
                    "totalMs": 1200,
                    "ttftMs": 450,
                    "secret": "drop-me",
                    "nodes": {
                        "classify_query": 5,
                        "unknown_node": 99,
                        "hybrid_retrieve": -1,
                        "read_and_expand": True,
                        "synthesize_answer": (1 << 53),
                    },
                    "channels": {
                        "onnx": {"durationMs": 120, "hits": 4, "active": True, "paths": ["secret.md"]},
                        "fts": {"durationMs": (1 << 60), "hits": 2},
                        "bad": {"durationMs": 1},
                    },
                }
            }
        )
        self.assertEqual(
            cleaned["timings"],
            {
                "totalMs": 1200,
                "ttftMs": 450,
                "nodes": {"classify_query": 5},
                "channels": {
                    "onnx": {"durationMs": 120, "hits": 4, "active": True},
                    "fts": {"hits": 2},
                },
            },
        )

    def test_whitespace_stream_waits_for_recovery_before_ttft_and_token_emit(self) -> None:
        class _WhitespaceThenRecoverLLM:
            default_model = "reasoning-model"

            def stream(self, _request: LLMRequest):
                yield "   \n"
                yield "\t "

            def last_stream_meta(self) -> dict:
                return {"finishReason": "length", "sawReasoning": True}

            def complete(self, _request: LLMRequest) -> LLMResponse:
                return LLMResponse(content="DRAM stores bits in capacitors [S1].", model="reasoning-model")

        graph = WikiChatGraph(self.retrieval, _WhitespaceThenRecoverLLM(), store=self.store)
        events = list(graph.run_stream(query="DRAM architecture", conversation_id="conv_ws"))
        by_type = [(ev.event_type, ev.data) for ev, _ in events]
        recover_idx = next(i for i, (t, d) in enumerate(by_type) if t == "llm_status" and d.get("phase") == "recovering_empty")
        token_indices = [i for i, (t, _d) in enumerate(by_type) if t == "token"]
        self.assertTrue(token_indices)
        self.assertTrue(all(i > recover_idx for i in token_indices), "whitespace must not stream before recovery")
        synth_end = next(d for t, d in by_type if t == "node_end" and d.get("node") == "synthesize_answer")
        self.assertTrue(synth_end.get("recovered"))
        self.assertIsInstance(synth_end.get("ttftMs"), int)

    def test_read_and_expand_isolates_emit_exception_and_checks_mid_read_cancel(self) -> None:
        graph = WikiChatGraph(self.retrieval, CallableLLMClient(lambda _r: "ok"), store=self.store)
        state = ChatState(
            run_id="r1",
            workspace_root=str(self.tmp),
            mode="wiki",
            conversation_id="c1",
            query="DRAM architecture",
            candidate_paths=["wiki/concepts/dram.md"],
        )

        def boom(_ev) -> None:
            raise RuntimeError("callback error")

        _st, excerpts, read_events = graph.read_and_expand(state, emit=boom)
        self.assertIn("wiki/concepts/dram.md", excerpts)
        self.assertEqual(len(read_events), 1)

        cancel = threading.Event()
        emitted: list = []
        orig_read = self.retrieval.read_document

        def cancel_during_read(*args, **kwargs):
            receipt = orig_read(*args, **kwargs)
            cancel.set()
            return receipt

        state2 = ChatState(
            run_id="r2",
            workspace_root=str(self.tmp),
            mode="wiki",
            conversation_id="c2",
            query="DRAM architecture",
            candidate_paths=["wiki/concepts/dram.md"],
        )
        with patch.object(self.retrieval, "read_document", side_effect=cancel_during_read):
            with self.assertRaises(CancelledError):
                graph.read_and_expand(state2, cancel_event=cancel, emit=emitted.append)
        self.assertEqual(emitted, [])

    def test_rate_limiter_notifies_wait_extension_and_resume(self) -> None:
        limiter = _RateLimiter(max_rpm=0, max_tpm=0)
        waits: list[float] = []
        now = {"t": 100.0}
        step = {"n": 0}

        def fake_monotonic() -> float:
            return now["t"]

        def fake_sleep(_sec, *_args, **_kwargs) -> None:
            step["n"] += 1
            if step["n"] == 1:
                limiter._cooldown_until = 110.0  # extend from 1s to 10s
            else:
                now["t"] = 111.0  # finish wait

        limiter._cooldown_until = 101.0
        with patch("studio.core.llm.time.monotonic", side_effect=fake_monotonic), patch(
            "studio.core.llm._sleep_cancellable", side_effect=fake_sleep
        ):
            limiter.acquire("https://api.example.com/v1", 100, on_wait=waits.append)
        self.assertGreaterEqual(len(waits), 3)
        self.assertAlmostEqual(waits[0], 1.0, delta=0.1)
        self.assertAlmostEqual(waits[1], 10.0, delta=0.1)
        self.assertEqual(waits[-1], 0.0)

    def test_llm_client_emits_status_callback_on_429_retry(self) -> None:
        client = OpenAICompatibleClient(
            base_url="http://127.0.0.1:9999/v1",
            default_model="test-model",
            max_retries_429=2,
        )
        statuses: list[dict] = []
        calls = {"n": 0}

        class _OkResp:
            headers: dict[str, str] = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

        def fake_urlopen(_req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTPError(
                    "http://127.0.0.1:9999/v1/chat/completions",
                    429,
                    "Too Many Requests",
                    {"Retry-After": "1"},
                    BytesIO(b"rate limited"),
                )
            return _OkResp()

        def fake_sleep(seconds, *_args, **_kwargs):
            client._limiter.reset()

        with patch("studio.core.llm.urlopen", side_effect=fake_urlopen), patch(
            "studio.core.llm._sleep_cancellable", side_effect=fake_sleep
        ) as mock_sleep:
            resp = client.complete(
                LLMRequest(
                    messages=[LLMMessage("user", "hi")],
                    status_callback=statuses.append,
                )
            )
        self.assertEqual(resp.content, "ok")
        self.assertGreaterEqual(mock_sleep.call_count, 1)
        self.assertTrue(any(item.get("phase") == "rate_limit" and item.get("status") == 429 for item in statuses))


TRACE_DOM_SETUP = r"""
import assert from "node:assert/strict";
import { createChatController } from "./studio/web/chat.js";

class FakeClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...names) { names.filter(Boolean).forEach(n => this.set.add(n)); this.el.className = [...this.set].join(" "); }
  remove(...names) { names.forEach(n => this.set.delete(n)); this.el.className = [...this.set].join(" "); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : Boolean(force);
    if (on) this.set.add(name); else this.set.delete(name);
    this.el.className = [...this.set].join(" ");
    return on;
  }
  contains(name) { return this.set.has(name); }
}

class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this._className = "";
    this.classList = new FakeClassList(this);
    this._text = "";
    this.open = false;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.scrollTop = 0;
  }
  set className(v) {
    this._className = String(v || "");
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get className() { return this._className; }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._text; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children.at(-1) || null; }
  insertBefore(node, before) {
    if (!before) return this.append(node);
    const index = this.children.indexOf(before);
    assert.notEqual(index, -1);
    node.parentNode = this;
    this.children.splice(index, 0, node);
  }
  set innerHTML(_) { assert.fail("innerHTML violates CSP"); }
  set outerHTML(_) { assert.fail("outerHTML violates CSP"); }
  get style() { assert.fail("inline styling violates CSP"); }
  append(...nodes) { for (const n of nodes) if (n) { n.parentNode = this; this.children.push(n); } }
  appendChild(n) { this.append(n); return n; }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
  }
  setAttribute(k, v) {
    assert.notEqual(k.toLowerCase(), "style");
    this.attributes[k] = String(v);
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  dispatch(type, event = {}) {
    for (const fn of this.listeners.get(type) || []) fn(event);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const child of node.children || []) {
        if (matches(child, sel)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  scrollTo() {}
  focus() {}
}

function matches(el, sel) {
  if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
  if (sel.startsWith("[")) {
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    if (!m) return false;
    const [, attr, val] = m;
    if (attr.startsWith("data-")) {
      const key = attr.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      return val === undefined ? key in el.dataset : el.dataset[key] === val;
    }
    return val === undefined ? attr in el.attributes : el.attributes[attr] === val;
  }
  return el.tagName === sel.toUpperCase();
}

const byId = new Map();
for (const id of [
  "chat-messages", "stream-status", "node-pills", "send-chat-btn", "stop-chat-btn",
  "model-input", "conversation-list", "chat-jump-controls", "chat-jump-top", "chat-jump-bottom",
  "chat-input", "empty-truss-canvas", "chat-opening",
]) {
  byId.set(id, new FakeEl("div"));
}

globalThis.document = {
  createElement: tag => new FakeEl(tag),
  getElementById: id => byId.get(id),
};
globalThis.requestAnimationFrame = fn => { fn(); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.matchMedia = () => ({ matches: true });

let scriptedEvents = [];
globalThis.fetch = async () => ({ ok: true, body: {} });

const state = {
  conversations: [],
  activeConversationId: null,
  activeAbort: null,
  activeScanPaths: new Set(),
  isStreaming: false,
  mode: "wiki",
  reasoningEffort: "",
  sourceScope: { general: true, email: true, wiki: true, raw: true },
  workspaceRoot: "/tmp/vault",
  files: [],
  filesLoaded: true,
  filePage: { total: 2 },
};

const element = (tag, text, cls) => {
  const el = new FakeEl(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};

"""


class ChatDagTraceFrontendTests(unittest.TestCase):
    def test_chat_dag_trace_live_channels_auto_collapse_and_reopen(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        repo_root = Path(__file__).resolve().parents[1]
        script = TRACE_DOM_SETUP + r"""
const controller = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => ({
    id: "conv_saved",
    messages: [
      { role: "user", content: "질문" },
      {
        role: "assistant",
        content: "답변 [S1]",
        receipts: [{ path: "wiki/concepts/dram.md" }],
        warnings: [],
        readPaths: ["wiki/concepts/dram.md"],
        retrievalUsage: {
          timings: {
            totalMs: 2400,
            ttftMs: 900,
            nodes: {
              classify_query: 3,
              hybrid_retrieve: 185,
              read_and_expand: 22,
              synthesize_answer: 2150,
              verify_citations: 12,
            },
            channels: {
              inventory: { durationMs: 8, docs: 42, total: 42 },
              onnx: { durationMs: 120, hits: 6, active: true },
              fts: { durationMs: 14, hits: 5 },
              scan: { durationMs: 36, hits: 4, scanned: 42, total: 42, limited: false },
              fusion: { durationMs: 7, hits: 5, pprBridge: false },
            },
          },
        },
      },
    ],
  }),
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () {
    for (const ev of scriptedEvents) yield ev;
  },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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

// 1. Live trace expands while preparing, renders channel timings, and auto-collapses on first token.
const phases = [];
scriptedEvents = [
  { eventType: "node_start", payload: { node: "classify_query" } },
  { eventType: "node_end", payload: { node: "classify_query", intent: "lookup", durationMs: 4 } },
  { eventType: "node_start", payload: { node: "hybrid_retrieve" } },
  {
    eventType: "tool_call",
    payload: {
      tool: "hybrid_retrieve",
      candidateCount: 2,
      candidates: ["wiki/concepts/dram.md"],
      channels: {
        inventory: { durationMs: 6, docs: 10, total: 10 },
        onnx: { durationMs: 140, hits: 2, active: true },
        fts: { durationMs: 11, hits: 2 },
        scan: { durationMs: 28, hits: 2, scanned: 10, total: 10, limited: false },
        fusion: { durationMs: 5, hits: 2, pprBridge: false },
      },
    },
  },
  { eventType: "node_end", payload: { node: "hybrid_retrieve", candidateCount: 2, durationMs: 190 } },
  { eventType: "node_start", payload: { node: "read_and_expand" } },
  {
    eventType: "tool_call",
    payload: { tool: "read_document", path: "wiki/concepts/dram.md", chars: 1200, durationMs: 9, index: 1, planned: 2, sources: ["onnx_semantic"] },
  },
  { eventType: "node_end", payload: { node: "read_and_expand", readDocs: 1, totalChars: 1200, durationMs: 12 } },
  { eventType: "node_start", payload: { node: "synthesize_answer" } },
  { eventType: "llm_status", payload: { phase: "rate_limit", status: 429, attempt: 1, maxRetries: 4, waitSeconds: 2.5 } },
];

// Capture open state mid-stream via readEvents generator wrapper.
let traceDuringPrepOpen = null;
let traceAfterFirstTokenOpen = null;
let channelChipCount = 0;
let sawRateLimitText = false;

const fullEvents = [
  ...scriptedEvents,
  { eventType: "token", payload: { text: "DRAM은 메모리입니다." } },
  { eventType: "node_end", payload: { node: "synthesize_answer", durationMs: 1500, ttftMs: 820, tokenChars: 12 } },
  { eventType: "node_start", payload: { node: "verify_citations" } },
  { eventType: "citations", payload: { verified: [{ path: "wiki/concepts/dram.md" }], invalidated: [], warnings: [] } },
  { eventType: "node_end", payload: { node: "verify_citations", durationMs: 7, verifiedCount: 1, invalidatedCount: 0, totalMs: 1713 } },
  {
    eventType: "done",
    payload: {
      conversationId: "conv_live",
      verifiedCitations: [{ path: "wiki/concepts/dram.md" }],
      retrievalUsage: {
        timings: {
          totalMs: 1713,
          ttftMs: 820,
          nodes: {
            classify_query: 4,
            hybrid_retrieve: 190,
            read_and_expand: 12,
            synthesize_answer: 1500,
            verify_citations: 7,
          },
          channels: {
            inventory: { durationMs: 6, docs: 10, total: 10 },
            onnx: { durationMs: 140, hits: 2, active: true },
            fts: { durationMs: 11, hits: 2 },
            scan: { durationMs: 28, hits: 2, scanned: 10, total: 10, limited: false },
            fusion: { durationMs: 5, hits: 2, pprBridge: false },
          },
        },
      },
    },
  },
];

// Run with inspection hook inside readEvents.
const origController = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => ({}),
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () {
    for (const ev of fullEvents) {
      yield ev;
      const details = byId.get("chat-messages").querySelector(".chat-dag-trace");
      if (ev.eventType === "llm_status") {
        traceDuringPrepOpen = details.open;
        channelChipCount = details.querySelectorAll(".chat-dag-channel-chip").length;
        sawRateLimitText = details.textContent.includes("429");
      }
      if (ev.eventType === "token") {
        traceAfterFirstTokenOpen = details.open;
      }
    }
  },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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

await origController.sendChatMessage("DRAM 설명해줘");
assert.equal(traceDuringPrepOpen, true, "trace should be open during preparation");
assert.equal(channelChipCount, 5, "all 5 retrieval channel chips should render with durations");
assert.equal(sawRateLimitText, true, "429 retry wait status should be visible during preparation");
assert.equal(traceAfterFirstTokenOpen, false, "trace should auto-collapse on first answer token");

const finalTrace = byId.get("chat-messages").querySelector(".chat-dag-trace");
assert.equal(finalTrace.dataset.state, "done");
assert.equal(finalTrace.open, false);
assert.match(finalTrace.querySelector(".chat-dag-headline").textContent, /완료 1\.7s/);
assert.match(finalTrace.querySelector(".chat-dag-headline").textContent, /첫 토큰 820ms/);
const onnxChip = finalTrace.querySelector('[data-channel="onnx"]');
assert.equal(onnxChip.dataset.slow, "true", "dominant slowest channel should be highlighted");
assert.equal(onnxChip.querySelector(".chat-dag-channel-time").textContent, "140ms");

// 2. Manual user toggle during preparation is respected (first token must not force-collapse).
let openAfterUserToggleAndToken = null;
const manualToggleController = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => ({}),
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () {
    for (const ev of fullEvents) {
      yield ev;
      const details = byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
      if (ev.eventType === "llm_status") {
        details.querySelector(".chat-dag-summary").dispatch("click");
        details.open = true;
      }
      if (ev.eventType === "token") {
        openAfterUserToggleAndToken = details.open;
      }
    }
  },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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
await manualToggleController.sendChatMessage("DRAM 설명해줘");
assert.equal(openAfterUserToggleAndToken, true, "manual user toggle should prevent forced auto-collapse");

// 3. Reopened conversation renders collapsed trace with persisted timings & channel chips.
state.conversations = [{ id: "conv_saved", title: "Saved" }];
await controller.loadConversation("conv_saved");
const reopened = byId.get("chat-messages").querySelector(".chat-dag-trace");
assert.equal(reopened.open, false);
assert.equal(reopened.querySelectorAll(".chat-dag-node").length, 5);
assert.equal(reopened.querySelectorAll(".chat-dag-channel-chip").length, 5);
assert.match(reopened.querySelector(".chat-dag-headline").textContent, /완료 2\.4s/);

// 4. Null channel entry does not crash, insufficient evidence shows no bogus TTFT,
//    whitespace-only token does not auto-collapse, resumed clears backoff headline,
//    and failed loadConversation marks aborted running trace as stopped.
let afterWhitespaceOpen = null;
let headlineAfterResumed = "";
const edgeEvents = [
  { eventType: "node_start", payload: { node: "hybrid_retrieve" } },
  {
    eventType: "tool_call",
    payload: { tool: "hybrid_retrieve", candidateCount: 1, candidates: [], channels: { onnx: null, fts: { durationMs: 5, hits: 1 } } },
  },
  { eventType: "node_end", payload: { node: "hybrid_retrieve", candidateCount: 1, durationMs: 6 } },
  { eventType: "node_start", payload: { node: "synthesize_answer" } },
  { eventType: "llm_status", payload: { phase: "rate_limit_wait", waitSeconds: 2.0 } },
  { eventType: "llm_status", payload: { phase: "resumed" } },
  { eventType: "token", payload: { text: "   \n" } },
  { eventType: "token", payload: { text: "근거 부족" } },
  { eventType: "node_end", payload: { node: "synthesize_answer", durationMs: 3, evidenceStatus: "insufficient" } },
  { eventType: "done", payload: { conversationId: "conv_edge", verifiedCitations: [], retrievalUsage: { timings: { totalMs: 12, nodes: { synthesize_answer: 3 } } } } },
];
const edgeController = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => { throw new Error("network down"); },
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () {
    for (const ev of edgeEvents) {
      yield ev;
      const details = byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
      if (ev.eventType === "llm_status" && ev.payload.phase === "resumed") {
        headlineAfterResumed = details.querySelector(".chat-dag-headline").textContent;
      }
      if (ev.eventType === "token" && !ev.payload.text.trim()) {
        afterWhitespaceOpen = details.open;
      }
    }
  },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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
await edgeController.sendChatMessage("근거 없는 질문");
assert.equal(afterWhitespaceOpen, true, "whitespace-only token must not collapse trace");
assert.match(headlineAfterResumed, /LLM 첫 토큰 대기/, "resumed should restore waiting headline");
const insufficientTrace = byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
assert.equal(insufficientTrace.querySelectorAll(".chat-dag-channel-chip").length, 1);

// 4b. Insufficient evidence without any llm_status must never show a bogus TTFT.
const abstainEvents = [
  { eventType: "node_start", payload: { node: "synthesize_answer" } },
  { eventType: "token", payload: { text: "근거 부족" } },
  { eventType: "node_end", payload: { node: "synthesize_answer", durationMs: 2, evidenceStatus: "insufficient" } },
  { eventType: "done", payload: { conversationId: "conv_abs", verifiedCitations: [], retrievalUsage: { timings: { totalMs: 5, nodes: { synthesize_answer: 2 } } } } },
];
const abstainController = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => ({}),
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () { for (const ev of abstainEvents) yield ev; },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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
await abstainController.sendChatMessage("근거 없는 질문2");
const abstainTrace = byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
assert.equal(abstainTrace.querySelector(".chat-dag-headline").textContent.includes("첫 토큰"), false, "abstained turn must not show TTFT");

// Aborted trace switches to stopped even if loadConversation GET fails.
let releaseHang;
const hangController = createChatController({
  $: id => byId.get(id),
  state,
  element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async () => { throw new Error("fetch failed"); },
  apiPost: async () => ({ ok: true, body: {} }),
  readEvents: async function* () {
    yield { eventType: "node_start", payload: { node: "hybrid_retrieve" } };
    await new Promise(resolve => { releaseHang = resolve; });
  },
  showToast: () => {},
  reportError: () => {},
  openDocument: () => {},
  citationRow: () => element("div", "cites"),
  answerMarkdown: text => element("p", text),
  formatAnswerForCopy: t => t,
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
const pendingSend = hangController.sendChatMessage("멈춘 질문");
await new Promise(r => setTimeout(r, 15));
await hangController.loadConversation("conv_saved");
const abortedTrace = byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
assert.equal(abortedTrace.dataset.state, "stopped", "aborted trace must switch to stopped when loadConversation GET fails");
releaseHang?.();
await pendingSend;
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(f"Node frontend trace test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_chat_js_remains_strictly_csp_clean(self) -> None:
        chat_js = (Path(__file__).resolve().parents[1] / "studio" / "web" / "chat.js").read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", ".style.", 'setAttribute("style"', "setAttribute('style'"):
            self.assertNotIn(forbidden, chat_js)


if __name__ == "__main__":
    unittest.main()
