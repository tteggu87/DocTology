from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from textwrap import dedent


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = (
    ROOT
    / ".agents"
    / "skills"
    / "llm-wiki-bootstrap"
    / "scripts"
    / "bootstrap_llm_wiki.py"
)
LOOP_SKILL_PATH = ROOT / ".agents" / "skills" / "llm-wiki-loop" / "SKILL.md"


def load_bootstrap():
    spec = importlib.util.spec_from_file_location(
        "bootstrap_for_sqlite_index_test", BOOTSTRAP_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class WikiSqliteIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bootstrap = load_bootstrap()

    def scaffold(self, root: Path, profile: str = "wiki-only") -> None:
        self.bootstrap.scaffold(root, force=False, profile=profile)

    def rebuild(self, root: Path, threshold: int | None = None) -> Path:
        command = [
            sys.executable,
            str(root / "scripts" / "reindex_sqlite_operational.py"),
            "--repo-root",
            str(root),
        ]
        if threshold is not None:
            command.extend(["--chunk-threshold", str(threshold)])
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rebuilt derived SQLite index", result.stdout)
        return root / "state" / "wiki_index.sqlite"

    def test_wiki_only_sqlite_choice_controls_retrieval_files(self) -> None:
        for sqlite_enabled in (True, False):
            with (
                self.subTest(sqlite_enabled=sqlite_enabled),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp) / "vault"
                self.bootstrap.scaffold(
                    root,
                    force=False,
                    sqlite_enabled=sqlite_enabled,
                )
                self.assertFalse((root / "warehouse" / "jsonl").exists())
                self.assertFalse((root / "intelligence").exists())
                agents = (root / "AGENTS.md").read_text(encoding="utf-8")
                readme = (root / "README.md").read_text(encoding="utf-8")
                self.assertIn("Markdown", agents)
                self.assertIn("Certified Source Ingest", agents)
                self.assertIn("llm-wiki-loop", agents)
                for name in (
                    "wiki_workflow.py",
                    "wiki_batch.py",
                    "pipeline_check.py",
                ):
                    self.assertFalse((root / "scripts" / name).exists())
                self.assertFalse(
                    (root / "templates" / "coverage_receipt_template.md").exists()
                )
                self.assertFalse(
                    (root / "wiki" / "_meta" / "representative_questions.json").exists()
                )
                if not sqlite_enabled:
                    self.assertFalse(
                        (root / "scripts" / "reindex_sqlite_operational.py").exists()
                    )
                    self.assertFalse((root / "scripts" / "wiki_retrieval.py").exists())
                    self.assertFalse((root / "scripts" / "raw_retrieval.py").exists())
                    self.assertFalse(
                        (
                            root
                            / "templates"
                            / "llm-wiki-three-layer"
                            / "sqlite_operational.schema.sql"
                        ).exists()
                    )
                    self.assertIn("without the optional SQLite", readme)
                    self.assertIn("not_enabled", agents)
                    self.assertIn("not_enabled", readme)
                    continue
                self.assertTrue(
                    (root / "scripts" / "reindex_sqlite_operational.py").is_file()
                )
                self.assertTrue((root / "scripts" / "wiki_retrieval.py").is_file())
                self.assertTrue((root / "scripts" / "raw_retrieval.py").is_file())
                self.assertTrue(
                    (
                        root
                        / "templates"
                        / "llm-wiki-three-layer"
                        / "sqlite_operational.schema.sql"
                    ).is_file()
                )
                ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
                self.assertIn("state/*.sqlite", ignored)
                self.assertIn("state/retrieval_config.json", ignored)
                for document in (agents, readme):
                    self.assertIn("Markdown", document)
                    self.assertIn("64 KiB", document)
                    self.assertIn("ONNX", document)
                    self.assertIn("RRF", document)
                    self.assertIn("--mode both", document)
                    self.assertIn("--mode auto --raw-fallback", document)
                    self.assertIn("configure --model-path", document)
                    self.assertIn("same-size", document.lower())
                    self.assertIn("doctor", document.lower())
                    self.assertIn("refresh", document.lower())
                    self.assertIn("zero API tokens", document)
                    self.assertIn("wiki_complete", document)
                    self.assertIn("retrieval_ready", document)
                    self.assertIn("raw-fallback", document)
                    self.assertIn("separate", document.lower())
                self.assertIn("no `warehouse/jsonl/`", agents)

    def test_retrieval_helpers_resolve_the_selected_vault_and_its_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            first, second = folder / "first", folder / "second"
            for vault in (first, second):
                self.scaffold(vault)
                (vault / "wiki" / "concepts" / "marker.md").write_text(
                    f"# {vault.name} marker\n", encoding="utf-8"
                )
            scripts = first / "scripts"
            installed = folder / "installed-skills"
            subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "manage_skills.py"),
                    "install", "--target", str(installed),
                ],
                check=True,
                capture_output=True,
            )
            installed_scripts = installed / "llm-wiki-bootstrap" / "scripts"
            for name in ("reindex_sqlite_operational.py", "wiki_retrieval.py"):
                self.assertEqual(
                    (scripts / name).read_bytes(), (installed_scripts / name).read_bytes()
                )

            def run(script_dir, *args, cwd=folder):
                result = subprocess.run(
                    [sys.executable, str(script_dir / "wiki_retrieval.py"), *args],
                    cwd=cwd, check=True, capture_output=True, text=True,
                )
                return json.loads(result.stdout)

            (scripts / "bootstrap_llm_wiki.py").touch()
            own = run(scripts, "rebuild", cwd=second)
            self.assertEqual(
                Path(own["index"]), (first / "state" / "wiki_index.sqlite").resolve()
            )

            template = Path("templates/llm-wiki-three-layer/sqlite_operational.schema.sql")
            schema = second / template
            with schema.open("a", encoding="utf-8") as handle:
                handle.write("\n-- Unique to the explicitly selected vault.\n")
            subprocess.run(
                [
                    sys.executable, str(scripts / "reindex_sqlite_operational.py"),
                    "--repo-root", str(second),
                ],
                cwd=folder, check=True, capture_output=True,
            )
            for script_dir in (scripts, second / "scripts", BOOTSTRAP_PATH.parent, installed_scripts):
                with self.subTest(script_dir=script_dir):
                    target = ("--repo-root", str(second))
                    for command in ("status", "doctor"):
                        self.assertEqual(
                            run(script_dir, *target, command)["state"], "ready"
                        )
                    rows = run(script_dir, *target, "search", "marker")["results"]
                    self.assertEqual([row["title"] for row in rows], ["second marker"])
            for script_dir in (BOOTSTRAP_PATH.parent, installed_scripts):
                result = run(script_dir, "status", cwd=second / "wiki" / "concepts")
                self.assertEqual(
                    Path(result["index"]), (second / "state" / "wiki_index.sqlite").resolve()
                )
            missing = subprocess.run(
                [sys.executable, str(installed_scripts / "wiki_retrieval.py"), "rebuild"],
                cwd=folder, capture_output=True, text=True,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertIn(str((folder / template).resolve()), missing.stderr)
            self.assertFalse((installed / "llm-wiki-bootstrap" / "state").exists())

    def test_generated_and_loop_guidance_keep_structure_navigation_optional(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.bootstrap.scaffold(root, force=False, sqlite_enabled=True)
            agents = (root / "AGENTS.md").read_text(encoding="utf-8")
            readme = (root / "README.md").read_text(encoding="utf-8")

        for document in (agents, readme):
            normalized = " ".join(document.split())
            self.assertIn("tree <raw-path>", normalized)
            self.assertIn("ancestors <node-id>", normalized)
            self.assertIn("subtree <node-id>", normalized)
            self.assertIn("optional planning", normalized)
            self.assertIn("canonical Markdown before synthesis", normalized)
            self.assertIn("state: stale", normalized)
            self.assertIn("never rebuild", normalized)
            self.assertIn("rebuild --exact", normalized)
            self.assertIn("reading Markdown directly", normalized)

        loop_skill = LOOP_SKILL_PATH.read_text(encoding="utf-8")
        normalized_loop = " ".join(loop_skill.split())
        self.assertIn("only when they help plan", normalized_loop)
        self.assertIn("Reopen canonical Markdown before any synthesis", normalized_loop)
        self.assertIn("SQLite is off, unavailable, or stale", normalized_loop)
        self.assertIn("fall back to direct Markdown reading", normalized_loop)
        self.assertIn("do not create a tree coverage ledger", normalized_loop)
        self.assertIn("existing heading/bounded-chunk inventory", normalized_loop)

    def test_force_switch_from_sqlite_on_to_off_removes_managed_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.bootstrap.scaffold(root, force=False, sqlite_enabled=True)
            database = self.rebuild(root)
            self.assertTrue(database.exists())
            protected = (
                "AGENTS.md",
                "README.md",
                "templates/source_page_template.md",
                "wiki/_meta/dashboard.md",
                "wiki/_meta/index.md",
                "wiki/_meta/log.md",
                "raw/inbox/source.md",
                "wiki/concepts/concept.md",
                "state/retrieval_config.json",
            )
            config = root / protected[-1]
            for name in protected[:-1]:
                path = root / name
                with path.open("ab") as stream:
                    stream.write(b"\nRetained operational history.\n")
            config.write_text('{"query_prefix": "keep "}', encoding="utf-8")
            original = {name: (root / name).read_bytes() for name in protected}
            (root / ".gitignore").write_bytes(b"# keep this\r\nmy.local")
            lock = root / "state/retrieval.lock"
            inode = lock.stat().st_ino
            legacy = root / "state/retrieval_config_lock.sqlite"
            legacy.write_bytes(b"malformed retired lock")

            for mode in ("off", "on"):
                subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PATH), str(root), "--force", "--sqlite", mode],
                    check=True, capture_output=True,
                )
                self.assertFalse(database.exists())
                self.assertFalse(legacy.exists())
                self.assertEqual(lock.stat().st_ino, inode)
                for helper in self.bootstrap.RETRIEVAL_HELPERS:
                    self.assertEqual((root / "scripts" / helper).exists(), mode == "on")
                schema = root / "templates/llm-wiki-three-layer/sqlite_operational.schema.sql"
                self.assertEqual(schema.exists(), mode == "on")
                self.assertEqual(
                    {name: (root / name).read_bytes() for name in protected}, original
                )
                self.assertEqual(
                    (root / ".gitignore").read_bytes(),
                    b"# keep this\r\nmy.local\nstate/*.sqlite\n"
                    b"state/retrieval_config.json\nstate/retrieval.lock\n",
                )

    def test_sqlite_off_bootstrap_works_without_sqlite_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            subprocess.run(
                [sys.executable, "-c",
                 "import runpy, sys; sys.modules['sqlite3'] = None; "
                 "script = sys.argv.pop(1); runpy.run_path(script, run_name='__main__')",
                 str(BOOTSTRAP_PATH), str(root), "--sqlite", "off"],
                check=True, capture_output=True,
            )
            self.assertTrue((root / "AGENTS.md").is_file())
            self.assertFalse((root / "scripts" / "vault_config_lock.py").exists())

    def test_configure_rejects_non_vault_before_creating_state(self) -> None:
        script = BOOTSTRAP_PATH.with_name("wiki_retrieval.py")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ordinary = folder / "ordinary"
            ordinary.mkdir()
            (ordinary / "AGENTS.md").write_text("# Project instructions", encoding="utf-8")
            missing = folder / "typo"
            for root in (ordinary, missing):
                result = subprocess.run(
                    [sys.executable, str(script), "--repo-root", str(root),
                     "configure", "--model-path", "model.onnx"],
                    capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("SQLite-enabled wiki vault", result.stderr)
                self.assertFalse((root / "state").exists())
            self.assertFalse(missing.exists())

    def test_force_off_serializes_retrieval_even_if_agents_file_is_replaced(self) -> None:
        writers = (
            ("wiki_retrieval", "write_onnx_config", ["configure", "--query-prefix", "retained: "]),
            ("reindex_sqlite_operational", "rebuild_locked", []),
            ("raw_retrieval", "_rebuild", ["rebuild"]),
        )
        for module, function, arguments in writers:
            with self.subTest(writer=module), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                vault = folder / "vault"
                self.scaffold(vault)
                source = BOOTSTRAP_PATH.parent
                generated = vault / "scripts"
                (vault / "raw/inbox/source.md").write_text("# Source", encoding="utf-8")

                def wait_for_marker(proc, marker):
                    deadline = time.monotonic() + 10
                    while not marker.exists():
                        if proc.poll() is not None:
                            self.fail(f"{marker.name} exited early: {proc.communicate()}")
                        if time.monotonic() >= deadline:
                            self.fail(f"{marker.name} did not reach its lock boundary")
                        time.sleep(0.01)

                def launch(body, script_dir, args, event):
                    marker = folder / event
                    setup = dedent(f"""
                        import sys
                        from contextlib import contextmanager
                        from pathlib import Path
                        sys.path.insert(0, {str(script_dir)!r})
                        marker = Path({str(marker)!r})
                    """)
                    proc = subprocess.Popen(
                        [sys.executable, "-c", setup + dedent(body), *args],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True,
                    )

                    def cleanup():
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate()

                    self.addCleanup(cleanup)
                    wait_for_marker(proc, marker)
                    return proc

                root_args = ["--repo-root", str(vault)]
                writer = launch(f"""
                    import {module} as cli
                    write = cli.{function}
                    def paused(*args, **kwargs):
                        marker.touch()
                        sys.stdin.readline()
                        return write(*args, **kwargs)
                    cli.{function} = paused
                    raise SystemExit(cli.main())
                    """, generated, [*root_args, *arguments], "writing")
                transition = launch("""
                    import bootstrap_llm_wiki as cli
                    run_path = cli.runpy.run_path
                    def traced(*args, **kwargs):
                        gate = run_path(*args, **kwargs)
                        acquire = gate['retrieval_lock']
                        @contextmanager
                        def marked(root):
                            marker.touch()
                            with acquire(root):
                                yield
                        gate['retrieval_lock'] = marked
                        return gate
                    cli.runpy.run_path = traced
                    sync = cli._sync_retrieval
                    def paused(*args, **kwargs):
                        marker.with_name('switching').touch()
                        sys.stdin.readline()
                        return sync(*args, **kwargs)
                    cli._sync_retrieval = paused
                    raise SystemExit(cli.main())
                    """, source, [str(vault), "--force", "--sqlite", "off"], "waiting")
                with self.assertRaises(subprocess.TimeoutExpired):
                    transition.wait(timeout=0.2)
                self.assertFalse((folder / "switching").exists())
                writer_out = writer.communicate(input="finish\n", timeout=10)
                self.assertEqual(writer.returncode, 0, writer_out)
                wait_for_marker(transition, folder / "switching")

                agents = vault / "AGENTS.md"
                replacement = vault / ".AGENTS.new"
                replacement.write_bytes(agents.read_bytes())
                replacement.replace(agents)

                late = launch("""
                    import wiki_retrieval as cli
                    admit = cli.indexer.sqlite_write_lock
                    def traced(*args, **kwargs):
                        marker.touch()
                        return admit(*args, **kwargs)
                    cli.indexer.sqlite_write_lock = traced
                    raise SystemExit(cli.main())
                    """, source, [*root_args, "configure", "--query-prefix", "late"], "late")
                with self.assertRaises(subprocess.TimeoutExpired):
                    late.wait(timeout=0.2)
                transitioned = transition.communicate(input="finish\n", timeout=10)
                self.assertEqual(transition.returncode, 0, transitioned)
                _, late_err = late.communicate(timeout=10)
                self.assertEqual(late.returncode, 2, late_err)
                self.assertIn("SQLite-enabled wiki vault", late_err)
                self.assertFalse((vault / "state/retrieval_config_lock.sqlite").exists())
                self.assertFalse((generated / "vault_config_lock.py").exists())
                self.assertFalse((vault / "state/wiki_index.sqlite").exists())
                self.assertFalse((vault / "state/raw_index.sqlite").exists())

                after_off = subprocess.run(
                    [sys.executable, str(source / "raw_retrieval.py"), *root_args, "rebuild"],
                    capture_output=True, text=True,
                )
                self.assertEqual(after_off.returncode, 2, after_off.stderr)
                self.assertFalse((vault / "state/raw_index.sqlite").exists())

                if module == "wiki_retrieval":
                    config = (vault / "state/retrieval_config.json").read_text(encoding="utf-8")
                    self.assertEqual(json.loads(config), {"query_prefix": "retained: "})

    def test_standalone_raw_index_can_rebuild_without_a_wiki_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            (root / "raw/note.md").write_text("# Field note", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PATH.with_name("raw_retrieval.py")),
                 "--repo-root", str(root), "--database", str(root / "derived.sqlite"), "rebuild"],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(result.stdout)["documents"], 1)
            self.assertTrue((root / "derived.sqlite").is_file())
            self.assertFalse((root / "state/retrieval.lock").exists())

    def test_small_page_stays_one_chunk_and_records_metadata_fts_links_sources_tags(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            (root / "wiki" / "sources" / "source-one.md").write_text(
                "# Source One\n", encoding="utf-8"
            )
            (root / "wiki" / "concepts" / "target.md").write_text(
                "# Target\n", encoding="utf-8"
            )
            (root / "wiki" / "concepts" / "small.md").write_text(
                '---\ntitle: Small\ntags:\n  - retrieval\nsources:\n  - "[[source-one]]"\n---\n# Small\nNeedle text [[target]] and [[missing-page]].\n',
                encoding="utf-8",
            )
            db_path = self.rebuild(root)
            with sqlite3.connect(db_path) as db:
                document_id = db.execute(
                    "SELECT id FROM documents WHERE path = 'wiki/concepts/small.md'"
                ).fetchone()[0]
                chunk = db.execute(
                    "SELECT line_start, byte_start, byte_end, content_hash FROM chunks WHERE document_id = ?",
                    (document_id,),
                ).fetchall()
                self.assertEqual(len(chunk), 1)
                self.assertEqual(chunk[0][0:2], (1, 0))
                self.assertGreater(chunk[0][2], 0)
                self.assertEqual(len(chunk[0][3]), 64)
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM chunk_fts WHERE chunk_fts MATCH 'Needle'"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    dict(db.execute("SELECT key, value FROM index_metadata"))[
                        "truth_source"
                    ],
                    "markdown",
                )
                small_page_id = db.execute(
                    "SELECT id FROM pages WHERE path = 'wiki/concepts/small.md'"
                ).fetchone()[0]
                self.assertEqual(
                    set(
                        db.execute(
                            "SELECT status FROM page_links WHERE from_page_id = ?",
                            (small_page_id,),
                        )
                    ),
                    {("resolved",), ("unresolved",)},
                )
                self.assertEqual(
                    db.execute(
                        "SELECT tag FROM tags WHERE page_id = ?", (small_page_id,)
                    ).fetchone()[0],
                    "retrieval",
                )
                self.assertEqual(
                    db.execute(
                        "SELECT source_id FROM page_sources WHERE page_id = ?",
                        (small_page_id,),
                    ).fetchone()[0],
                    "source-one",
                )
            self.rebuild(root)

    def test_large_heading_page_splits_with_heading_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            content = (
                "# Large\n" + ("alpha " * 7000) + "\n## Details\n" + ("beta " * 7000)
            )
            self.assertGreater(len(content.encode("utf-8")), 65536)
            (root / "wiki" / "concepts" / "large.md").write_text(
                content, encoding="utf-8"
            )
            db_path = self.rebuild(root)
            with sqlite3.connect(db_path) as db:
                rows = db.execute(
                    "SELECT heading_path, byte_start, byte_end FROM chunks ORDER BY chunk_index"
                ).fetchall()
                self.assertGreater(len(rows), 1)
                self.assertTrue(
                    any(heading == "Large > Details" for heading, _, _ in rows)
                )
                self.assertTrue(all(end - start <= 65536 for _, start, end in rows))

    def test_peer_headings_do_not_inherit_the_previous_peer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            (root / "wiki" / "concepts" / "peers.md").write_text(
                "# First\n" + ("alpha " * 80) + "\n# Second\n" + ("beta " * 80),
                encoding="utf-8",
            )
            db_path = self.rebuild(root, threshold=120)
            with sqlite3.connect(db_path) as db:
                headings = {
                    row[0]
                    for row in db.execute(
                        "SELECT heading_path FROM chunks WHERE heading_path != ''"
                    )
                }
            self.assertIn("First", headings)
            self.assertIn("Second", headings)
            self.assertNotIn("First > Second", headings)

    def test_headingless_oversized_page_uses_paragraph_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            content = ("first paragraph " * 20) + "\n\n" + ("second paragraph " * 20)
            (root / "wiki" / "concepts" / "headingless.md").write_text(
                content, encoding="utf-8"
            )
            db_path = self.rebuild(root, threshold=300)
            with sqlite3.connect(db_path) as db:
                rows = db.execute(
                    "SELECT heading_path, byte_start, byte_end, content FROM chunks ORDER BY chunk_index"
                ).fetchall()
                self.assertGreater(len(rows), 1)
                self.assertTrue(all(heading == "" for heading, *_ in rows))
                self.assertTrue(all(end - start <= 300 for _, start, end, _ in rows))
                self.assertEqual("".join(row[3] for row in rows), content)

    def test_fallback_page_ids_include_normalized_wiki_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            (root / "wiki" / "concepts" / "shared.md").write_text(
                "# Concept Shared\n", encoding="utf-8"
            )
            (root / "wiki" / "entities" / "shared.md").write_text(
                "# Entity Shared\n", encoding="utf-8"
            )
            db_path = self.rebuild(root)
            with sqlite3.connect(db_path) as db:
                rows = db.execute(
                    "SELECT id, path FROM pages WHERE path LIKE '%/shared.md' ORDER BY path"
                ).fetchall()
            self.assertEqual(
                [row[1] for row in rows],
                ["wiki/concepts/shared.md", "wiki/entities/shared.md"],
            )
            self.assertEqual(len({row[0] for row in rows}), 2)
            self.assertTrue(all(row[0].startswith("page-") for row in rows))

    def test_fallback_page_ids_do_not_collapse_distinct_unicode_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            self.scaffold(root)
            for name in ("한글", "한국", "A", "Ａ"):
                (root / "wiki" / "concepts" / f"{name}.md").write_text(
                    f"# {name}\n", encoding="utf-8"
                )
            db_path = self.rebuild(root)
            with sqlite3.connect(db_path) as db:
                rows = db.execute(
                    "SELECT id FROM pages WHERE path IN (?, ?, ?, ?)",
                    (
                        "wiki/concepts/한글.md",
                        "wiki/concepts/한국.md",
                        "wiki/concepts/A.md",
                        "wiki/concepts/Ａ.md",
                    ),
                ).fetchall()
            self.assertEqual(len(rows), 4)
            self.assertEqual(len({row[0] for row in rows}), 4)

    def test_headingless_split_uses_precomputed_utf8_offsets(self) -> None:
        source = (
            ROOT
            / ".agents"
            / "skills"
            / "llm-wiki-bootstrap"
            / "scripts"
            / "reindex_sqlite_operational.py"
        ).read_text(encoding="utf-8")
        self.assertIn("byte_offsets", source)
        self.assertNotIn('text[:offset].encode("utf-8")', source)
        self.assertNotIn('page.text.count("\\n", 0,', source)


if __name__ == "__main__":
    unittest.main()
