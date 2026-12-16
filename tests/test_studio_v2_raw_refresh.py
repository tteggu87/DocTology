"""Outlook saves refresh existing lexical and semantic indexes before returning."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from studio.api.routes_outlook import handle_outlook_post
from studio.api.server import StudioServerApp
from studio.core.llm import CallableLLMClient
from studio.core.outlook_mail import OutlookMailService
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from tests.test_outlook_to_markdown import _FakeFolder, _FakeMailItem, _FakeOutlookApp, _FakePythonCom
from tests.test_studio_v2_passages import CharacterTokenizer


class OutlookRawRefreshTests(unittest.TestCase):
    folder = "user@company.com/Inbox"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.page = self.write("wiki/concepts/project.md", "# Project\nGeneral maintenance.\n")
        self.db = self.root / "state/raw_index.sqlite"
        self.primary = self.root / "state/wiki_index.sqlite"
        self.extra = self.root / "state/studio_extra_vectors.sqlite"
        self.module = WikiBootstrapBinding._load_module(self.root)
        self.enterContext(patch.dict(os.environ))
        for env_name, _ in self.module.ONNX_SETTINGS.values():
            os.environ.pop(env_name, None)

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def start_outlook(self, bodies):
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        items = [
            _FakeMailItem(
                entry_id=f"ID-{i}", store_id="STORE", subject=f"안내 {i:03d}",
                received=start + timedelta(days=i), text_body=body,
            )
            for i, body in enumerate(bodies)
        ]
        inbox = _FakeFolder("Inbox", store_id="STORE", items=items)
        stores = [_FakeFolder("user@company.com", store_id="STORE", subfolders=[inbox])]
        self.app = StudioServerApp(
            workspace_root=self.root, mode="wiki", llm=CallableLLMClient(lambda _: ""),
            outlook_factory=lambda: OutlookMailService(
                coinitialize=True, app_factory=lambda: _FakeOutlookApp(stores), pythoncom_module=_FakePythonCom(),
            ),
        )
        self.addCleanup(self.app.close)

    def post(self, action, **options):
        body = {"folder": self.folder, "days": None, "limit": None, **options}
        handler = Mock()
        handler._read_json_body.return_value = body
        self.assertTrue(handle_outlook_post(handler, self.app, f"/api/v2/outlook/{action}"))
        handler._send_json.assert_called_once()
        args, kwargs = handler._send_json.call_args
        payload = args[0]
        self.assertEqual(kwargs.get("code", 200), 200, payload)
        return payload

    def configure_vectors(self):
        self.write("model.onnx", "fixture")
        self.write("tokenizer.json", "fixture")
        self.write("state/retrieval_config.json", json.dumps({
            "model_path": "model.onnx", "tokenizer_path": "tokenizer.json",
        }))
        provider = Mock(
            model_identity="test-model", tokenizer_identity="test-tokenizer",
            preprocessing_identity="test-preprocessing", _fixed_width=False,
            max_sequence_length=512, document_prefix="", batch_size=12,
        )
        provider.embed.side_effect = lambda texts: [[0., 1.] for _ in texts]
        provider.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
        provider.embed_query.return_value = [1., 0.]
        factory = self.enterContext(patch.object(self.module, "provider_from_config", return_value=provider))
        self.enterContext(patch("studio.core.passage_index._unrestricted", return_value=CharacterTokenizer()))
        self.enterContext(patch.object(WikiBootstrapBinding, "_probe_packages", return_value={
            "allReady": True, "onnxruntime": True, "tokenizers": True,
        }))
        return factory

    def test_export_451_raw_mails_indexes_latest_body_before_return(self):
        self.start_outlook(["일반 공지"] * 450 + ["마지막 본문의 청록수정단서"])
        self.assertFalse(self.db.exists())
        report = self.post("export", saveImages=False)
        self.assertEqual(report["exported"], 451, report.get("errors"))
        self.assertEqual(report["rawIndexRefresh"]["documents"], 451)
        self.assertTrue(self.db.is_file())
        self.assertFalse(self.primary.exists())
        last = sorted(report["exportedPaths"])[450]
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                """SELECT d.path FROM raw_chunk_fts
                   JOIN raw_chunks c ON c.rowid = raw_chunk_fts.rowid
                   JOIN raw_documents d ON d.id = c.document_id
                   WHERE raw_chunk_fts MATCH ?""",
                ("청록수정단서",),
            ).fetchone()[0], last)
        search = UnifiedRetrieval(self.root, profile="baseline").search("청록수정단서", scope="raw", lexical_only=True)
        self.assertTrue(search.metadata["scanLimited"])
        self.assertEqual(search.candidates[0].path, last)
        self.assertIn("vault_raw_fts", search.metadata["candidateSources"][last])

    def test_outlook_recovers_missing_then_stale_primary_before_search(self):
        factory = self.configure_vectors()
        self.start_outlook(["청개구리 회의록입니다.", "열대과일 결과입니다.", "붉은산호 일정입니다."])
        keys = {m["entryId"]: m["dedupKey"] for m in self.post("messages")["messages"]}
        self.assertFalse(self.primary.exists())
        first = self.post("export", dedupKeys=[keys["ID-0"]], saveImages=False)
        self.assertEqual(first["vectorRefresh"]["status"], "ready", first)
        self.assertTrue(self.primary.is_file())
        self.assertTrue(self.extra.is_file())
        self.assertEqual(first["vectorRefresh"]["documents"], 1)
        self.assert_semantic_search(first["exportedPaths"][0], "semantic-alias")

        self.page.write_text("# Project\nNew canonical wiki content.\n", encoding="utf-8")
        with self.assertRaises(self.module.IndexStateError):
            with closing(self.module.open_current_index(self.root)):
                pass
        second = self.post("export", dedupKeys=[keys["ID-1"]], saveImages=False)
        self.assertEqual(second["vectorRefresh"]["status"], "ready", second)
        self.assertEqual(second["vectorRefresh"]["documents"], 2)
        self.assertEqual(second["rawIndexRefresh"]["changed_files"], 1)
        self.assertEqual(second["rawIndexRefresh"]["unchanged_files"], 1)
        self.assert_semantic_search(second["exportedPaths"][0], "열대과일")

        # A current FTS snapshot can still carry vectors for a prior model.
        factory.return_value.model_identity = "replacement-model"
        third = self.post("export", dedupKeys=[keys["ID-2"]], saveImages=False)
        self.assertEqual(third["vectorRefresh"]["status"], "ready", third)
        self.assertEqual(third["vectorRefresh"]["documents"], 3)
        self.assert_semantic_search(third["exportedPaths"][0], "붉은산호")

    def assert_semantic_search(self, expected, query):
        result = UnifiedRetrieval(self.root, profile="baseline").search(query, scope="raw")
        self.assertTrue(result.metadata["onnxUsed"], result.warnings)
        self.assertEqual(result.candidates[0].path, expected)

    def test_outlook_recovers_primary_when_its_schema_is_missing(self):
        self.configure_vectors()
        self.start_outlook(["회의록입니다.", "산호초 일정입니다."])
        keys = {m["entryId"]: m["dedupKey"] for m in self.post("messages")["messages"]}
        self.assertEqual(self.post("export", dedupKeys=[keys["ID-0"]])["vectorRefresh"]["status"], "ready")
        schema = self.module.indexer.schema_path_for(self.root)
        schema.unlink()
        self.assertTrue(self.primary.is_file())

        report = self.post("export", dedupKeys=[keys["ID-1"]])

        self.assertTrue(schema.is_file())
        self.assertEqual(report["vectorRefresh"]["status"], "ready", report)
        self.assert_semantic_search(report["exportedPaths"][0], "산호초")

    def test_vector_recovery_failure_preserves_outlook_and_raw_fts(self):
        factory = self.configure_vectors()
        factory.side_effect = self.module.SemanticLaneUnavailable("unavailable model")
        self.start_outlook(["재난대응계획을 첨부합니다."])
        report = self.post("export", saveImages=False)
        self.assertEqual((report["exported"], report["failed"]), (1, 0))
        self.assertEqual(report["vectorRefresh"], {"status": "error", "reason": "reindex_required"})
        self.assertEqual(report["rawIndexRefresh"]["status"], "refreshed")
        path = report["exportedPaths"][0]
        self.assertTrue((self.root / path).is_file())
        result = UnifiedRetrieval(self.root).search("재난대응계획을", scope="raw", lexical_only=True)
        self.assertEqual(result.candidates[0].path, path)

    def test_raw_fts_refuses_redirected_destination_without_failing_export(self):
        target = self.write("unrelated.txt", "keep")
        self.db.parent.mkdir(exist_ok=True)
        try:
            self.db.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.start_outlook(["강의 일정입니다."])

        report = self.post("export")

        self.assertEqual(report["exported"], 1)
        self.assertEqual(report["rawIndexRefresh"]["status"], "error")
        self.assertTrue((self.root / report["exportedPaths"][0]).is_file())
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")


    def test_outlook_extra_vectors_start_at_body_and_preserve_byte_hashes(self):
        import argparse
        from contextlib import closing
        import hashlib
        import struct
        from unittest import mock
        from studio.core.extra_index import _email_body_start_char, extra_blocks, refresh_extra
        from studio.core.retrieval import WikiBootstrapBinding

        self.write("wiki/concepts/guide.md", "# Guide\n\nPrimary wiki note.\n")
        body_line = "본문 핵심 안건: 워크숍 예산 승인 요청드립니다."
        self.start_outlook([body_line])
        report = self.post("export")
        email_rel = report["exportedPaths"][0]
        email_text = (self.root / email_rel).read_text(encoding="utf-8")
        email_bytes = email_text.encode("utf-8")

        plain_rel = "raw/notes/plain.md"
        self.write(plain_rel, "# 일반 메모\n\n헤더가 없는 일반 원문입니다.\n")
        empty_email_rel = "raw/outlook/empty.md"
        self.write(
            empty_email_rel,
            '---\nsource: "outlook"\n---\n\n# 빈 메일\n\n| 항목 | 내용 |\n| --- | --- |\n| 보낸 사람 | A |\n\n## 본문\n\n(본문 없음)\n',
        )
        self.assertGreater(_email_body_start_char(email_rel, email_text), 0)
        self.assertEqual(_email_body_start_char(plain_rel, (self.root / plain_rel).read_text(encoding="utf-8")), 0)
        self.assertEqual(
            _email_body_start_char(empty_email_rel, (self.root / empty_email_rel).read_text(encoding="utf-8")), 0
        )

        import shutil
        schema_rel = Path("templates/llm-wiki-three-layer/sqlite_operational.schema.sql")
        (self.root / schema_rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path.cwd() / schema_rel, self.root / schema_rel)
        mod = WikiBootstrapBinding._load_module(self.root)
        self.assertIsNotNone(mod)
        mod.indexer.rebuild(self.root, mod.indexer.DEFAULT_CHUNK_THRESHOLD)

        class _FakeEncoder:
            padding = None
            truncation = None

            def no_truncation(self):
                self.truncation = None

            def no_padding(self):
                self.padding = None

            def encode(self, s):
                class _Enc:
                    def __init__(self, value):
                        parts = []
                        pos = 0
                        for word in value.split():
                            start = value.find(word, pos)
                            end = start + len(word)
                            parts.append((start, end))
                            pos = end
                        self.ids = list(range(len(parts)))
                        self.offsets = parts

                return _Enc(s)

        vocab_file = self.root / "state" / "fake_vocab.json"
        vocab_file.parent.mkdir(parents=True, exist_ok=True)
        vocab_file.write_bytes(b"{}")

        class _FakeProvider:
            model_identity = "fake-model"
            tokenizer_identity = "fake-vocab-v1"
            preprocessing_identity = "fake-pre"
            tokenizer_path = str(vocab_file)
            document_prefix = ""
            max_sequence_length = 64
            _fixed_width = None
            batch_size = 8

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def close(self):
                return None

            def verify_artifacts(self, before_use=True):
                return None

            def embed_query(self, value):
                return [1.0, 0.0, 0.0, 0.0]

            def embed_documents(self, texts):
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        fake_provider = _FakeProvider()
        fake_cfg = argparse.Namespace(model_path=str(vocab_file), tokenizer_path=str(vocab_file))
        with (
            mock.patch.object(mod, "resolve_onnx_config", return_value=fake_cfg),
            mock.patch.object(mod, "provider_from_config", return_value=fake_provider),
            mock.patch("studio.core.passage_index._unrestricted", return_value=_FakeEncoder()),
            mock.patch("studio.core.extra_index.disabled", return_value=False),
        ):
            with closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")) as conn, conn:
                chunk_id, chunk_hash = conn.execute("SELECT id, content_hash FROM chunks LIMIT 1").fetchone()
                vec = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)
                conn.execute(
                    "INSERT OR REPLACE INTO chunk_embeddings "
                    "(chunk_id, chunk_hash, model_identity, tokenizer_identity, preprocessing_identity, "
                    "dimensions, vector, vector_fingerprint, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (chunk_id, chunk_hash, "fake-model", fake_provider.tokenizer_identity, "fake-pre", 4,
                     vec, hashlib.sha256(vec).hexdigest(), "2026-12-16T00:00:00Z"),
                )
            info = refresh_extra(self.root, overflow=False)
            self.assertEqual(info["status"], "ready")

            with closing(sqlite3.connect(self.extra)) as db:
                row = db.execute(
                    "SELECT start, stop, text_hash FROM passages WHERE chunk_id=?", (email_rel,)
                ).fetchone()
                plain_row = db.execute(
                    "SELECT start, stop FROM passages WHERE chunk_id=?", (plain_rel,)
                ).fetchone()
                empty_row = db.execute(
                    "SELECT start, stop FROM passages WHERE chunk_id=?", (empty_email_rel,)
                ).fetchone()

            self.assertIsNotNone(row)
            start, stop, text_hash = row
            self.assertGreater(start, 0)
            sliced = email_bytes[start:stop]
            self.assertEqual(hashlib.sha256(sliced).hexdigest(), text_hash)
            sliced_text = sliced.decode("utf-8")
            self.assertTrue(sliced_text.startswith(body_line))
            self.assertNotIn("| 보낸 사람 |", sliced_text)
            self.assertEqual(plain_row[0], 0)
            self.assertEqual(empty_row[0], 0)

            with closing(mod.open_current_index(self.root)) as conn:
                rows = [
                    r for blk in extra_blocks(conn, fake_provider, 4, 32, "all")
                    for r in blk if r["path"] == email_rel
                ]
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["passage_hash"])
            self.assertEqual(rows[0]["byte_start"], start)
            self.assertEqual(rows[0]["byte_end"], stop)


if __name__ == "__main__":
    unittest.main()
