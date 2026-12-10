"""Tests for native LangGraph 1.1.6 runtime, StudioSqliteSaver, ONNX binding, and Sleek v3 / SCR-Lite."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph

from studio.core.checkpoint import StudioSqliteSaver, create_checkpointer
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3
from studio.core.store import StudioStore
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph


def _ingest_llm() -> CallableLLMClient:
    return CallableLLMClient(
        lambda _req: json.dumps(
            {
                "target_path": "wiki/alpha-note.md",
                "title": "Alpha Policy",
                "content": "# Alpha Policy\n\nAlpha budget is 200M KRW for Q4.\n",
                "claims": ["Alpha budget is 200M KRW for Q4."],
                "omitted": False,
            },
            ensure_ascii=False,
        )
    )


def _chat_llm() -> CallableLLMClient:
    return CallableLLMClient(
        lambda _req: "알파([Alpha](wiki/alpha.md))와 브릿지([Bridge](wiki/bridge.md)) 문서를 근거로 요약합니다."
    )


class TestStudioV2LangGraphRuntime(unittest.TestCase):
    def test_all_three_graphs_compile_to_native_langgraph_stategraphs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "intro.md").write_text("# Intro\n\nHello wiki.\n", encoding="utf-8")

            retrieval = UnifiedRetrieval(root, mode="wiki")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)
            cp = create_checkpointer(root, mode="wiki")
            try:
                chat_g = WikiChatGraph(retrieval, _chat_llm())
                ingest_g = WikiIngestGraph(root, _ingest_llm(), store, mode="wiki", checkpointer=cp)
                lint_g = WikiLintGraph(root, store, mode="wiki")

                self.assertIsInstance(chat_g.compiled_graph, CompiledStateGraph)
                self.assertIsInstance(ingest_g.compiled_graph, CompiledStateGraph)
                self.assertIsInstance(lint_g.compiled_graph, CompiledStateGraph)

                self.assertTrue({"classify_query", "hybrid_retrieve", "read_and_expand", "synthesize_answer", "verify_citations"}.issubset(set(chat_g.compiled_graph.nodes.keys())))
                self.assertTrue({"preflight_and_plan", "plan_units", "draft_unit", "reconcile_conflicts", "review_gate", "apply_and_gate"}.issubset(set(ingest_g.compiled_graph.nodes.keys())))
                self.assertTrue({"scan_pages", "check_links_and_structure", "check_raw_sources", "summarize_report"}.issubset(set(lint_g.compiled_graph.nodes.keys())))
            finally:
                cp.close()
                store.close()

    def test_project_mode_uses_in_memory_checkpointer_without_creating_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cp = create_checkpointer(root, mode="project")
            self.assertIsInstance(cp, InMemorySaver)
            self.assertFalse((root / "state").exists())

    def test_sqlite_checkpointer_persists_interrupt_across_fresh_graph_instance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            (root / "wiki").mkdir()
            (root / "raw" / "alpha-note.md").write_text(
                "# Alpha Policy\n\nAlpha budget is 200M KRW for Q4.\n",
                encoding="utf-8",
            )
            (root / "wiki" / "alpha-note.md").write_text(
                "# Existing Alpha\n\nPrior manual wiki content.\n",
                encoding="utf-8",
            )

            db_path = root / "state" / "studio.db"
            cp_path = root / "state" / "studio_checkpoints.sqlite"

            # Phase 1: Start ingest with require_review=True -> hits native LangGraph interrupt().
            store1 = StudioStore(db_path, workspace_root=root)
            cp1 = StudioSqliteSaver(cp_path)
            try:
                g1 = WikiIngestGraph(root, _ingest_llm(), store1, mode="wiki", checkpointer=cp1)
                started = g1.start(["raw/alpha-note.md"], require_review=True)
                self.assertEqual(started.status, "interrupted")
                self.assertIsNotNone(started.interrupt)
                run_id = started.run_id
                self.assertTrue(cp_path.is_file())
            finally:
                cp1.close()
                store1.close()

            # Phase 2: Fresh store + fresh StudioSqliteSaver + fresh WikiIngestGraph resumes via Command(resume=...).
            store2 = StudioStore(db_path, workspace_root=root)
            cp2 = StudioSqliteSaver(cp_path)
            try:
                g2 = WikiIngestGraph(root, _ingest_llm(), store2, mode="wiki", checkpointer=cp2)
                resumed = g2.resume(
                    run_id,
                    decision="approve",
                    feedback="Overwrite confirmed after restart",
                )
                self.assertEqual(resumed.status, "certified")
                self.assertIn("wiki/alpha-note.md", resumed.written_targets)
            finally:
                cp2.close()
                store2.close()


class TestStudioV2SleekRankingAndOnnx(unittest.TestCase):
    def test_mean_idf_adaptive_gate_vector_backbone_vs_lexical_blend(self) -> None:
        # Natural query with common terms (low Mean-IDF) -> vector_backbone (no-fuse)
        lex = {
            "wiki/noisy.md": RankedCandidate("wiki/noisy.md", "Noisy", 90.0, "lexical_scan"),
            "wiki/true.md": RankedCandidate("wiki/true.md", "True", 10.0, "lexical_scan"),
        }
        sem = {
            "wiki/true.md": RankedCandidate("wiki/true.md", "True", 0.92, "onnx_semantic"),
            "wiki/noisy.md": RankedCandidate("wiki/noisy.md", "Noisy", 0.41, "onnx_semantic"),
        }
        common_df = {"how": 8, "does": 8, "work": 7}
        out_nat = rank_sleek_v3(
            query="how does work",
            terms=["how", "does", "work"],
            lexical_candidates=lex,
            semantic_candidates=sem,
            doc_freq=common_df,
            corpus_size=10,
            adjacency={},
            doc_titles={"wiki/noisy.md": "Noisy", "wiki/true.md": "True"},
            doc_snippets={},
            limit=5,
        )
        self.assertEqual(out_nat.fusion_mode, "vector_backbone")
        self.assertEqual(out_nat.candidates[0].path, "wiki/true.md")

        # Identifier/code query -> lexical_blend
        out_id = rank_sleek_v3(
            query="wiki_retrieval.py semantic_rows",
            terms=["wiki_retrieval.py", "semantic_rows"],
            lexical_candidates=lex,
            semantic_candidates=sem,
            doc_freq={"wiki_retrieval.py": 1, "semantic_rows": 1},
            corpus_size=10,
            adjacency={},
            doc_titles={"wiki/noisy.md": "Noisy", "wiki/true.md": "True"},
            doc_snippets={},
            limit=5,
        )
        self.assertEqual(out_id.fusion_mode, "lexical_blend")

    def test_local_ppr_reserves_novel_bridge_slot_and_falls_back_on_weak_graph(self) -> None:
        lex = {
            "wiki/a.md": RankedCandidate("wiki/a.md", "A", 80.0, "lexical_scan"),
            "wiki/b.md": RankedCandidate("wiki/b.md", "B", 70.0, "lexical_scan"),
            "wiki/c.md": RankedCandidate("wiki/c.md", "C", 60.0, "lexical_scan"),
            "wiki/d.md": RankedCandidate("wiki/d.md", "D", 50.0, "lexical_scan"),
        }
        # All top seeds link to wiki/bridge.md, which had 0 lexical match.
        adj = {
            "wiki/a.md": {"wiki/bridge.md"},
            "wiki/b.md": {"wiki/bridge.md"},
            "wiki/c.md": {"wiki/bridge.md"},
            "wiki/bridge.md": {"wiki/a.md", "wiki/b.md", "wiki/c.md"},
        }
        titles = {
            "wiki/a.md": "A",
            "wiki/b.md": "B",
            "wiki/c.md": "C",
            "wiki/d.md": "D",
            "wiki/bridge.md": "Bridge Hub",
        }
        out_bridge = rank_sleek_v3(
            query="topic query",
            terms=["topic", "query"],
            lexical_candidates=lex,
            semantic_candidates={},
            doc_freq={"topic": 4, "query": 4},
            corpus_size=5,
            adjacency=adj,
            doc_titles=titles,
            doc_snippets={"wiki/bridge.md": "Bridge summary"},
            limit=3,
        )
        self.assertTrue(out_bridge.ppr_qualified)
        self.assertEqual(out_bridge.ppr_bridge_path, "wiki/bridge.md")
        self.assertEqual(out_bridge.candidates[0].path, "wiki/a.md")
        self.assertEqual(out_bridge.candidates[-1].path, "wiki/bridge.md")
        self.assertEqual(out_bridge.candidates[-1].origin, "graph_bridge")

        # Disconnected graph -> 0-slot fallback
        out_empty = rank_sleek_v3(
            query="topic query",
            terms=["topic", "query"],
            lexical_candidates=lex,
            semantic_candidates={},
            doc_freq={"topic": 4, "query": 4},
            corpus_size=5,
            adjacency={},
            doc_titles=titles,
            doc_snippets={},
            limit=3,
        )
        self.assertFalse(out_empty.ppr_qualified)
        self.assertIsNone(out_empty.ppr_bridge_path)

    def test_scr_lite_multi_anchor_coverage_and_single_entity_zero_intervention(self) -> None:
        # Pool has alpha (100), filler1 (80), filler2 (70), beta (60 -> >= 0.75 * 70 = 52.5), gamma (10 -> below floor)
        lex = {
            "wiki/alpha.md": RankedCandidate("wiki/alpha.md", "알파엔진", 100.0, "lexical_scan"),
            "wiki/filler1.md": RankedCandidate("wiki/filler1.md", "일반문서1", 80.0, "lexical_scan"),
            "wiki/filler2.md": RankedCandidate("wiki/filler2.md", "일반문서2", 70.0, "lexical_scan"),
            "wiki/beta.md": RankedCandidate("wiki/beta.md", "베타엔진", 60.0, "lexical_scan"),
            "wiki/gamma.md": RankedCandidate("wiki/gamma.md", "감마엔진", 10.0, "lexical_scan"),
        }
        titles = {k: v.title for k, v in lex.items()}

        # Multi-entity Korean query with particles ("알파엔진과 베타엔진과 감마엔진 비교")
        out_multi = rank_sleek_v3(
            query="알파엔진과 베타엔진과 감마엔진 비교",
            terms=["알파엔진과", "베타엔진과", "감마엔진", "비교"],
            lexical_candidates=lex,
            semantic_candidates={},
            doc_freq={"비교": 5},
            corpus_size=5,
            adjacency={},
            doc_titles=titles,
            doc_snippets={},
            limit=3,
        )
        paths = [c.path for c in out_multi.candidates]
        self.assertEqual(paths[0], "wiki/alpha.md")  # Top-1 protected
        self.assertIn("wiki/beta.md", paths)  # Swapped in via SCR-Lite
        self.assertGreaterEqual(out_multi.scr_swaps, 1)
        self.assertIn("감마엔진", out_multi.missing_matched_entities)  # Below floor -> reported deterministically

        # Single-entity query -> 0% intervention
        out_single = rank_sleek_v3(
            query="알파엔진 설명",
            terms=["알파엔진", "설명"],
            lexical_candidates=lex,
            semantic_candidates={},
            doc_freq={"알파엔진": 1, "설명": 5},
            corpus_size=5,
            adjacency={},
            doc_titles=titles,
            doc_snippets={},
            limit=3,
        )
        self.assertEqual(out_single.scr_swaps, 0)
        self.assertEqual(out_single.missing_matched_entities, [])

    def test_unified_retrieval_onnx_lane_and_chat_graph_usage_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "wiki" / "alpha.md").write_text(
                "# Alpha Guide\n\nAlpha connects to [[bridge]].\n",
                encoding="utf-8",
            )
            (root / "wiki" / "beta.md").write_text(
                "# Beta Guide\n\nBeta also links to [[bridge]].\n",
                encoding="utf-8",
            )
            (root / "wiki" / "gamma.md").write_text(
                "# Gamma Guide\n\nGamma also links to [[bridge]].\n",
                encoding="utf-8",
            )
            (root / "wiki" / "bridge.md").write_text(
                "# Bridge Architecture\n\nCentral connector referenced by Alpha, Beta, and Gamma.\n",
                encoding="utf-8",
            )

            # Without ONNX configured: graceful fallback with detailed diagnostic fields
            ret_plain = UnifiedRetrieval(root, mode="wiki")
            status_plain = ret_plain.get_retrieval_status()
            self.assertIn("onnx", status_plain)
            self.assertFalse(status_plain["onnx"]["available"])
            self.assertIn("packages", status_plain["onnx"])
            self.assertIn("allReady", status_plain["onnx"]["packages"])
            self.assertFalse(status_plain["onnx"]["modelConfigured"])
            self.assertFalse(status_plain["onnx"]["modelPresent"])
            self.assertEqual(status_plain["onnx"]["vectorsRows"], 0)

            # With ONNX semantic search lane injected:
            def fake_onnx(query: str, limit: int):
                return [
                    {"path": "wiki/alpha.md", "title": "Alpha Guide", "semantic_score": 0.91},
                    {"path": "wiki/beta.md", "title": "Beta Guide", "semantic_score": 0.84},
                    {"path": "wiki/gamma.md", "title": "Gamma Guide", "semantic_score": 0.78},
                ]

            ret_onnx = UnifiedRetrieval(root, mode="wiki", semantic_search_fn=fake_onnx)
            status_onnx = ret_onnx.get_retrieval_status()
            self.assertTrue(status_onnx["onnx"]["available"])
            self.assertTrue(status_onnx["onnx"]["modelConfigured"])
            self.assertTrue(status_onnx["onnx"]["modelPresent"])
            self.assertEqual(status_onnx["onnx"]["vectorsRows"], 4)
            self.assertTrue(status_onnx["lanes"]["onnx"])

            res = ret_onnx.search("guide overview", limit=3)
            self.assertTrue(res.metadata["onnxUsed"])
            self.assertEqual(res.metadata["pprBridgePath"], "wiki/bridge.md")

            chat = WikiChatGraph(ret_onnx, _chat_llm())
            final_state = None
            for _ev, st in chat.run_stream(query="guide overview", conversation_id="conv_test"):
                final_state = st
            self.assertIsNotNone(final_state)
            assert final_state is not None
            usage = final_state.retrieval_usage
            self.assertGreater(usage["lanes"]["onnx"], 0)
            self.assertIn(usage["fusionMode"], {"vector_backbone", "lexical_blend"})
            origins = {c["path"]: c.get("origin") for c in final_state.verified_citations}
            self.assertEqual(origins.get("wiki/bridge.md"), "graph_bridge")


if __name__ == "__main__":
    unittest.main()
