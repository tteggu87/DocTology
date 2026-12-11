import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.graphs.lint_graph import LintReport, WikiLintGraph


STAGES = [
    ("scan_pages", "위키 페이지 스캔"),
    ("check_links_and_structure", "링크 · 구조 검증"),
    ("check_raw_sources", "원문 · 해시 대조"),
    ("summarize_report", "건강 점수 집계"),
]


def read_frame(response):
    name = response.readline().decode().removeprefix("event: ").rstrip("\n")
    data = json.loads(response.readline().decode().removeprefix("data: "))
    if response.readline() != b"\n":
        raise ValueError("Missing SSE frame separator")
    return name, data


class TestLintStream(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        pages = {
            "wiki/index.md": "# Index\n[Alpha](alpha.md)",
            "wiki/alpha.md": "# Alpha\n[Broken](missing.md) and [[absent]]",
            "wiki/orphan.md": "No heading",
            **{f"wiki/_meta/m{i}.md": "# Meta" for i in range(4)},
        }
        for path, content in pages.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.paths = sorted(pages)
        (self.root / "raw").mkdir()
        (self.root / "raw/source.md").write_text("New source", encoding="utf-8")
        self.app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(self.app.close)
        server = create_server(self.app, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api/v2/lint"

    def latest(self):
        with urlopen(self.base + "/latest", timeout=5) as response:
            return json.load(response)["report"]

    def post(self, route, *, token=True, root=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Studio-Token"] = self.app.token
        request = Request(self.base + route, headers=headers,
                          data=json.dumps({"expectedRoot": str(root or self.root)}).encode())
        return urlopen(request, timeout=5)

    def assert_frames(self, frames):
        self.assertEqual([name for name, _ in frames], ["node_start", "node_end"] * 4 + ["done"])
        report = frames[-1][1]
        self.assertEqual(report, self.latest())
        counts = {"total": 7, "error": 2, "warning": 2, "info": 3}
        self.assertEqual(report["counts"], counts)
        self.assertEqual(len(report["issues"]), counts["total"])
        metrics = [
            {"pageCount": 7, "samplePaths": self.paths[:6]},
            {"issueCount": 6, "brokenLinks": 2, "orphans": 2, "missingHeadings": 1},
            {"issueCount": 1},
            {"checkedPages": 7, "healthScore": 54, "counts": counts},
        ]
        for i, (node, label) in enumerate(STAGES):
            identity = {"node": node, "runId": report["run_id"]}
            self.assertEqual(frames[2 * i][1], {**identity, "label": label})
            end = frames[2 * i + 1][1]
            duration = end["durationMs"]
            self.assertIsInstance(duration, int)
            self.assertGreaterEqual(duration, 0)
            self.assertEqual(end, {**identity, **metrics[i], "durationMs": duration})

    def test_graph_stream_matches_persisted_report(self):
        graph = WikiLintGraph(self.root, self.app.store)
        results = list(graph.run_stream())
        self.assertTrue(all(report is None for _, report in results[:-1]))
        event, report = results[-1]
        self.assertIsInstance(report, LintReport)
        self.assertEqual(event.data, report.to_record())
        self.assert_frames([(event.event_type, event.data) for event, _ in results])
        self.assertEqual(graph._run_pages, {})

    def test_http_stream_delivers_first_frame_during_scan(self):
        release = threading.Event()
        scan = WikiLintGraph._scan_wiki_pages

        def wait_then_scan(graph):
            if not release.wait(5):
                raise TimeoutError("Client did not receive scan start")
            return scan(graph)

        with patch.object(WikiLintGraph, "_scan_wiki_pages", wait_then_scan):
            try:
                with self.post("/run/stream") as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Content-Type"], "text/event-stream; charset=utf-8")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertEqual(response.headers["Connection"], "close")
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    frames = [read_frame(response)]
                    self.assertIsNone(self.latest())
                    release.set()
                    frames.extend(read_frame(response) for _ in range(8))
                    self.assertEqual(response.read(), b"")
            finally:
                release.set()
        self.assert_frames(frames)

    def test_request_guards_and_sync_response(self):
        for kwargs, status in [({"token": False}, 403), ({"root": self.root / "other"}, 409)]:
            with self.assertRaises(HTTPError) as caught:
                self.post("/run/stream", **kwargs)
            with caught.exception as response:
                self.assertEqual(response.code, status)
        self.assertIsNone(self.latest())
        with self.post("/run") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            report = json.load(response)
        self.assertEqual(report, self.latest())
        self.assertEqual(report["healthScore"], 54)

    def test_failure_streams_error_and_discards_scan(self):
        graph = WikiLintGraph(self.root, self.app.store)
        with patch.object(graph, "_raw_source_issues", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                list(graph.run_stream())
        self.assertEqual(graph._run_pages, {})
        with patch.object(WikiLintGraph, "_scan_wiki_pages", side_effect=RuntimeError("audit failed")):
            with self.post("/run/stream") as response:
                self.assertEqual(read_frame(response)[0], "node_start")
                self.assertEqual(read_frame(response), ("error", {"error": "audit failed"}))
                self.assertEqual(response.read(), b"")
        self.assertIsNone(self.latest())
