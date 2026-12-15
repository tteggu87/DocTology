"""Loom ingest events at the graph and HTTP streaming boundaries."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.graphs.ingest_graph import WikiIngestGraph


class TestLoomStream(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: "# Draft"))
        self.addCleanup(self.app.close)

    def source(self, name, markdown):
        path = "raw/" + name + ".md"
        (self.root / path).write_text(markdown, encoding="utf-8")
        return path

    def serve(self):
        self.server = create_server(self.app)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def post(self, operation, body):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", f"/api/v2/ingest/{operation}/stream", json.dumps(body),
                     {"X-Studio-Token": self.app.token})
        return conn.getresponse()

    def frames(self, response):
        self.assertEqual(response.status, 200)
        for header, value in (("Content-Type", "text/event-stream; charset=utf-8"),
                              ("Cache-Control", "no-store"), ("Connection", "close"),
                              ("X-Content-Type-Options", "nosniff")):
            self.assertEqual(response.getheader(header), value)
        while line := response.readline():
            name = line.decode().strip().removeprefix("event: ")
            data = json.loads(response.readline().decode().removeprefix("data: "))
            self.assertEqual(response.readline(), b"\n")
            yield name, data

    def test_live_draft_reaches_client_while_another_worker_is_blocked(self):
        fast = self.source("fast", "# Fast\n\nEvidence A.")
        slow = self.source("slow", "# Slow\n\nEvidence B.")
        release = threading.Event()
        requests = []
        shared = "wiki/shared.md"

        def draft(req):
            requests.append(req)
            if "semantic merge worker" in req.messages[0].content:
                return json.dumps({"merged_markdown": "# Combined\n\nEvidence A and B."})
            if slow in req.messages[-1].content and not release.wait(8):
                raise RuntimeError("Client did not receive the first draft during fan-out")
            return json.dumps({"action": "project", "target_path": shared, "markdown": "# Result"})

        self.app.llm = CallableLLMClient(draft)
        self.serve()
        self.addCleanup(release.set)
        resp = self.post("start", {"sourcePaths": [fast, slow], "autonomous": True,
                                   "incremental": True, "model": "loom", "reasoningEffort": ""})
        events = []
        for name, data in self.frames(resp):
            events.append((name, data))
            if name == "unit_drafted" and data["rawPath"] == fast:
                release.set()
        self.assertTrue(release.is_set())
        names = [name for name, _ in events]
        nodes = [(name, data.get("node")) for name, data in events]
        reconcile = nodes.index(("node_start", "reconcile_conflicts"))
        drafted = [data for i, (name, data) in enumerate(events) if name == "unit_drafted" and i < reconcile]
        self.assertEqual(names.count("unit_drafted"), 2)
        self.assertEqual([(d["rawPath"], d["title"]) for d in drafted], [(fast, "Fast"), (slow, "Slow")])
        self.assertEqual(len({d["unitId"] for d in drafted}), 2)
        for data in drafted:
            self.assertEqual((data["action"], data["status"], data["targetPath"]), ("project", "drafted", shared))
        merged = events[nodes.index(("node_end", "reconcile_conflicts"))][1]
        self.assertEqual(merged["mergedTargets"], [shared])
        self.assertEqual(merged["conflicts"][0]["sources"], [fast, slow])
        self.assertEqual(merged["conflicts"][0]["targetPath"], shared)
        self.assertLess(names.index("certified"), nodes.index(("node_end", "refresh_retrieval")))
        name, state = events[-1]
        self.assertEqual((name, state["status"], state["autonomous"], state["incremental"]),
                         ("done", "certified", True, True))
        self.assertEqual({d["runId"] for d in drafted}, {state["run_id"]})
        self.assertTrue(all((r.model, r.reasoning_effort) == ("loom", "") for r in requests))

    def test_incremental_preflight_and_unit_counts_include_only_active_sources(self):
        old = self.source("old", "# Already certified\n")
        new = self.source("new", "# First\n\n" + "A" * 50 + "\n\n# Second\n\nB.\n")
        graph = self.app.create_ingest_graph()
        graph.max_unit_bytes = 64
        self.assertEqual(graph.start([old]).status, "certified")
        for paths, active, skipped in (([old, new], [new], [old]), ([old, new], [], [old, new])):
            with self.subTest(active=active):
                events = [e for e, _ in graph.start_stream(paths, incremental=True)]
                ends = {e.data["node"]: e.data for e in events if e.event_type == "node_end"}
                preflight = ends["preflight_and_plan"]
                self.assertEqual((preflight["sourcePaths"], preflight["skippedSources"]), (active, skipped))
                if active:
                    self.assertEqual(ends["plan_units"]["unitCountsBySource"], {new: 2})
                    self.assertEqual(ends["plan_units"]["unitCount"], 2)
                    self.assertEqual(len([e for e in events if e.event_type == "unit_drafted"]), 2)
                else:
                    self.assertNotIn("plan_units", ends)
                    self.assertEqual(events[-1].event_type, "certified")

    def test_fallback_fills_only_the_missing_unit(self):
        path = self.source("source", "# First\n\n" + "Alpha." * 6000 + "\n\n# Second\n\n" + "Beta." * 6000)
        original = WikiIngestGraph.start_stream

        def drop_one(graph, *args, **kwargs):
            for event, state in original(graph, *args, **kwargs):
                if event.event_type != "unit_drafted" or event.data["title"] != "Second":
                    yield event, state

        self.serve()
        with patch.object(WikiIngestGraph, "start_stream", drop_one):
            events = list(self.frames(self.post("start", {"sourcePaths": [path]})))
        drafts = [d for name, d in events if name == "unit_drafted"]
        self.assertEqual([d["title"] for d in drafts], ["First", "Second"])
        self.assertEqual([name for name, _ in events[-2:]], ["unit_drafted", "done"])
        self.assertCountEqual([d["unitId"] for d in drafts], events[-1][1]["completed_unit_ids"])

    def test_repair_and_quarantine_identify_the_affected_pages(self):
        good = self.source("fixable", "# Fixable\n")
        bad = self.source("broken", "# Broken\n")

        def draft(req):
            if "repair worker" in req.messages[0].content:
                return json.dumps({"files": {"wiki/fixable.md": "# Repaired"}})
            target = "wiki/fixable.md" if good in req.messages[-1].content else "wiki/broken.md"
            return json.dumps({"target_path": target, "markdown": "# Note\n[Missing](./missing.md)"})

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        graph.max_retries = 1
        events = [e for e, _ in graph.start_stream([good, bad], autonomous=True)]
        repairs = [e for e in events if e.data.get("node") == "repair_node"]
        self.assertEqual([e.event_type for e in repairs], ["node_start", "node_end"])
        self.assertEqual(repairs[-1].data["repairedTargets"], ["wiki/fixable.md"])
        quarantine = next(e.data for e in events if e.event_type == "quarantined")
        self.assertEqual(quarantine["quarantinedTargets"], quarantine["targets"])
        target, = quarantine["quarantinedTargets"]
        self.assertEqual(target["targetPath"], "wiki/broken.md")
        self.assertTrue(target["errors"])
        certified = next(e.data for e in events if e.event_type == "certified")
        self.assertEqual(certified["runId"], quarantine["runId"])
        self.assertEqual(certified["writtenTargets"], ["wiki/fixable.md"])

    def test_resume_stream_approves_checkpoint_and_preserves_http_validation(self):
        path = self.source("review", "# Review\n\nEvidence.")
        self.serve()
        start = list(self.frames(self.post("start", {"sourcePaths": [path], "requireReview": True})))
        name, paused = start[-1]
        self.assertEqual((name, paused["status"], paused["require_review"]), ("done", "interrupted", True))
        self.assertIsNone(paused["reasoning_effort"])
        approve = {"runId": paused["run_id"], "decision": "approve", "feedback": "Reviewed",
                   "expectedRoot": str(self.root), "model": "review-model", "reasoningEffort": "high"}
        for override, status in (({"runId": "missing"}, 404), ({"decision": "wrong"}, 400),
                                 ({"expectedRoot": "another vault"}, 409)):
            response = self.post("resume", {**approve, **override})
            self.assertEqual(response.status, status)
            self.assertIn("error", json.load(response))
        events = list(self.frames(self.post("resume", approve)))
        stages = [(name, data.get("node")) for name, data in events]
        apply = stages.index(("node_start", "single_writer_apply"))
        seal = stages.index(("node_start", "seal_and_certify"))
        self.assertLess(apply, seal)
        self.assertLess(seal, stages.index(("certified", None)))
        self.assertNotIn(("unit_drafted", None), stages)
        self.assertNotIn(("interrupted", None), stages)
        name, state = events[-1]
        self.assertEqual((name, state["status"], state["review_feedback"]), ("done", "certified", "Reviewed"))
        self.assertEqual((state["model"], state["reasoning_effort"]), ("review-model", "high"))
        self.assertEqual(state, self.app.store.get_graph_run(paused["run_id"])["state"])
        terminal = self.post("resume", approve)
        self.assertEqual(terminal.status, 400)
        self.assertIn("already terminal", json.load(terminal)["error"])
