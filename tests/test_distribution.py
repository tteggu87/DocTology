from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MANAGER = ROOT / "scripts" / "manage_skills.py"
SKILLS = {"llm-wiki-bootstrap", "llm-wiki-loop", "repo-docs-intelligence-bootstrap"}


class DistributionTests(unittest.TestCase):
    def run_manager(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(MANAGER), *args], cwd=ROOT, text=True,
            encoding="utf-8", errors="replace",
            capture_output=True, check=False,
        )

    def test_check_accepts_exact_public_inventory(self) -> None:
        result = self.run_manager("check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            {path.name for path in (ROOT / ".agents" / "skills").iterdir() if path.is_dir()},
            SKILLS | {"llm-wiki-query"},
        )

    def test_repo_docs_guidance_stays_within_line_limits(self) -> None:
        skill_root = ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap"
        for relative, limit in (("assets/AGENTS.template.md", 70), ("SKILL.md", 255)):
            with self.subTest(relative=relative):
                lines = (skill_root / relative).read_text(encoding="utf-8").splitlines()
                self.assertLessEqual(len(lines), limit)

    def test_install_is_complete_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "skills 한글"
            bootstrap = target / "llm-wiki-bootstrap"
            removed = (
                bootstrap / "scripts" / "refresh_duckdb_analytics.py",
                bootstrap / "scripts" / "verify_three_layer_drift.py",
                bootstrap / "results.tsv",
            )
            for stale in removed:
                stale.parent.mkdir(parents=True, exist_ok=True)
                stale.write_text("previous installation", encoding="utf-8")
            first = self.run_manager("install", "--target", str(target))
            second = self.run_manager("install", "--target", str(target))
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn(str(target.resolve()), first.stdout)
            self.assertEqual({path.name for path in target.iterdir()}, SKILLS)
            self.assertEqual(second.stdout.count("CURRENT "), len(SKILLS))
            for stale in removed:
                self.assertFalse(stale.exists(), stale)
            bootstrap_text = (bootstrap / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('"<SKILL_DIR>/scripts/bootstrap_llm_wiki.py"', bootstrap_text)
            self.assertNotIn("~/.codex/skills/llm-wiki-bootstrap", bootstrap_text)

            repo_docs = "repo-docs-intelligence-bootstrap"
            for name in ("workflow-guide.md", "retrieval-and-templates.md"):
                relative = Path(repo_docs) / "references" / name
                self.assertEqual(
                    (target / relative).read_bytes(),
                    (ROOT / ".agents" / "skills" / relative).read_bytes(),
                )
            installed_repo_docs = (target / repo_docs).resolve()
            self.assertTrue((installed_repo_docs / "scripts" / "bootstrap_repo_docs.py").is_file())
            cli = installed_repo_docs / "scripts" / "repo_docs.py"
            self.assertTrue(cli.is_file())
            self.assertTrue(os.access(cli, os.X_OK))
            self.assertTrue(
                (installed_repo_docs / "assets" / "intelligence" / "harness.template.yaml").is_file()
            )
            self.assertTrue(
                (installed_repo_docs / "assets" / "intelligence" / "lessons.template.yaml").is_file()
            )
            agents_template = Path("assets") / "AGENTS.template.md"
            installed_template = (installed_repo_docs / agents_template).read_text(encoding="utf-8")
            self.assertEqual(
                installed_template,
                (ROOT / ".agents" / "skills" / repo_docs / agents_template).read_text(encoding="utf-8"),
            )
            self.assertLessEqual(len(installed_template.splitlines()), 45)
            self.assertNotIn("<!--", installed_template)
            repo_docs_text = (installed_repo_docs / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('"<SKILL_DIR>/scripts/bootstrap_repo_docs.py"', repo_docs_text)
            self.assertIn('"<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py"', repo_docs_text)
            self.assertIn('"<SKILL_DIR>/scripts/repo_docs.py"', repo_docs_text)
            self.assertNotIn("<repo-docs-intelligence-bootstrap-skill-dir>", repo_docs_text)
            eval_path = installed_repo_docs / "evals" / "evals.json"
            evals = json.loads(eval_path.read_text(encoding="utf-8"))["evals"]
            self.assertGreaterEqual(len(evals), 14)
            self.assertEqual(
                sorted(evaluation["id"] for evaluation in evals), list(range(1, 15))
            )
            for evaluation in evals:
                for file in evaluation["files"]:
                    with self.subTest(eval_id=evaluation["id"], file=file):
                        relative_file = Path(file)
                        self.assertFalse(relative_file.is_absolute())
                        installed_file = (installed_repo_docs / relative_file).resolve()
                        self.assertTrue(installed_file.is_relative_to(installed_repo_docs))
                        self.assertTrue(installed_file.is_file())

            loop = target / "llm-wiki-loop"
            self.assertTrue((loop / "scripts" / "wiki_loop.py").is_file())
            skill_text = (loop / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('"<SKILL_DIR>/scripts/wiki_loop.py"', skill_text)
            self.assertNotIn("python scripts/wiki_loop.py", skill_text)
            self.assertFalse((target / "llm-wiki-query").exists())
            query_skill = ROOT / ".agents" / "skills" / "llm-wiki-query"
            self.assertTrue((query_skill / "scripts" / "wiki_query.py").is_file())
            self.assertTrue((query_skill / "scripts" / "sleek_ranker.py").is_file())
            query_text = (query_skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('"<SKILL_DIR>/scripts/wiki_query.py"', query_text)

    def test_install_rejects_canonical_source_as_target(self) -> None:
        source = ROOT / ".agents" / "skills"
        result = self.run_manager("install", "--target", str(source))
        self.assertEqual(result.returncode, 1)
        self.assertIn("must not be the canonical source tree", result.stdout)

    def test_failed_install_and_restore_preserve_the_backup(self) -> None:
        spec = importlib.util.spec_from_file_location("manage_skills", MANAGER)
        assert spec is not None and spec.loader is not None
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary).resolve() / "skills"
            name = manager.SKILLS[0]
            destination = target / name
            destination.mkdir(parents=True)
            (destination / "SKILL.md").write_text("existing installation", encoding="utf-8")
            prior_backup = target / f".{name}.previous-{os.getpid()}"
            prior_backup.mkdir()
            (prior_backup / "SKILL.md").write_text("prior backup", encoding="utf-8")

            original_replace = manager.atomic_replace

            def fail_publish_and_restore(source: Path, dest: Path) -> None:
                if dest == destination:
                    raise PermissionError("simulated sharing violation")
                original_replace(source, dest)

            output = io.StringIO()
            with (
                redirect_stdout(output),
                patch.object(manager, "atomic_replace", side_effect=fail_publish_and_restore) as replace,
            ):
                with self.assertRaises(OSError) as failure:
                    manager.install(target, dry_run=False)

            self.assertEqual(replace.call_count, 3)
            self.assertNotIn("SYNCED ", output.getvalue())
            backup, = set(target.iterdir()) - {prior_backup}
            self.assertEqual((backup / "SKILL.md").read_text(encoding="utf-8"), "existing installation")
            self.assertEqual((prior_backup / "SKILL.md").read_text(encoding="utf-8"), "prior backup")
            self.assertIn(str(backup), str(failure.exception))

    def test_atomic_replace_retries_windows_locks(self) -> None:
        spec = importlib.util.spec_from_file_location("manage_skills", MANAGER)
        assert spec is not None and spec.loader is not None
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        src = Path("pending")
        dst = Path("installed")
        delays = (0.02, 0.04, 0.08, 0.16)
        with (
            patch.object(manager.os, "name", "nt"),
            patch.object(manager.os, "replace") as replace,
            patch.object(manager.time, "sleep") as sleep,
        ):
            replace.side_effect = [PermissionError("sharing violation")] * len(delays) + [None]
            manager.atomic_replace(src, dst)
        self.assertEqual(replace.call_count, 5)
        replace.assert_called_with(src, dst)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], list(delays))

    def test_install_replaces_file_or_symlink_destination(self) -> None:
        for kind in ("file", "symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                target = Path(temporary) / "skills"
                target.mkdir()
                destination = target / "llm-wiki-bootstrap"
                if kind == "file":
                    destination.write_text("stale", encoding="utf-8")
                else:
                    try:
                        destination.symlink_to(target / "missing-skill")
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            self.skipTest("symlink privilege unavailable on Windows")
                        raise
                result = self.run_manager("install", "--target", str(target))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue((destination / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
