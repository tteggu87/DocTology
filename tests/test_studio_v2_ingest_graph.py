"""Unit and HTTP integration tests for Studio v2 Phase 2 (WikiIngestGraph)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient, LLMRequest
from studio.core.store import StudioStore
from studio.core.units import read_unit_text, split_source_units
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.state import IngestState, UnitMapping


class TestStudioV2Units(unittest.TestCase):
    def test_deterministic_korean_utf8_unit_splitting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "raw"
            raw_dir.mkdir(parents=True)
            long_korean = ("한글 문단 데이터입니다. " * 25) + "\n\n" + ("두 번째 긴 문단 내용입니다. " * 25) + "\n"
            content = (
                "# 제목\n\n도입 설명입니다.\n\n"
                "```python\n# 코드 블록 안의 주석은 헤딩이 아님\nprint('ok')\n```\n\n"
                "## 긴 섹션\n\n"
                + long_korean
            )
            src = raw_dir / "guide.md"
            src.write_bytes(content.encode("utf-8"))

            units_a = split_source_units(root, "raw/guide.md", max_unit_bytes=180)
            units_b = split_source_units(root, "raw/guide.md", max_unit_bytes=180)
            self.assertEqual(units_a, units_b)
            self.assertGreaterEqual(len(units_a), 3)

            # Verify contiguous non-overlapping coverage and clean UTF-8 decoding
            raw_bytes = src.read_bytes()
            cursor = 0
            reconstructed = []
            for unit in units_a:
                self.assertEqual(unit.start_byte, cursor)
                self.assertGreater(unit.end_byte, unit.start_byte)
                self.assertLessEqual(unit.end_byte - unit.start_byte, 180)
                text = read_unit_text(root, unit)
                reconstructed.append(text)
                cursor = unit.end_byte
            self.assertEqual(cursor, len(raw_bytes))
            self.assertEqual("".join(reconstructed), content)
            # Fenced code block comment must NOT create a heading
            self.assertFalse(any("코드 블록 안의 주석" in u.heading_path for u in units_a))

            # Mutating raw file must trigger stale hash error on read_unit_text
            src.write_text(content + "\n변경됨\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_unit_text(root, units_a[0])


class TestStudioV2IngestGraph(unittest.TestCase):
    def _make_workspace(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / "raw").mkdir(parents=True)
        (root / "wiki").mkdir(parents=True)
        return root

    def test_identical_sources_keep_separate_drafts_and_receipts(self) -> None:
        root = self._make_workspace(self.enterContext(tempfile.TemporaryDirectory()))
        sources = ["raw/a.md", "raw/b.md"]
        for path in sources:
            (root / path).write_text("# Same\n\nIdentical section.\n", encoding="utf-8")
        store = StudioStore(root / "state" / "studio.db", workspace_root=root)
        self.addCleanup(store.close)

        def draft(req):
            name = "a" if "Source: raw/a.md" in req.messages[-1].content else "b"
            return json.dumps({"action": "project", "target_path": f"wiki/{name}.md", "markdown": f"# {name}\n"})

        graph = WikiIngestGraph(root, CallableLLMClient(draft), store)
        self.addCleanup(graph.close)
        state = graph.start(sources)
        self.assertEqual(state.status, "certified", state.gate_errors)
        self.assertCountEqual(state.written_targets, ["wiki/a.md", "wiki/b.md"])
        self.assertEqual(len({m["unitId"] for m in state.unit_mappings}), 2)
        self.assertCountEqual([r["rawPath"] for r in state.coverage_receipts], sources)
        for name in ("a", "b"):
            self.assertEqual((root / f"wiki/{name}.md").read_text().strip(), f"# {name}")

    def test_parallel_fanout_pointer_only_state_and_certification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            unique_body_marker = "UNIQUE_RAW_BODY_SENTINEL_9981"
            (root / "raw" / "spec.md").write_text(
                f"# 아키텍처 개요\n\n{unique_body_marker}\n\n## 부록\n\n불필요한 메타 로그\n",
                encoding="utf-8",
            )
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            def fake_llm(req: LLMRequest) -> str:
                user_text = req.messages[-1].content
                if "부록" in user_text.split("--- UNIT CONTENT ---")[-1]:
                    return json.dumps({"action": "omit", "reason": "non_substantive_appendix"})
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/architecture.md",
                        "markdown": "# 아키텍처 개요\n\n핵심 설계 요약입니다.\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(fake_llm), store, mode="wiki", max_unit_bytes=64)
            state = graph.start(["raw/spec.md"])

            self.assertEqual(state.status, "certified")
            self.assertEqual(state.gate_errors, [])
            self.assertEqual(state.written_targets, ["wiki/concepts/architecture.md"])
            self.assertTrue((root / "wiki" / "concepts" / "architecture.md").is_file())
            self.assertTrue((root / "state" / "studio_ingest" / state.run_id / "receipt.json").is_file())
            self.assertEqual(len(state.coverage_receipts), 1)
            receipt = state.coverage_receipts[0]
            self.assertEqual(receipt["totalUnits"], 2)
            self.assertEqual(receipt["projectedUnits"], 1)
            self.assertEqual(receipt["omittedUnits"], 1)
            self.assertEqual(receipt["deferredUnits"], 0)

            # Pointer-only guarantee: raw body must never appear in persisted graph state
            saved = store.get_graph_run(state.run_id)
            assert saved is not None
            self.assertNotIn(unique_body_marker, json.dumps(saved["state"], ensure_ascii=False))
            store.close()

    def test_chunk_context_and_semantic_merge_are_scoped_to_one_source(self):
        root = self._make_workspace(self.enterContext(tempfile.TemporaryDirectory()))
        store = StudioStore(root / "state" / "studio.db", workspace_root=root)
        self.addCleanup(store.close)
        sentinel = "PRIVATE_BODY_913"
        first = "# Budget\n" + sentinel * 2000 + "\n"
        second = "## Costs\n" + "항목\n" * 5000
        (root / "raw/plan.md").write_bytes((first + second).encode())
        (root / "raw/note.md").write_bytes(b"# Note\n## Summary\nDetails\n")
        drafts, merges = [], []
        merged = "# Budget\n\nTotal 100, costs 80."

        def respond(request):
            system, prompt = (message.content for message in request.messages)
            if "semantic merge worker" in system:
                merges.append((system, prompt))
                return json.dumps({"merged_markdown": merged})
            drafts.append((system, prompt))
            if "Source: raw/note.md" in prompt:
                return "# Note\n\nDetails"
            return "# Budget\n\nTotal 100" if sentinel in prompt else "# Costs (part 2/2)\n\nCosts 80"

        graph = WikiIngestGraph(root, CallableLLMClient(respond), store)
        self.addCleanup(graph.close)
        state = graph.start(["raw/plan.md", "raw/note.md"])
        self.assertEqual(state.status, "certified", state.gate_errors)
        self.assertEqual(state.conflicts, [])
        self.assertEqual(len(drafts), 3)
        whole, = [req for req in drafts if "Source: raw/note.md" in req[1]]
        self.assertIn("complete source document", whole[0])
        self.assertIn("Unit Position: 1/1\n", whole[1])
        self.assertNotIn("Document Outline:", whole[1])
        for index, body in enumerate((first, second), 1):
            system, prompt = next(req for req in drafts if f"Unit Position: {index}/2\n" in req[1])
            self.assertIn("Document Outline:\nBudget\nCosts\n", prompt)
            self.assertIn("Default Target: wiki/sources/plan.md", prompt)
            self.assertIn(f"--- UNIT CONTENT ---\n{body}\n--- END UNIT ---", prompt)
            for instruction in ("merged later", "truncation", "Never omit substantive content",
                                "*-part1.md", "*-part2.md", "Default Target", "(part k/n)"):
                self.assertIn(instruction, system)
        merge_system, merge_prompt = merges[0]
        self.assertEqual(len(merges), 1)
        self.assertIn("single H1", merge_system)
        self.assertIn("truncation disclaimers", merge_system)
        self.assertLess(merge_prompt.index("Total 100"), merge_prompt.index("Costs 80"))
        self.assertEqual((root / "wiki/sources/plan.md").read_text().strip(), merged)
        persisted = json.dumps(store.get_graph_run(state.run_id)["state"])
        self.assertNotIn(sentinel, persisted)
        self.assertNotIn("document_outline", persisted)
        self.assertEqual(graph._run_outlines, {})

    def test_fallback_cleans_only_demoted_heading_suffixes(self):
        root = self._make_workspace(self.enterContext(tempfile.TemporaryDirectory()))
        store = StudioStore(None, workspace_root=root)
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, CallableLLMClient(lambda _: "{}"), store)
        self.addCleanup(graph.close)
        drafts = ["# Overview\n\nFact 1", "# Details (part 2/3)\n\nFact 2 (part 2/3)",
                  "# References (section 3/3)\n\nFact 3 (section 3/3)"]
        mappings = []
        for index, draft in enumerate(drafts):
            rel = f"draft{index}.md"
            (root / rel).write_text(draft, encoding="utf-8")
            mappings.append({"sourcePath": "raw/plan.md", "draftPath": rel})
        path = graph._merge_drafts("fallback", "wiki/plan.md", mappings)
        self.assertEqual((root / path).read_text(), "# Overview\n\nFact 1\n\n## Details\n\n"
                         "Fact 2 (part 2/3)\n\n## References\n\nFact 3 (section 3/3)\n")

    def test_cross_source_conflict_interrupt_reject_and_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            (root / "raw" / "a.md").write_text("# A\n\n소스 A 내용\n", encoding="utf-8")
            (root / "raw" / "b.md").write_text("# B\n\n소스 B 내용\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            def colliding_llm(req: LLMRequest) -> str:
                user_text = req.messages[-1].content
                label = "A" if "raw/a.md" in user_text else "B"
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/shared.md",
                        "markdown": f"# 공유 문서 {label}\n\n내용 {label}\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(colliding_llm), store, mode="wiki")

            # Run 1: interrupts on cross-source conflict, then rejected -> wiki untouched
            state1 = graph.start(["raw/a.md", "raw/b.md"])
            self.assertEqual(state1.status, "interrupted")
            self.assertEqual(len(state1.conflicts), 1)
            self.assertEqual(state1.interrupt["reason"], "cross_source_conflict")
            self.assertFalse((root / "wiki" / "concepts" / "shared.md").exists())

            rejected = graph.resume(state1.run_id, decision="reject", feedback="분리 필요")
            self.assertEqual(rejected.status, "rejected")
            self.assertFalse((root / "wiki" / "concepts" / "shared.md").exists())

            # Run 2: interrupts on conflict, then approved -> merged & certified
            state2 = graph.start(["raw/a.md", "raw/b.md"])
            self.assertEqual(state2.status, "interrupted")
            approved = graph.resume(state2.run_id, decision="approve")
            self.assertEqual(approved.status, "certified")
            merged_text = (root / "wiki" / "concepts" / "shared.md").read_text(encoding="utf-8")
            self.assertIn("내용 A", merged_text)
            self.assertIn("내용 B", merged_text)
            store.close()

    def test_unit_boundary_resume_skips_completed_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            (root / "raw" / "multi.md").write_text(
                "# 첫 섹션\n\n첫 번째 내용입니다.\n\n## 둘째 섹션\n\n두 번째 내용입니다.\n",
                encoding="utf-8",
            )
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)
            units = split_source_units(root, "raw/multi.md", max_unit_bytes=64)
            self.assertEqual(len(units), 2)

            # Seed checkpoint as if unit 0 already completed and wrote its draft
            run_id = "ing_resume_test"
            draft0 = root / "state" / "studio_ingest" / run_id / "drafts" / f"{units[0].unit_id}.md"
            draft0.parent.mkdir(parents=True, exist_ok=True)
            draft0.write_text("# 멀티 문서\n\n첫 번째 요약\n", encoding="utf-8")

            partial_state = IngestState(
                run_id=run_id,
                workspace_root=str(root),
                mode="wiki",
                source_paths=["raw/multi.md"],
                source_hashes={"raw/multi.md": units[0].source_sha256},
                planned_units=[u.to_dict() for u in units],
                completed_unit_ids=[units[0].unit_id],
                unit_mappings=[
                    UnitMapping(
                        unit_id=units[0].unit_id,
                        source_path="raw/multi.md",
                        status="projected",
                        target_path="wiki/concepts/multi.md",
                        draft_path=draft0.relative_to(root).as_posix(),
                    ).to_dict()
                ],
                current_node="fan_out_drafts",
                status="running",
            )
            store.save_graph_run(
                run_id=run_id,
                graph_id="wiki_ingest",
                status="running",
                state_record=partial_state.to_record(),
            )

            called_units: list[str] = []

            def tracking_llm(req: LLMRequest) -> str:
                user_text = req.messages[-1].content
                if "semantic merge worker" in req.messages[0].content:
                    return "{}"
                self.assertIn("Unit Position: 2/2\n", user_text)
                self.assertIn("Document Outline:\n첫 섹션\n둘째 섹션", user_text)
                for u in units:
                    if u.unit_id in user_text:
                        called_units.append(u.unit_id)
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/multi.md",
                        "markdown": "# 둘째 섹션\n\n두 번째 요약\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(tracking_llm), store, mode="wiki")
            final_state = graph.resume(run_id)

            self.assertEqual(final_state.status, "certified")
            self.assertEqual(called_units, [units[1].unit_id])
            self.assertEqual(len(final_state.unit_mappings), 2)
            store.close()

    def test_gate_failure_triggers_repair_and_fails_closed_when_unrecoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            (root / "raw" / "doc.md").write_text("# 문서\n\n내용입니다.\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            # Case A: Recoverable gate failure (missing H1 & broken link -> fixed by repair_node)
            def recoverable_llm(req: LLMRequest) -> str:
                sys_text = req.messages[0].content
                if "repair worker" in sys_text:
                    return json.dumps(
                        {
                            "files": {
                                "wiki/concepts/doc.md": "# 복구된 문서\n\n정상 본문입니다.\n",
                            }
                        }
                    )
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/doc.md",
                        "markdown": "H1이 없는 본문과 [깨진 링크](missing.md)\n",
                    }
                )

            graph_ok = WikiIngestGraph(root, CallableLLMClient(recoverable_llm), store, mode="wiki", max_retries=2)
            repaired_state = graph_ok.start(["raw/doc.md"])
            self.assertEqual(repaired_state.status, "certified")
            self.assertEqual(repaired_state.repair_attempts, 1)

            # Case B: Unrecoverable gate failure -> fails closed, never certifies
            def always_broken_llm(req: LLMRequest) -> str:
                sys_text = req.messages[0].content
                if "repair worker" in sys_text:
                    return json.dumps({"files": {"wiki/concepts/bad.md": "여전히 H1 없음"}})
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/bad.md",
                        "markdown": "H1 없음",
                    }
                )

            graph_fail = WikiIngestGraph(root, CallableLLMClient(always_broken_llm), store, mode="wiki", max_retries=1)
            failed_state = graph_fail.start(["raw/doc.md"])
            self.assertEqual(failed_state.status, "failed")
            self.assertEqual(failed_state.repair_attempts, 1)
            self.assertTrue(any("missing_h1_heading" in e for e in failed_state.gate_errors))
            store.close()

    def test_stale_raw_source_before_apply_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            src = root / "raw" / "note.md"
            src.write_text("# 원본\n\n초기 내용\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            llm = CallableLLMClient(
                lambda _req: json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/note.md",
                        "markdown": "# 원본\n\n초기 요약\n",
                    }
                )
            )
            graph = WikiIngestGraph(root, llm, store, mode="wiki")
            paused = graph.start(["raw/note.md"], require_review=True)
            self.assertEqual(paused.status, "interrupted")

            # Mutate raw source before user approves
            src.write_text("# 원본\n\n중간에 변경된 내용\n", encoding="utf-8")
            resumed = graph.resume(paused.run_id, decision="approve")
            self.assertEqual(resumed.status, "failed")
            self.assertTrue(any(err.startswith("stale_source:") for err in resumed.gate_errors))
            self.assertFalse((root / "wiki" / "concepts" / "note.md").exists())
            store.close()


class TestStudioV2IngestHttpApi(unittest.TestCase):
    def _post(self, url: str, token: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-Studio-Token": token},
        )
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def _get(self, url: str) -> tuple[int, dict]:
        try:
            with urlopen(url) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_project_mode_rejects_ingest_and_hides_graph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Project\n", encoding="utf-8")
            llm = CallableLLMClient(lambda _req: "{}")
            app = StudioServerApp(workspace_root=root, mode="project", llm=llm)
            server = create_server(app, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                _, graphs_body = self._get(f"{base}/api/v2/graphs")
                ids = [g["id"] for g in graphs_body["graphs"]]
                self.assertIn("wiki_chat", ids)
                self.assertNotIn("wiki_ingest", ids)

                _, sess = self._get(f"{base}/api/v2/session")
                code, err = self._post(
                    f"{base}/api/v2/ingest/start",
                    sess["token"],
                    {"sourcePaths": ["README.md"]},
                )
                self.assertEqual(code, 403)
                self.assertIn("read-only/project", err["error"])
            finally:
                server.shutdown()
                server.server_close()
                app.close()

    def test_wiki_mode_ingest_start_interrupt_resume_and_expected_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            (root / "wiki").mkdir()
            (root / "raw" / "item.md").write_text("# 항목\n\n내용\n", encoding="utf-8")

            llm = CallableLLMClient(
                lambda _req: json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/item.md",
                        "markdown": "# 항목\n\n정리된 내용\n",
                    }
                )
            )
            app = StudioServerApp(workspace_root=root, mode="wiki", llm=llm)
            server = create_server(app, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                _, graphs_body = self._get(f"{base}/api/v2/graphs")
                ids = [g["id"] for g in graphs_body["graphs"]]
                self.assertEqual(ids, ["wiki_chat", "wiki_ingest", "wiki_lint"])

                _, sess = self._get(f"{base}/api/v2/session")
                token = sess["token"]

                # expectedRoot mismatch -> 409
                code_mismatch, _ = self._post(
                    f"{base}/api/v2/ingest/start",
                    token,
                    {"sourcePaths": ["raw/item.md"], "expectedRoot": "/wrong/root"},
                )
                self.assertEqual(code_mismatch, 409)

                # Start with requireReview=True -> 202 interrupted
                code_start, started = self._post(
                    f"{base}/api/v2/ingest/start",
                    token,
                    {
                        "sourcePaths": ["raw/item.md"],
                        "requireReview": True,
                        "expectedRoot": str(root.resolve()),
                    },
                )
                self.assertEqual(code_start, 202)
                self.assertEqual(started["status"], "interrupted")
                run_id = started["run_id"]

                # GET run checkpoint
                code_get, fetched = self._get(f"{base}/api/v2/ingest/runs/{run_id}")
                self.assertEqual(code_get, 200)
                self.assertEqual(fetched["status"], "interrupted")

                # Resume with approve -> 200 certified
                code_resume, resumed = self._post(
                    f"{base}/api/v2/ingest/resume",
                    token,
                    {
                        "runId": run_id,
                        "decision": "approve",
                        "expectedRoot": str(root.resolve()),
                    },
                )
                self.assertEqual(code_resume, 200)
                self.assertEqual(resumed["status"], "certified")
                self.assertTrue((root / "wiki" / "concepts" / "item.md").is_file())
            finally:
                server.shutdown()
                server.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
