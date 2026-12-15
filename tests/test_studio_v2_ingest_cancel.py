"""Cooperative stop, persistent draft recovery, and the publish boundary."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, create_server
from studio.core.gates import WriterLock, file_digest
from studio.core.llm import CallableLLMClient
from studio.core.units import split_source_units


class IngestCancelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.paths = [f"raw/{i}.md" for i in range(4)]
        for i, path in enumerate(self.paths):
            (self.root / path).write_text(f"# Item {i}\n\nEvidence {i}.", encoding="utf-8")
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: "# Draft"))
        self.addCleanup(self.app.close)

    def serve(self):
        server = create_server(self.app)
        self.port = server.server_port
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def http(self, route, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST" if body is not None else "GET", "/api/v2/ingest/" + route,
                     json.dumps(body) if body is not None else None, {"X-Studio-Token": self.app.token})
        response = conn.getresponse()
        if response.status >= 400:
            response.read()
        return response

    def frames(self, response):
        self.assertEqual(response.status, 200)
        while line := response.readline():
            name = line.decode().strip().removeprefix("event: ")
            data = json.loads(response.readline().decode().removeprefix("data: "))
            self.assertEqual(response.readline(), b"\n")
            yield name, data

    def test_http_stop_while_two_lanes_are_busy_then_resume_into_review(self):
        calls = []
        entered = threading.Barrier(3, timeout=8)
        release = threading.Event()

        def draft(req):
            calls.append(req)
            if len(calls) <= 2:
                entered.wait()
                if not release.wait(8):
                    raise RuntimeError("timed out waiting for stop")
            return "# Completed"

        self.app.llm = CallableLLMClient(draft)
        self.serve()
        self.addCleanup(release.set)
        stream = self.frames(self.http("start/stream", {"sourcePaths": self.paths, "parallelism": 2,
                                                        "requireReview": True}))
        name, initial = next(stream)
        self.assertEqual((name, initial["node"]), ("node_start", "preflight_and_plan"))
        rid = initial["runId"]
        entered.wait()
        body = {"runId": rid, "expectedRoot": str(self.root)}
        self.assertEqual(self.http("cancel", {"runId": rid}).status, 400)
        self.assertEqual(self.http("cancel", {**body, "expectedRoot": "/wrong"}).status, 409)
        self.assertEqual(self.http("cancel", {**body, "runId": "other"}).status, 409)
        self.assertEqual(self.http("resume/stream", body).status, 400)
        for _ in range(2):
            response = self.http("cancel", body)
            self.assertEqual(response.status, 202)
            self.assertEqual(json.load(response), {"runId": rid, "status": "cancelling"})
        release.set()
        events = list(stream)
        self.assertEqual(events[-2], ("cancelled", {"runId": rid, "completedUnits": 2, "totalUnits": 4}))
        name, state = events[-1]
        self.assertEqual((name, state["status"], len(calls)), ("done", "cancelled", 2))
        self.assertFalse({"certified", "error", "interrupted"} & {name for name, _ in events})
        self.assertEqual(state["coverage_receipts"], [])
        self.assertEqual(state["written_targets"], [])
        self.assertEqual(list((self.root / "wiki").iterdir()), [])
        self.assertEqual(json.load(self.http("runs"))["runs"][0]["state"], state)
        self.assertEqual(self.http("cancel", body).status, 409)
        self.assertEqual(self.http("resume/stream", {**body, "decision": "approve"}).status, 400)
        resumed = list(self.frames(self.http("resume/stream", body)))
        self.assertEqual(resumed[-1][1]["status"], "interrupted")
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.http("resume/stream", body).status, 400)
        self.assertEqual(self.http("cancel", body).status, 409)
        self.assertEqual(list((self.root / "wiki").iterdir()), [])
        approved = json.load(self.http("resume", {**body, "decision": "approve"}))
        self.assertEqual(approved["status"], "certified")
        self.assertEqual(len(approved["written_targets"]), 4)

    def test_stop_in_preflight_does_not_save_partial_source_hashes(self):
        graph = self.app.create_ingest_graph()

        def stop(path):
            self.app.ingest_controls.cancel("early")
            return file_digest(path)

        with patch("studio.graphs.ingest_graph.file_digest", side_effect=stop):
            stopped = graph.start(self.paths, run_id="early")
        self.assertEqual(stopped.status, "cancelled")
        self.assertEqual(stopped.source_hashes, {})
        self.assertEqual(stopped.source_paths, self.paths)
        resumed = graph.resume("early")
        self.assertEqual(resumed.status, "certified")
        self.assertEqual(len(resumed.written_targets), 4)

    def test_stop_wins_race_with_incremental_noop_certification(self):
        graph = self.app.create_ingest_graph()
        previous = graph.start(self.paths)
        self.assertEqual(previous.status, "certified")

        def stop(*_):
            self.app.ingest_controls.cancel("noop")
            return []

        with patch("studio.graphs.ingest_graph.check_source_freshness", side_effect=stop):
            events = list(graph.start_stream(self.paths, run_id="noop", incremental=True))
        self.assertEqual(events[-1][1].status, "cancelled")
        self.assertNotIn("certified", [e.event_type for e, _ in events])
        self.assertEqual(graph.resume("noop").skipped_sources, self.paths)

    def test_stop_during_planning_and_again_before_provider_dispatch(self):
        graph = self.app.create_ingest_graph()

        def stop_planning(*args, **kwargs):
            self.app.ingest_controls.cancel("repeat")
            return split_source_units(*args, **kwargs)

        with patch("studio.graphs.ingest_graph.split_source_units", side_effect=stop_planning):
            stopped = graph.start(self.paths, run_id="repeat", parallelism=1)
        self.assertEqual(stopped.status, "cancelled")
        self.assertEqual(stopped.planned_units, [])

        def stop_retrieval(*args, **kwargs):
            self.app.ingest_controls.cancel("repeat")
            return unittest.mock.Mock(candidates=[])

        with patch("studio.graphs.ingest_graph.UnifiedRetrieval.search", side_effect=stop_retrieval), \
                patch.object(graph.llm, "complete") as provider:
            stopped = graph.resume("repeat")
        provider.assert_not_called()
        self.assertEqual(stopped.status, "cancelled")
        self.assertEqual(len(stopped.planned_units), 4)
        self.assertEqual(stopped.completed_unit_ids, [])
        resumed = graph.resume("repeat")
        self.assertEqual(resumed.status, "certified", resumed.gate_errors)
        self.assertEqual(len(resumed.written_targets), 4)

    def test_restart_reuses_only_intact_drafts_and_clears_worker_errors(self):
        calls = []

        def draft(req):
            calls.append(req)
            if len(calls) == 3:
                self.app.ingest_controls.cancel("restart")
                raise RuntimeError("provider stopped")
            return "# Draft"

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        stopped = graph.start(self.paths, run_id="restart", parallelism=1)
        self.assertEqual((stopped.status, len(stopped.completed_unit_ids)), ("cancelled", 2))
        self.assertEqual(graph._slot_pools, {})
        (self.root / stopped.unit_mappings[0]["draftPath"]).write_text("# Tampered", encoding="utf-8")
        self.app.close()
        restarted = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(draft))
        self.addCleanup(restarted.close)
        events = list(restarted.create_ingest_graph().resume_stream("restart"))
        starts = [e.data for e, _ in events if e.event_type == "unit_started"]
        self.assertEqual([e["parallelism"] for e in starts], [1, 1, 1])
        self.assertNotIn(stopped.completed_unit_ids[1], [e["unitId"] for e in starts])
        result = events[-1][1]
        self.assertEqual(result.status, "certified", result.gate_errors)
        self.assertEqual(len(result.written_targets), 4)
        for target in result.written_targets:
            self.assertNotIn("Tampered", (self.root / target).read_text(encoding="utf-8"))

    def test_resume_preserves_original_chunk_positions_and_merges_once(self):
        path = self.paths[0]
        (self.root / path).write_bytes("".join(f"# {i}\n" + "x" * 40 + "\n" for i in range(3)).encode())
        prompts, merges = [], []

        def draft(req):
            if "semantic merge worker" in req.messages[0].content:
                merges.append(req)
                return json.dumps({"merged_markdown": "# Complete"})
            prompts.append(req.messages[-1].content)
            if len(prompts) == 1:
                self.app.ingest_controls.cancel("chunks")
            return "# Draft"

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        graph.max_unit_bytes = 64
        stopped = graph.start([path], run_id="chunks", parallelism=1)
        self.assertEqual((stopped.status, len(stopped.completed_unit_ids)), ("cancelled", 1))
        self.assertEqual(merges, [])
        self.assertEqual(graph._run_outlines, {})
        resumed = graph.resume("chunks")
        self.assertEqual(resumed.status, "certified", resumed.gate_errors)
        self.assertEqual(len(prompts), 3)
        for index, prompt in enumerate(prompts, 1):
            self.assertIn(f"Document Position: chunk {index}/3", prompt)
            self.assertIn("Document Outline:\n0\n1\n2\n", prompt)
        self.assertEqual(len(merges), 1)
        self.assertEqual(resumed.conflicts, [])

    def test_changed_input_blocks_stopped_run_before_another_provider_call(self):
        def draft(_):
            self.app.ingest_controls.cancel("stale")
            return "# Draft"

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        self.assertEqual(graph.start(self.paths, run_id="stale", parallelism=1).status, "cancelled")
        (self.root / self.paths[-1]).write_text("# Changed", encoding="utf-8")
        with patch.object(graph.llm, "complete") as complete:
            resumed = graph.resume("stale")
        complete.assert_not_called()
        self.assertEqual(resumed.status, "failed")
        self.assertIn("stale_source", str(resumed.gate_errors))
        self.assertEqual(list((self.root / "wiki").iterdir()), [])

    def test_stop_during_merge_does_not_publish_and_apply_refuses_late_stop(self):
        target = self.root / "wiki" / "shared.md"
        target.write_text("# Original", encoding="utf-8")

        def draft(req):
            if "semantic merge worker" in req.messages[0].content:
                self.app.ingest_controls.cancel("merge")
                return json.dumps({"merged_markdown": "# Merged"})
            return json.dumps({"target_path": "wiki/shared.md", "markdown": "# Proposed"})

        self.app.llm = CallableLLMClient(draft)
        graph = self.app.create_ingest_graph()
        stopped = graph.start(self.paths, run_id="merge", autonomous=True)
        self.assertEqual(stopped.status, "cancelled")
        self.assertEqual(stopped.draft_manifest, {})
        self.assertEqual(target.read_text(encoding="utf-8"), "# Original")
        with WriterLock(self.root):
            pass
        graph.llm = CallableLLMClient(lambda _: json.dumps({"merged_markdown": "# Reviewed"}))
        original = graph._apply_and_gate
        accepted = []

        def apply(state):
            accepted.append(self.app.ingest_controls.cancel(state.run_id))
            return original(state)

        with patch.object(graph, "_apply_and_gate", side_effect=apply):
            resumed = graph.resume("merge")
        self.assertEqual(accepted, [False])
        self.assertEqual(resumed.status, "certified", resumed.gate_errors)
        self.assertEqual(target.read_text(encoding="utf-8").strip(), "# Reviewed")
        with WriterLock(self.root):
            pass
