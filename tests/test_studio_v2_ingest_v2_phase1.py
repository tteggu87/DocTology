"""Phase 1 tests for WikiIngestGraph v2: safe merge, optimistic target locking, and wiki/_meta/ sync."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from studio.core.llm import CallableLLMClient, LLMRequest
from studio.core.store import StudioStore
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph


class TestWikiIngestGraphV2Phase1(unittest.TestCase):
    def _make_workspace(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / "raw").mkdir(parents=True)
        (root / "wiki" / "concepts").mkdir(parents=True)
        return root

    def test_existing_wiki_page_semantic_merge_preserves_prior_knowledge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            existing = root / "wiki" / "concepts" / "cache.md"
            existing.write_text("# 캐시 정책\n\n기존 사실: TTL은 60초입니다.\n", encoding="utf-8")
            (root / "raw" / "cache-v2.md").write_text("# 캐시 v2\n\n신규 사실: 최대 크기는 512MB입니다.\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            seen_existing_hint = []
            seen_merge_call = []

            def smart_llm(req: LLMRequest) -> str:
                sys_text = req.messages[0].content
                user_text = req.messages[-1].content
                if "semantic merge worker" in sys_text:
                    seen_merge_call.append(user_text)
                    return json.dumps(
                        {
                            "merged_markdown": (
                                "# 캐시 정책\n\n"
                                "기존 사실: TTL은 60초입니다.\n\n"
                                "## v2 확장\n\n"
                                "신규 사실: 최대 크기는 512MB입니다.\n"
                            )
                        }
                    )
                if "wiki/concepts/cache.md" in user_text:
                    seen_existing_hint.append(True)
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/cache.md",
                        "markdown": "# 캐시 v2\n\n신규 사실: 최대 크기는 512MB입니다.\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(smart_llm), store, mode="wiki")
            state = graph.start(["raw/cache-v2.md"])

            self.assertEqual(state.status, "certified")
            self.assertTrue(seen_existing_hint, "Draft worker should receive existing wiki candidates")
            self.assertEqual(len(seen_merge_call), 1, "Semantic merge worker should run for existing target")
            self.assertIn("wiki/concepts/cache.md", state.base_target_hashes)
            self.assertTrue(state.base_target_hashes["wiki/concepts/cache.md"].startswith("sha256:"))

            final_text = existing.read_text(encoding="utf-8")
            self.assertIn("TTL은 60초입니다", final_text)
            self.assertIn("최대 크기는 512MB입니다", final_text)
            store.close()

    def test_existing_wiki_page_lossless_fallback_when_llm_omits_merged_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            existing = root / "wiki" / "concepts" / "cache.md"
            existing.write_text("# 캐시 정책\n\n기존 핵심 문단입니다.\n", encoding="utf-8")
            (root / "raw" / "extra.md").write_text("# 추가 노트\n\n새로운 문단입니다.\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            def naive_llm(_req: LLMRequest) -> str:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/cache.md",
                        "markdown": "# 추가 노트\n\n새로운 문단입니다.\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(naive_llm), store, mode="wiki")
            state = graph.start(["raw/extra.md"])

            self.assertEqual(state.status, "certified")
            final_text = existing.read_text(encoding="utf-8")
            self.assertIn("기존 핵심 문단입니다", final_text)
            self.assertIn("새로운 문단입니다", final_text)
            self.assertIn("## 추가 노트", final_text)
            store.close()

    def test_stale_target_optimistic_lock_fails_closed_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            existing = root / "wiki" / "concepts" / "cache.md"
            existing.write_text("# 캐시 정책\n\n초기 버전\n", encoding="utf-8")
            (root / "raw" / "update.md").write_text("# 업데이트\n\n신규 내용\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            def draft_llm(_req: LLMRequest) -> str:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/cache.md",
                        "markdown": "# 업데이트\n\n신규 내용\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(draft_llm), store, mode="wiki")
            paused = graph.start(["raw/update.md"], require_review=True)
            self.assertEqual(paused.status, "interrupted")

            # External concurrent edit while paused for review
            external_edit = "# 캐시 정책\n\n외부에서 방금 수정한 중요 내용\n"
            existing.write_text(external_edit, encoding="utf-8")

            resumed = graph.resume(paused.run_id, decision="approve")
            self.assertEqual(resumed.status, "failed")
            self.assertTrue(any(e.startswith("stale_target:") for e in resumed.gate_errors))
            # External edit must remain untouched
            self.assertEqual(existing.read_text(encoding="utf-8"), external_edit)
            store.close()

    def test_meta_sync_updates_index_log_report_and_passes_wiki_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_workspace(tmp)
            (root / "raw" / "guide.md").write_text("# 분산 락\n\n락 프로토콜 설명입니다.\n", encoding="utf-8")
            store = StudioStore(root / "state" / "studio.db", workspace_root=root)

            def draft_llm(_req: LLMRequest) -> str:
                return json.dumps(
                    {
                        "action": "project",
                        "target_path": "wiki/concepts/distributed-lock.md",
                        "markdown": "# 분산 락\n\n락 프로토콜 설명입니다.\n",
                    }
                )

            graph = WikiIngestGraph(root, CallableLLMClient(draft_llm), store, mode="wiki")
            state = graph.start(["raw/guide.md"])

            self.assertEqual(state.status, "certified")
            self.assertIn("wiki/_meta/index.md", state.meta_updates)
            self.assertIn("wiki/_meta/log.md", state.meta_updates)
            self.assertTrue(any(p.startswith("wiki/_meta/ingest_reports/") for p in state.meta_updates))

            index_text = (root / "wiki" / "_meta" / "index.md").read_text(encoding="utf-8")
            log_text = (root / "wiki" / "_meta" / "log.md").read_text(encoding="utf-8")
            self.assertIn("../concepts/distributed-lock.md", index_text)
            self.assertIn(state.run_id, log_text)

            # WikiLintGraph must find 0 unindexed_wiki_page and 0 broken_link
            lint = WikiLintGraph(root, store, mode="wiki").run()
            codes = [issue.code for issue in lint.issues]
            self.assertNotIn("unindexed_wiki_page", codes)
            self.assertNotIn("broken_link", codes)
            store.close()


if __name__ == "__main__":
    unittest.main()
