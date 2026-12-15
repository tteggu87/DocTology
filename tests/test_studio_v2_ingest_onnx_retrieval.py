"""Ingest plans and drafts lexically even in an ONNX-configured workspace."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from studio.core import extra_index
from studio.core.llm import CallableLLMClient
from studio.core.onnx_config import _ensure_schema
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.store import StudioStore
from studio.core.units import split_source_units
from studio.graphs.ingest_graph import WikiIngestGraph


class IngestLexicalTests(unittest.TestCase):
    def setUp(self):
        self.root = root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for directory in ("state", "raw", "wiki/concepts"):
            (root / directory).mkdir(parents=True)
        (root / "wiki/concepts/main.md").write_text("# Turtle", encoding="utf-8")
        (root / "raw/source.md").write_text("# Turtle habitat\nWarm coastal seas\n# Turtle diet\nSeagrass and algae\n", encoding="utf-8")
        store = StudioStore(None, workspace_root=root)
        self.addCleanup(store.close)
        self.reply = Mock(return_value='{"action":"omit","reason":"fixture"}')
        self.graph = WikiIngestGraph(root, CallableLLMClient(self.reply), store, parallelism=2, max_unit_bytes=64)
        self.addCleanup(self.graph.close)

    def test_plan_and_parallel_drafts_skip_onnx_until_apply(self):
        root = self.root
        (root / "model.onnx").touch()
        (root / "tokens.json").write_text("{}", encoding="utf-8")
        (root / "state/retrieval_config.json").write_text(
            '{"model_path":"model.onnx","tokenizer_path":"tokens.json"}', encoding="utf-8")
        _ensure_schema(root)
        mod = WikiBootstrapBinding._load_module(root)
        # Check the work skipped on the path to fan-out without a machine-dependent time limit.
        with (patch.object(WikiBootstrapBinding, "_probe_packages", return_value={"allReady": True}) as packages,
              patch.object(mod, "resolve_onnx_config", wraps=mod.resolve_onnx_config) as resolve,
              patch.object(mod, "provider_from_config") as provider,
              patch.object(WikiBootstrapBinding, "query_semantic", return_value=([], None)) as query,
              patch("studio.graphs.ingest_graph.refresh_wiki_retrieval_index") as refresh):
            stream = list(self.graph.start_stream(["raw/source.md"], require_review=True))

        self.assertEqual(stream[-1][1].status, "interrupted")
        plan, = [e.data for e, _ in stream if e.event_type == "node_end" and e.data["node"] == "plan_units"]
        self.assertEqual(plan["unitCount"], 2)
        self.assertNotIn("retrievalPreflight", plan)
        self.assertEqual(self.reply.call_count, 2)
        for call in self.reply.call_args_list:
            self.assertIn("wiki/concepts/main.md", call.args[0].messages[-1].content)
        packages.assert_not_called()
        resolve.assert_not_called()
        refresh.assert_not_called()
        query.assert_not_called()
        provider.assert_not_called()

    def test_source_changed_before_split_stops_fan_out(self):
        def mutate(*args, **kwargs):
            (self.root / "raw/source.md").write_text("# Changed\n", encoding="utf-8")
            return split_source_units(*args, **kwargs)

        with patch("studio.graphs.ingest_graph.split_source_units", side_effect=mutate):
            state = self.graph.start(["raw/source.md"])
        self.assertEqual(state.status, "failed")
        self.assertIn("stale_source", state.gate_errors[0])
        self.reply.assert_not_called()

    def test_wiki_candidates_cannot_follow_a_junction_or_read_a_raw_path(self):
        engine = UnifiedRetrieval(self.root)
        rel = "wiki/concepts/main.md"
        page = engine.inventory()[rel]
        with patch.object(Path, "is_junction", lambda path: path == page.parent, create=True):
            self.assertNotIn(rel, engine.inventory())
            with self.assertRaises(ValueError):
                extra_index._read(engine, rel, page)
        with self.assertRaises(ValueError):
            extra_index._read(engine, rel, self.root / "raw/source.md")
