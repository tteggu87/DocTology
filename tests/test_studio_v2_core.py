from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from studio.core.llm import LLMMessage, LLMRequest, OpenAICompatibleClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.skills import CANONICAL_SKILLS, SkillLoader
from studio.core.store import StudioStore

REPO_ROOT = Path(__file__).resolve().parents[1]


class StudioV2CoreTests(unittest.TestCase):
    def test_skill_loader_canonical_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in CANONICAL_SKILLS:
                skill_dir = root / ".agents" / "skills" / name
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text(f"# {name}\nInstructions.\n", encoding="utf-8")
            loader = SkillLoader(root)
            self.assertEqual(loader.list_skills(), list(CANONICAL_SKILLS))
            doc = loader.load_skill("llm-wiki-loop")
            self.assertEqual(doc.name, "llm-wiki-loop")
            self.assertIn("Instructions.", doc.content)
            with self.assertRaises(ValueError):
                loader.load_skill("../etc/passwd")
            with self.assertRaises(ValueError):
                loader.load_skill("unknown-skill")

        real_loader = SkillLoader(REPO_ROOT)
        if (REPO_ROOT / ".agents" / "skills").is_dir():
            self.assertEqual(real_loader.list_skills(), list(CANONICAL_SKILLS))

    def test_store_persistence_and_read_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state" / "studio.db"
            store = StudioStore(db_path, workspace_root=root)
            try:
                result = store.append_turn_atomic(
                    conversation_id="conv_1",
                    workspace_root=str(root),
                    user_content="위키 요약해줘",
                    assistant_content="요약입니다 [Index](wiki/_meta/index.md)",
                    receipts=[{"path": "wiki/_meta/index.md", "sha256": "abc"}],
                    warnings=[],
                    run_record={"run_id": "run_1", "graph_id": "wiki_chat", "status": "completed"},
                )
                self.assertEqual(result["conversationId"], "conv_1")
            finally:
                store.close()

            reopened = StudioStore(db_path, workspace_root=root)
            try:
                convs = reopened.list_conversations(str(root))
                self.assertEqual(len(convs), 1)
                detail = reopened.get_conversation("conv_1")
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(len(detail["messages"]), 2)
                self.assertEqual(detail["messages"][1]["receipts"][0]["path"], "wiki/_meta/index.md")
            finally:
                reopened.close()

        with tempfile.TemporaryDirectory() as tmp:
            ro_root = Path(tmp)
            ro_store = StudioStore(ro_root / "state" / "studio.db", workspace_root=ro_root, read_only_workspace=True)
            try:
                ro_store.create_conversation(str(ro_root), title="RO", conversation_id="conv_ro")
                self.assertFalse((ro_root / "state").exists())
            finally:
                ro_store.close()

    def test_retrieval_two_char_korean_and_readonly_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki" / "_meta").mkdir(parents=True)
            (root / "raw").mkdir()
            (root / "state").mkdir()
            (root / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            (root / "wiki" / "_meta" / "index.md").write_text("# 색인\n전체 목록\n", encoding="utf-8")
            (root / "wiki" / "batch.md").write_text("# 배치\n위키 배치 처리 규칙\n", encoding="utf-8")
            (root / "wiki" / "other.md").write_text("# 기타\n본문에 배치 단어가 한 번 나옵니다.\n", encoding="utf-8")

            # Add an unrelated file outside allowed surface and a corrupt sqlite index.
            (root / "secret.txt").write_text("배치 비밀", encoding="utf-8")
            (root / "state" / "wiki_index.sqlite").write_text("not a sqlite db", encoding="utf-8")

            retrieval = UnifiedRetrieval(root, mode="wiki")
            res = retrieval.search("배치", limit=5)
            self.assertGreaterEqual(len(res.candidates), 2)
            self.assertEqual(res.candidates[0].path, "wiki/batch.md")
            self.assertFalse((root / "state" / "studio_search.sqlite").exists())

            with self.assertRaises(ValueError):
                retrieval.read_document("secret.txt")

            receipt = retrieval.read_document("wiki/batch.md")
            ok, reason = retrieval.verify_receipt(receipt)
            self.assertTrue(ok)
            self.assertEqual(reason, "verified")

    def test_retrieval_reads_existing_ro_sqlite_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wiki").mkdir()
            (root / "state").mkdir()
            (root / "wiki" / "alpha.md").write_text("# Alpha Guide\nDetails about hybrid bonding.\n", encoding="utf-8")

            db_path = root / "state" / "studio_search.sqlite"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, path TEXT, title TEXT)")
                conn.execute("CREATE VIRTUAL TABLE document_fts USING fts5(path UNINDEXED, content)")
                conn.execute("INSERT INTO documents(path, title) VALUES (?, ?)", ("wiki/alpha.md", "Alpha Guide"))
                conn.execute("INSERT INTO document_fts(path, content) VALUES (?, ?)", ("wiki/alpha.md", "hybrid bonding"))
                conn.commit()
            finally:
                conn.close()

            retrieval = UnifiedRetrieval(root, mode="wiki")
            res = retrieval.search("hybrid", limit=5)
            self.assertEqual(len(res.candidates), 1)
            self.assertEqual(res.candidates[0].path, "wiki/alpha.md")
            self.assertEqual(res.candidates[0].source, "studio_fts")

    def test_openai_client_validation(self) -> None:
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("file:///etc/passwd")
        client = OpenAICompatibleClient("http://127.0.0.1:11434/v1", default_model="llama3")
        req = client._build_request(LLMRequest(messages=[LLMMessage("user", "hi")]), stream=False)
        self.assertEqual(req.full_url, "http://127.0.0.1:11434/v1/chat/completions")


if __name__ == "__main__":
    unittest.main()
