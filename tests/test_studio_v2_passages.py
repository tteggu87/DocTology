"""Long-document support must never replace the canonical ONNX cohort."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.prepare_studio_index import prepare
from scripts.bench_studio_scale import token_coverage
from studio.core import passage_index
from studio.core.eval_vectors import prepare_semantic
from studio.core.onnx_config import rebuild_onnx_vectors, save_onnx_config
from studio.core.passage_index import INDEX, build_passages
from studio.core.passage_windows import PassageRef, token_windows
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index
from studio.core.search_profiles import index_identity


class CharacterTokenizer:
    truncation = padding = None

    def encode(self, text):
        offsets = [(0, 0)] + [(i, i + 1) for i in range(len(text))] + [(0, 0)]
        return SimpleNamespace(ids=list(range(len(offsets))), offsets=offsets)


class PassageWindowTests(unittest.TestCase):
    def test_prefix_special_tokens_overlap_unicode_and_progress(self):
        text = "한글\r\n🍒e\u0301" * 1000
        tokenizer = CharacterTokenizer()
        parts = list(token_windows(text, tokenizer, "p: ", 66, overlap=9))
        self.assertEqual((parts[0].start, parts[0].end, parts[-1].end), (0, 61, len(text)))
        for a, b in zip(parts, parts[1:]):
            self.assertEqual(a.end - b.start, 9)
            self.assertLess(a.start, b.start)
        for part in parts:
            self.assertEqual(len(tokenizer.encode("p: " + text[part.start:part.end]).ids), part.tokens)
            self.assertLessEqual(part.tokens, 66)

    def test_invalid_capacity_or_truncation_never_silently_drops_a_tail(self):
        tokenizer = CharacterTokenizer()
        self.assertEqual(list(token_windows("", tokenizer, "p:", 10)), [])
        with self.assertRaises(ValueError):
            list(token_windows("content", tokenizer, "p:", 4))
        tokenizer.truncation = {"max_length": 4}
        with self.assertRaises(ValueError):
            list(token_windows("content", tokenizer, "", 8))

    def test_reference_checks_current_bytes_and_unicode_boundary(self):
        raw = "머리\r\n🍒끝".encode()
        tail = "🍒끝".encode()
        start = len(raw)-len(tail)
        ref = PassageRef(start, len(raw), hashlib.sha256(tail).hexdigest())
        self.assertEqual(ref.center(raw), len("머리\r\n🍒"))
        self.assertIsNone(ref.center(raw[:-1] + b"X"))
        self.assertIsNone(PassageRef(start+1, len(raw), hashlib.sha256(tail[1:]).hexdigest()).center(raw))


@unittest.skipUnless(all(importlib.util.find_spec(pkg) for pkg in ("numpy", "onnx", "onnxruntime", "tokenizers")),
                     "requires optional local ONNX packages")
class PassageIndexTests(unittest.TestCase):
    def setUp(self):
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers, processors
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        self.root = root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        wiki = root / "wiki/sources"
        wiki.mkdir(parents=True)
        self.page = wiki / "z.md"
        self.page.write_bytes(("# 기록\r\n" + "early " * 140 + "late " * 14).encode())
        (wiki / "a.md").write_text("early early late")
        tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "early": 1, "late": 2, "query": 3}, unk_token="[UNK]"))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.post_processor = processors.TemplateProcessing(single="[CLS] $A [SEP]",
                                                                  special_tokens=[("[CLS]", 0), ("[SEP]", 0)])
        tokenizer.save(str(root / "tokenizer.json"))
        graph = helper.make_graph(
            [helper.make_node("Gather", ["weights", "input_ids"], ["output"])], "test",
            [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", 16])],
            [helper.make_tensor_value_info("output", TensorProto.FLOAT, ["batch", 16, 2])],
            [helper.make_tensor("weights", TensorProto.FLOAT, [4, 2], [0, 0, 1, 0, 0, 1, 0, 1])])
        save_model(helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]),
                   root / "model.onnx")
        self.config = dict(modelPath="model.onnx", tokenizerPath="tokenizer.json",
                           documentPrefix="passage: ", maxSequenceLength=128)
        prepare(root, self.config)
        self.path = root / "state" / INDEX
        self.engine = UnifiedRetrieval(root, profile="ko_precision")

    def test_live_batch_and_late_read_agree_after_opt_in(self):
        before = index_identity(self.root)
        primary = prepare_semantic(self.root, ["query"], 1)["query"]
        self.assertEqual(primary[0]["path"], "wiki/sources/a.md")
        self.assertFalse(self.path.exists())
        info = build_passages(self.root)
        self.assertEqual(info["tokenLimit"], 16)
        questions = [{"expected_evidence": [{"path": "wiki/sources/z.md", "text": text}
                                             for text in ("early early", "late late")]}]
        self.assertEqual(token_coverage(self.root, questions), {"quotes": 2, "primary": 1, "combined": 2})
        self.assertNotEqual(before, index_identity(self.root))
        self.assertEqual(info["extendedChunks"], 1)
        self.assertGreater(info["windows"], info["embedded"])
        after = prepare_semantic(self.root, ["query"], 1)["query"]
        self.assertEqual(after[0]["path"], "wiki/sources/z.md")
        self.assertEqual(len(after), 2)
        live, warn = WikiBootstrapBinding.query_semantic(self.root, "query", 1)
        self.assertEqual(live, after)
        self.assertIsNone(warn)
        result = self.engine.search("query", limit=1)
        self.assertEqual(result.metadata["passageHits"], 1)
        hit = result.candidates[0]
        excerpt = self.engine.read_document(hit.path, limit=80, focus_query="query", focus_hint=hit.passage)
        self.assertIn("late late", excerpt.excerpt)
        self.assertTrue(self.engine.verify_receipt(excerpt)[0])
        self.assertEqual(self.engine.read_document(hit.path, offset=4, limit=50, focus_hint=hit.passage).offset, 4)
        disabled = rebuild_onnx_vectors(self.root, passages=False)
        self.assertEqual(disabled["status"], "ready")
        self.assertFalse(self.path.exists())
        self.assertEqual(primary, prepare_semantic(self.root, ["query"], 1)["query"])

    def test_preserve_on_refresh_reuse_change_and_explicit_disable(self):
        first = rebuild_onnx_vectors(self.root, passages=True)
        self.assertEqual(first["onnx"]["status"]["passages"]["state"], "indexed")
        with patch.object(passage_index, "_plan", wraps=passage_index._plan) as plan:
            again = build_passages(self.root)
            self.assertEqual(again["embedded"], 0)
            self.assertEqual(plan.call_count, 1)  # only the page with no overflow
        self.page.write_bytes(self.page.read_bytes() + b"early early")
        self.assertEqual(WikiBootstrapBinding.probe_onnx_status(self.root)["passages"]["state"], "stale")
        update = refresh_wiki_retrieval_index(self.root)
        self.assertGreater(update["passages"]["reused"], 0)
        self.assertGreater(update["passages"]["embedded"], 0)
        save_onnx_config(self.root, {**self.config, "documentPrefix": "new: "})
        self.assertGreater(rebuild_onnx_vectors(self.root)["passages"]["embedded"], 0)

    def test_failed_rebuild_is_atomic_and_late_corruption_discards_earlier_hits(self):
        build_passages(self.root)
        saved = self.path.read_bytes()
        with patch("studio.core.passage_index._build", side_effect=RuntimeError("stopped")):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                build_passages(self.root)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertFalse(list(self.path.parent.glob(".passages-*")))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM passages WHERE rowid=1")
        with patch("studio.core.vector_search._BLOCK_ROWS", 1):
            result = self.engine.search("query", limit=2)
        self.assertEqual(result.metadata["passageHits"], 0)
        self.assertEqual(result.candidates[0].path, "wiki/sources/a.md")
        self.assertTrue(result.metadata["onnxUsed"])
        self.assertTrue(result.warnings)
        self.assertGreater(build_passages(self.root)["embedded"], 0)

    def test_previous_passages_cannot_be_used_after_a_primary_only_refresh(self):
        build_passages(self.root)
        self.page.write_text("early " * 30 + "late " * 9)
        with patch("studio.core.retrieval_refresh.build_passages", side_effect=ValueError("interrupted")):
            report = refresh_wiki_retrieval_index(self.root)
        self.assertEqual(report["passages"]["error"], "interrupted")
        self.assertEqual(report["semanticStatus"], "ready")
        result = self.engine.search("query")
        self.assertTrue(result.metadata["onnxUsed"])
        self.assertFalse(result.metadata["passageHits"])
        self.assertTrue(result.warnings)
        self.assertEqual(WikiBootstrapBinding.probe_onnx_status(self.root)["passages"]["state"], "stale")

    def test_same_stat_edit_cannot_publish_a_stale_extension(self):
        original = passage_index._build
        def change(*args):
            result = original(*args)
            stamp = self.page.stat()
            self.page.write_bytes(self.page.read_bytes().replace(b"late", b"past"))
            os.utime(self.page, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return result
        with patch.object(passage_index, "_build", side_effect=change):
            with self.assertRaisesRegex(ValueError, "contents changed"):
                build_passages(self.root)
        self.assertFalse(self.path.exists())

    def test_dynamic_left_padding_must_not_hide_the_final_tokens(self):
        from tokenizers import Tokenizer
        path = self.root / "tokenizer.json"
        tokenizer = Tokenizer.from_file(str(path))
        tokenizer.enable_padding(direction="left", length=5)
        tokenizer.save(str(path))
        provider = SimpleNamespace(tokenizer_path=path, _fixed_width=None, max_sequence_length=4,
                                   tokenizer_identity="tok:" + hashlib.sha256(path.read_bytes()).hexdigest())
        with self.assertRaisesRegex(ValueError, "left padding"):
            passage_index._unrestricted(provider)

    def test_symlinked_secondary_index_never_followed(self):
        other = self.root / "other"
        other.write_bytes(b"unrelated")
        self.path.symlink_to(other)
        with self.assertRaises(ValueError):
            build_passages(self.root)
        self.assertTrue(self.engine.search("query").warnings)
        self.assertEqual(rebuild_onnx_vectors(self.root, passages=False)["status"], "error")
        self.assertEqual(other.read_bytes(), b"unrelated")

    def test_nearly_tied_tail_does_not_replace_page_level_hit(self):
        from studio.core.vector_search import _merge_block
        import numpy as np
        mod = WikiBootstrapBinding._load_module(self.root)
        vector = mod.pack_vector([1., 0.])
        row = dict(path="wiki/sources/z.md", page_id="z", chunk_index=1, vector=vector,
                   embeds_text=True, passage_hash="digest", vector_fingerprint=hashlib.sha256(vector).hexdigest())
        original = dict(path="wiki/sources/a.md", page_id="a", chunk_index=0, semantic_score=.99)
        results = _merge_block([original], [row], np.array([1.]), [1., 0.], 0, 2, mod)
        self.assertEqual(results[0], original)
        self.assertEqual(results[1]["passage_cosine"], 1.)

    def test_wiki_and_raw_are_separate_even_when_raw_dominates_top_k(self):
        raw = self.root / "raw"
        raw.mkdir()
        for n in range(17):
            (raw / f"raw{n}.md").write_text("late " * 22)
        (raw / "blank.md").write_text("  \n")
        (self.root / "AGENTS.md").write_text("late")
        (self.root / "wiki/_meta").mkdir()
        (self.root / "wiki/_meta/log.md").write_text("late")
        (self.root / "wiki/decisions").mkdir()
        (self.root / "wiki/decisions/doc.md").write_text("late early")
        result = rebuild_onnx_vectors(self.root, passages=True)
        self.assertEqual(result["status"], "ready", result)
        status = self.engine.get_retrieval_status()
        cv = status["vectorCoverage"]
        self.assertEqual((cv["eligible"], cv["indexed"], cv["excluded"]), (20, 20, 3))
        self.assertEqual((cv["wiki"]["indexed"], cv["raw"]["indexed"]), (3, 17))
        self.assertEqual(cv["primaryVectors"], 2)
        self.assertEqual(cv["additionalVectors"], 18)
        self.assertEqual(cv["totalVectors"], 20 + cv["passageVectors"])
        wiki = self.engine.search("query", scope="wiki", limit=1)
        self.assertTrue(wiki.metadata["onnxUsed"])
        self.assertTrue(wiki.candidates[0].path.startswith("wiki/"))
        raw_result = self.engine.search("query", scope="raw", limit=5)
        self.assertTrue(raw_result.metadata["onnxUsed"])
        self.assertTrue(all(c.path.startswith("raw/") for c in raw_result.candidates))
        self.assertEqual(raw_result.candidates[0].score, 1.)
        project = UnifiedRetrieval(self.root, mode="project")
        scoped = project.get_retrieval_status()["vectorCoverage"]
        self.assertEqual((scoped["state"], scoped["raw"]["indexed"]), ("current", 0))
        self.assertEqual(scoped["passageVectors"], result["passages"]["windows"] - result["extra"]["windows"] + 18)
        self.assertFalse(any(c.path.startswith("raw/") for c in project.search("query").candidates))
        self.assertEqual(rebuild_onnx_vectors(self.root)["extra"]["embedded"], 0)
        # Excluding secondary windows must keep first windows operational.
        self.assertEqual(rebuild_onnx_vectors(self.root, passages=False)["extra"]["windows"], 18)
        self.assertTrue(self.engine.search("query", scope="raw").metadata["onnxUsed"])

    def test_raw_only_with_blank_wiki_page_and_same_stat_update(self):
        from studio.core.extra_index import refresh_extra
        self.page.write_text("")
        self.page.with_name("a.md").unlink()
        raw = self.root / "raw"
        raw.mkdir()
        item = raw / "inbox.md"
        item.write_text("early " * 32 + "late late")
        result = rebuild_onnx_vectors(self.root, passages=True)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["indexed"], 1)
        self.assertEqual(prepare_semantic(self.root, ["query"], 5)["query"][0]["path"], "raw/inbox.md")
        stats = token_coverage(self.root, [{"expected_evidence": [{"path": "raw/inbox.md", "text": "late late"}]}])
        self.assertEqual(stats, {"quotes": 1, "primary": 0, "combined": 1})
        st = item.stat()
        item.write_text(item.read_text().replace("late", "past"))
        os.utime(item, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertFalse(self.engine.search("query").metadata["onnxUsed"])
        self.assertFalse(self.engine.get_retrieval_status()["onnx"]["available"])
        self.assertEqual(refresh_extra(self.root)["status"], "ready")
        self.assertTrue(self.engine.get_retrieval_status()["onnx"]["available"])
        item.unlink()
        self.assertFalse(self.engine.get_retrieval_status()["onnx"]["available"])

    def test_windows_same_stat_edit_invalidates_secondary_vectors(self):
        from studio.core import extra_index
        raw = self.root / "raw"
        raw.mkdir()
        source = raw / "note.md"
        source.write_bytes(b"late late")
        self.assertEqual(extra_index.refresh_extra(self.root)["documents"], 1)
        stamp = extra_index._stamp(source)
        original = extra_index._stamp
        with patch.object(extra_index, "_WINDOWS", True), patch.object(
            extra_index, "_stamp", side_effect=lambda p: stamp if p == source else original(p)
        ):
            self.assertTrue(self.engine.search("query", scope="raw").metadata["onnxUsed"])
            before = source.stat()
            source.write_bytes(b"late past")
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertFalse(self.engine.search("query", scope="raw").metadata["onnxUsed"])
            status = self.engine.get_retrieval_status()
            self.assertEqual(status["onnx"]["extra"]["state"], "stale")
            self.assertEqual(status["vectorCoverage"]["raw"]["indexed"], 0)
            self.assertEqual(extra_index.refresh_extra(self.root)["status"], "ready")
            self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["raw"]["indexed"], 1)

    def test_extra_corruption_rejects_partial_rows_and_keeps_primary(self):
        from studio.core.extra_index import INDEX as EXTRA, refresh_extra
        raw = self.root / "raw"
        raw.mkdir()
        item = raw / "inbox.md"
        item.write_text("late " * 16)
        other = self.root / "foreign.md"
        other.write_text("late")
        (raw / "linked.md").symlink_to(other)
        self.assertEqual(refresh_extra(self.root)["documents"], 1)
        path = self.root / "state" / EXTRA
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE passages SET vector=zeroblob(length(vector))")
        raw_hits = self.engine.search("query", scope="raw")
        self.assertFalse(raw_hits.metadata["onnxUsed"])
        self.assertTrue(raw_hits.warnings)
        general = self.engine.search("query")
        self.assertTrue(general.metadata["onnxUsed"])
        self.assertTrue(general.warnings)
        self.assertEqual(general.candidates[0].path, "wiki/sources/a.md")
        self.assertEqual(refresh_extra(self.root)["embedded"], 1)
        old = path.read_bytes()
        with patch("studio.core.extra_index._write_windows", side_effect=RuntimeError("stopped")):
            with self.assertRaises(RuntimeError):
                refresh_extra(self.root)
        self.assertEqual(old, path.read_bytes())
        path.unlink()
        path.symlink_to(other)
        with self.assertRaises(ValueError):
            refresh_extra(self.root)
        self.assertEqual(other.read_text(), "late")

    def test_background_extra_releases_vault_lock_during_embedding(self):
        from studio.core.extra_index import INDEX as EXTRA, refresh_extra

        raw = self.root / "raw"
        raw.mkdir()
        (raw / "outlook.md").write_text("late late")
        mod = WikiBootstrapBinding._load_module(self.root)
        provider_from_config = mod.provider_from_config
        embedding_started = Event()
        allow_embedding = Event()

        def blocking_provider(config):
            provider = provider_from_config(config)
            embed_documents = provider.embed_documents

            def embed(texts):
                embedding_started.set()
                if not allow_embedding.wait(timeout=5):
                    raise TimeoutError("Raw FTS failed to finish during vector generation")
                return embed_documents(texts)

            provider.embed_documents = embed
            return provider

        with patch.object(mod, "provider_from_config", side_effect=blocking_provider), ThreadPoolExecutor() as pool:
            vectors = pool.submit(refresh_extra, self.root, background=True)
            try:
                self.assertTrue(embedding_started.wait(timeout=5))
                lexical = pool.submit(WikiBootstrapBinding.refresh_raw_fts_index, self.root)
                self.assertEqual(lexical.result(timeout=3)["status"], "refreshed")
                self.assertFalse((self.root / "state" / EXTRA).exists())
                self.assertFalse(vectors.done())
            finally:
                allow_embedding.set()
            self.assertEqual(vectors.result(timeout=5)["status"], "ready")
        self.assertTrue(self.engine.search("query", scope="raw").metadata["onnxUsed"])

    def test_background_extra_rejects_changed_inputs_before_publish(self):
        from studio.core import extra_index

        raw = self.root / "raw"
        raw.mkdir()
        source = raw / "outlook.md"
        source.write_text("early early")
        extra_index.refresh_extra(self.root)
        path = self.root / "state" / extra_index.INDEX
        published = path.read_bytes()
        write_stage = extra_index._write_extra_stage

        def change_source():
            source.write_text("past past")

        def change_configuration():
            save_onnx_config(self.root, dict(self.config, documentPrefix="new: "))

        for mutate, message in (
            (change_source, "sources changed"),
            (change_configuration, "configuration changed"),
        ):
            with self.subTest(message=message):
                source.write_text("late late")

                def write_and_mutate(*args, **kwargs):
                    result = write_stage(*args, **kwargs)
                    mutate()
                    return result

                with patch.object(extra_index, "_write_extra_stage", side_effect=write_and_mutate):
                    with self.assertRaisesRegex(ValueError, message):
                        extra_index.refresh_extra(self.root, background=True)
                self.assertEqual(path.read_bytes(), published)
                self.assertEqual(list(path.parent.glob(".extra-vectors-*")), [])

    def test_intake_addition_and_deletion_update_the_scoped_inventory(self):
        from studio.api.server import _refresh_after_intake
        from studio.core.extra_index import refresh_extra
        note = self.root / "raw/notes/latest.md"
        note.parent.mkdir(parents=True)
        note.write_text("late late")
        self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["missing"], 1)
        first = _refresh_after_intake(self.root, {"path": "raw/notes/latest.md"})
        self.assertEqual(first["vectorRefresh"]["documents"], 1)
        self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["missing"], 0)
        with patch("studio.api.server.refresh_extra", side_effect=RuntimeError("temporary")):
            report = _refresh_after_intake(self.root, {"path": "raw/notes/latest.md"})
            self.assertEqual(report["vectorRefresh"]["status"], "error")
            self.assertTrue(note.is_file())
        note.unlink()
        self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["state"], "stale")
        self.assertEqual(refresh_extra(self.root)["documents"], 0)
        self.assertEqual(self.engine.get_retrieval_status()["vectorCoverage"]["state"], "current")

    def test_mixed_policy_chooses_fields_by_leading_sources_and_preserves_scope(self):
        raw = self.root / "raw"
        raw.mkdir()
        for i in range(3):
            (raw / f"item{i}.md").write_text("late " * 5)
        refresh_wiki_retrieval_index(self.root)
        r = UnifiedRetrieval(self.root, profile="ko_mixed", rerank=False)
        with patch("studio.core.sleek_ranking._rerank_passages", side_effect=AssertionError):
            result = r.search("query", limit=1)
            scoped = r.search("query", limit=1, scope="wiki")
        self.assertTrue(result.metadata["extraLed"])
        self.assertTrue(result.metadata["fieldScoring"])
        self.assertFalse(scoped.metadata["extraLed"])
        self.assertFalse(scoped.metadata["fieldScoring"])
        self.assertTrue(scoped.candidates[0].path.startswith("wiki/"))
