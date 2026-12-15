"""Regression tests for Studio v2 fast document reading, graph caching, and retrieval status deduplication."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from studio.api import server as server_mod
from studio.api.server import StudioServerApp, _build_raw_source_board, _upload_batch, create_server
from studio.core import extra_index as extra_index_mod
from studio.core import retrieval as retrieval_mod
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore
from studio.graphs.ingest_graph import WikiIngestGraph


class StudioReadPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.app = StudioServerApp(workspace_root=self.root, llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(self.app.close)

    def write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def serve(self):
        srv = self.enterContext(create_server(self.app))
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def get_json(self, port: int, route: str, params: dict[str, str]):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", f"/api/v2/{route}?{urlencode(params)}")
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_fast_document_read_skips_inventory_and_graph_and_relations_endpoint_matches(self):
        for i in range(60):
            nxt = (i + 1) % 60
            self.write(f"wiki/doc-{i:02d}.md", f"# Doc {i}\n\nSee [[doc-{nxt:02d}]].\n")
        self.write("raw/source.md", "# Source\nBody\n")
        port = self.serve()

        with (
            patch.object(self.app.retrieval, "inventory", wraps=self.app.retrieval.inventory) as inv_spy,
            patch.object(
                self.app.retrieval, "build_knowledge_graph", wraps=self.app.retrieval.build_knowledge_graph
            ) as graph_spy,
        ):
            status, fast_doc = self.get_json(port, "files/read", {"path": "wiki/doc-00.md", "relations": "0"})
            self.assertEqual(status, 200)
            self.assertEqual(fast_doc["title"], "Doc 0")
            self.assertIn("See [[doc-01]].", fast_doc["content"])
            self.assertNotIn("relations", fast_doc)
            self.assertEqual(inv_spy.call_count, 0)
            self.assertEqual(graph_spy.call_count, 0)

        rel_status, rel_payload = self.get_json(port, "files/relations", {"path": "wiki/doc-00.md"})
        full_status, full_doc = self.get_json(port, "files/read", {"path": "wiki/doc-00.md"})
        self.assertEqual(rel_status, 200)
        self.assertEqual(full_status, 200)
        self.assertEqual(rel_payload["path"], "wiki/doc-00.md")
        self.assertEqual(rel_payload["relations"], full_doc["relations"])
        self.assertEqual(rel_payload["relations"]["outgoing"], [{"path": "wiki/doc-01.md", "title": "Doc 1"}])
        self.assertEqual(rel_payload["relations"]["incoming"], [{"path": "wiki/doc-59.md", "title": "Doc 59"}])

        bad_status, _ = self.get_json(port, "files/relations", {"path": "../etc/passwd"})
        self.assertEqual(bad_status, 400)
        missing_status, _ = self.get_json(port, "files/relations", {"path": "wiki/missing.md"})
        self.assertEqual(missing_status, 404)

    def test_knowledge_graph_caches_unchanged_files_and_revalidates_changes_and_symlinks(self):
        first = self.write("wiki/a.md", "# Alpha\n\n[[b]]\n")
        second = self.write("wiki/b.md", "# Beta\n")
        ret = UnifiedRetrieval(self.root, semantic_search_fn=lambda *_: [])

        orig_open = Path.open
        reads: list[Path] = []

        def tracked_open(path_self: Path, *args, **kwargs):
            reads.append(path_self)
            return orig_open(path_self, *args, **kwargs)

        with patch.object(Path, "open", tracked_open):
            g1 = ret.build_knowledge_graph()
            self.assertEqual(len(reads), 2)
            self.assertEqual(g1["edgeCount"], 1)

            reads.clear()
            g2 = ret.build_knowledge_graph()
            self.assertEqual(reads, [])
            self.assertEqual(g2, g1)

            # Updating one file re-reads only that modified file.
            second.write_text("# Beta Updated\n\nExtra content.\n", encoding="utf-8")
            reads.clear()
            g3 = ret.build_knowledge_graph()
            self.assertEqual(len(reads), 1)
            self.assertEqual(reads[0].resolve(), second.resolve())
            titles = {n["id"]: n["title"] for n in g3["nodes"]}
            self.assertEqual(titles["wiki/b.md"], "Beta Updated")

            # Adding an ambiguous stem updates resolution for cached files without re-reading them.
            self.write("raw/b.md", "# Raw Beta\n")
            reads.clear()
            g4 = ret.build_knowledge_graph()
            self.assertEqual(len(reads), 1)
            self.assertEqual(g4["edgeCount"], 0)

            # Passing a partial scoped inventory must not evict cached entries from other scopes.
            wiki_only = ret.inventory(scope="wiki")
            reads.clear()
            ret.build_knowledge_graph(inventory=wiki_only)
            self.assertEqual(reads, [])
            self.assertIn("raw/b.md", ret._graph_file_cache)

        # Replacing a cached file with a symlink must still be rejected immediately.
        outside = self.write("outside.md", "# Secret\n")
        first.unlink()
        try:
            first.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        g5 = ret.build_knowledge_graph()
        self.assertNotIn("wiki/a.md", {n["id"] for n in g5["nodes"]})

    def test_scoped_wiki_inventory_skips_raw_and_ingest_shares_snapshot_per_run(self):
        for i in range(15):
            self.write(f"raw/email-{i:02d}.md", f"# Mail {i}\nBody {i}\n")
        self.write("wiki/concepts/alpha.md", "# Alpha\nTopic body.\n")

        ret = UnifiedRetrieval(self.root, mode="wiki", semantic_search_fn=lambda *_: [])
        wiki_inv = ret.inventory(scope="wiki")
        self.assertEqual(list(wiki_inv.keys()), ["wiki/concepts/alpha.md"])

        source = self.write(
            "raw/multi.md",
            "# Part One\n" + ("alpha details\n" * 20) + "\n## Part Two\n" + ("beta details\n" * 20),
        )
        store = StudioStore(self.root / "state/studio.db", workspace_root=self.root)
        self.addCleanup(store.close)
        llm = CallableLLMClient(
            lambda _: json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/sources/multi.md",
                    "reason": "",
                    "markdown": "# Multi\n\nProjected body.\n",
                }
            )
        )
        graph = WikiIngestGraph(
            self.root, llm, store, max_unit_bytes=200, parallelism=2, autonomous=False
        )
        self.addCleanup(graph.close)

        with (
            patch.object(UnifiedRetrieval, "inventory", wraps=UnifiedRetrieval.inventory, autospec=True) as inv_spy,
            patch.object(UnifiedRetrieval, "search", wraps=UnifiedRetrieval.search, autospec=True) as search_spy,
        ):
            state = graph.start([source.relative_to(self.root).as_posix()], require_review=True)

        self.assertEqual(state.status, "interrupted")
        self.assertGreaterEqual(len(state.planned_units), 2)
        self.assertEqual(inv_spy.call_count, 1)
        self.assertEqual(inv_spy.call_args.kwargs.get("scope"), "wiki")
        self.assertEqual(search_spy.call_count, len(state.planned_units))
        for call in search_spy.call_args_list:
            self.assertEqual(call.kwargs.get("max_scan_files"), 48)
            self.assertIsNotNone(call.kwargs.get("inventory"))
        self.assertEqual(graph._run_wiki_snapshots, {})

    def test_raw_source_board_caches_unchanged_files_and_refreshes_on_edit(self):
        a = self.write("raw/a.md", "# A\nfirst\n")
        self.write("raw/b.md", "# B\nsecond\n")

        with patch.object(
            server_mod, "_read_raw_meta_and_digest", wraps=server_mod._read_raw_meta_and_digest
        ) as read_spy:
            board1 = _build_raw_source_board(self.app)
            self.assertEqual(board1["summary"]["total"], 2)
            self.assertEqual(read_spy.call_count, 2)

            read_spy.reset_mock()
            board2 = _build_raw_source_board(self.app)
            self.assertEqual(read_spy.call_count, 0)
            self.assertEqual(board2["sources"], board1["sources"])

            a.write_text("# A\nupdated body with more text\n", encoding="utf-8")
            read_spy.reset_mock()
            board3 = _build_raw_source_board(self.app)
            self.assertEqual(read_spy.call_count, 1)
            sha1 = {s["path"]: s["sha256"] for s in board1["sources"]}
            sha3 = {s["path"]: s["sha256"] for s in board3["sources"]}
            self.assertNotEqual(sha1["raw/a.md"], sha3["raw/a.md"])
            self.assertEqual(sha1["raw/b.md"], sha3["raw/b.md"])

    def test_windows_retrieval_status_deduplicates_per_request_digests(self):
        import runpy
        from runtime.wiki_dashboard_index import StudioIndex
        from runtime import wiki_dashboard_index

        scripts = Path(__file__).resolve().parent.parent / ".agents/skills/llm-wiki-bootstrap/scripts"
        schema = runpy.run_path(str(scripts / "bootstrap_llm_wiki.py"))["sqlite_operational_schema_sql"]()
        self.write("templates/llm-wiki-three-layer/sqlite_operational.schema.sql", schema)
        (self.root / "state").mkdir(exist_ok=True)
        self.write("wiki/concepts/entry.md", "# Entry\nbody\n")
        self.write("raw/note.md", "# Note\nbody\n")
        ret = UnifiedRetrieval(self.root, semantic_search_fn=lambda *_: [])
        mod = retrieval_mod.WikiBootstrapBinding._load_module(self.root)
        self.assertIsNotNone(mod)

        with (
            patch.object(retrieval_mod, "_WINDOWS", True),
            patch.object(mod, "_WINDOWS", True),
            patch.object(wiki_dashboard_index, "_WINDOWS", True),
        ):
            mod.indexer.rebuild(self.root, 65536)
            raw_helper = runpy.run_path(str(scripts / "raw_retrieval.py"))
            raw_helper["rebuild"](self.root, self.root / "state/raw_index.sqlite", 65536)
            StudioIndex(self.root).ensure(ret.inventory())

            digest_calls: list[Path] = []
            orig_digest = UnifiedRetrieval._document_digest

            def spy_digest(inst, path: Path, cache=None):
                if cache is None or path not in cache:
                    digest_calls.append(path)
                return orig_digest(inst, path, cache)

            with patch.object(UnifiedRetrieval, "_document_digest", spy_digest):
                status = ret.get_retrieval_status()
            self.assertEqual(status["sqlite"]["state"], "current")
            # raw/note.md is checked by both studio_search and raw_index, but must only be hashed once.
            self.assertEqual(len(digest_calls), len(set(digest_calls)))

    def test_direct_convertible_source_supports_fast_read_and_relations_endpoint(self):
        uploaded = _upload_batch(
            self.root,
            {"files": [{"name": "report.csv", "content": "city,amount\nSeoul,100\n"}]},
        )["uploaded"][0]
        self.write("wiki/summary.md", f"# Summary\n\n[csv](../{uploaded['path']})\n")
        port = self.serve()

        fast_status, fast_doc = self.get_json(
            port, "files/read", {"path": uploaded["originalPath"], "relations": "0"}
        )
        self.assertEqual(fast_status, 200)
        self.assertEqual(fast_doc["path"], uploaded["originalPath"])
        self.assertNotIn("relations", fast_doc)
        self.assertEqual(fast_doc["originalFile"]["path"], uploaded["originalPath"])

        rel_status, rel_payload = self.get_json(port, "files/relations", {"path": uploaded["originalPath"]})
        full_status, full_doc = self.get_json(port, "files/read", {"path": uploaded["originalPath"]})
        self.assertEqual(rel_status, 200)
        self.assertEqual(full_status, 200)
        self.assertEqual(rel_payload["relations"], full_doc["relations"])
        self.assertEqual(
            rel_payload["relations"]["incoming"],
            [{"path": "wiki/summary.md", "title": "Summary"}],
        )

    def test_ingest_fanout_prewarm_error_falls_back_gracefully(self):
        source = self.write("raw/solo.md", "# Solo\nBody\n")
        store = StudioStore(self.root / "state/studio.db", workspace_root=self.root)
        self.addCleanup(store.close)
        llm = CallableLLMClient(
            lambda _: json.dumps(
                {
                    "action": "project",
                    "target_path": "wiki/sources/solo.md",
                    "reason": "",
                    "markdown": "# Solo\n\nProjected.\n",
                }
            )
        )
        graph = WikiIngestGraph(self.root, llm, store, parallelism=1, autonomous=False)
        self.addCleanup(graph.close)
        with patch.object(UnifiedRetrieval, "inventory", side_effect=OSError("transient scan error")):
            state = graph.start([source.relative_to(self.root).as_posix()], require_review=True)
        self.assertEqual(state.status, "interrupted")
        self.assertEqual(len(state.unit_mappings), 1)

    def test_retrieval_status_deduplicates_lightweight_health_and_extra_current_with_onnx(self):
        import hashlib
        import runpy
        from types import SimpleNamespace
        from studio.core import passage_index as passage_index_mod
        from studio.core.onnx_config import rebuild_onnx_vectors, save_onnx_config

        scripts = Path(__file__).resolve().parent.parent / ".agents/skills/llm-wiki-bootstrap/scripts"
        schema = runpy.run_path(str(scripts / "bootstrap_llm_wiki.py"))["sqlite_operational_schema_sql"]()
        self.write("templates/llm-wiki-three-layer/sqlite_operational.schema.sql", schema)
        (self.root / "state").mkdir(exist_ok=True)
        self.write("wiki/concepts/entry.md", "# Entry\nalpha beta\n")
        self.write("raw/note.md", "# Note\ngamma delta\n")
        model = self.write("models/m.onnx", "m")
        tok = self.write("models/tokenizer.json", "t")
        save_onnx_config(self.root, {"modelPath": str(model), "tokenizerPath": str(tok)})
        mod = retrieval_mod.WikiBootstrapBinding._load_module(self.root)
        self.assertIsNotNone(mod)
        tok_sha = hashlib.sha256(tok.read_bytes()).hexdigest()

        class CharTok:
            truncation = padding = None

            def encode(self, text):
                offsets = [(0, 0)] + [(i, i + 1) for i in range(len(text))] + [(0, 0)]
                return SimpleNamespace(ids=list(range(len(offsets))), offsets=offsets)

        class FakeProvider:
            model_identity = "m1"
            tokenizer_identity = f"sha256:{tok_sha}"
            preprocessing_identity = "p1"
            model_path = str(model)
            tokenizer_path = str(tok)
            max_sequence_length = 128
            batch_size = 8
            document_prefix = ""
            _fixed_width = False

            def close(self):
                pass

            def verify_artifacts(self, **_):
                pass

            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

            def embed_documents(self, texts):
                return [[1.0, 0.0] for _ in texts]

            def embed_texts(self, texts):
                return [[1.0, 0.0] for _ in texts]

            def embed_query(self, _text):
                return [1.0, 0.0]

        with (
            patch.object(mod, "provider_from_config", side_effect=lambda *_: FakeProvider()),
            patch.object(passage_index_mod, "_unrestricted", side_effect=lambda *_: CharTok()),
            patch.object(
                retrieval_mod.WikiBootstrapBinding,
                "_probe_packages",
                return_value={"allReady": True, "onnxruntime": True, "tokenizers": True},
            ),
        ):
            res = rebuild_onnx_vectors(self.root)
            self.assertEqual(res["status"], "ready", res)
            ret = UnifiedRetrieval(self.root)
            with (
                patch.object(mod, "lightweight_health", wraps=mod.lightweight_health) as health_spy,
                patch.object(extra_index_mod, "_current", wraps=extra_index_mod._current) as current_spy,
            ):
                status = ret.get_retrieval_status()
            self.assertEqual(status["onnx"]["state"], "ready")
            self.assertEqual(status["vectorCoverage"]["state"], "current")
            self.assertEqual(health_spy.call_count, 1)
            self.assertEqual(current_spy.call_count, 1)

    def test_app_js_opens_documents_with_deferred_relations(self):
        web = Path(__file__).resolve().parent.parent / "studio/web"
        app_js = (web / "app.js").read_text(encoding="utf-8")
        reader_js = (web / "reader.js").read_text(encoding="utf-8")
        self.assertIn('from "/reader.js"', app_js)
        self.assertIn("&relations=0", reader_js)
        self.assertIn("/api/v2/files/relations?path=", reader_js)
        port = self.serve()
        for module_name in ("chat.js", "ingest.js", "outlook.js", "intake.js", "reader.js", "layout_resize.js"):
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.request("GET", f"/{module_name}")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200, module_name)
                self.assertIn("javascript", resp.getheader("Content-Type", ""))
                self.assertNotRegex(
                    body, r"(?:inner|outer)HTML|\.style\s*[.\[]|setAttribute\(\s*[\"']style[\"']"
                )


if __name__ == "__main__":
    unittest.main()
