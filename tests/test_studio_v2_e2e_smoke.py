"""Offline Studio v2 smoke test for ingest, citation, and workspace reopen."""
from contextlib import closing
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import unittest


class StudioV2EndToEndSmokeTest(unittest.TestCase):
    def test_ingest_chat_and_reopen_workspace(self) -> None:
        if find_spec("langgraph") is None:
            self.skipTest("Studio v2 requires LangGraph")

        from studio.core.llm import CallableLLMClient, LLMRequest
        from studio.core.retrieval import UnifiedRetrieval
        from studio.core.store import StudioStore
        from studio.graphs.chat_graph import WikiChatGraph
        from studio.graphs.ingest_graph import WikiIngestGraph

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = "raw/aurora.md"
        target = "wiki/sources/aurora.md"
        fact = "The Aurora calibration threshold is 42 seconds"
        canonical = f"# Aurora equipment\n\n## Calibration\n\n{fact}.\n"
        (root / "raw").mkdir()
        (root / source).write_text(f"# Field notes\n\n{fact}.\n", encoding="utf-8")
        meta = root / "wiki/_meta"
        reports = meta / "ingest_reports"
        reports.mkdir(parents=True)
        index = meta / "index.md"
        log = meta / "log.md"
        index.write_text("# Wiki Index\n", encoding="utf-8")
        log.write_text("# Maintenance Log\n", encoding="utf-8")

        db_path = root / "state/studio.db"
        query = "Aurora calibration threshold"
        conversation_id = "aurora-smoke"
        wiki_scope = {"general": True, "email": False, "wiki": True, "raw": False}

        def draft(request: LLMRequest) -> str:
            self.assertIn(fact, request.messages[-1].content)
            return json.dumps({"action": "project", "target_path": target, "markdown": canonical})

        def answer(request: LLMRequest) -> str:
            self.assertIn(target, request.messages[-1].content)
            self.assertIn(fact, request.messages[-1].content)
            return f"{fact} [Calibration]({target}#calibration)."

        def query_wiki(store: StudioStore):
            retrieval = UnifiedRetrieval(root, mode="wiki")
            results = retrieval.search(query, scope="wiki")
            self.assertIn(target, [candidate.path for candidate in results.candidates])
            chat = WikiChatGraph(retrieval, CallableLLMClient(answer), store=store)
            events = list(chat.run_stream(query=query, conversation_id=conversation_id, source_scope=wiki_scope))
            self.assertTrue(events)
            event, turn = events[-1]
            self.assertEqual(turn.status, "completed", event.data)
            self.assertIn(fact, turn.draft_answer)
            self.assertEqual([read["path"] for read in turn.read_receipts], [target])
            evidence = turn.retrieval_usage["evidenceCheck"]
            self.assertEqual(evidence["status"], "supported", evidence)
            self.assertEqual(evidence["citationStatus"], "verified", evidence)
            self.assertEqual(turn.invalidated_citations, [])
            self.assertEqual(len(turn.verified_citations), 1)
            citation = turn.verified_citations[0]
            self.assertEqual((citation["path"], citation["anchor"]), (target, "calibration"))
            self.assertIn(fact, citation["excerpt"])
            valid, reason = retrieval.verify_receipt(citation)
            self.assertTrue(valid, reason)
            return turn, results.candidates

        with closing(StudioStore(db_path, workspace_root=root)) as store:
            with closing(WikiIngestGraph(root, CallableLLMClient(draft), store)) as ingest:
                review = ingest.start([source], require_review=True)
                self.assertEqual(review.status, "interrupted", review.gate_errors)
                self.assertEqual(len(review.completed_unit_ids), 1)
                self.assertFalse((root / target).exists())
                self.assertEqual(list(reports.iterdir()), [])
                self.assertEqual(index.read_text(encoding="utf-8"), "# Wiki Index\n")
                self.assertEqual(log.read_text(encoding="utf-8"), "# Maintenance Log\n")
                applied = ingest.resume(review.run_id, decision="approve")

            self.assertEqual(applied.status, "certified", applied.gate_errors)
            self.assertEqual(applied.written_targets, [target])
            self.assertEqual((root / target).read_text(encoding="utf-8"), canonical)
            self.assertIn("[Aurora equipment](../sources/aurora.md)", index.read_text(encoding="utf-8"))
            self.assertIn(f"`{applied.run_id}`", log.read_text(encoding="utf-8"))
            report = reports / f"{applied.run_id}.md"
            self.assertCountEqual(applied.meta_updates, [p.relative_to(root).as_posix() for p in (index, log, report)])
            report_text = report.read_text(encoding="utf-8")
            self.assertIn(f"`{source}`", report_text)
            self.assertIn(f"`{target}`", report_text)

            first, first_results = query_wiki(store)
            store.append_turn_atomic(
                conversation_id=conversation_id,
                workspace_root=str(root),
                user_content=query,
                assistant_content=first.draft_answer,
                receipts=first.verified_citations,
                warnings=first.warnings,
                run_record=first.to_record(),
            )

        del ingest, store
        with closing(StudioStore(db_path, workspace_root=root)) as reopened_store:
            saved = reopened_store.get_conversation(conversation_id)
            self.assertIsNotNone(saved)
            self.assertEqual(saved["messages"][-1]["receipts"], first.verified_citations)
            self.assertEqual((root / target).read_text(encoding="utf-8"), canonical)
            reopened, reopened_results = query_wiki(reopened_store)
            self.assertEqual(reopened_results, first_results)
            self.assertEqual(reopened.draft_answer, first.draft_answer)
            self.assertEqual(reopened.verified_citations, first.verified_citations)

            before = {p: p.read_bytes() for p in (root / "wiki").rglob("*.md")}

            def reject_redraft(_request: LLMRequest) -> str:
                self.fail("Unchanged certified source should skip drafting")

            with closing(WikiIngestGraph(root, CallableLLMClient(reject_redraft), reopened_store)) as ingest:
                unchanged = ingest.start([source], incremental=True)
            self.assertEqual(unchanged.status, "certified", unchanged.gate_errors)
            self.assertEqual(unchanged.skipped_sources, [source])
            self.assertEqual(unchanged.written_targets, [])
            self.assertEqual({p: p.read_bytes() for p in (root / "wiki").rglob("*.md")}, before)


if __name__ == "__main__":
    unittest.main()
