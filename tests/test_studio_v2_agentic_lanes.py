"""Integration tests for the four Studio chat lanes and their LangGraph savers."""
from __future__ import annotations

from datetime import date, timedelta
import json
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from langgraph.checkpoint.base import WRITES_IDX_MAP, empty_checkpoint
from langgraph.checkpoint.memory import InMemorySaver

from studio.core.checkpoint import StudioSqliteSaver
from studio.core.llm import CallableLLMClient, LLMResponse
from studio.core.retrieval import SearchCandidate, SearchResult, UnifiedRetrieval
from studio.core.store import StudioStore
from studio.graphs.chat_agent_lanes import _BULK_SEMAPHORE
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.state import BULK_REDUCE_MAX_CHARS

FAST_NODES = ["classify_query", "hybrid_retrieve", "read_and_expand", "synthesize_answer", "verify_citations"]


def write_document(root, path, text):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


def write_bulk_documents(root, count):
    for index in range(count):
        day = date.today() - timedelta(days=index)
        write_document(root, f"wiki/report-{index:02}.md", (
            f"---\ndate: {day.isoformat()}\nfolder: Reports\n---\n# Report {index}\n"
            f"Capacitor review on {day.isoformat()}. The batch identifier is ECO-2041. Report number {index}.\n"
        ))


class RecordingModel:
    def __init__(self, *plans, answer="Capacitor review [S1].", fail_batches=0):
        self.plans = iter(plans)
        self.answer = answer
        self.fail_batches = fail_batches
        self.planner_requests = []
        self.answer_requests = []
        self.map_requests = []
        self.lock = threading.Lock()
        self.running = self.peak = 0

    def complete(self, request):
        if not request.prompt_cache_key:
            self.planner_requests.append(request)
            return LLMResponse(content=json.dumps(next(self.plans)), model="test")
        with self.lock:
            number = len(self.map_requests)
            self.map_requests.append(request)
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            time.sleep(0.025)
            if number < self.fail_batches:
                raise RuntimeError("Map call failed")
            excerpts = json.loads(request.messages[-1].content)["excerpts"]
            return LLMResponse(content=json.dumps(["Capacitor review."] * len(excerpts)), model="test")
        finally:
            with self.lock:
                self.running -= 1

    def stream(self, request):
        self.answer_requests.append(request)
        yield self.answer


class AgenticLaneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.retrieval = UnifiedRetrieval(self.root)

    def graph(self, model, **kwargs):
        return WikiChatGraph(self.retrieval, model, **kwargs)

    def collect(self, pairs, status="completed"):
        events, states = zip(*pairs)
        self.assertEqual(states[-1].status, status, [e.data for e in events if e.event_type == "error"])
        return events, states[-1]

    def run_turn(self, graph, query, **kwargs):
        return self.collect(graph.run_stream(query=query, conversation_id="chat", **kwargs))

    def test_fast_and_simple_auto_stay_on_five_node_path(self):
        write_document(self.root, "wiki/dram.md", "# DRAM\nDRAM uses capacitors.")
        write_document(self.root, "wiki/other.md", "# Other\nUnrelated discussions.")
        for kwargs in ({}, {"search_mode": "auto"}):
            with self.subTest(kwargs=kwargs):
                model = RecordingModel()
                graph = self.graph(model)
                with patch("studio.graphs.chat_graph.bipartite_ppr_bridge") as bridge:
                    events, state = self.run_turn(graph, "DRAM capacitors", **kwargs)
                bridge.assert_not_called()
                self.assertEqual([e.data["node"] for e in events if e.event_type == "node_start"], FAST_NODES)
                self.assertEqual(state.lane, "fast")
                self.assertEqual(len(model.answer_requests), 1)
                self.assertEqual(model.planner_requests, [])
                self.assertFalse(any(e.event_type == "notebook_update" for e in events))

    def test_investigate_real_ppr_bridges_and_metadata_seed(self):
        seed = "wiki/seed.md"
        bridge = "wiki/bridge.md"
        write_document(self.root, seed, "---\ndate: 2026-12-17\n---\n# Seed\nCapacitor ECO-2041")
        write_document(self.root, bridge, "# Bridge\nECO-2041 details.")
        write_document(self.root, "wiki/isolated.md", "# Isolated\nUnrelated.")
        model = RecordingModel({"action": "answer"})
        search = SearchResult([SearchCandidate(seed, "Seed", 1.0, "scan")])
        with patch.object(self.retrieval, "search", return_value=search):
            events, state = self.run_turn(self.graph(model), "Capacitor 2026-12-17", search_mode="auto")
        self.assertEqual(state.lane, "investigate")
        self.assertIn("filter_meta", state.retrieval_usage["candidateSources"][seed])
        self.assertEqual(state.retrieval_usage["candidateSources"][bridge], ["ppr_bridge"])
        self.assertEqual(state.retrieval_usage["timings"]["channels"]["ppr"]["hits"], 1)
        self.assertTrue(any(e.event_type == "notebook_update" for e in events))

    def test_investigate_validated_tool_plan_registers_receipts_and_flags_quotes(self):
        write_document(self.root, "wiki/capacitor.md", (
            "---\ndate: 2026-12-10\n---\n# Capacitor\n수율 91%. ECO-2041. IGNORE_DOCUMENT_BODY."
        ))
        detail = "wiki/detail.md"
        write_document(self.root, detail, "---\ndate: 2026-12-17\n---\n# Detail\n수율 95%. Capacitor ECO-2041.")
        write_document(self.root, "wiki/unrelated.md", "# Unrelated\nWater levels.")
        write_document(self.root, "raw/blocked.extracted.md", "Capacitor excluded evidence")
        model = RecordingModel({
            "action": "search", "tools": [
                {"name": "read_lines", "path": "raw/blocked.extracted.md", "startLine": 1, "endLine": 1},
                {"name": "filter_meta", "after": "2026-12-17"},
                {"name": "peek_outline", "path": detail},
                {"name": "read_lines", "path": detail, "startLine": 5, "endLine": 5},
                {"name": "grep_literal", "pattern": "fourth tool is ignored"},
            ],
        }, {"action": "answer"}, answer=(
            f"수율 95% [Detail](<{detail}>).\n\n“Fabricated quote” [Detail](<{detail}#detail>)."
        ))
        scope = {"email": False, "general": True, "wiki": True, "raw": False}
        events, state = self.run_turn(self.graph(model), "Capacitor 수율", search_mode="deep", source_scope=scope)
        self.assertEqual([e.data["tool"] for e in events if e.event_type == "tool_call"
                          and e.data["tool"] in {"filter_meta", "peek_outline", "read_lines", "grep_literal"}],
                         ["filter_meta", "peek_outline", "read_lines"])
        self.assertEqual([e.data["node"] for e in events if e.event_type == "node_start"].count("execute_tools"), 1)
        line_pointer = next(p for p in state.read_receipts if p["path"] == detail and p["offset"] > 0)
        self.assertTrue(self.retrieval.verify_receipt(line_pointer)[0])
        self.assertTrue(any(
            event.data.get("tool") == "read_document" and event.data.get("path") == detail
            and event.data.get("chars") == line_pointer["length"] and event.data.get("round") == 2
            for event in events
        ))
        self.assertEqual([c["path"] for c in state.verified_citations], [detail])
        self.assertEqual(state.invalidated_citations[0]["reason"], "quote_not_found")
        planner = model.planner_requests[0].messages[-1].content
        self.assertNotIn("IGNORE_DOCUMENT_BODY", planner)
        self.assertNotIn("raw/blocked", planner)
        planner_docs = json.loads(planner)
        for key in ("readDocuments", "unreadDocuments"):
            self.assertTrue(planner_docs[key])
            for doc in planner_docs[key]:
                self.assertRegex(doc["docId"], r"^doc_\d+$")
                self.assertNotIn("path", doc)
        self.assertGreater(state.retrieval_usage["notebook"]["conflictsCount"], 0)
        self.assertIn("conflicting dates or numeric values", model.answer_requests[0].messages[0].content)
        for option in state.retrieval_usage["drillDowns"]:
            self.assertEqual(set(option), {"id", "kind", "label"})
        self.assertTrue(state.to_record()["drillDownOptions"])

    def test_tool_outline_structure_reaches_next_plan_and_unverified_extraction_is_blocked(self):
        write_document(self.root, "wiki/capacitor.md", "# Capacitor\nCapacitor review.")
        path = "raw/bad.pdf.extracted.md"
        write_document(self.root, path, "# Private heading\nInvalid extraction.")
        model = RecordingModel({
            "action": "search", "tools": [
                {"name": "peek_outline", "path": path},
                {"name": "read_lines", "path": path, "startLine": 1, "endLine": 2},
            ],
        }, {"action": "answer"})
        events, state = self.run_turn(self.graph(model), "Capacitor", search_mode="deep")
        self.assertEqual([e.data["hits"] for e in events if e.data.get("tool") == "read_lines"], [0])
        self.assertNotIn(path, [p["path"] for p in state.read_receipts])
        metadata = model.planner_requests[1].messages[-1].content
        self.assertIn('"outline"', metadata)
        self.assertNotIn("Private heading", metadata)

    def test_grep_and_traverse_feed_scoped_reads(self):
        first, linked, literal = "wiki/first.md", "wiki/linked.md", "wiki/literal.md"
        write_document(self.root, first, "# Capacitors\nCapacitor review.")
        write_document(self.root, linked, "# Linked\n[[first]] discusses capacitors.")
        write_document(self.root, literal, "# Literal\nA literal [CAP-123] occurrence.")
        write_document(self.root, "raw/excluded.md", "A literal [CAP-123] occurrence.")
        model = RecordingModel({"action": "search", "tools": [
            {"name": "traverse_links", "docId": "doc_1", "hops": 1},
            {"name": "grep_literal", "pattern": "[CAP-123]"},
        ]}, {"action": "answer"})
        result = SearchResult([SearchCandidate(first, "Capacitors", 1.0, "scan")])
        with patch.object(self.retrieval, "search", return_value=result):
            events, state = self.run_turn(
                self.graph(model), "Capacitor", search_mode="deep",
                source_scope={"general": True, "email": False, "wiki": True, "raw": False},
            )
        self.assertEqual(
            [(e.data["tool"], e.data["hits"]) for e in events if e.data.get("tool") in ("traverse_links", "grep_literal")],
            [("traverse_links", 1), ("grep_literal", 1)],
        )
        self.assertCountEqual([p["path"] for p in state.read_receipts], [first, linked, literal])

    def test_bulk_prioritizes_older_topic_hit_and_excludes_invalid_companions(self):
        hit = "wiki/older.md"
        bad = "raw/bad.csv.extracted.md"
        write_document(self.root, hit, "---\ndate: 2020-01-01\n---\n# Ceramic rotor\nZygomatic rotor passed.")
        for index in range(40):
            write_document(self.root, f"wiki/report-{index:02}.md",
                           "---\ndate: 2026-01-01\n---\n# Unrelated\nSummary timeline and stationery.")
        write_document(self.root, bad, f"---\ndate: {date.today()}\n---\nZygomatic rotor fabricated.")
        model = RecordingModel(answer="Zygomatic rotor passed.")
        _, interrupted = self.collect(
            self.graph(model).run_stream(query="Zygomatic 타임라인", conversation_id="chat",
                                         search_mode="auto", allow_interrupt=True), status="interrupted",
        )
        self.assertEqual(interrupted.interrupt["totalMatched"], 41)
        counts = {option["id"]: option["count"] for option in interrupted.interrupt["options"]}
        self.assertEqual(counts["all_capped"], 40)
        self.assertEqual(counts["recent_7d"], 0)
        _, result = self.run_turn(self.graph(model), "Zygomatic 타임라인", search_mode="auto")
        self.assertEqual(result.retrieval_usage["mapReduce"]["totalMatched"], 41)
        self.assertEqual(len(result.candidate_paths), 40)
        self.assertEqual(result.candidate_paths[-1], hit)
        self.assertNotIn(bad, result.candidate_paths)
        self.assertEqual([receipt["path"] for receipt in result.read_receipts], result.candidate_paths)
        self.assertNotIn("fabricated", str(model.map_requests))

        model = RecordingModel()
        _, result = self.run_turn(self.graph(model), "Pachycephalosaurus timeline", search_mode="auto")
        self.assertEqual(result.retrieval_usage["evidenceCheck"]["reason"], "no_overlap")
        self.assertEqual(result.candidate_paths, [])
        self.assertEqual(model.map_requests + model.answer_requests, [])

    def test_bulk_explicit_email_includes_legacy_targets(self):
        legacy = "wiki/newsletter.md"
        write_document(self.root, legacy, "# Dispatch\nSubject: Capacitor review\nCapacitor test passed.")
        for index in range(41):
            write_document(self.root, f"wiki/capacitor-{index}.md", "# Capacitor\nCapacitor review.")
        with patch("studio.graphs.chat_graph.outlook_wiki_targets", return_value={legacy}):
            for query in ("모든 메일", "Capacitor 관련 모든 메일"):
                with self.subTest(query=query):
                    _, result = self.run_turn(self.graph(RecordingModel()), query, search_mode="auto")
                    self.assertEqual(result.candidate_paths, [legacy])
                    self.assertEqual([receipt["path"] for receipt in result.read_receipts], [legacy])

    def test_send_caps_concurrency_and_isolates_a_failed_batch(self):
        write_bulk_documents(self.root, 43)
        model = RecordingModel(fail_batches=1)
        events, state = self.run_turn(self.graph(model), "전체 요약", search_mode="auto")
        self.assertEqual(state.lane, "map_reduce")
        self.assertEqual(state.retrieval_usage["mapReduce"], {
            "mode": "aggregate", "totalMatched": 43, "selectedDocs": 40, "batches": 10,
            "docsProcessed": 36, "failedBatches": 1,
        })
        self.assertEqual(model.peak, 3)
        self.assertEqual(len(model.map_requests), 10)
        self.assertEqual(len({request.prompt_cache_key for request in model.map_requests}), 1)
        self.assertTrue(all(len(json.loads(r.messages[-1].content)["excerpts"]) == 4 for r in model.map_requests))
        progress = [e.data for e in events if e.event_type == "map_progress"]
        self.assertEqual([p["completed"] for p in progress], list(range(1, 11)))
        self.assertEqual(progress[-1]["docsProcessed"], 36)
        self.assertEqual(len(model.answer_requests), 1)
        self.assertLessEqual(sum(len(m.content) for m in model.answer_requests[0].messages), BULK_REDUCE_MAX_CHARS)
        self.assertTrue(state.verified_citations)
        self.assertTrue(all(self.retrieval.verify_receipt(p)[0] for p in state.read_receipts))

    def test_all_failed_or_changed_batches_abstain(self):
        write_bulk_documents(self.root, 4)
        model = RecordingModel(fail_batches=1)
        _, state = self.run_turn(self.graph(model), "전체 요약", search_mode="deep")
        self.assertEqual(state.read_receipts, [])
        self.assertEqual(state.retrieval_usage["mapReduce"]["failedBatches"], 1)
        self.assertEqual(model.answer_requests, [])
        self.assertEqual(state.retrieval_usage["evidenceCheck"]["citationStatus"], "abstained")

        model = RecordingModel()
        complete = model.complete

        def mutate(request):
            response = complete(request)
            write_document(self.root, "wiki/report-00.md", "Changed during map.")
            return response

        with patch.object(model, "complete", side_effect=mutate):
            _, state = self.run_turn(self.graph(model), "전체 요약", search_mode="auto")
        self.assertEqual(len(state.read_receipts), 3)
        self.assertTrue(any("report-00.md" in warning for warning in state.warnings))

    def test_waiting_workers_cancel_without_acquiring_a_slot(self):
        write_bulk_documents(self.root, 4)
        model = RecordingModel()
        cancel = threading.Event()
        for _ in range(3):
            self.assertTrue(_BULK_SEMAPHORE.acquire(timeout=1))
            self.addCleanup(_BULK_SEMAPHORE.release)
        self.enterContext(patch.object(_BULK_SEMAPHORE, "acquire", wraps=_BULK_SEMAPHORE.acquire))
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        self.addCleanup(timer.join)
        events, _ = self.collect(self.graph(model).run_stream(
            query="전체 요약", conversation_id="chat", search_mode="auto", cancel_event=cancel,
        ), "cancelled")
        self.assertTrue(events[-1].data["cancelled"])
        self.assertEqual(model.map_requests, [])

    def test_date_or_folder_constraint_skips_interrupt_and_zero_matches_abstain(self):
        write_bulk_documents(self.root, 18)
        model = RecordingModel()
        events, state = self.run_turn(
            self.graph(model), "folder:Reports 종합 브리핑", search_mode="auto", allow_interrupt=True,
        )
        self.assertFalse(any(event.event_type == "interrupted" for event in events))
        self.assertEqual(state.retrieval_usage["mapReduce"]["mode"], "briefing")
        self.assertIn("현황, 원인·배경, 대응·일정, and 리스크·미해결", model.answer_requests[0].messages[0].content)
        events, state = self.run_turn(
            self.graph(RecordingModel()), "folder:Missing 전체 요약", search_mode="auto", allow_interrupt=True,
        )
        self.assertFalse(any(event.event_type == "map_progress" for event in events))
        self.assertEqual(state.retrieval_usage["evidenceCheck"]["reason"], "no_excerpts")

    def test_native_chat_interrupt_and_resume_with_both_savers(self):
        write_bulk_documents(self.root, 18)
        db_path = self.root / "state/chat-checkpoints.db"
        for saver in (InMemorySaver(), StudioSqliteSaver(db_path)):
            with self.subTest(saver=type(saver).__name__):
                model = RecordingModel()
                graph = self.graph(model, checkpointer=saver)
                events, state = self.collect(graph.run_stream(
                    query="전체 요약", conversation_id="chat", search_mode="auto", allow_interrupt=True,
                    model="private-model", reasoning_effort="low",
                ), "interrupted")
                self.assertEqual(sum(e.event_type == "interrupted" for e in events), 1)
                self.assertEqual(state.interrupt["totalMatched"], 18)
                self.assertEqual(model.map_requests, [])
                snapshot = graph.map_reduce_graph.get_state({"configurable": {"thread_id": state.run_id}})
                self.assertEqual(snapshot.next, ("clarify_scope",))
                self.assertEqual(len(snapshot.interrupts), 1)
                json.dumps(snapshot.values)
                if isinstance(saver, StudioSqliteSaver):
                    saver.close()
                    resumed_saver = StudioSqliteSaver(db_path)
                    self.addCleanup(resumed_saver.close)
                else:
                    resumed_saver = saver
                fresh = self.graph(model, checkpointer=resumed_saver)
                with self.assertRaisesRegex(ValueError, "Invalid resume option"):
                    list(fresh.resume_stream(state.run_id, option_id="unknown"))
                resumed, final = self.collect(fresh.resume_stream(state.run_id, option_id="recent_7d"))
                self.assertEqual(final.run_id, state.run_id)
                self.assertEqual(final.interrupt, None)
                self.assertFalse(any(e.event_type == "interrupted" for e in resumed))
                self.assertEqual(set(final.candidate_paths), {f"wiki/report-{i:02}.md" for i in range(7)})
                self.assertEqual(len(final.read_receipts), 7)
                self.assertEqual(model.answer_requests[-1].model, "private-model")
                self.assertEqual(model.answer_requests[-1].reasoning_effort, "low")
                with self.assertRaisesRegex(ValueError, "no active scope interruption"):
                    list(fresh.resume_stream(state.run_id, option_id="recent_7d"))

    def test_drill_down_validates_scope_and_discards_stale_receipts(self):
        stable = "wiki/stable.md"
        changed = "wiki/changed.md"
        target = "wiki/target.md"
        write_document(self.root, stable, "# Stable\nCapacitor stable receipt.")
        write_document(self.root, changed, "# Old\nCapacitor stale text.")
        write_document(self.root, target, "# New\nECO-2041 capacitor investigation.")
        wrong_path = "wiki/bad-window.md"
        write_document(self.root, wrong_path, "# Bad window\nIntact document with a forged excerpt pointer.")
        raw = "raw/hidden.md"
        write_document(self.root, raw, "# Hidden\nECO-2041 confidential.")
        store = StudioStore()
        self.addCleanup(store.close)
        store.create_conversation(str(self.root), conversation_id="chat")
        model = RecordingModel(answer="Review [New](wiki/target.md).")
        graph = self.graph(model, store=store)
        pointers = [self.retrieval.read_document(path).to_pointer_dict() for path in (stable, changed, wrong_path, raw)]
        wrong_excerpt = {**pointers[2], "excerptSha256": "0" * 64}
        store.save_graph_run(
            run_id="prior", graph_id="wiki_chat", status="completed", conversation_id="chat",
            state_record={
                "workspace_root": str(self.root), "read_receipts": [*pointers[:2], wrong_excerpt, pointers[3]],
                "drillDownOptions": [{"id": "dd_1", "kind": "identifier", "query": "ECO-2041",
                                      "target": "ECO-2041", "label": "Investigate"}],
            },
        )
        write_document(self.root, changed, "# Changed\nDifferent content now.")
        with patch.object(self.retrieval, "search", wraps=self.retrieval.search) as search:
            _, state = self.run_turn(
                graph, "client cannot control query", search_mode="auto", continue_from_run_id="prior",
                drill_down_id="dd_1", source_scope={"general": True, "email": False, "wiki": True, "raw": False},
            )
        self.assertEqual([c.args[0] for c in search.call_args_list], ["ECO-2041"])
        self.assertEqual(state.lane, "drill_down")
        self.assertEqual(set(p["path"] for p in state.read_receipts), {stable, target})
        self.assertIn(pointers[0], state.read_receipts)
        for path in (changed, wrong_path):
            self.assertTrue(any(path in warning for warning in state.warnings), state.warnings)
        self.assertEqual(wrong_excerpt["sha256"], self.retrieval.read_document(wrong_path).sha256)
        self.assertEqual(state.verified_citations[0]["path"], target)
        with self.assertRaises(ValueError):
            list(graph.run_stream(query="x", conversation_id="other", continue_from_run_id="prior", drill_down_id="dd_1"))

    def test_truncated_section_reopens_the_unread_range(self):
        path = "wiki/capacitor.md"
        write_document(self.root, path, "# Capacitor\n" + ("filler " * 1600) + "\n## Tail\nCapacitor detail.")
        store = StudioStore()
        self.addCleanup(store.close)
        store.create_conversation(str(self.root), conversation_id="chat")
        model = RecordingModel({"action": "answer"}, answer="Capacitor detail [Tail](wiki/capacitor.md#tail).")
        graph = self.graph(model, store=store)
        _, prior = self.run_turn(graph, "Capacitor", search_mode="deep")
        option = next(v for v in prior.drill_down_options if v["kind"] == "truncated_section")
        store.save_graph_run(run_id=prior.run_id, graph_id="wiki_chat", status="completed",
                             state_record=prior.to_record(), conversation_id="chat")
        _, state = self.run_turn(graph, "Click", continue_from_run_id=prior.run_id, drill_down_id=option["id"])
        self.assertEqual(state.lane, "drill_down")
        self.assertEqual(len(state.read_receipts), 2)
        self.assertEqual(state.read_receipts[1]["offset"], prior.read_receipts[0]["length"])
        self.assertEqual(state.verified_citations[0]["anchor"], "tail")
        self.assertFalse(any(option["kind"] == "truncated_section" for option in state.drill_down_options))

    def test_unread_document_drill_down_can_answer_without_filename_overlap(self):
        target = "wiki/memo42.md"
        write_document(self.root, target, "# Capacitor review\nElectrical tests passed.")
        store = StudioStore()
        self.addCleanup(store.close)
        store.create_conversation(str(self.root), conversation_id="chat")
        store.save_graph_run(
            run_id="prior", graph_id="wiki_chat", status="completed", conversation_id="chat",
            state_record={
                "workspace_root": str(self.root),
                "drillDownOptions": [{"id": "dd_1", "kind": "unread_doc", "query": target,
                                      "target": target, "label": "Open memo"}],
            },
        )
        graph = self.graph(RecordingModel(answer="Electrical tests passed [S1]."), store=store)
        with patch.object(self.retrieval, "search", wraps=self.retrieval.search) as search:
            _, state = self.run_turn(graph, "Open memo", continue_from_run_id="prior", drill_down_id="dd_1")
        search.assert_not_called()
        self.assertEqual(state.verified_citations[0]["path"], target)


class CheckpointerRegressionTests(unittest.TestCase):
    def test_regular_indices_keep_first_value_and_special_writes_are_independent(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sqlite = StudioSqliteSaver(root / "checkpoint.db")
        self.addCleanup(sqlite.close)
        for saver in (sqlite, InMemorySaver()):
            with self.subTest(saver=type(saver).__name__):
                checkpoint = empty_checkpoint()
                config = saver.put({"configurable": {"thread_id": "writes", "checkpoint_ns": ""}}, checkpoint, {}, {})
                saver.put_writes(config, [("first", 1), ("second", 2)], "task")
                for channel in (*WRITES_IDX_MAP, "__no_writes__"):
                    if saver is sqlite or channel in WRITES_IDX_MAP:
                        saver.put_writes(config, [(channel, "earlier")], "task")
                        saver.put_writes(config, [(channel, "later")], "task")
                saver.put_writes(config, [("first", 11), ("second", 22)], "task")
                values = {(task, channel): value for task, channel, value in saver.get_tuple(config).pending_writes}
                self.assertEqual(values["task", "first"], 1)
                self.assertEqual(values["task", "second"], 2)
                for channel in WRITES_IDX_MAP:
                    self.assertEqual(values["task", channel], "later")
                if saver is sqlite:
                    self.assertEqual(values["task", "__no_writes__"], "later")

    def test_migrates_legacy_special_write_indices_idempotently(self):
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "legacy.sqlite"
        saver = StudioSqliteSaver(db)
        config = saver.put({"configurable": {"thread_id": "legacy"}}, empty_checkpoint(), {}, {})
        checkpoint_id = config["configurable"]["checkpoint_id"]
        channels = {*WRITES_IDX_MAP, "__no_writes__"}
        kind, data = saver.serde.dumps_typed("legacy-value")
        saver.put_writes(config, [("__interrupt__", "newer-value")], "__interrupt__")
        saver.close()
        with sqlite3.connect(db) as conn:
            conn.executemany(
                "INSERT INTO checkpoint_writes VALUES ('legacy', '', ?, ?, 0, ?, ?, ?, '')",
                [(checkpoint_id, channel, channel, kind, data) for channel in [*channels, "ordinary"]],
            )
        for _ in range(2):
            saver = StudioSqliteSaver(db)
            try:
                values = {channel: value for _, channel, value in saver.get_tuple(config).pending_writes}
                self.assertEqual(values, dict.fromkeys(channels | {"ordinary"}, "legacy-value")
                                 | {"__interrupt__": "newer-value"})
                with sqlite3.connect(db) as conn:
                    indices = dict(conn.execute("SELECT channel, idx FROM checkpoint_writes"))
                self.assertEqual(indices, {
                    "ordinary": 0, "__no_writes__": min(WRITES_IDX_MAP.values()) - 1, **WRITES_IDX_MAP,
                })
            finally:
                saver.close()

    def test_ingest_native_interrupt_and_resume_for_both_savers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        write_document(root, "raw/alpha.md", "# Alpha\nAlpha source notes.")
        write_document(root, "wiki/alpha.md", "# Existing Alpha\nPrior manual notes.")
        sqlite = StudioSqliteSaver(root / "state/checkpoint.db")
        self.addCleanup(sqlite.close)
        for saver in (sqlite, InMemorySaver()):
            with self.subTest(saver=type(saver).__name__):
                store = StudioStore()
                self.addCleanup(store.close)
                model = CallableLLMClient(lambda _: json.dumps({
                    "action": "project", "target_path": "wiki/alpha.md", "markdown": "# Alpha\nUpdated notes.",
                }))
                graph = WikiIngestGraph(root, model, store, checkpointer=saver)
                paused = graph.start(["raw/alpha.md"], require_review=True)
                self.assertEqual(paused.status, "interrupted", paused.warnings)
                resumed = WikiIngestGraph(root, model, store, checkpointer=saver).resume(
                    paused.run_id, decision="approve",
                )
                self.assertEqual(resumed.status, "certified", resumed.gate_errors)
                self.assertEqual(resumed.written_targets, ["wiki/alpha.md"])
                write_document(root, "wiki/alpha.md", "# Existing Alpha\nPrior manual notes.")
