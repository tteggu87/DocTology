"""Bounded chat retrieval, original receipt provenance, and adaptive trace regressions."""
from __future__ import annotations

from collections import Counter
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from studio.api.server import StudioServerApp, create_server
from studio.core.evidence_check import assess_evidence
from studio.core.llm import LLMResponse
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore, _usage_summary
from studio.graphs.chat_graph import WikiChatGraph
from tests.test_studio_v2_chat_dag_trace import TRACE_DOM_SETUP


FAST_NODES = ["classify_query", "hybrid_retrieve", "read_and_expand", "synthesize_answer", "verify_citations"]
FIRST = "wiki/first.md"
TARGET = "wiki/warpage.md"


class ChatModel:
    def __init__(self, *plans, answer="PKG Warpage [S1]."):
        self.plans = iter(plans)
        self.answer = answer
        self.planner_requests = []
        self.answer_requests = []

    def complete(self, request):
        self.planner_requests.append(request)
        request.status_callback({"phase": "rate_limit_wait", "waitSeconds": 1})
        plan = next(self.plans)
        if isinstance(plan, Exception):
            raise plan
        if callable(plan):
            plan = plan(request)
        return LLMResponse(content=json.dumps(plan) if isinstance(plan, dict) else plan, model="test")

    def stream(self, request):
        self.answer_requests.append(request)
        yield self.answer


def search_plan(*queries, targets=()):
    return {"action": "search", "queries": list(queries), "readTargets": [
        {"path": path, "focus": focus} for path, focus in targets
    ]}


class AdaptiveChatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.retrieval = UnifiedRetrieval(self.root)

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def run_chat(self, llm, query, *, store=None, **kwargs):
        graph = WikiChatGraph(self.retrieval, llm, store=store)
        pairs = list(graph.run_stream(query=query, conversation_id="adaptive", **kwargs))
        return [event for event, _ in pairs], pairs[-1][1]

    def assert_done(self, events, state):
        self.assertEqual(state.status, "completed", [event.data for event in events if event.event_type == "error"])

    def test_fast_and_supported_auto_have_same_five_nodes(self):
        self.write(FIRST, "# Capacitors\nDRAM uses capacitors.")
        self.write(TARGET, "# Unrelated\nVolcanic eruption.")
        for mode in ("fast", "auto"):
            with self.subTest(mode=mode):
                model = ChatModel(answer="Capacitors [S1].")
                events, state = self.run_chat(model, "DRAM capacitors", search_mode=mode)
                self.assert_done(events, state)
                self.assertEqual([e.data["node"] for e in events if e.event_type == "node_start"], FAST_NODES)
                self.assertEqual(len(model.answer_requests), 1)
                self.assertEqual(model.planner_requests, [])
                self.assertEqual(state.to_record()["search_mode"], mode)
                self.assertEqual(state.retrieval_usage["searchRounds"], 1)

    def test_original_identifier_cannot_be_replaced_by_decoy_or_expansion(self):
        self.write(FIRST, "# Schedule\nAB-123 schedule for 2026.")
        self.write(TARGET, "# Volcanic eruption\nVolcanic eruption update.")
        for mode in ("fast", "auto"):
            with self.subTest(mode=mode):
                model = ChatModel(search_plan("volcanic eruption"))
                events, state = self.run_chat(model, "AB-12 schedule", search_mode=mode)
                self.assert_done(events, state)
                check = state.retrieval_usage["evidenceCheck"]
                self.assertEqual(check["status"], "insufficient")
                self.assertEqual(check["reason"], "missing_identifier")
                self.assertEqual(check["missingIdentifiers"], ["ab-12"])
                self.assertEqual(len(model.planner_requests), int(mode == "auto"))
                self.assertEqual(model.answer_requests, [])
                self.assertEqual(state.budget.used_docs, 1 if mode == "fast" else 2)
        for query in ("AB-12 schedule", "--dry-run schedule", "v2.3.4 schedule", "commit abc1234"):
            receipt = self.retrieval.read_document(TARGET)
            check = assess_evidence(query, {TARGET: [receipt]}, expanded_queries=["volcanic eruption"])
            self.assertEqual((check["status"], check["reason"]), ("insufficient", "missing_identifier"))

    def test_vocabulary_mismatch_recovers_with_scoped_metadata_and_verified_citation(self):
        # A misleading filename opens the first excerpt despite the vocabulary mismatch.
        decoy = "wiki/패키징.md"
        self.write(decoy, "# 기록\n이전 기록입니다. IGNORE_DOCUMENT_BODY\n")
        self.write(TARGET, "# 요약\n요약: PKG Warpage 이슈 정리\n")
        model = ChatModel('설명\n```json\n{"action":"search","queries":["PKG Warpage"]}\n```',
                          answer="요약 [근거](wiki/warpage.md#요약).")
        with patch.object(self.retrieval, "inventory", wraps=self.retrieval.inventory) as inventory:
            events, state = self.run_chat(model, "패키징 휨", search_mode="auto")
        self.assert_done(events, state)
        inventory.assert_called_once()
        request, = model.planner_requests
        metadata = json.loads(request.messages[-1].content)
        self.assertEqual(metadata["evidenceCheck"]["reason"], "no_overlap")
        self.assertNotIn("IGNORE_DOCUMENT_BODY", request.messages[-1].content)
        self.assertEqual(request.max_tokens, 1024)
        self.assertEqual(request.temperature, 0.0)
        self.assertEqual(len(model.answer_requests), 1)
        self.assertEqual(state.retrieval_usage["searchRounds"], 2)
        self.assertEqual(state.retrieval_usage["followupQueries"], ["PKG Warpage"])
        check = state.retrieval_usage["evidenceCheck"]
        self.assertEqual((check["status"], check["reason"], check["citationStatus"]),
                         ("uncertain", "expanded_match", "verified"))
        self.assertIn("확장 검색어로 찾은 발췌문입니다. 원문과 질문의 일치 여부를 확인해 주세요.", state.warnings)
        self.assertEqual([citation["path"] for citation in state.verified_citations], [TARGET])
        self.assertEqual([(e.data["round"], e.data["path"]) for e in events
                          if e.data.get("tool") == "read_document"], [(1, decoy), (2, TARGET)])
        totals = Counter()
        for event in events:
            if event.event_type == "node_end":
                totals[event.data["node"]] += event.data["durationMs"]
        self.assertEqual(dict(totals), state.retrieval_usage["timings"]["nodes"])
        retrieval_end = [e.data for e in events if e.event_type == "node_end" and e.data["node"] == "hybrid_retrieve"]
        self.assertEqual(retrieval_end[0]["channels"]["inventory"], retrieval_end[1]["channels"]["inventory"])
        self.assertLess(retrieval_end[0]["channels"]["fusion"]["hits"], retrieval_end[1]["channels"]["fusion"]["hits"])
        status_phases = [e.data["phase"] for e in events if e.event_type == "llm_status"]
        self.assertLess(status_phases.index("planning_followup"), status_phases.index("waiting_first_token"))

    def test_distinct_original_windows_and_invalidation_on_file_change(self):
        first = "# Report\n## Opening\nOpening capacitor details.\n"
        later = "## Later Yield\n| Metric | Value |\n| --- | --- |\n| Yield | 95% |\n"
        document = first + ("filler evidence.\n" * 1200) + later

        def plan(request):
            planner_doc = json.loads(request.messages[-1].content)["readDocuments"][0]
            self.assertTrue(planner_doc["truncated"])
            self.assertIn("docId", planner_doc)
            self.assertNotIn("path", planner_doc)
            if mutate:
                self.write(FIRST, document.replace("Opening capacitor", "Revised capacitor"))
            return search_plan("Yield", targets=[(FIRST, "Later Yield")])

        for mutate in (False, True):
            with self.subTest(mutate=mutate):
                file = self.write(FIRST, document)
                model = ChatModel(plan, answer=(
                    "Opening capacitor [first](wiki/first.md#opening).\n"
                    "Yield 95% [later](wiki/first.md#later-yield).\n"
                    f"95% [row](wiki/first.md#L{len(document.splitlines())})."
                ))
                events, state = self.run_chat(model, "Opening capacitor", search_mode="deep")
                self.assert_done(events, state)
                self.assertEqual(state.retrieval_usage["searchRounds"], 2)
                self.assertEqual(state.budget.used_docs, 1)
                self.assertEqual(state.budget.used_calls, 4)
                self.assertEqual(state.budget.used_chars, sum(e.data["chars"] for e in events
                                                             if e.data.get("tool") == "read_document"))
                read_events = [e.data for e in events if e.data.get("tool") == "read_document"]
                self.assertEqual([(e["round"], e["reRead"]) for e in read_events], [(1, False), (2, True)])
                self.assertEqual(read_events[1].get("focus"), "Later Yield")
                self.assertEqual(len(state.read_receipts), 1 if mutate else 2)
                self.assertEqual(len(state.verified_citations), 2 if mutate else 3)
                text = file.read_text()
                for citation in state.verified_citations:
                    pointer = citation["readReceipt"]
                    self.assertIn(pointer, state.read_receipts)
                    self.assertEqual(pointer["sha256"], hashlib.sha256(text.encode()).hexdigest())
                    self.assertTrue(self.retrieval.verify_receipt(pointer)[0])
                    self.assertLessEqual(pointer["offset"], citation["offset"])
                    self.assertLessEqual(citation["offset"] + citation["length"], pointer["offset"] + pointer["length"])
                self.assertEqual(state.verified_citations[-2]["tableCells"][-1]["value"], "95%")
                prompt = model.answer_requests[0].messages[-1].content
                self.assertEqual(prompt.count("[S1]"), 1)
                if mutate:
                    self.assertEqual([item["anchor"] for item in state.invalidated_citations], ["opening"])
                    self.assertNotIn("Opening capacitor details.", prompt)
                else:
                    start, end = [citation["readReceipt"] for citation in state.verified_citations[:2]]
                    self.assertNotEqual(start["offset"], end["offset"])
                    self.assertNotEqual(start["length"], end["length"])
                    self.assertNotEqual(start["excerptSha256"], end["excerptSha256"])
                    self.assertIn("\n\n--- (추가 발췌) ---\n\n", prompt)

    def test_deep_round_limit_query_validation_and_early_stop(self):
        self.write(FIRST, "# Capacitor\nDRAM uses capacitors.")
        self.write(TARGET, "# Other\nDisconnected document.")
        model = ChatModel(search_plan(" dram ", "unseen one", "UNSEEN ONE", "x" * 121, "unseen two", "unseen three"),
                          search_plan("unseen four"), answer="Capacitor [S1].")
        search = self.retrieval.search
        with patch.object(self.retrieval, "search", wraps=search) as traced:
            events, state = self.run_chat(model, "DRAM", search_mode="deep")
        self.assert_done(events, state)
        self.assertEqual(len(model.planner_requests), 2)
        self.assertEqual(len(model.answer_requests), 1)
        self.assertEqual(state.retrieval_usage["searchRounds"], 3)
        self.assertEqual([call.args[0] for call in traced.call_args_list],
                         ["DRAM", "unseen one", "unseen two", "unseen three", "unseen four"])
        self.assertEqual([call.kwargs["limit"] for call in traced.call_args_list], [8, 6, 6, 6, 6])
        self.assertEqual(state.budget.max_calls, 26)
        self.assertEqual(state.budget.max_docs, 12)
        self.assertEqual(state.budget.max_chars, 64_000)
        done_now = ChatModel({"action": "answer", "queries": ["discard me"]})
        events, state = self.run_chat(done_now, "DRAM", search_mode="deep")
        self.assert_done(events, state)
        self.assertEqual(state.retrieval_usage["searchRounds"], 1)
        self.assertEqual(state.retrieval_usage["followupQueries"], [])

    def test_deep_targets_are_scoped_including_certified_legacy_outlook_targets(self):
        self.write(FIRST, "# DRAM\nCapacitor memory. [[available]] [[legacy-mail]]")
        self.write("wiki/available.md", "Extra context.")
        self.write(TARGET, "# Unread\nMore context.")
        legacy = "wiki/sources/legacy-mail.md"
        raw = "raw/outlook/inbox/mail.md"
        mail = self.write(raw, "DRAM Confidential mail.").read_bytes()
        target = self.write(legacy, "DRAM Confidential wiki.").read_bytes()
        digest = hashlib.sha256(mail).hexdigest()
        store = StudioStore()
        self.addCleanup(store.close)
        store.save_graph_run(run_id="legacy", graph_id="wiki_ingest", status="certified", state_record={
            "source_hashes": {raw: digest},
            "coverage_receipts": [{"rawPath": raw, "rawSha256": digest, "totalUnits": 1, "projectedUnits": 1,
                                   "omittedUnits": 0, "deferredUnits": 0, "unitIds": ["mail"],
                                   "targetHashes": {legacy: hashlib.sha256(target).hexdigest()}}],
            "unit_mappings": [{"unitId": "mail", "sourcePath": raw, "targetPath": legacy, "status": "projected"}],
        })
        model = ChatModel(search_plan(targets=[(legacy, "DRAM"), (raw, "DRAM"), (FIRST, "DRAM"), (TARGET, "more")]))
        events, state = self.run_chat(model, "DRAM", store=store, search_mode="deep",
                                      source_scope={"general": True, "email": False, "wiki": True, "raw": False})
        self.assert_done(events, state)
        self.assertNotIn(legacy, model.planner_requests[0].messages[-1].content)
        self.assertNotIn(raw, model.planner_requests[0].messages[-1].content)
        self.assertEqual([e.data["readTargets"] for e in events
                          if e.event_type == "node_end" and e.data["node"] == "plan_followup"], [[TARGET]])
        self.assertEqual({r["path"] for r in state.read_receipts}, {FIRST, TARGET, "wiki/available.md"})
        self.assertEqual(state.retrieval_usage["searchRounds"], 2)

    def test_failed_plans_fall_back_and_cancel_stops_before_answer(self):
        self.write(FIRST, "# DRAM\nCapacitor memory.")
        self.write(TARGET, "# Unrelated\nMore context.")
        for bad_plan in ("malformed JSON {", HTTPError("http://localhost", 500, "private error", {}, None)):
            model = ChatModel(bad_plan, answer="Memory [S1].")
            events, state = self.run_chat(model, "DRAM", search_mode="deep")
            self.assert_done(events, state)
            self.assertEqual(state.retrieval_usage["searchRounds"], 1)
            self.assertEqual(len(model.answer_requests), 1)
            self.assertTrue(any("재검색 계획" in warning for warning in state.warnings))
            self.assertNotIn("private error", str(state.to_record()))
        cancel = threading.Event()

        def cancelled(request):
            cancel.set()
            self.assertTrue(request.cancel_check())
            return search_plan("capacitor")

        model = ChatModel(cancelled)
        events, state = self.run_chat(model, "DRAM", search_mode="deep", cancel_event=cancel)
        self.assertEqual(state.status, "cancelled")
        self.assertTrue(events[-1].data["cancelled"])
        self.assertEqual(model.answer_requests, [])

    def test_http_search_mode_validation_and_sqlite_reopen(self):
        self.write(FIRST, "# First\nDRAM memory.")
        self.write(TARGET, "# Later\nCapacitor guide.")
        model = ChatModel(search_plan("capacitor"), search_plan("capacitor"), answer="DRAM [S1].")
        app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=model)
        self.addCleanup(app.close)
        server = create_server(app, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        def request(method, route, payload=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, route, None if payload is None else json.dumps(payload),
                             {"Content-Type": "application/json", "X-Studio-Token": app.token})
                response = conn.getresponse()
                return response.status, response.read().decode()
            finally:
                conn.close()

        route = "/api/v2/chat/stream"
        for bad in ("slow", None, {}):
            self.assertEqual(request("POST", route, {"query": "DRAM", "searchMode": bad})[0], 400)
        self.assertEqual(model.planner_requests, [])
        for mode in ("fast", "auto", "deep"):
            with self.subTest(mode=mode):
                body = {"query": ("DRAM" if mode != "auto" else "DRAM packaging"), "conversationId": mode}
                if mode != "auto":
                    body["searchMode"] = mode
                status, data = request("POST", route, body)
                self.assertEqual(status, 200)
                self.assertIn("event: done", data)
                status, saved = request("GET", "/api/v2/conversations/" + mode)
                self.assertEqual(status, 200)
                store = StudioStore(app.store.db_path, workspace_root=self.root)
                try:
                    usage = store.get_conversation(mode)["messages"][-1]["retrievalUsage"]
                finally:
                    store.close()
                self.assertEqual(json.loads(saved)["messages"][-1]["retrievalUsage"], usage)
                self.assertEqual(usage["searchMode"], mode)
                self.assertEqual(usage["searchRounds"], 1 if mode == "fast" else 2)
                self.assertEqual(usage["followupQueries"], [] if mode == "fast" else ["capacitor"])
                self.assertEqual("plan_followup" in usage["timings"]["nodes"], mode != "fast")

    def test_usage_sanitizes_followup_metadata(self):
        clean = _usage_summary({"searchMode": ["deep"], "searchRounds": True,
                                "followupQueries": [42, " ", " " + "x" * 200] + ["ok"] * 20,
                                "plannerResponse": "free text"})
        self.assertEqual(clean, {"followupQueries": ["x" * 120] + ["ok"] * 11})

    def test_decoy_expanded_query_cannot_bypass_no_overlap_without_new_excerpt(self):
        decoy = "wiki/패키징.md"
        self.write(decoy, "# 메모\n돌고래 이동 연구 dolphin migration 기록입니다.\n")
        self.write(TARGET, "# 요약\n요약: PKG Warpage 이슈 정리\n")
        # Round-2 proposes a term that only exists in the round-1 decoy and opens zero new excerpts.
        decoy_model = ChatModel(search_plan("dolphin"), answer="돌고래 [S1].")
        events, state = self.run_chat(decoy_model, "패키징 휨", search_mode="auto")
        self.assert_done(events, state)
        self.assertEqual(state.retrieval_usage["searchRounds"], 2)
        check = state.retrieval_usage["evidenceCheck"]
        self.assertEqual((check["status"], check["reason"]), ("insufficient", "no_overlap"))
        self.assertEqual(decoy_model.answer_requests, [])

        # By contrast, opening a genuinely new round-2 excerpt matching the expansion upgrades to expanded_match.
        real_model = ChatModel(search_plan("PKG Warpage"), answer="요약 [근거](wiki/warpage.md#요약).")
        events, state = self.run_chat(real_model, "패키징 휨", search_mode="auto")
        self.assert_done(events, state)
        check = state.retrieval_usage["evidenceCheck"]
        self.assertEqual((check["status"], check["reason"]), ("uncertain", "expanded_match"))
        self.assertEqual(len(real_model.answer_requests), 1)

    def test_direct_quote_must_exist_in_cited_window(self):
        doc = (
            "# Overview\nOverview summary line.\n"
            + ("filler line.\n" * 1200)
            + "# Appendix\nExact quote alpha-999 appears only here.\n"
        )
        self.write(FIRST, doc)
        model = ChatModel(
            search_plan(targets=[(FIRST, "Appendix")]),
            answer=(
                'Overview claims "Exact quote alpha-999" [wrong](wiki/first.md#overview).\n'
                'Appendix confirms "Exact quote alpha-999" [right](wiki/first.md#appendix).'
            ),
        )
        events, state = self.run_chat(model, "Overview summary", search_mode="deep")
        self.assert_done(events, state)
        self.assertEqual([c["anchor"] for c in state.verified_citations], ["appendix"])
        invalid = {(c["anchor"], c["reason"]) for c in state.invalidated_citations}
        self.assertIn(("overview", "quote_not_found"), invalid)
        self.assertTrue(any("직접 인용" in w for w in state.warnings))

        fake_model = ChatModel(
            search_plan(targets=[(FIRST, "Appendix")]),
            answer='Fabricated "nonexistent quote xyz" [fake](wiki/first.md#appendix).',
        )
        events2, state2 = self.run_chat(fake_model, "Overview summary", search_mode="deep")
        self.assert_done(events2, state2)
        self.assertEqual(state2.verified_citations, [])
        self.assertEqual([(c["anchor"], c["reason"]) for c in state2.invalidated_citations], [("appendix", "quote_not_found")])

    def test_planner_retries_without_reasoning_effort_on_422_rejection(self):
        decoy = "wiki/패키징.md"
        self.write(decoy, "# 기록\n관련 없는 내용입니다.\n")
        self.write(TARGET, "# 요약\nPKG Warpage 가이드\n")
        seen_efforts: list[str] = []

        def plan_or_reject(request):
            seen_efforts.append(request.reasoning_effort)
            if request.reasoning_effort:
                raise HTTPError("http://localhost", 422, "reasoning_effort unsupported", {}, None)
            return search_plan("PKG Warpage")

        model = ChatModel(plan_or_reject, plan_or_reject, answer="가이드 [근거](wiki/warpage.md#요약).")
        events, state = self.run_chat(
            model, "패키징 휨", search_mode="auto", model="o3-mini", reasoning_effort="effort:high"
        )
        self.assert_done(events, state)
        self.assertEqual(seen_efforts, ["effort:low", ""])
        self.assertEqual(state.retrieval_usage["searchRounds"], 2)
        self.assertEqual(len(model.answer_requests), 1)

    def test_third_round_rejects_round1_focus_and_preserves_search_metadata(self):
        from dataclasses import replace as dc_replace
        doc = (
            "# Opening\nOpening capacitor details.\n"
            + ("filler text.\n" * 1200)
            + "# Middle\nMiddle thermal note.\n"
            + ("filler text.\n" * 1200)
            + "# Ending\nEnding yield note.\n"
        )
        self.write(FIRST, doc)
        model = ChatModel(
            search_plan("Middle", targets=[(FIRST, "Opening capacitor"), (FIRST, "Middle")]),
            search_plan(targets=[(FIRST, "Opening capacitor"), (FIRST, "Middle")]),
            answer="Opening capacitor [S1].",
        )
        orig_search = self.retrieval.search
        call_no = 0

        def wrapped_search(*args, **kwargs):
            nonlocal call_no
            call_no += 1
            res = orig_search(*args, **kwargs)
            if call_no == 1:
                meta = {**res.metadata, "onnxUsed": True, "passageHits": 3, "scanLimited": True, "scanCount": 40}
                return dc_replace(res, limited=True, metadata=meta)
            meta = {**res.metadata, "onnxUsed": False, "passageHits": 2, "scanLimited": False, "scanCount": 10}
            return dc_replace(res, limited=False, metadata=meta)

        with patch.object(self.retrieval, "search", side_effect=wrapped_search):
            events, state = self.run_chat(model, "Opening capacitor", search_mode="deep")
        self.assert_done(events, state)
        # Round 2 accepted only "Middle"; round 3 rejected both previously tried focuses and stopped cleanly.
        plan_ends = [e.data for e in events if e.event_type == "node_end" and e.data["node"] == "plan_followup"]
        self.assertEqual(plan_ends[0]["action"], "search")
        self.assertEqual(plan_ends[0]["readTargets"], [FIRST])
        self.assertEqual(plan_ends[1]["action"], "answer")
        self.assertEqual(plan_ends[1]["readTargets"], [])
        self.assertEqual(state.retrieval_usage["searchRounds"], 2)
        # Multi-round search metadata preserves round-1 flags and sums passageHits.
        self.assertTrue(state.retrieval_usage["onnxUsed"])
        self.assertTrue(state.retrieval_usage["scanLimited"])
        self.assertEqual(state.retrieval_usage["passageHits"], 5)
        self.assertEqual(state.retrieval_usage["scanCount"], 40)
        # Round-2 hybrid_retrieve emits queries in both tool_call and node_end.
        ret_tools = [e.data for e in events if e.data.get("tool") == "hybrid_retrieve"]
        self.assertEqual(ret_tools[1]["queries"], ["Middle"])


class AdaptiveChatFrontendTests(unittest.TestCase):
    def test_search_mode_placement_and_live_and_saved_trace_under_csp(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "studio/web/index.html").read_text()
        model_controls = re.search(r'<div id="model-control"[^>]*>(.*?)</div>', html, re.S)[1]
        self.assertIn('<select id="chat-search-mode-select" aria-label="탐색 모드">', model_controls)
        self.assertIn('<option value="auto" selected>', model_controls)
        self.assertIn('<option value="fast">', model_controls)
        self.assertIn('<option value="deep">', model_controls)
        for name in ("chat.js", "app.js"):
            js = (root / "studio/web" / name).read_text()
            self.assertNotRegex(js, r"""innerHTML|outerHTML|\.style\.|setAttribute\(\s*["']style["']""")
        result = subprocess.run(
            ["node", "--input-type=module"], input=TRACE_DOM_SETUP + ADAPTIVE_TRACE, cwd=root,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


ADAPTIVE_TRACE = r"""
const noOp = () => {};
const trace = () => byId.get("chat-messages").querySelectorAll(".chat-dag-trace").at(-1);
const timeFor = node => trace().querySelector(`[data-node="${node}"]`).querySelector(".chat-dag-node-time").textContent;
const searchMode = element("select");
searchMode.value = "deep";
byId.set("chat-search-mode-select", searchMode);
state.mode = "project";
globalThis.fetch = async (_url, options) => {
  assert.equal(JSON.parse(options.body).searchMode, "deep");
  assert.equal(JSON.parse(options.body).sourceScope, undefined);
  return { ok: true, body: {} };
};

const terms = ["PKG Warpage", "<expanded query>"];
const usage = { searchMode: "deep", searchRounds: 3, followupQueries: terms,
  timings: { nodes: { hybrid_retrieve: 60, read_and_expand: 12, plan_followup: 10,
    synthesize_answer: 2, verify_citations: 1, classify_query: 1 } } };
const fastUsage = { searchMode: "fast", searchRounds: 1, followupQueries: [],
  timings: { nodes: { hybrid_retrieve: 15, read_and_expand: 4, synthesize_answer: 2,
    verify_citations: 1, classify_query: 1 } } };
const earlyDeepUsage = { searchMode: "deep", searchRounds: 1, followupQueries: [],
  timings: { nodes: { hybrid_retrieve: 18, read_and_expand: 5, plan_followup: 6,
    synthesize_answer: 2, verify_citations: 1, classify_query: 1 } } };
const controller = createChatController({
  $: id => byId.get(id), state, element,
  actionButton: (label, _fn, cls) => element("button", label, cls),
  copyButton: (label, _fn, cls) => element("button", label, cls),
  clearElement: el => el.replaceChildren(),
  apiGet: async url => {
    if (url.endsWith("fast-vs-deep")) {
      return { id: "fast-vs-deep", messages: [
        { role: "assistant", content: "빠른 응답", receipts: [], readPaths: ["wiki/a.md"], retrievalUsage: fastUsage },
        { role: "assistant", content: "심층 조기 종료", receipts: [], readPaths: ["wiki/a.md"], retrievalUsage: earlyDeepUsage },
      ] };
    }
    return { id: "adaptive", messages: [
      { role: "assistant", content: "근거 부족", receipts: [], readPaths: [], retrievalUsage: usage }
    ] };
  },
  readEvents: async function* () {
    for (let round = 1; round <= 3; round++) {
      yield { eventType: "node_start", payload: { node: "hybrid_retrieve", round } };
      if (round === 2) {
        yield { eventType: "tool_call", payload: { tool: "hybrid_retrieve", round, candidateCount: 1, queries: [terms[0]] } };
      }
      yield { eventType: "node_end", payload: { node: "hybrid_retrieve", round, durationMs: round * 10 } };
      yield { eventType: "node_start", payload: { node: "read_and_expand", round } };
      if (round === 1) {
        yield { eventType: "tool_call", payload: { tool: "read_document", round, path: "wiki/first.md", reRead: false, chars: 1200, durationMs: 2 } };
      } else if (round === 2) {
        yield { eventType: "tool_call", payload: { tool: "read_document", round, path: "wiki/first.md", reRead: true, focus: "Later Yield", chars: 800, durationMs: 2 } };
      }
      yield { eventType: "node_end", payload: { node: "read_and_expand", round, durationMs: round * 2 } };
      if (round === 1) assert.equal(trace().querySelectorAll(".chat-dag-node").length, 5);
      if (round === 2) {
        assert.equal(trace().querySelector(".chat-dag-round").textContent, "2라운드");
        assert.equal(trace().querySelector(".chat-dag-reread").textContent, "재열람");
        const rereadItem = trace().querySelectorAll(".chat-dag-doc-item").find(el => el.dataset.reread === "true");
        assert.ok(rereadItem);
        assert.match(rereadItem.querySelector(".chat-dag-doc-meta").textContent, /Later Yield/);
        assert.equal(trace().querySelector(".chat-dag-section-label").textContent, "읽은 문서 (1)");
      }
      if (round < 3) {
        yield { eventType: "node_start", payload: { node: "plan_followup", round } };
        yield { eventType: "llm_status", payload: { phase: "planning_followup", waitSeconds: 1 } };
        yield { eventType: "node_end", payload: {
          node: "plan_followup", round, action: "search", durationMs: 5, queries: [terms[round - 1]],
        } };
      }
    }
    assert.equal(trace().querySelectorAll(".chat-dag-node").length, 6);
    assert.equal(trace().querySelector(".chat-dag-mode").textContent, "심층");
    assert.equal(trace().querySelector(".chat-dag-round").textContent, "3라운드");
    assert.equal(trace().querySelector(".chat-dag-followup-queries").children.length, 2);
    assert.equal(timeFor("hybrid_retrieve"), "60ms");
    assert.equal(timeFor("read_and_expand"), "12ms");
    assert.equal(timeFor("plan_followup"), "10ms");
    yield { eventType: "node_start", payload: { node: "synthesize_answer" } };
    yield { eventType: "token", payload: { text: "근거 부족" } };
    assert.doesNotMatch(trace().querySelector(".chat-dag-headline").textContent, /첫 토큰/);
    yield { eventType: "done", payload: { conversationId: "adaptive", retrievalUsage: usage } };
  },
  showToast: noOp, reportError: error => { throw error; }, openDocument: noOp,
  citationRow: () => element("div"), answerMarkdown: text => element("p", text),
  formatAnswerForCopy: text => text, appendUsageBar: noOp, renderGraphPanel: noOp,
  renderReceiptsInspector: noOp, updatePromoteButtonVisibility: noOp,
  refreshConversations: async () => {}, switchTab: noOp, destroyMiniLooms: noOp, restoreMiniCards: noOp,
  chatLoomCards: new Map(), nearChatBottom: () => false, reducedMotion: () => true,
});
await controller.sendChatMessage("패키징 휨");
assert.equal(trace().dataset.state, "done");
assert.equal(trace().querySelector(".chat-dag-mode").dataset.mode, "deep");
state.conversations = [{ id: "adaptive", title: "Saved" }, { id: "fast-vs-deep", title: "Modes" }];
await controller.loadConversation("adaptive");
assert.equal(trace().open, false);
assert.equal(trace().querySelectorAll(".chat-dag-node").length, 6);
assert.equal(trace().querySelector(".chat-dag-mode").textContent, "심층");
assert.equal(trace().querySelector(".chat-dag-round").textContent, "3라운드");
assert.deepEqual(trace().querySelector(".chat-dag-followup-queries").children.map(chip => chip.textContent), terms);
assert.equal(timeFor("hybrid_retrieve"), "60ms");
assert.equal(timeFor("plan_followup"), "10ms");
await controller.loadConversation("fast-vs-deep");
const traces = byId.get("chat-messages").querySelectorAll(".chat-dag-trace");
assert.equal(traces.length, 2);
assert.equal(traces[0].querySelector(".chat-dag-mode").textContent, "빠른");
assert.equal(traces[0].querySelector(".chat-dag-mode").dataset.mode, "fast");
assert.equal(traces[0].querySelectorAll(".chat-dag-node").length, 5);
assert.equal(traces[1].querySelector(".chat-dag-mode").textContent, "심층");
assert.equal(traces[1].querySelector(".chat-dag-mode").dataset.mode, "deep");
assert.equal(traces[1].querySelectorAll(".chat-dag-node").length, 6);
"""
