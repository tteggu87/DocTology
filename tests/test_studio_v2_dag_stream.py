"""Command Deck telemetry from the real LangGraph executor and HTTP event stream."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient


class TestIngestDagStream(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: "# Draft"))
        self.addCleanup(self.app.close)

    def source(self, name, markdown="Source text without a heading."):
        path = f"raw/{name}.md"
        (self.root / path).write_text(markdown, encoding="utf-8")
        return path

    def test_fan_out_lanes_and_fan_in(self):
        sources = [self.source(f"source-{i}", f"Evidence from source {i}.") for i in range(8)]
        barrier = threading.Barrier(4, timeout=5)

        def draft(_):
            barrier.wait()
            return "# Draft"

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        events = [event for event, _ in graph.start_stream(sources, parallelism=4)]
        ends = {e.data["node"]: e.data for e in events if e.event_type == "node_end"}
        for e in events:
            if e.event_type == "node_end":
                self.assertGreaterEqual(e.data["durationMs"], 0)
            if e.data.get("node") == "preflight_and_plan":
                self.assertEqual((e.data["parallelism"], e.data["activeSourceCount"]), (4, 8))
        stages = ["preflight_and_plan", "plan_units", "reconcile_conflicts", "review_gate",
                  "apply_and_gate", "refresh_retrieval"]
        for kind in ("node_start", "node_end"):
            self.assertEqual([e.data["node"] for e in events
                              if e.event_type == kind and e.data["node"] in stages], stages)
        apply = ends["apply_and_gate"]
        self.assertEqual((apply["status"], apply["quarantinedTargets"], apply["repairAttempts"],
                          apply["gateErrors"]), ("certified", [], 0, []))
        self.assertEqual(len(apply["writtenTargets"]), len(sources))
        plan = ends["plan_units"]
        self.assertEqual((plan["parallelism"], plan["unitCount"], plan["unitCountsBySource"]),
                         (4, 8, dict.fromkeys(sources, 1)))
        units = {u["unitId"]: u for u in plan["units"]}
        self.assertEqual([u["sourcePath"] for u in plan["units"]], sources)
        active = {}
        completed = set()
        peak = 0
        for e in events:
            d = e.data
            if e.event_type in {"unit_started", "unit_drafted"}:
                uid, slot = d["unitId"], d["workerSlot"]
                self.assertEqual({key: d[key] for key in units[uid]}, units[uid])
                self.assertEqual((d["parallelism"], d["title"]), (4, Path(d["sourcePath"]).stem))
                self.assertIn(slot, range(1, 5))
                if e.event_type == "unit_started":
                    self.assertNotIn(slot, active)
                    self.assertNotIn(uid, completed)
                    active[slot] = uid
                    peak = max(peak, len(active))
                else:
                    self.assertEqual(active.pop(slot), uid)
                    self.assertGreaterEqual(d["durationMs"], 0)
                    completed.add(uid)
            if e.event_type == "node_start" and d["node"] == "reconcile_conflicts":
                self.assertEqual(completed, units.keys())
                self.assertFalse(active)
        self.assertEqual(peak, 4)
        self.assertEqual(completed, units.keys())

    def test_failed_worker_releases_its_lane(self):
        sources = [self.source("broken", "# Broken"), self.source("next")]
        graph = self.app.create_ingest_graph()
        observed_pools = []

        def draft(request):
            if "raw/broken.md" in request.messages[-1].content:
                observed_pools.append(graph._slot_pools["failure-test"])
                raise RuntimeError("draft unavailable")
            return "# Draft"

        graph.llm = CallableLLMClient(draft)
        events = [e for e, _ in graph.start_stream(sources, run_id="failure-test", parallelism=0)]
        workers = [e for e in events if e.event_type.startswith("unit_")]
        self.assertEqual([e.event_type for e in workers],
                         ["unit_started", "unit_failed", "unit_started", "unit_drafted"])
        self.assertTrue(all((e.data["parallelism"], e.data["workerSlot"]) == (1, 1) for e in workers))
        failure = workers[1].data
        self.assertEqual(failure, {**workers[0].data, "durationMs": failure["durationMs"],
                                   "error": "draft unavailable"})
        self.assertGreaterEqual(failure["durationMs"], 0)
        self.assertEqual(observed_pools[0].get_nowait(), 1)
        self.assertTrue(observed_pools[0].empty())
        self.assertFalse(graph._slot_pools)
        self.assertEqual(events[-1].event_type, "error")

    def test_resume_uses_checkpoint_parallelism(self):
        graph = self.app.create_ingest_graph()
        state = graph.start([self.source("review")], parallelism=20, require_review=True)
        self.assertEqual(state.status, "interrupted")
        resumed = self.app.create_ingest_graph()
        with patch.object(resumed.compiled_graph, "stream", wraps=resumed.compiled_graph.stream) as stream:
            events = [e for e, _ in resumed.resume_stream(state.run_id, decision="approve")]
        self.assertEqual(stream.call_args.kwargs["config"]["max_concurrency"], 8)
        review = next(e for e in events if e.event_type == "node_end" and e.data["node"] == "review_gate")
        self.assertEqual(review.data["decision"], "approve")
        self.assertGreaterEqual(review.data["durationMs"], 0)

    def test_http_parallelism_and_live_worker_start(self):
        path = self.source("stream", "# Stream")
        release = threading.Event()

        def draft(_):
            if not release.wait(5):
                raise RuntimeError("Client did not receive unit_started while drafting")
            return "# Draft"

        self.app.llm = CallableLLMClient(draft)
        server = create_server(self.app)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)

        def post(operation, parallelism):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("POST", f"/api/v2/ingest/{operation}",
                         json.dumps({"sourcePaths": [path], "parallelism": parallelism}),
                         {"X-Studio-Token": self.app.token})
            return conn.getresponse()

        for operation in ("start", "start/stream"):
            for invalid in (0, 9, "abc", True, 2.5):
                with self.subTest(operation=operation, invalid=invalid):
                    response = post(operation, invalid)
                    self.assertEqual(response.status, 400)
                    self.assertIn("parallelism", json.load(response)["error"])
        response = post("start/stream", 6)
        self.assertEqual(response.status, 200)
        workers = []
        while line := response.readline():
            name = line.decode().strip().removeprefix("event: ")
            data = json.loads(response.readline().decode().removeprefix("data: "))
            self.assertEqual(response.readline(), b"\n")
            if name == "unit_started":
                release.set()
            if name.startswith("unit_"):
                workers.append((name, data["parallelism"], data["workerSlot"]))
        self.assertEqual(workers, [("unit_started", 6, 1), ("unit_drafted", 6, 1)])
        self.assertEqual((name, data["status"]), ("done", "certified"))
