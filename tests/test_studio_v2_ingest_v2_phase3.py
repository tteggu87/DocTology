"""Tests for WikiIngestGraph v2 Phase 3: non-blocking refresh_retrieval node, immediate WikiChatGraph citation, and autonomous batch regression."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

from studio.core.llm import CallableLLMClient, LLMClient, LLMRequest, LLMResponse
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BOOTSTRAP_PATH = (
    _REPO_ROOT / ".agents" / "skills" / "llm-wiki-bootstrap" / "scripts" / "bootstrap_llm_wiki.py"
)


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("_phase3_bootstrap_llm_wiki", _BOOTSTRAP_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FnLLM(LLMClient):
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        return LLMResponse(content=self._handler(request), model=request.model or "mock-model")


class TestWikiIngestGraphV2Phase3(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bootstrap = _load_bootstrap()

    def _make_vault(self, *, with_sqlite_schema: bool = False, schema_override: str | None = None) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "vault"
        if with_sqlite_schema:
            self.bootstrap.scaffold(root, force=False, sqlite_enabled=True)
            if schema_override is not None:
                schema_dest = root / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
                schema_dest.write_text(schema_override, encoding="utf-8")
            (root / "raw").mkdir(parents=True, exist_ok=True)
            (root / "wiki" / "concepts").mkdir(parents=True, exist_ok=True)
            return root

        (root / "raw").mkdir(parents=True)
        (root / "wiki" / "concepts").mkdir(parents=True)
        (root / "wiki" / "_meta").mkdir(parents=True)
        (root / "wiki" / "_meta" / "index.md").write_text(
            "---\ntitle: Wiki Index\ntype: meta\nstatus: active\nupdated: 2026-12-10\n---\n\n# Wiki Index\n",
            encoding="utf-8",
        )
        (root / "wiki" / "_meta" / "log.md").write_text(
            "---\ntitle: Maintenance Log\ntype: meta\nstatus: active\nupdated: 2026-12-10\n---\n\n# Maintenance Log\n",
            encoding="utf-8",
        )
        return root

    def test_sqlite_vault_refresh_retrieval_and_immediate_chat_citation(self) -> None:
        root = self._make_vault(with_sqlite_schema=True)
        (root / "raw" / "photonics.md").write_text(
            "# Silicon Photonics\n\nCo-packaged optics reduces interconnect power to 4.2 pJ/bit.\n",
            encoding="utf-8",
        )

        def ingest_handler(_req: LLMRequest) -> str:
            return json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/concepts/silicon-photonics.md",
                    "markdown": (
                        "# Silicon Photonics\n\n"
                        "Co-packaged optics reduces interconnect power to 4.2 pJ/bit.\n"
                    ),
                },
                ensure_ascii=False,
            )

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, _FnLLM(ingest_handler), store, mode="wiki")
        self.addCleanup(graph.close)

        state = graph.start(["raw/photonics.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.retrieval_refresh.get("status"), "refreshed")
        self.assertGreaterEqual(int(state.retrieval_refresh.get("pages", 0)), 1)
        self.assertTrue((root / "state" / "wiki_index.sqlite").is_file())

        # Immediately query via UnifiedRetrieval + WikiChatGraph and verify citation
        retrieval = UnifiedRetrieval(root, mode="wiki")
        search_res = retrieval.search("Silicon Photonics 4.2 pJ/bit", limit=5, scope="wiki")
        hit_paths = [c.path for c in search_res.candidates]
        self.assertIn("wiki/concepts/silicon-photonics.md", hit_paths)

        chat_llm = CallableLLMClient(
            lambda _req: (
                "Co-packaged optics reduces interconnect power to 4.2 pJ/bit "
                "([Silicon Photonics](wiki/concepts/silicon-photonics.md))."
            )
        )
        chat = WikiChatGraph(retrieval, chat_llm)
        chat_state = None
        for _, st in chat.run_stream(
            query="What is the interconnect power of Silicon Photonics?",
            conversation_id="conv_phase3",
        ):
            chat_state = st
        self.assertIsNotNone(chat_state)
        assert chat_state is not None
        self.assertEqual(chat_state.status, "completed")
        cited_paths = [c.get("path") for c in chat_state.verified_citations]
        self.assertIn("wiki/concepts/silicon-photonics.md", cited_paths)

    def test_plain_vault_without_sqlite_schema_skips_refresh_cleanly(self) -> None:
        root = self._make_vault(with_sqlite_schema=False)
        (root / "raw" / "plain.md").write_text("# Plain Note\n\nSimple fact.\n", encoding="utf-8")

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(
            root,
            _FnLLM(
                lambda _req: json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/plain.md",
                        "markdown": "# Plain Note\n\nSimple fact.\n",
                    }
                )
            ),
            store,
            mode="wiki",
        )
        self.addCleanup(graph.close)

        state = graph.start(["raw/plain.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.retrieval_refresh["status"], "skipped")
        self.assertEqual(state.retrieval_refresh["reason"], "sqlite_not_configured")
        self.assertEqual(state.retrieval_refresh["rawIndexRefresh"]["status"], "refreshed")
        self.assertTrue((root / "state" / "raw_index.sqlite").is_file())
        self.assertFalse((root / "state" / "wiki_index.sqlite").exists())

    def test_refresh_error_is_non_blocking_and_preserves_certification(self) -> None:
        root = self._make_vault(with_sqlite_schema=True, schema_override="INVALID SQL STATEMENT;;;")
        (root / "raw" / "resilient.md").write_text("# Resilient\n\nStill certified.\n", encoding="utf-8")

        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(
            root,
            _FnLLM(
                lambda _req: json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/resilient.md",
                        "markdown": "# Resilient\n\nStill certified.\n",
                    }
                )
            ),
            store,
            mode="wiki",
        )
        self.addCleanup(graph.close)

        state = graph.start(["raw/resilient.md"], autonomous=True)
        self.assertEqual(state.status, "certified")
        self.assertEqual(state.retrieval_refresh.get("status"), "error")
        self.assertTrue(any(w.startswith("retrieval_refresh_failed:") for w in state.warnings))
        self.assertTrue((root / "wiki" / "concepts" / "resilient.md").is_file())

    def test_large_autonomous_batch_with_incremental_rerun_and_lint_zero_issues(self) -> None:
        root = self._make_vault(with_sqlite_schema=True)
        sources: list[str] = []
        for idx in range(1, 9):
            rel = f"raw/topic_{idx}.md"
            (root / rel).write_text(f"# Topic {idx}\n\nVerified fact #{idx}.\n", encoding="utf-8")
            sources.append(rel)

        def handler(req: LLMRequest) -> str:
            sys_txt = req.messages[0].content
            user_txt = req.messages[-1].content
            if "semantic merge worker" in sys_txt:
                return json.dumps(
                    {
                        "merged_markdown": (
                            "# Shared Topic\n\n"
                            "- Verified fact #7.\n"
                            "- Verified fact #8.\n"
                        )
                    },
                    ensure_ascii=False,
                )
            for idx in range(1, 9):
                if f"raw/topic_{idx}.md" in user_txt:
                    target = (
                        "wiki/concepts/shared-topic.md"
                        if idx in (7, 8)
                        else f"wiki/concepts/topic-{idx}.md"
                    )
                    return json.dumps(
                        {
                            "action": "project",
                            "target_path": target,
                            "markdown": f"# Topic {idx}\n\nVerified fact #{idx}.\n",
                        },
                        ensure_ascii=False,
                    )
            return json.dumps({"action": "omit", "reason": "unexpected"})

        llm = _FnLLM(handler)
        store = StudioStore(root / "state" / "studio.db")
        self.addCleanup(store.close)
        graph = WikiIngestGraph(root, llm, store, mode="wiki")
        self.addCleanup(graph.close)

        first = graph.start(sources, autonomous=True, incremental=True)
        self.assertEqual(first.status, "certified")
        self.assertEqual(len(first.written_targets), 7)  # 6 unique + 1 auto-merged shared target
        self.assertEqual(len(first.conflicts), 1)
        self.assertEqual(first.retrieval_refresh.get("status"), "refreshed")

        lint = WikiLintGraph(root).run()
        bad_lint = [i for i in lint.issues if i.code in {"unindexed_page", "broken_link"}]
        self.assertEqual(bad_lint, [])

        calls_after_first = len(llm.calls)
        second = graph.start(sources, autonomous=True, incremental=True)
        self.assertEqual(second.status, "certified")
        self.assertEqual(len(second.skipped_sources), 8)
        self.assertEqual(len(llm.calls), calls_after_first)


if __name__ == "__main__":
    unittest.main()
