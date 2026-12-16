"""Korean matching must admit late raw and wiki candidates within chat scope."""
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest

from runtime.wiki_dashboard_index import StudioIndex
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import DocumentInventory, UnifiedRetrieval, WikiBootstrapBinding
from studio.graphs.chat_graph import WikiChatGraph


class KoreanIndexedMatchingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "state").mkdir()
        self.engine = UnifiedRetrieval(self.root, profile="baseline", semantic_search_fn=lambda *_: [])

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def build_raw_index(self):
        mod = WikiBootstrapBinding._load_module(self.root)
        raw = runpy.run_path(str(Path(mod.__file__).with_name("raw_retrieval.py")))
        db = self.root / "state" / "raw_index.sqlite"
        raw["rebuild"](self.root, db, 65536)
        return db

    def build_wiki_index(self):
        mod = WikiBootstrapBinding._load_module(self.root)
        bootstrap = runpy.run_path(str(Path(mod.__file__).with_name("bootstrap_llm_wiki.py")))
        self.write("templates/llm-wiki-three-layer/sqlite_operational.schema.sql",
                   bootstrap["sqlite_operational_schema_sql"]())
        mod.indexer.rebuild(self.root, 65536)

    def test_unicode61_prefix_and_query_particle_admit_late_raw_and_wiki_paths(self):
        for prefix in ("raw/outlook/inbox", "wiki/concepts"):
            self.write(f"{prefix}/a.md", "# 기타\n일반 안내")
            self.write(f"{prefix}/z.md", "# 행사 공지\n워크숍에서 토론합니다.")
        self.build_raw_index()
        self.build_wiki_index()

        for layer, target in (("raw", "raw/outlook/inbox/z.md"), ("wiki", "wiki/concepts/z.md")):
            with self.subTest(layer=layer):
                result = self.engine.search("워크숍은", scope=layer, lexical_only=True, max_scan_files=1)
                self.assertTrue(result.metadata["scanLimited"])
                self.assertEqual(result.warnings, [])
                self.assertEqual([(c.path, c.source) for c in result.candidates],
                                 [(target, f"vault_{layer}_fts")])

    def test_raw_compound_lookup_filters_excluded_paths_before_its_limit(self):
        target = "raw/outlook/inbox/z.md"
        self.write("raw/outlook/inbox/a.md", "# 기타\n일반 안내")
        self.write(target, "# 여행 안내\n숙소예약 안내입니다.")
        for i in range(30):
            self.write(f"raw/general/{i:02d}.md", "# 일반 안내\n숙소예약 여행예약")
        db = self.build_raw_index()
        with closing(sqlite3.connect(db)) as conn:
            count, = conn.execute("SELECT count(*) FROM raw_chunk_fts WHERE raw_chunk_fts MATCH ?",
                                  ('"예약"*',)).fetchone()
            self.assertEqual(count, 0)

        inventory = DocumentInventory(self.engine, {
            p: file for p, file in self.engine.inventory().items() if p.startswith("raw/outlook/")
        })
        result = self.engine.search(
            "예약을", scope="raw", inventory=inventory, lexical_only=True, limit=1, max_scan_files=1,
        )
        self.assertTrue(result.metadata["scanLimited"])
        self.assertEqual(result.warnings, [])
        self.assertEqual([(c.path, c.source) for c in result.candidates], [(target, "vault_raw_fts")])

    def test_raw_compound_lookup_runs_when_other_terms_fill_the_fts_budget(self):
        for i in range(8):
            self.write(f"raw/outlook/inbox/{i}.md", "# 메일\n일반 안내")
        target = "raw/outlook/inbox/z.md"
        self.write(target, "# 메일\n숙소예약 여행예약 호텔예약 항공예약 철도예약")
        self.build_raw_index()

        result = self.engine.search("예약을 안내", scope="raw", lexical_only=True, limit=1, max_scan_files=4)

        self.assertTrue(result.metadata["scanLimited"])
        self.assertEqual(result.warnings, [])
        self.assertEqual([(c.path, c.source) for c in result.candidates], [(target, "vault_raw_fts")])

    def test_technical_identifier_keeps_its_exact_indexed_candidate(self):
        for i in range(8):
            self.write(f"wiki/concepts/{i}.md", "# Repeated\n" + " DOC-123" * 100)
        target = "wiki/concepts/target.md"
        self.write(target, "# Target\nDOC-12 exact record")
        self.build_wiki_index()
        engine = UnifiedRetrieval(self.root, profile="ko_technical")

        result = engine.search("DOC-12", scope="wiki", lexical_only=True, limit=1, max_scan_files=1)

        self.assertTrue(result.metadata["scanLimited"])
        self.assertEqual([(c.path, c.source) for c in result.candidates], [(target, "vault_wiki_fts")])

    def test_baseline_body_match_accepts_a_query_particle_without_an_index(self):
        target = "raw/outlook/inbox/mail.md"
        self.write(target, "# 행사 공지\n담당자 김철수")

        result = self.engine.search("김철수가", scope="raw", lexical_only=True)

        self.assertEqual([(c.path, c.source) for c in result.candidates], [(target, "lexical_scan")])

    def test_baseline_particle_keeps_a_filename_anchor_inside_the_scan_budget(self):
        for i in range(400):
            self.write(f"raw/outlook/inbox/{i:03d}.md", "# 기타\n일반 안내")
        target = "raw/outlook/inbox/김철수.md"
        self.write(target, "# 행사 공지\n일반 안내")

        result = self.engine.search("김철수가", scope="raw", lexical_only=True)

        self.assertTrue(result.metadata["scanLimited"])
        self.assertEqual(result.metadata["scanCount"], 400)
        self.assertEqual([(c.path, c.source) for c in result.candidates], [(target, "lexical_scan")])

    def test_baseline_focused_read_finds_the_particle_match_deep_in_a_mail(self):
        target = "raw/outlook/inbox/mail.md"
        evidence = "김철수는 워크숍을 준비합니다."
        self.write(target, "# 받은 메일\n" + "일반 배경.\n\n" * 1500 + evidence)
        requests = []
        graph = WikiChatGraph(self.engine, CallableLLMClient(lambda request: requests.append(request) or "확인 [S1]"))
        scope = {"general": False, "email": True, "wiki": False, "raw": True}

        state = list(graph.run_stream(query="김철수가", conversation_id="test", source_scope=scope))[-1][1]

        self.assertEqual(state.candidate_paths, [target])
        request, = requests
        self.assertIn(evidence, request.messages[-1].content)

    def test_chat_source_scope_keeps_indexed_candidates_and_reads_in_the_selected_cell(self):
        paths = {
            ("general", "wiki"): "wiki/concepts/note.md",
            ("email", "wiki"): "wiki/outlook/inbox/mail.md",
            ("general", "raw"): "raw/general/note.md",
            ("email", "raw"): "raw/outlook/inbox/mail.md",
        }
        for relative in [*paths.values(), "wiki/_meta/index.md"]:
            self.write(relative, "# 행사 공지\n워크숍에서 토론합니다.")
        self.build_raw_index()
        self.build_wiki_index()
        # The bootstrap wiki index includes canonical page directories only.
        extra_wiki_path = paths["email", "wiki"]
        StudioIndex(self.root).ensure({extra_wiki_path: self.root / extra_wiki_path})
        graph = WikiChatGraph(self.engine, CallableLLMClient(lambda _: "행사 공지 [S1]"))

        for (domain, layer), path in paths.items():
            with self.subTest(domain=domain, layer=layer):
                scope = {key: key in (domain, layer) for key in ("general", "email", "wiki", "raw")}
                state = list(graph.run_stream(query="워크숍은", conversation_id="test", source_scope=scope))[-1][1]

                self.assertEqual(state.candidate_paths, [path])
                self.assertEqual([receipt["path"] for receipt in state.read_receipts], [path])
                self.assertEqual(state.retrieval_usage["sourceScope"], scope)
                index = "studio_fts" if path == extra_wiki_path else f"vault_{layer}_fts"
                self.assertIn(index, state.retrieval_usage["candidateSources"][path])
