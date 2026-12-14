"""Studio ingest candidate retrieval, wiki-only preflight and run lifetime."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from studio.core import extra_index, passage_index, retrieval, retrieval_refresh
from studio.core.gates import WriterLock
from studio.core.llm import CallableLLMClient
from studio.core.onnx_config import _ensure_schema
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.search_profiles import index_identity, load_profile, save_profile
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, split_source_units
from studio.core.vector_search import prepare_ingest_semantic_candidates
from studio.graphs import ingest_graph as ingest
from studio.graphs.ingest_graph import WikiIngestGraph, _build_candidate_semantic_query, inspect_ingest_wiki_retrieval


class IngestSemanticSearchTests(unittest.TestCase):
    def test_semantic_text_never_changes_lexical_policy_or_sleek_inputs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "wiki").mkdir()
        heading = "바다거북 개요"
        body = "배포기록 AB-12 v2.0 cached.md API cache"
        target = "wiki/turtle.md"
        (root / target).write_text("# " + heading, encoding="utf-8")
        (root / "wiki/cached.md").write_text("# " + body, encoding="utf-8")
        for profile, size, extra, budget in (
            ("ko_precision", 400, False, 12), ("ko_precision", 401, False, 40),
            ("ko_mixed", 400, False, 40), ("ko_mixed", 400, True, 40),
        ):
            with self.subTest(profile=profile, size=size, extra=extra):
                semantic = Mock(return_value=[{"path": target, "semantic_score": .89, "extra_source": extra}])
                engine = retrieval.UnifiedRetrieval(root, profile=profile, semantic_search_fn=semantic)
                paths = dict(engine.inventory())
                # Maintain the real policy threshold with inexpensive discovery hints.
                paths.update({f"wiki/{i}.md": root / f"wiki/{i}.md" for i in range(size - 2)})
                inv = retrieval.DocumentInventory(engine, paths)
                with (patch.object(engine, "_probe_sqlite_candidates", return_value=({}, [])) as fts,
                      patch.object(retrieval, "rank_sleek_v3", wraps=retrieval.rank_sleek_v3) as rank):
                    before = engine.search(heading, inventory=inv, limit=5)
                    semantic.assert_called_once_with(heading, budget)
                    after = engine.search(heading, semantic_query=body, inventory=inv, limit=5)
                    semantic.assert_called_with(body, budget)
                    self.assertEqual(fts.call_args_list[0], fts.call_args_list[1])
                    self.assertEqual(rank.call_args_list[0], rank.call_args_list[1])
                self.assertEqual(before, after)
                self.assertEqual(after.candidates[0].path, target)
                self.assertEqual(after.metadata["fieldScoring"], extra or size > 400)
                if profile == "ko_mixed":
                    self.assertEqual(after.metadata["extraLed"], extra)

    def test_empty_semantic_override_and_failure_preserve_lexical_hits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "wiki").mkdir()
        (root / "wiki/a.md").write_text("# Turtle", encoding="utf-8")
        semantic = Mock(side_effect=RuntimeError())
        engine = retrieval.UnifiedRetrieval(root, semantic_search_fn=semantic)
        plain = engine.search("Turtle", semantic_query="")
        semantic.assert_not_called()
        failed = engine.search("Turtle", semantic_query="body")
        self.assertTrue(plain.candidates)
        self.assertEqual(plain.candidates, failed.candidates)
        self.assertIn("ONNX 의미 검색 폴백", failed.warnings[0])


class IngestSemanticBatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mod = retrieval.WikiBootstrapBinding._load_module(self.root)
        config = SimpleNamespace(model_path="model", tokenizer_path="tokenizer")
        self.enterContext(patch.object(self.mod, "resolve_onnx_config", return_value=config))
        self.provider = Mock(model_identity="m", tokenizer_identity="t", preprocessing_identity="p")
        self.provider.embed_query.return_value = [1., 0.]
        self.factory = self.enterContext(patch.object(self.mod, "provider_from_config", return_value=self.provider))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.opened = self.enterContext(patch.object(self.mod, "open_current_index", return_value=self.db))
        self.statements = []
        self.db.set_trace_callback(self.statements.append)

    def test_one_provider_snapshot_and_scan_with_duplicate_queries_and_ties(self):
        bootstrap = runpy.run_path(str(Path(self.mod.__file__).with_name("bootstrap_llm_wiki.py")))
        self.db.executescript(bootstrap["sqlite_operational_schema_sql"]())
        packed = self.mod.pack_vector([1., 0.])
        for i in reversed(range(45)):
            path = f"wiki/{i}.md"
            self.db.execute("INSERT INTO pages VALUES (?, ?, 'T', 'concept', '', '')", (i, path))
            self.db.execute("INSERT INTO documents VALUES (?, ?, ?, 'T', '', 1)", (i, i, path))
            self.db.execute("INSERT INTO chunks VALUES (?, ?, 0, '', 1, 1, 0, 1, 'T', 'h')", (i, i))
            self.db.execute("INSERT INTO chunk_embeddings VALUES (?, 'h', 'm', 't', 'p', 2, ?, ?, '')",
                            (i, packed, hashlib.sha256(packed).hexdigest()))
        expected = self.mod.semantic_rows(self.db, [1., 0.], "m", "t", 40, "p")
        self.statements.clear()
        with patch("studio.core.vector_search.extra_blocks", return_value=[]) as extra:
            hits, warning = prepare_ingest_semantic_candidates(self.root, ["A", "B"] * 10, limit=40)
        self.assertIsNone(warning)
        self.assertEqual(hits, {"A": expected, "B": expected})
        self.assertEqual(extra.call_args.args[-1], "wiki")
        self.assertEqual(self.provider.embed_query.call_count, 2)
        self.provider.embed_documents.assert_not_called()
        self.provider.verify_artifacts.assert_called_once_with(before_use=True)
        self.factory.assert_called_once()
        self.opened.assert_called_once()
        for token in ("SAVEPOINT", "FROM chunk_embeddings", "RELEASE"):
            self.assertEqual(sum(token in s for s in self.statements), 1)
        self.provider.close.assert_called_once()

    def test_cancellation_stops_before_next_embedding_and_releases_resources(self):
        hits, warning = prepare_ingest_semantic_candidates(
            self.root, ["A", "B"], cancelled=lambda: self.provider.embed_query.called)
        self.assertEqual((hits, warning), ({}, None))
        self.provider.embed_query.assert_called_once_with("A")
        self.assertTrue(any("RELEASE" in s for s in self.statements))
        self.provider.close.assert_called_once()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.db.execute("SELECT 1")

    def test_changed_artifact_discards_all_hits_and_sanitizes_warning(self):
        self.provider.verify_artifacts.side_effect = RuntimeError("/secret/path body")
        with patch("studio.core.vector_search.semantic_batch", return_value={"body": [{"path": "wiki/a.md"}]}):
            hits, warning = prepare_ingest_semantic_candidates(self.root, ["body"])
        self.assertEqual(hits, {})
        self.assertIn("ONNX 의미 검색 폴백", warning)
        self.assertNotIn("/secret", warning)
        self.assertNotIn("body", warning)
        self.provider.close.assert_called_once()

    def test_disabled_or_cancelled_skips_index_and_provider(self):
        for disabled, cancelled in ((True, False), (False, True)):
            with patch("studio.core.vector_search.disabled", return_value=disabled):
                self.assertEqual(prepare_ingest_semantic_candidates(
                    self.root, ["A"], cancelled=lambda: cancelled), ({}, None))
        self.opened.assert_not_called()
        self.factory.assert_not_called()


class WikiIndexFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.mod = WikiBootstrapBinding._load_module(self.root)
        self.enterContext(patch.object(WikiBootstrapBinding, "_probe_packages", return_value={"allReady": True}))
        self.provider = Mock(model_identity="model", tokenizer_identity="tokens", preprocessing_identity="prep",
                             batch_size=4, _fixed_width=64, document_prefix="")
        self.provider.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
        self.provider.embed_query.return_value = [1., 0.]
        self.factory = self.enterContext(patch.object(self.mod, "provider_from_config", return_value=self.provider))
        self.enterContext(patch("studio.core.passage_index._unrestricted"))
        self.enterContext(patch("studio.core.passage_index._plan", side_effect=self.plan))
        self.write("model.onnx", "")
        self.write("tokens.json", "{}")
        self.config = self.write("state/retrieval_config.json", json.dumps({
            "model_path": "model.onnx", "tokenizer_path": "tokens.json",
        }))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def plan(text, *args, **kwargs):
        start = 0
        for part in text.encode().splitlines(keepends=True):
            yield start, start + len(part), extra_index._hash(part), 1
            start += len(part)

    def index(self, *, overflow=False):
        _ensure_schema(self.root)
        self.mod.refresh_retrieval(self.root, argparse.Namespace(chunk_threshold=4096))
        extra_index.refresh_extra(self.root, overflow=overflow)
        self.provider.reset_mock()
        self.factory.reset_mock()


class IngestWikiInspectionTests(WikiIndexFixture):
    def check_status(self, status, eligible, indexed):
        before = index_identity(self.root)
        result = inspect_ingest_wiki_retrieval(self.root)
        self.assertEqual((result["status"], result["wikiEligible"], result["wikiIndexed"], result["onnxReady"]),
                         (status, eligible, indexed, bool(indexed)), result)
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertEqual(index_identity(self.root), before)
        self.provider.embed_query.assert_not_called()
        self.provider.embed_documents.assert_not_called()

    def test_unconfigured_and_disabled_do_no_inventory_or_index_work(self):
        with patch.object(UnifiedRetrieval, "inventory") as inventory, patch.object(self.mod, "open_index") as db:
            self.config.unlink()
            self.check_status("unconfigured", 0, 0)
            self.write("state/studio_embedding_profiles.json",
                       '{"version":1,"profiles":{},"disabled":true,"active":null}')
            self.check_status("disabled", 0, 0)
            inventory.assert_not_called()
            db.assert_not_called()
            self.factory.assert_not_called()

    def test_missing_database_then_lexical_only_index(self):
        self.write("wiki/concepts/topic.md", "# Topic")
        self.check_status("missing", 1, 0)
        self.assertFalse((self.root / "templates").exists())
        _ensure_schema(self.root)
        self.mod.indexer.rebuild(self.root, 4096)
        self.check_status("unavailable", 1, 0)

    def test_current_stale_and_mismatched_cohorts_never_embed_new_raw(self):
        page = self.write("wiki/concepts/topic.md", "# Topic")
        self.index()
        self.write("raw/new.md", "private raw")
        self.check_status("ready", 1, 1)
        self.factory.assert_called_once()
        self.provider.close.assert_called_once()
        for field in ("model_identity", "tokenizer_identity", "preprocessing_identity"):
            with self.subTest(field=field), patch.object(self.provider, field, "other"):
                self.check_status("stale", 1, 0)
        page.write_text("# Topic changed")
        self.check_status("stale", 1, 0)

    def test_extra_only_and_raw_only_are_distinct(self):
        self.write("wiki/_meta/index.md", "metadata")
        self.write("wiki/blank.md", " ")
        self.write("raw/note.md", "raw")
        self.index()
        self.check_status("empty", 0, 0)
        self.write("wiki/decisions/other.md", "other")
        self.check_status("missing", 1, 0)
        self.index()
        self.write("raw/note.md", "raw changed")
        self.check_status("ready", 1, 1)
        self.write("wiki/decisions/other.md", "other changed")
        self.check_status("stale", 1, 0)

    def test_new_or_changed_supplemental_page_leaves_primary_available(self):
        self.write("wiki/concepts/main.md", "# Topic")
        self.index()
        self.write("wiki/decisions/other.md", "other")
        self.check_status("partial", 2, 1)
        self.index()
        self.check_status("ready", 2, 2)
        self.write("wiki/decisions/other.md", "other changed")
        self.check_status("partial", 2, 1)

    def test_parallel_drafting_shares_provider_and_never_serializes_candidates(self):
        self.write("wiki/concepts/main.md", "# Topic")
        self.index()
        self.write("raw/new.md", "# Topic\nSECRET_BODY\n" * 20)
        store = StudioStore(None, workspace_root=self.root)
        self.addCleanup(store.close)
        reply = Mock(return_value='{"action":"omit","reason":"fixture"}')
        graph = WikiIngestGraph(self.root, CallableLLMClient(reply), store, parallelism=4)
        self.addCleanup(graph.close)
        before = index_identity(self.root)
        with (patch.object(WikiBootstrapBinding, "query_semantic") as single,
              patch.object(self.mod, "open_current_index", wraps=self.mod.open_current_index) as opened,
              patch.object(ingest, "refresh_wiki_retrieval_index") as refresh):
            stream = list(graph.start_stream(["raw/new.md"], require_review=True, run_id="many"))
        self.assertEqual(stream[-1][1].status, "interrupted")
        summary, = [e.data["retrievalPreflight"] for e, _ in stream if "retrievalPreflight" in e.data]
        self.assertEqual((summary["status"], summary["pendingUnits"], summary["prefetchedQueries"]),
                         ("ready", 20, 1))
        self.assertGreaterEqual(summary["durationMs"], 0)
        self.assertEqual(reply.call_count, 20)
        self.assertIn("wiki/concepts/main.md", reply.call_args.args[0].messages[-1].content)
        self.factory.assert_called_once()
        self.provider.close.assert_called_once()
        self.provider.embed_query.assert_called_once()
        self.provider.embed_documents.assert_not_called()
        opened.assert_called_once()
        single.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(index_identity(self.root), before)
        self.assertFalse(graph._run_semantic_cache)
        history = list(graph.checkpointer.list({"configurable": {"thread_id": "many"}}))
        self.assertTrue(history)
        public = repr((stream, history, store.get_graph_run("many")))
        for secret in ("SECRET_BODY", "semantic_score", "model_identity", "semantic_query"):
            self.assertNotIn(secret, public)


class IngestWikiRefreshTests(WikiIndexFixture):
    def graph(self, **options):
        self.write("raw/input.md", "# Unrelated\nPRIVATE_RAW")
        store = StudioStore(None, workspace_root=self.root)
        self.addCleanup(store.close)
        reply = Mock(return_value='{"action":"omit","reason":"fixture"}')
        graph = WikiIngestGraph(self.root, CallableLLMClient(reply), store, **options)
        self.addCleanup(graph.close)
        return graph, reply

    def draft(self, graph):
        events = list(graph.start_stream(["raw/input.md"], require_review=True))
        state = events[-1][1]
        self.assertEqual(state.status, "interrupted", state.gate_errors)
        summary, = [e.data["retrievalPreflight"] for e, _ in events if "retrievalPreflight" in e.data]
        return state, summary

    def test_stale_primary_feeds_semantic_hit_and_reports_profile_fallback(self):
        target = "wiki/concepts/turtle.md"
        self.write(target, "# Turtle")
        self.index()
        self.write(target, "# Turtle changed")
        graph, reply = self.graph()
        validation = dict(queries=1, falseVerifications=0, baselineTop1=0, top1=1, baselineRecall=0, recall=1)
        save_profile(self.root, "ko_mixed", validation, index_identity(self.root))
        saved = self.root / "state/studio_search_profile.json"
        original = saved.read_bytes()
        self.assertEqual(load_profile(self.root)["source"], "validated")
        result = {}

        def refresh(*args, **kwargs):
            result.update(retrieval_refresh.refresh_wiki_only_retrieval_index(*args, **kwargs))
            return result

        with patch.object(ingest, "refresh_wiki_only_retrieval_index", side_effect=refresh):
            state, summary = self.draft(graph)
        self.assertEqual((summary["status"], summary["prefetchedQueries"]), ("ready", 1), summary)
        self.assertEqual(summary["refresh"]["status"], "refreshed")
        self.assertTrue(summary["refresh"]["primaryRefreshed"])
        self.assertTrue(summary["refresh"]["profileFallback"])
        self.assertEqual((result["profileBefore"], result["profileAfter"]), ("ko_mixed", "baseline"))
        self.assertTrue(any(w.startswith("preflight_search_profile_fallback:") for w in state.warnings))
        self.assertEqual(load_profile(self.root)["source"], "fallback")
        self.assertEqual(saved.read_bytes(), original)
        self.assertIn(target, reply.call_args.args[0].messages[-1].content)
        self.provider.embed_query.assert_called_once()
        self.assertNotIn("PRIVATE_RAW", repr(self.provider.embed_documents.call_args_list))
        self.assertFalse((self.root / "state" / extra_index.INDEX).exists())

    def raw_snapshot(self):
        with extra_index._reader(self.root / "state" / extra_index.INDEX) as db:
            return (db.execute("SELECT * FROM sources WHERE path LIKE 'raw/%' ORDER BY path").fetchall(),
                    db.execute("SELECT * FROM passages WHERE chunk_id LIKE 'raw/%' ORDER BY chunk_id,start").fetchall())

    def test_secondary_only_preserves_raw_windows_and_skips_unchanged_wiki(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.write("raw/keep.md", "KEEP\nSECOND")
        self.write("raw/edit.md", "OLD")
        self.write("wiki/decisions/edit.md", "old wiki")
        self.write("wiki/decisions/keep.md", "unchanged wiki")
        deleted = self.write("wiki/decisions/gone.md", "deleted wiki")
        self.index(overflow=True)
        before = self.raw_snapshot()
        self.assertEqual(tuple(map(len, before)), (2, 3))
        primary = self.root / "state/wiki_index.sqlite"
        stamp = extra_index._stamp(primary)
        deleted.unlink()
        self.write("raw/edit.md", "CHANGED_RAW")
        self.write("raw/new.md", "NEW_RAW")
        self.write("wiki/decisions/edit.md", "edited wiki")
        self.write("wiki/decisions/new.md", "new wiki")
        self.write("wiki/_meta/ignore.md", "metadata")
        with patch.object(retrieval_refresh, "build_passages") as passages:
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["status"], "refreshed", result)
        self.assertFalse(result["primaryRefreshed"])
        self.assertTrue(result["extraRefreshed"])
        self.assertEqual(extra_index._stamp(primary), stamp)
        passages.assert_not_called()
        texts = [text for call in self.provider.embed_documents.call_args_list for text in call.args[0]]
        self.assertCountEqual(texts, ["edited wiki", "new wiki"])
        self.assertEqual(self.raw_snapshot(), before)
        with extra_index._reader(self.root / "state" / extra_index.INDEX) as db:
            meta = extra_index._open_meta(db, self.provider)
            manifest, docs = extra_index._manifest(db)
            counts = dict(db.execute("SELECT chunk_id,count(*) FROM passages GROUP BY chunk_id"))
            self.assertEqual((meta["manifest"], meta["overflow"]), (manifest, "1"))
            self.assertEqual(len(docs), int(meta["documents"]))
            self.assertEqual(sum(counts.values()), int(meta["windows"]))
            self.assertEqual(set(counts), set(docs))
            self.assertEqual((len(docs), sum(counts.values())), (5, 6))
        status = extra_index.extra_status(self.root, self.provider, only_extra=True)
        self.assertEqual((status["state"], status["documents"]), ("stale", 4), status)
        with closing(self.mod.open_current_index(self.root)) as conn:
            paths = [row["path"] for block in extra_index.extra_blocks(conn, self.provider, 2, 2, "all")
                     for row in block]
        self.assertCountEqual(paths, ["raw/keep.md", "raw/keep.md", "wiki/decisions/edit.md",
                                      "wiki/decisions/keep.md", "wiki/decisions/new.md"])
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")
        self.assertEqual(retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)["reason"], "already_current")

    def test_missing_primary_with_only_supplemental_wiki_can_bootstrap(self):
        self.write("raw/private.md", "private")
        self.write("wiki/decisions/a.md", "supplemental")
        _ensure_schema(self.root)
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["status"], "refreshed", result)
        self.assertTrue(result["primaryRefreshed"])
        self.assertTrue(result["extraRefreshed"])
        self.provider.embed_documents.assert_called_once_with(["supplemental"])
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")

    def test_empty_wiki_only_refresh_creates_no_extra_db_and_deletion_drops_last_wiki(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.index()
        self.write("raw/new.md", "new raw")
        result = extra_index.refresh_extra(self.root, wiki_only=True)
        self.assertEqual(result, {"status": "empty", "documents": 0, "windows": 0})
        self.assertFalse((self.root / "state" / extra_index.INDEX).exists())
        deleted = self.write("wiki/decisions/gone.md", "gone")
        self.index()
        before = self.raw_snapshot()
        deleted.unlink()
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertTrue(result["extraRefreshed"], result)
        self.assertFalse(result["primaryRefreshed"])
        self.assertEqual(self.raw_snapshot(), before)
        self.provider.embed_documents.assert_not_called()
        self.assertEqual(extra_index.extra_status(self.root, self.provider, only_extra=True)["state"], "indexed")
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")

    def test_incompatible_raw_cache_never_reembedded(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.write("raw/secret.md", "SECRET")
        self.write("wiki/decisions/page.md", "wiki")
        for key in ("identity", "dimensions"):
            with self.subTest(key=key):
                self.index()
                with closing(sqlite3.connect(self.root / "state" / extra_index.INDEX)) as db, db:
                    db.execute("UPDATE metadata SET value='99' WHERE key=?", (key,))
                result = extra_index.refresh_extra(self.root, wiki_only=True)
                self.assertEqual(result["documents"], 1)
                self.assertEqual(self.raw_snapshot(), ([], []))
                self.assertNotIn("SECRET", repr(self.provider.embed_documents.call_args_list))
                self.assertEqual(extra_index.extra_status(self.root, self.provider, only_extra=True)["state"],
                                 "indexed")

    def test_corrupt_retained_rows_require_full_reindex_and_prevent_publication(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.write("wiki/decisions/page.md", "wiki")
        self.write("raw/secret.md", "SECRET")
        path = self.root / "state" / extra_index.INDEX
        for damage in ("vector", "manifest", "digest"):
            with self.subTest(damage=damage):
                self.index()
                with closing(sqlite3.connect(path)) as db, db:
                    if damage == "vector":
                        db.execute("UPDATE passages SET vector=zeroblob(length(vector)) WHERE chunk_id LIKE 'raw/%'")
                    else:
                        db.execute("UPDATE metadata SET value='99' WHERE key=?", (damage,))
                before = index_identity(self.root), path.read_bytes()
                check = inspect_ingest_wiki_retrieval(self.root)
                self.assertEqual((check["status"], check["wikiIndexed"], check["refreshNeeded"]),
                                 ("partial", 1, False))
                self.assertEqual(check["reason"], "extra_full_reindex_required")
                result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
                self.assertEqual(result["reason"], check["reason"])
                with self.assertRaises(ValueError):
                    extra_index.refresh_extra(self.root, wiki_only=True)
                self.assertEqual((index_identity(self.root), path.read_bytes()), before)
                self.provider.embed_documents.assert_not_called()
        extra_index.refresh_extra(self.root)
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")

    def test_wiki_only_corruption_without_raw_can_be_repaired(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.write("wiki/decisions/page.md", "wiki")
        self.index()
        with closing(sqlite3.connect(self.root / "state" / extra_index.INDEX)) as db, db:
            db.execute("UPDATE passages SET vector=NULL")
        self.assertTrue(inspect_ingest_wiki_retrieval(self.root)["refreshNeeded"])
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertTrue(result["extraRefreshed"])
        self.assertFalse(result["primaryRefreshed"])
        self.provider.embed_documents.assert_called_once_with(["wiki"])
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")

    def test_existing_must_propagate_retention_scan_errors(self):
        for error in (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error, OSError):
            with (self.subTest(error=error), closing(sqlite3.connect(":memory:")) as db,
                  patch.object(passage_index, "_previous_windows", side_effect=error("bad record")),
                  self.assertRaisesRegex(error, "bad record")):
                passage_index._existing(db, Path("old"), "identity", 2, retain={"raw/keep.md": "hash"})

    def test_stale_passages_rebuild_alone_only_when_enabled(self):
        self.write("wiki/concepts/main.md", "# Main\nBody")
        self.write("wiki/decisions/page.md", "wiki")
        self.index(overflow=True)
        passage_index.build_passages(self.root)
        state = self.root / "state"
        with closing(sqlite3.connect(state / passage_index.INDEX)) as db, db:
            db.execute("UPDATE metadata SET value='old' WHERE key='cohort'")
        unchanged = [state / name for name in ("wiki_index.sqlite", extra_index.INDEX)]
        before = list(map(extra_index._stamp, unchanged))
        with retrieval_refresh._IngestResources() as plan:
            check = inspect_ingest_wiki_retrieval(self.root, resources=plan)
            self.assertTrue(check["refreshNeeded"])
            self.assertTrue(plan.passages_needed)
            self.assertFalse(plan.primary_needed or plan.extra_needed)
        with patch.object(retrieval_refresh, "build_passages", wraps=passage_index.build_passages) as build:
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["status"], "refreshed", result)
        build.assert_called_once_with(self.root)
        self.assertEqual(list(map(extra_index._stamp, unchanged)), before)
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["status"], "ready")
        with patch.object(retrieval_refresh, "passage_status", return_value={"state": "stale"}):
            with retrieval_refresh._IngestResources() as plan:
                inspect_ingest_wiki_retrieval(self.root, resources=plan, passages=False)
                self.assertFalse(plan.passages_needed)

    def test_lazy_load_failure_leaves_all_three_indexes_and_profile_intact(self):
        main = self.write("wiki/concepts/main.md", "# Main\nBody")
        self.write("wiki/decisions/extra.md", "extra")
        self.index(overflow=True)
        passage_index.build_passages(self.root)
        self.provider.reset_mock()
        validation = dict(queries=1, falseVerifications=0, baselineTop1=0, top1=1, baselineRecall=0, recall=1)
        save_profile(self.root, "ko_mixed", validation, index_identity(self.root))
        main.write_text("# New")
        files = [self.root / "state" / name for name in ("wiki_index.sqlite", extra_index.INDEX, passage_index.INDEX)]
        before = [(extra_index._stamp(p), p.read_bytes()) for p in files]
        self.provider._load.side_effect = self.mod.SemanticLaneUnavailable("/private/model")
        with patch.object(self.mod.indexer, "rebuild_locked") as rebuild:
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual((result["status"], result["reason"]), ("error", "onnx_load_failed"))
        self.assertNotIn("/private", repr(result))
        self.assertFalse(result["profileFallback"])
        self.assertEqual(load_profile(self.root)["source"], "validated")
        self.assertEqual([(extra_index._stamp(p), p.read_bytes()) for p in files], before)
        rebuild.assert_not_called()
        self.provider._load.assert_called_once()
        self.provider.embed_documents.assert_not_called()

    def test_provider_initialization_failure_cannot_replace_a_current_or_stale_primary(self):
        page = self.write("wiki/concepts/main.md", "# Main")
        self.index()
        before = index_identity(self.root)
        self.factory.side_effect = self.mod.SemanticLaneUnavailable("private details")
        for text in (None, "# Changed"):
            if text:
                page.write_text(text)
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
            self.assertEqual(result["status"], "skipped", result)
            self.assertEqual(result["reason"], "onnx_provider_unavailable")
            self.assertEqual(index_identity(self.root), before)
        self.provider.embed_documents.assert_not_called()

    def test_canonical_symlink_to_raw_cannot_embed_the_target(self):
        self.write("wiki/concepts/main.md", "# Main")
        secret = self.write("raw/private.md", "RAW_SECRET")
        _ensure_schema(self.root)
        try:
            (self.root / "wiki/concepts/link.md").symlink_to(secret)
        except OSError:
            self.skipTest("File symlinks unavailable")
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["reason"], "unsafe_wiki_path")
        self.assertFalse((self.root / "state/wiki_index.sqlite").exists())
        self.provider.embed_documents.assert_not_called()

    def test_junction_ancestor_blocks_canonical_rebuild(self):
        self.write("wiki/concepts/main.md", "# Main")
        alias = self.write("wiki/concepts/alias/nested/private.md", "RAW_SECRET")
        _ensure_schema(self.root)
        with patch.object(Path, "is_junction", lambda path: path == alias.parents[1], create=True):
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["reason"], "unsafe_wiki_path")
        self.assertFalse((self.root / "state/wiki_index.sqlite").exists())
        self.provider.embed_documents.assert_not_called()

    def test_junction_is_excluded_from_discovery_and_rechecked_after_discovery(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.index()
        alias = self.write("wiki/decisions/alias/nested/private.md", "RAW_SECRET")
        engine = UnifiedRetrieval(self.root)
        previous = engine.inventory()
        rel = alias.relative_to(self.root).as_posix()
        with patch.object(Path, "is_junction", lambda path: path == alias.parents[1], create=True):
            self.assertNotIn(rel, engine.inventory())
            with self.assertRaises(ValueError):
                list(extra_index._inputs(engine, self.mod, previous, wiki_only=True))
            self.assertEqual(extra_index.refresh_extra(self.root, wiki_only=True)["status"], "empty")
        self.provider.embed_documents.assert_not_called()

    def test_wiki_resolved_path_cannot_escape_to_raw_even_without_link_detection(self):
        alias = self.write("wiki/decisions/alias/private.md", "RAW_SECRET")
        raw = self.write("raw/private.md", "RAW_SECRET")
        engine = UnifiedRetrieval(self.root)
        resolve = Path.resolve

        def redirect(path, *, strict=False):
            if path.is_relative_to(alias.parent):
                return raw.parent / path.relative_to(alias.parent)
            return resolve(path, strict=strict)

        with patch.object(Path, "resolve", redirect):
            self.assertNotIn("wiki/decisions/alias/private.md", engine.inventory())
            self.assertFalse(engine._is_safe_regular_file(alias))
            self.assertTrue(engine._is_safe_regular_file(raw))
            with self.assertRaises(ValueError):
                extra_index._read(engine, "wiki/decisions/alias/private.md", raw)

    def test_temporary_extra_read_failure_cannot_discard_raw_rows(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.write("raw/private.md", "KEEP")
        self.index()
        before = self.raw_snapshot()
        self.write("wiki/decisions/new.md", "new")
        with patch.object(extra_index, "_reader", side_effect=PermissionError("temporary")):
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root, passages=False)
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.raw_snapshot(), before)
        self.provider.embed_documents.assert_not_called()

    def test_no_writes_when_schema_missing_disabled_unready_current_or_cancelled(self):
        def unchanged(reason=None, **options):
            def files():
                return {p: extra_index._stamp(p) for p in self.root.rglob("*") if p.is_file()}
            before = files()
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root, **options)
            self.assertEqual(result["status"], "cancelled" if reason == "cancelled" else "skipped", result)
            if reason:
                self.assertEqual(result["reason"], reason)
            self.assertEqual(files(), before)
            self.provider.embed_documents.assert_not_called()

        self.write("wiki/concepts/main.md", "# Main")
        unchanged("sqlite_not_configured")
        self.index()
        (self.root / "state/retrieval.lock").unlink()
        self.write("raw/ignored.md", "SECRET")
        unchanged("already_current")
        self.write("wiki/concepts/main.md", "# Changed")
        unchanged("cancelled", cancelled=lambda: True)
        with patch.object(WikiBootstrapBinding, "_probe_packages", return_value={"allReady": False}):
            unchanged()
        (self.root / "model.onnx").unlink()
        unchanged()
        self.config.unlink()
        unchanged()
        self.write("state/studio_embedding_profiles.json",
                   '{"version":1,"profiles":{},"disabled":true,"active":null}')
        unchanged()

    def test_contended_writer_and_retrieval_locks_have_bounded_wait(self):
        self.write("wiki/concepts/main.md", "# Main")
        self.index()
        self.write("wiki/concepts/main.md", "# Changed")
        before = index_identity(self.root)
        # Inspection itself must not wait for SQLite's default five-second timeout.
        conn = self.enterContext(closing(sqlite3.connect(self.root / "state/wiki_index.sqlite")))
        conn.execute("BEGIN EXCLUSIVE")
        self.assertEqual(inspect_ingest_wiki_retrieval(self.root)["reason"], "wiki_inspection_failed")
        # Release the held lease before joining the worker even if the timeout assertion fails.
        for lock, reason in ((WriterLock(self.root), "writer_lock_contended"),
                             (self.mod.indexer.sqlite_write_lock(self.root), "retrieval_lock_contended")):
            with self.subTest(reason=reason), ThreadPoolExecutor(max_workers=1) as pool, lock:
                for timeout in (0.0, 0.05):
                    result = pool.submit(retrieval_refresh.refresh_wiki_only_retrieval_index, self.root,
                                         lock_timeout_s=timeout).result(timeout=2)
                    self.assertEqual((result["status"], result["reason"]), ("skipped", reason))
        self.assertEqual(index_identity(self.root), before)
        self.provider.embed_documents.assert_not_called()

    def test_writer_entering_during_load_or_embedding_blocks_publication_without_wait(self):
        main = self.write("wiki/concepts/main.md", "# Main")
        extra = self.write("wiki/decisions/extra.md", "original")
        self.index()
        for primary in (False, True):
            with self.subTest(primary=primary), ThreadPoolExecutor(max_workers=1) as pool:
                writer = WriterLock(self.root)
                before = index_identity(self.root)
                if primary:
                    main.write_text("# Updated")
                    self.provider._load.side_effect = writer.acquire
                else:
                    extra.write_text("changed")

                    def embed(texts):
                        writer.acquire()
                        return [[1., 0.] for _ in texts]

                    self.provider.embed_documents.side_effect = embed
                try:
                    result = pool.submit(retrieval_refresh.refresh_wiki_only_retrieval_index,
                                         self.root).result(timeout=3)
                finally:
                    writer.release()
                self.assertEqual((result["status"], result["reason"]), ("skipped", "writer_lock_contended"))
                self.assertEqual(index_identity(self.root), before)
                self.assertFalse(list((self.root / "state").glob(".extra-vectors-*")))

    def test_primary_embedding_does_not_hold_writer_lock(self):
        from studio.core.retrieval_lock import _try_lock

        self.write("wiki/concepts/main.md", "# Main")
        _ensure_schema(self.root)
        acquired = []

        def embed(texts):
            with _try_lock(WriterLock(self.root).lock_path, create=False) as available:
                acquired.append(available)
            return [[1., 0.] for _ in texts]

        self.provider.embed_documents.side_effect = embed
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(self.root)
        self.assertEqual(result["status"], "refreshed", result)
        self.assertEqual(acquired, [True])

    def test_cancel_while_waiting_for_retrieval_lock_stops_before_retry(self):
        self.write("wiki/concepts/topic.md", "# Topic")
        self.index()
        self.write("wiki/concepts/topic.md", "# Changed")
        before = index_identity(self.root)
        stop = Event()
        with (self.mod.indexer.sqlite_write_lock(self.root),
              patch("studio.core.retrieval_lock.time", wraps=time) as clock):
            clock.sleep.side_effect = lambda _: stop.set()
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(
                self.root, cancelled=stop.is_set, lock_timeout_s=5)
        clock.sleep.assert_called_once()
        self.assertEqual((result["status"], result["reason"]), ("cancelled", "cancelled"))
        self.assertEqual(index_identity(self.root), before)
        self.provider.embed_documents.assert_not_called()

    def test_failed_overflow_build_keeps_primary_candidates_and_sanitizes_warning(self):
        self.write("wiki/concepts/topic.md", "# Topic")
        self.write("wiki/decisions/page.md", "supplemental")
        self.index(overflow=True)
        self.write("wiki/concepts/topic.md", "# New")
        graph, reply = self.graph()
        with patch.object(retrieval_refresh, "build_passages", side_effect=ValueError("/secret/model")) as build:
            state, summary = self.draft(graph)
        build.assert_called_once_with(self.root)
        self.assertEqual(summary["refresh"]["status"], "partial")
        self.assertTrue(summary["refresh"]["primaryRefreshed"])
        self.assertTrue(any("passages_failed" in w for w in state.warnings))
        self.assertNotIn("/secret", repr((state.warnings, summary)))
        self.assertEqual(summary["prefetchedQueries"], 1)
        self.assertIn("wiki/concepts/topic.md", reply.call_args.args[0].messages[-1].content)

    def test_cancel_during_primary_refresh_stops_before_extensions_and_draft(self):
        self.write("wiki/concepts/a.md", "# Original")
        self.index()
        self.write("wiki/concepts/a.md", "# Updated")
        self.write("wiki/decisions/new.md", "extra")
        graph, reply = self.graph()

        def cancel(texts):
            graph.controls.cancel("stop")
            return [[1., 0.] for _ in texts]

        self.provider.embed_documents.side_effect = cancel
        with patch.object(retrieval_refresh, "refresh_extra") as extra:
            state = graph.start(["raw/input.md"], require_review=True, run_id="stop")
        self.assertEqual(state.status, "cancelled")
        self.assertFalse(state.gate_errors)
        extra.assert_not_called()
        reply.assert_not_called()
        self.provider.embed_query.assert_not_called()

    def test_opt_out_keeps_read_only_warning_and_lexical_search(self):
        self.write("wiki/concepts/a.md", "# Original")
        self.index()
        self.write("wiki/concepts/a.md", "# Unrelated")
        graph, reply = self.graph(preflight_refresh_wiki=False)
        before = index_identity(self.root)
        with patch.object(ingest, "refresh_wiki_only_retrieval_index") as refresh:
            state, summary = self.draft(graph)
        refresh.assert_not_called()
        self.assertEqual(summary["status"], "stale")
        self.assertTrue(any("ONNX 의미 검색 폴백" in w for w in state.warnings))
        self.assertIn("wiki/concepts/a.md", reply.call_args.args[0].messages[-1].content)
        self.assertEqual(index_identity(self.root), before)
        self.provider.embed_documents.assert_not_called()

    def test_lock_or_refresh_error_is_nonfatal_and_sanitized(self):
        self.write("wiki/concepts/topic.md", "# Unrelated")
        _ensure_schema(self.root)
        for result in ({"status": "skipped", "reason": "writer_lock_contended"},
                       {"status": "error", "error": "/private/model PRIVATE_RAW"}):
            graph, reply = self.graph()
            with self.subTest(result=result), patch.object(
                ingest, "refresh_wiki_only_retrieval_index", return_value=result
            ):
                state, summary = self.draft(graph)
                self.assertEqual(summary["refresh"]["status"], result["status"])
                self.assertTrue(state.warnings)
                self.assertNotIn("/private", repr((state.warnings, summary)))
                self.assertIn("wiki/concepts/topic.md", reply.call_args.args[0].messages[-1].content)


class IngestQueryTests(unittest.TestCase):
    def unit(self, heading):
        return SourceUnit("unit", "raw/guide.md", "hash", heading, 64, 128, "hash")

    def test_bound_reserved_headings_and_table_structure(self):
        context = "1. " + "먼 부모" * 200 + "\n가. 사업\n1) 연구비\n(단위: 만원)\n| 지자체 | 금액 |"
        for heading in ("(root)", "(empty)", "(root) (part 2/4)"):
            unit = self.unit(heading)
            body = "| 서울 | 42 |\n" + "긴 문서 API " * 200
            query = _build_candidate_semantic_query(unit, body, context)
            self.assertEqual(query, _build_candidate_semantic_query(unit, body, context))
            self.assertLessEqual(len(query), 420)
            self.assertNotIn("먼 부모", query)
            self.assertNotIn(heading, query)
            self.assertNotIn("(part", query)
            for expected in ("guide", "연구비", "단위: 만원", "지자체", "금액", "서울"):
                self.assertIn(expected, query)
            self.assertEqual(unit.heading_path, heading)
        unit = self.unit("(root) 인증 (part 1/2) 처리 (part 2/3)")
        query = _build_candidate_semantic_query(unit, "")
        self.assertIn("(root) 인증 (part 1/2) 처리", query)
        self.assertNotIn("2/3", query)
        self.assertLessEqual(len(_build_candidate_semantic_query(self.unit("A" * 500), body, max_chars=28)), 28)

    def test_truncated_fences_preserve_prose_and_identifiers(self):
        text = "print('noise')\n```\n**AB-12** v2.0 foo_bar.md C++ C# https://example.com\n~~~js\nnoise\n~~~"
        query = _build_candidate_semantic_query(self.unit("(root) (part 2/3)"), text)
        for token in ("AB-12", "v2.0", "foo_bar.md", "C++", "C#"):
            self.assertIn(token, query)
        for token in ("noise", "example.com", "**", "~~~", "```"):
            self.assertNotIn(token, query)
        self.assertEqual(_build_candidate_semantic_query(self.unit("(empty)"), "```py\nsecret"), "guide")
        self.assertEqual(_build_candidate_semantic_query(self.unit("***"), "```\ncode\n```"), "guide")


class IngestRunTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        self.src = "raw/source.md"
        self.path = self.root / self.src
        self.path.write_text("# First\nBody A\n# Second\nBody B\n", encoding="utf-8")
        self.store = StudioStore(None, workspace_root=self.root)
        self.addCleanup(self.store.close)
        self.prompts = []

        def draft(request):
            prompt = request.messages[-1].content
            self.prompts.append(prompt)
            name = "First" if "Heading Path: First" in prompt else "Second"
            return json.dumps({"action": "project", "target_path": f"wiki/{name}.md", "markdown": "# " + name})

        self.graph = WikiIngestGraph(self.root, CallableLLMClient(draft), self.store, parallelism=1)
        self.addCleanup(self.graph.close)
        self.enterContext(patch.object(ingest, "refresh_wiki_retrieval_index", return_value={}))
        self.inspect = self.enterContext(patch.object(ingest, "inspect_ingest_wiki_retrieval",
                                                    return_value=dict(status="ready", onnxReady=True)))
        self.prepare = self.enterContext(patch.object(ingest, "prepare_ingest_semantic_candidates",
                                                    side_effect=lambda root, qs, **kw: ({q: [] for q in qs}, None)))

    def test_meta_candidates_do_not_take_prompt_slots_and_unprepared_run_stays_lexical(self):
        paths = ["AGENTS.md", "wiki/_meta/index.md", "wiki/a.md", "wiki/b.md", "wiki/c.md", "wiki/d.md"]
        rows = [SimpleNamespace(path=p, title=p[-4]) for p in paths]
        unit = split_source_units(self.root, self.src)[0]
        with patch.object(UnifiedRetrieval, "search", return_value=Mock(candidates=rows)) as search:
            self.graph._draft_single_unit("direct", "", unit)
        self.assertEqual(search.call_args.args, ("First source",))
        self.assertIn("Body A", search.call_args.kwargs["semantic_query"])
        self.assertEqual(search.call_args.kwargs["limit"], 5)
        self.assertEqual(search.call_args.kwargs["scope"], "wiki")
        for i, path in enumerate(paths):
            self.assertEqual(path in self.prompts[0], 2 <= i < 5)
        (self.root / "wiki/First.md").write_text("# First")
        with patch.object(WikiBootstrapBinding, "query_semantic", return_value=([], None)) as single:
            self.graph._draft_single_unit("unprepared", "", unit)
        single.assert_not_called()

    def test_empty_wiki_and_empty_batch_never_retry_per_unit(self):
        (self.root / "AGENTS.md").write_text("# Rules")
        self.prepare.side_effect = None
        self.prepare.return_value = ({}, None)
        for status in ("empty", "ready"):
            with self.subTest(status=status), patch.object(WikiBootstrapBinding, "query_semantic") as single:
                self.inspect.return_value = dict(status=status, onnxReady=status == "ready")
                self.prepare.reset_mock()
                self.prompts.clear()
                state = self.graph.start([self.src], require_review=True)
                self.assertEqual(state.status, "interrupted")
                self.assertEqual(len(self.prompts), 2)
                self.assertEqual(self.prepare.call_count, int(status == "ready"))
                single.assert_not_called()

    def test_cached_candidates_require_unchanged_content_and_use_live_title(self):
        changed, deleted, kept = ("wiki/change.md", "wiki/gone.md", "wiki/stable.md")
        for path in (changed, deleted, kept):
            (self.root / path).write_text("# Original\nold")
        self.prepare.side_effect = lambda root, qs, **kw: ({
            q: [dict(path=p, title="Obsolete", semantic_score=.9) for p in (changed, deleted, kept)]
            for q in qs
        }, None)
        unit = split_source_units(self.root, self.src)[0]
        self.graph._prepare_draft_search("cached", [unit.to_dict()])
        page = self.root / changed
        stamp = page.stat()
        page.write_text("# Original\nnew")
        os.utime(page, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        (self.root / deleted).unlink()
        with patch.object(WikiBootstrapBinding, "query_semantic") as single:
            self.graph._draft_single_unit("cached", "", unit)
        single.assert_not_called()
        self.assertIn(f"{kept} (Original)", self.prompts[0])
        for stale in (changed, deleted, "Obsolete"):
            self.assertNotIn(stale, self.prompts[0])

    def test_noop_full_reuse_and_review_approval_skip_all_preparation(self):
        paused = self.graph.start([self.src], require_review=True)
        self.assertEqual(paused.status, "interrupted")
        self.assertFalse(self.graph._run_semantic_cache)
        self.inspect.reset_mock()
        self.prepare.reset_mock()
        approved = self.graph.resume(paused.run_id, decision="approve")
        self.assertEqual(approved.status, "certified", approved.gate_errors)
        noop = self.graph.start([self.src], incremental=True)
        self.assertEqual(noop.skipped_sources, [self.src])
        self.path.write_text("# First\nBody A\n")
        events = list(self.graph.start_stream([self.src], incremental=True))
        state = events[-1][1]
        self.assertEqual(state.status, "certified")
        self.assertTrue(any(w.startswith("removed_sections") for w in state.warnings))
        self.assertTrue(state.unit_mappings[0]["reusedFromRunId"])
        self.assertEqual(next(e.data["retrievalPreflight"]["pendingUnits"] for e, _ in events
                              if "retrievalPreflight" in e.data), 0)
        self.inspect.assert_not_called()
        self.prepare.assert_not_called()

    def test_cancelled_partial_run_prepares_only_unfinished_drafts_on_resume(self):
        draft = self.graph._draft_single_unit

        def stop_after_one(*args):
            result = draft(*args)
            self.graph.controls.cancel("partial")
            return result

        with patch.object(self.graph, "_draft_single_unit", side_effect=stop_after_one):
            stopped = self.graph.start([self.src], run_id="partial", require_review=True)
        self.assertEqual(stopped.status, "cancelled")
        self.assertEqual(len(stopped.completed_unit_ids), 1)
        self.assertFalse(self.graph._run_semantic_cache)
        self.prepare.reset_mock()
        self.assertEqual(self.graph.resume("partial").status, "interrupted")
        self.prepare.assert_called_once()
        queries = self.prepare.call_args.args[1]
        self.assertEqual(len(queries), 1)
        self.assertIn("Body B", queries[0])
        self.assertFalse(self.graph._run_semantic_cache)

    def test_prefetch_cancellation_or_stream_exception_cleans_cache(self):
        def cancel(*args, **kwargs):
            self.graph.controls.cancel("stop")
            self.assertTrue(kwargs["cancelled"]())
            return {}, None

        self.prepare.side_effect = cancel
        self.assertEqual(self.graph.start([self.src], run_id="stop").status, "cancelled")
        self.assertEqual(self.prompts, [])
        self.assertFalse(self.graph._run_semantic_cache)

        def crash(*args, **kwargs):
            self.graph._run_semantic_cache["crash"] = {"private": []}
            raise RuntimeError("synthetic stream failure")

        with patch.object(self.graph.compiled_graph, "stream", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "synthetic stream failure"):
                self.graph.start([self.src], run_id="crash")
        self.assertFalse(self.graph._run_semantic_cache)

    def test_changed_source_between_preflight_and_split_fails_before_search(self):
        def mutate(*args, **kwargs):
            self.path.write_text("# Changed\n")
            return split_source_units(*args, **kwargs)

        with patch.object(ingest, "split_source_units", side_effect=mutate):
            state = self.graph.start([self.src])
        self.assertEqual(state.status, "failed")
        self.assertIn("stale_source", state.gate_errors[0])
        self.assertFalse(self.prompts)
        self.inspect.assert_not_called()
        self.prepare.assert_not_called()

    def test_only_collision_redraft_uses_single_lookup_and_sanitizes_failure(self):
        self.assertEqual(self.graph.start([self.src]).status, "certified")
        self.path.write_text("# First\nBody A\n# Second\nChanged\n")
        self.prepare.reset_mock()
        self.graph.llm = CallableLLMClient(lambda request: json.dumps(
            dict(action="project", target_path="wiki/First.md", markdown="# First")
        ))
        with patch.object(WikiBootstrapBinding, "query_semantic",
                          return_value=([], "ONNX 의미 검색 폴백: /secret/model Body A")) as single:
            state = self.graph.start([self.src], incremental=True, require_review=True)
        self.prepare.assert_called_once()
        query, = self.prepare.call_args.args[1]
        self.assertIn("Changed", query)
        single.assert_called_once()
        self.assertIn("Body A", single.call_args.args[1])
        self.assertEqual(state.status, "interrupted")
        self.assertEqual(len(state.warnings), 1)
        self.assertIn("ONNX 의미 검색 폴백", state.warnings[0])
        self.assertNotIn("/secret", repr(state))
        self.assertNotIn("Body A", repr(state))

    def test_unusable_passages_leave_primary_hits_available_with_one_warning(self):
        path = "wiki/target.md"
        (self.root / path).write_text("# Target")
        self.prepare.side_effect = lambda root, qs, **kw: ({
            q: [dict(path=path, semantic_score=.9, passage_unavailable=True)] for q in qs
        }, None)
        events = list(self.graph.start_stream([self.src], require_review=True))
        summary = next(e.data["retrievalPreflight"] for e, _ in events if "retrievalPreflight" in e.data)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(len(events[-1][1].warnings), 1)
        self.assertIn(path, self.prompts[0])

    def test_corrupt_extra_reason_survives_primary_only_prefetch(self):
        path = "wiki/target.md"
        (self.root / path).write_text("# Target")
        self.inspect.return_value = dict(status="partial", onnxReady=True, refreshNeeded=False,
                                         reason="extra_full_reindex_required")
        self.prepare.side_effect = lambda root, qs, **kw: ({
            q: [dict(path=path, semantic_score=.9, extra_unavailable=True)] for q in qs
        }, None)
        events = list(self.graph.start_stream([self.src], require_review=True))
        summary = next(e.data["retrievalPreflight"] for e, _ in events if "retrievalPreflight" in e.data)
        self.assertEqual(summary["reason"], "extra_full_reindex_required")
        warning, = events[-1][1].warnings
        self.assertIn("extra_full_reindex_required", warning)
        self.assertIn(path, self.prompts[0])

    def test_degraded_or_failed_search_warns_once_and_keeps_other_warnings(self):
        (self.root / "wiki/page.md").write_text("# First")
        self.prepare.side_effect = None
        self.prepare.return_value = ({}, "ONNX 의미 검색 폴백: /secret/model")
        for status in ("stale", "missing", "unavailable", "partial", "ready"):
            self.inspect.return_value = dict(status=status, onnxReady=status in ("partial", "ready"))
            with (self.subTest(status=status),
                  patch.object(ingest, "reusable_units", return_value=([], ["removed_sections: earlier"])),
                  patch.object(WikiBootstrapBinding, "query_semantic") as single):
                events = list(self.graph.start_stream([self.src], require_review=True, incremental=True))
                single.assert_not_called()
                state = events[-1][1]
                self.assertEqual(state.status, "interrupted")
                self.assertIn("removed_sections: earlier", state.warnings)
                self.assertEqual(sum("ONNX 의미 검색 폴백" in w for w in state.warnings), 1)
                self.assertNotIn("/secret", repr(events))
                self.assertNotIn("Body A", repr(events))
                self.assertFalse(self.graph._run_semantic_cache)


@unittest.skipUnless(WikiBootstrapBinding._probe_packages()["allReady"], "requires optional CPU ONNX packages")
class IngestCpuSessionTests(unittest.TestCase):
    def indexed_root(self):
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers
        from studio.core.onnx_config import rebuild_onnx_vectors, save_onnx_config

        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        page = root / "wiki/concepts/alpha.md"
        page.parent.mkdir(parents=True)
        page.write_text("# Alpha")
        tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "Alpha": 1, "alias": 2}, unk_token="[UNK]"))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(root / "tokenizer.json"))
        model = helper.make_graph(
            [helper.make_node("Gather", ["weights", "input_ids"], ["tokens"])], "ingest",
            [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", "width"])],
            [helper.make_tensor_value_info("tokens", TensorProto.FLOAT, ["batch", "width", 2])],
            [helper.make_tensor("weights", TensorProto.FLOAT, [3, 2], [0, 0, 1, 0, 1, 0])])
        save_model(helper.make_model(model, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]),
                   root / "model.onnx")
        save_onnx_config(root, {"modelPath": "model.onnx", "tokenizerPath": "tokenizer.json"})
        self.assertEqual(rebuild_onnx_vectors(root)["status"], "ready")
        return root

    def test_lazy_session_and_tokenizer_errors_precede_primary_replacement(self):
        import onnxruntime

        root = self.indexed_root()
        (root / "wiki/concepts/alpha.md").write_text("# Alpha alias")
        before = index_identity(root)
        with patch.object(onnxruntime, "InferenceSession", side_effect=RuntimeError("session failed")) as session:
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(root)
        session.assert_called_once()
        self.assertEqual((result["status"], result["reason"]), ("error", "onnx_load_failed"))
        self.assertEqual(index_identity(root), before)
        tokenizer = root / "tokenizer.json"
        original = tokenizer.read_bytes()
        tokenizer.write_text("{")
        result = retrieval_refresh.refresh_wiki_only_retrieval_index(root)
        self.assertEqual((result["status"], result["reason"]), ("error", "onnx_load_failed"))
        self.assertEqual(index_identity(root), before)
        tokenizer.write_bytes(original)
        with patch.object(onnxruntime, "InferenceSession", wraps=onnxruntime.InferenceSession) as session:
            result = retrieval_refresh.refresh_wiki_only_retrieval_index(root)
        self.assertEqual(result["status"], "refreshed", result)
        session.assert_called_once()

    def test_one_real_session_for_twenty_parallel_drafts(self):
        import onnxruntime

        root = self.indexed_root()
        (root / "raw").mkdir()
        (root / "raw/test.md").write_text("".join(f"# Part {i}\nalias\n" for i in range(20)))
        store = StudioStore(None, workspace_root=root)
        self.addCleanup(store.close)
        reply = Mock(return_value='{"action":"omit","reason":"fixture"}')
        graph = WikiIngestGraph(root, CallableLLMClient(reply), store, parallelism=4)
        self.addCleanup(graph.close)
        mod = WikiBootstrapBinding._load_module(root)
        with (patch.object(onnxruntime, "InferenceSession", wraps=onnxruntime.InferenceSession) as session,
              patch.object(mod, "provider_from_config", wraps=mod.provider_from_config) as provider,
              patch.object(mod.OnnxSemanticProvider, "embed_documents") as documents):
            events = list(graph.start_stream(["raw/test.md"], require_review=True))
        self.assertEqual(events[-1][1].status, "interrupted")
        summary = next(e.data["retrievalPreflight"] for e, _ in events if "retrievalPreflight" in e.data)
        self.assertEqual(summary["prefetchedQueries"], 20, summary)
        self.assertEqual(reply.call_count, 20)
        for call in reply.call_args_list:
            self.assertIn("wiki/concepts/alpha.md", call.args[0].messages[-1].content)
        session.assert_called_once()
        provider.assert_called_once()
        documents.assert_not_called()
