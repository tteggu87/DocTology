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


if __name__ == "__main__":
    unittest.main()
