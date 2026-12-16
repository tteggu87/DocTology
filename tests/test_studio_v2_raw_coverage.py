"""Raw evidence and scan warnings when ONNX covers only part of a search."""
from contextlib import closing
from importlib.util import find_spec
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts.prepare_studio_index import prepare
from studio.core.extra_index import INDEX, refresh_extra
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatState


QUERY = "김철수가 보낸 워크숍 내용 알려줘"
OUTLOOK = "raw/outlook/inbox/2026-12-16-letter.md"
TARGET_BODY = "김철수 보낸 워크숍 내용은 지리산 답사입니다."


class RawFusionTests(unittest.TestCase):
    def test_common_terms_use_the_backbone_only_when_raw_vectors_are_complete(self):
        mail = RankedCandidate(OUTLOOK, "메일", 70.0, "lexical_scan")
        wiki = RankedCandidate("wiki/concepts/wiki.md", "문서", 1.0, "onnx_semantic")
        options = dict(
            query="보낸 내용", terms=["보낸", "내용"],
            lexical_candidates={mail.path: mail}, semantic_candidates={wiki.path: wiki},
            doc_freq={"보낸": 8, "내용": 8}, corpus_size=10, adjacency={},
            doc_titles={mail.path: mail.title, wiki.path: wiki.title}, doc_snippets={}, limit=1,
        )
        self.assertEqual(rank_sleek_v3(**options).fusion_mode, "vector_backbone")
        rescued = rank_sleek_v3(**options, raw_vector_coverage_incomplete=True)
        self.assertEqual(rescued.fusion_mode, "lexical_blend")
        self.assertEqual(rescued.candidates[0].path, OUTLOOK)
        self.assertGreater(rescued.candidates[0].score, 0.01)


@unittest.skipUnless(all(find_spec(p) for p in ("numpy", "onnx", "onnxruntime", "tokenizers")),
                     "requires optional local ONNX packages")
class RawVectorCoverageTests(unittest.TestCase):
    def setUp(self):
        from onnx import TensorProto, helper, save_model
        from tokenizers import Tokenizer, models, pre_tokenizers

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]
        tokenizer = Tokenizer(models.WordLevel(
            {"[UNK]": 0, "무관": 1, "인용": 2, "보낸": 3, "내용": 4, "알려줘": 5},
            unk_token="[UNK]",
        ))
        tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        tokenizer.save(str(self.root / "tokenizer.json"))
        graph = helper.make_graph(
            [helper.make_node("Gather", ["weights", "input_ids"], ["output"])], "test",
            [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", 16])],
            [helper.make_tensor_value_info("output", TensorProto.FLOAT, ["batch", 16, 2])],
            [helper.make_tensor("weights", TensorProto.FLOAT, [6, 2], [0, 0, 1, 0, 0, 1, 1, 0, 1, 0, 1, 0])],
        )
        save_model(helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]),
                   self.root / "model.onnx")
        self.config = dict(modelPath="model.onnx", tokenizerPath="tokenizer.json", maxSequenceLength=16)
        for i in range(8):
            self.write(f"wiki/concepts/other{i}.md", f"# 무관 {i}\n보낸 내용 알려줘\n")
        self.engine = UnifiedRetrieval(self.root, profile="baseline")

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_target(self, *, long=False):
        header = "# 이메일\n\n"
        if long:
            header += "| 보낸 사람 | 회신 담당자 |\n| 내용 | 인용문 |\n\n"
        body = "김철수: 지리산 답사입니다." if long else TARGET_BODY
        self.write(OUTLOOK, header + "인용 " * (4000 if long else 400) + "\n\n" + body)

    def assert_target_selected(self):
        result = self.engine.search(QUERY, limit=8)
        self.assertTrue(result.metadata["onnxUsed"], result.warnings)
        self.assertEqual(result.metadata["fusionMode"], "lexical_blend")
        hit = result.candidates[0]
        self.assertEqual(hit.path, OUTLOOK, result.candidates)
        self.assertGreater(hit.score, 0.01)
        return result

    def test_missing_partial_and_stale_extra_vectors_keep_mail_searchable(self):
        prepare(self.root, self.config, passages=False)
        extra = self.root / "state" / INDEX
        self.assertFalse(extra.exists())
        self.write_target()
        result = self.assert_target_selected()
        self.assertIn("지리산 답사", result.candidates[0].snippet)

        peer = "raw/outlook/inbox/earlier.md"
        (self.root / OUTLOOK).unlink()
        self.write(peer, "# 인용\n인용")
        self.assertEqual(refresh_extra(self.root)["documents"], 1)
        self.write_target()
        self.assert_target_selected()
        self.assertEqual(refresh_extra(self.root)["documents"], 2)
        self.write(OUTLOOK, "# 편집된 메일\n" + "인용 " * 400 + "\n\n" + TARGET_BODY)
        self.assertEqual(self.engine.get_retrieval_status()["onnx"]["extra"]["state"], "stale")
        self.assert_target_selected()

    def test_rare_body_match_survives_when_only_the_first_window_is_embedded(self):
        self.write_target(long=True)
        for i in range(16):
            self.write(f"raw/outlook/archive/other{i:02}.md", "무관 보낸 내용 알려줘")
        info = prepare(self.root, self.config, passages=False)
        self.assertEqual(info["extra"]["documents"], 17)
        with closing(sqlite3.connect(self.root / "state" / INDEX)) as db:
            start, stop = db.execute("SELECT start, stop FROM passages WHERE chunk_id = ?", (OUTLOOK,)).fetchone()
        self.assertEqual(start, 0)
        raw = (self.root / OUTLOOK).read_bytes()
        self.assertLess(stop, raw.index("김철수".encode()))
        result = self.assert_target_selected()
        self.assertLess(result.metadata["meanNormIdf"], .55)
        self.assertEqual(result.metadata["maxNormIdf"], 1.0)
        self.assertNotIn("onnx_semantic", result.metadata["candidateSources"][OUTLOOK])

        graph = WikiChatGraph(self.engine, CallableLLMClient(lambda _: ""))
        hints = {}
        state, _ = graph.hybrid_retrieve(ChatState("id", str(self.root), "wiki", "conv", QUERY), hints=hints)
        _, excerpts, _ = graph.read_and_expand(state, hints=hints)
        self.assertTrue(excerpts[OUTLOOK].truncated)
        self.assertIn("지리산 답사", excerpts[OUTLOOK].excerpt)

        # The checked raw vector still counts as coverage when its similarity
        # is too low to enter the requested results or the sole scan slot.
        capped = self.engine.search(QUERY, max_scan_files=1, limit=1)
        self.assertNotEqual(capped.candidates[0].path, OUTLOOK)
        self.assertTrue(capped.metadata["scanLimited"])
        self.assertFalse(capped.metadata["semanticCoverageIncomplete"])

    def test_fts_coverage_clears_warning_for_the_same_capped_scan(self):
        prepare(self.root, self.config, passages=False)
        for i in range(400):
            self.write(f"raw/outlook/inbox/note{i:03}.md", "인용")
        self.write_target()
        graph = WikiChatGraph(self.engine, CallableLLMClient(lambda _: ""))

        def retrieve():
            state, _ = graph.hybrid_retrieve(ChatState("id", str(self.root), "wiki", "conv", QUERY))
            self.assertTrue(state.retrieval_usage["onnxUsed"])
            self.assertTrue(state.retrieval_usage["scanLimited"])
            return state

        uncovered = retrieve()
        self.assertTrue(uncovered.retrieval_usage["semanticCoverageIncomplete"])
        self.assertTrue(any("본문 검색 범위" in warning for warning in uncovered.warnings))
        WikiBootstrapBinding.refresh_raw_fts_index(self.root)
        covered = retrieve()
        self.assertFalse(covered.retrieval_usage["semanticCoverageIncomplete"])
        self.assertFalse(any("본문 검색 범위" in warning for warning in covered.warnings))
