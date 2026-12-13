"""Per-request link discovery must stay linear without caching file reads."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio.api.server import StudioServerApp, _read_document
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph


class RequestInventoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.retrieval = UnifiedRetrieval(self.root, semantic_search_fn=lambda *_: [])
        self.llm = CallableLLMClient(lambda _: "ok")

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_bare_stem_is_unique_in_scope_and_explicit_paths_win(self):
        self.write("wiki/start.md", "[[note]] [[wiki/topic/note#section|named]] [[other]] [[start]] [[other]]")
        self.write("wiki/topic/note.md", "first")
        self.write("raw/note.md", "second")
        self.write("wiki/other.md", "third")
        inv = self.retrieval.inventory()
        links = self.retrieval.read_document("wiki/start.md", inventory=inv).links
        self.assertEqual(links, ["wiki/topic/note.md", "wiki/other.md"])
        self.assertIsNone(inv.by_stem["note"])
        self.assertEqual(self.retrieval._resolve_outbound_links("wiki/start.md", "[[note]]", inv), [])
        with patch.object(self.retrieval, "_resolve_outbound_links",
                          wraps=self.retrieval._resolve_outbound_links) as resolve:
            self.retrieval.search("first", scope="wiki", inventory=inv)
            self.assertEqual(resolve.call_args.args[2].by_stem["note"], "wiki/topic/note.md")
        self.assertIsNone(inv.by_stem["note"])

    def test_live_reads_reject_retargeted_paths_and_observe_changes(self):
        self.write("wiki/index.md", "[[target]]")
        target = self.write("wiki/target.md", "earlier")
        inv = self.retrieval.inventory()
        receipt = self.retrieval.read_document("wiki/target.md", inventory=inv)
        target.write_text("updated", encoding="utf-8")
        self.assertEqual(self.retrieval.read_document("wiki/target.md", inventory=inv).excerpt, "updated")
        self.assertEqual(self.retrieval.verify_receipt(receipt), (False, "content_changed"))
        target.unlink()
        try:
            target.symlink_to(self.write("private.md", "nonpublic"))
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(FileNotFoundError):
            self.retrieval.read_document("wiki/target.md", inventory=inv)
        self.assertEqual(self.retrieval.read_document("wiki/index.md", inventory=inv).links, [])
        self.assertEqual(self.retrieval.search("nonpublic", inventory=inv).candidates, [])
        graph = self.retrieval.build_knowledge_graph(inventory=inv)
        self.assertEqual((graph["edgeCount"], graph["nodeCount"], graph["nodes"][0]["degree"]), (0, 1, 0))

    def test_concurrent_turns_and_new_requests_have_independent_inventories(self):
        self.write("wiki/start.md", "[[note]]")
        self.write("wiki/note.md", "first")
        old = self.retrieval.inventory()
        self.write("raw/note.md", "second")
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(self.retrieval.read_document, "wiki/start.md", inventory=old)
            current = pool.submit(self.retrieval.read_document, "wiki/start.md")
            self.assertEqual(original.result().links, ["wiki/note.md"])
            self.assertEqual(current.result().links, [])
        with self.assertRaises(ValueError):
            UnifiedRetrieval(self.root, mode="project").search("first", inventory=old)

    def test_one_walk_and_stem_map_for_chat_then_fresh_preview(self):
        count = 240
        for i in range(count):
            self.write(f"wiki/topic-{i}.md", f"# Evidence {i}\n[[topic-{(i + 1) % count}]]")
        graph = WikiChatGraph(self.retrieval, self.llm)
        original = self.retrieval._resolve_outbound_links
        lookups = []

        def observe(relative, text, inventory):
            links = original(relative, text, inventory)
            lookups.append(inventory.by_stem)
            return links

        with patch.object(self.retrieval, "inventory", wraps=self.retrieval.inventory) as walk, \
             patch.object(self.retrieval, "_resolve_outbound_links", observe):
            state = list(graph.run_stream(query="Evidence", conversation_id="test"))[-1][1]
            self.assertEqual(state.status, "completed")
            self.assertEqual(state.budget.used_docs, 8)
            self.assertEqual(walk.call_count, 1)
            self.assertGreaterEqual(len(lookups), count + 8)
            self.assertTrue(all(item is lookups[0] for item in lookups))
            first = lookups[0]
            lookups.clear()
            app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=self.llm)
            app.retrieval = self.retrieval
            _read_document(app, "wiki/topic-0.md")
            self.assertEqual(walk.call_count, 2)
            self.assertIsNot(lookups[0], first)
            self.assertGreaterEqual(len(lookups), 201)
            self.assertTrue(all(item is lookups[0] for item in lookups))
