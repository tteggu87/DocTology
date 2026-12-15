from __future__ import annotations

import json
import os
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap"
BOOTSTRAP = SKILL / "scripts" / "bootstrap_repo_docs.py"
VALIDATOR = SKILL / "scripts" / "validate_repo_docs_intelligence.py"
FULL_ONLY_DOCS = {
    "docs/ARCHITECTURE.md",
    "docs/LAYERS.md",
    "docs/ROADMAP.md",
    "docs/SKILLS_INTEGRATION.md",
}
ROLE_INDEXES = {
    "docs/adr/README.md",
    "docs/archive/README.md",
    "docs/evidence/README.md",
    "docs/plans/README.md",
    "docs/reviews/README.md",
    "wiki/decisions/README.md",
}
RETRIEVAL_FILES = {
    "scripts/repo_docs_query.ps1",
    "scripts/repo_docs_query.sh",
    "scripts/repo_docs_retrieval.py",
    "scripts/repo_docs_search.sql",
    "scripts/repo_docs_traverse.sql",
}
WIKI_MARKERS = {
    "wiki/analyses/.gitkeep",
    "wiki/concepts/.gitkeep",
    "wiki/projects/.gitkeep",
    "wiki/sources/.gitkeep",
}
MANIFESTS = {
    "intelligence/glossary.yaml": "terms",
    "intelligence/manifests/actions.yaml": "actions",
    "intelligence/manifests/datasets.yaml": "datasets",
    "intelligence/manifests/entities.yaml": "entities",
    "intelligence/registry/capabilities.yaml": "capabilities",
}
MINIMAL_FILES = ROLE_INDEXES | WIKI_MARKERS | {
    "AGENTS.md",
    "docs/CURRENT_STATE.md",
    "docs/IMPACT_SUMMARY.md",
    "docs/README.md",
    "docs/repo-map/DATA_FLOW.md",
    "docs/repo-map/ENTRYPOINTS.md",
    "docs/repo-map/MODULES.md",
    "docs/repo-map/README.md",
    "docs/repo-map/SYMBOL_GRAPH.md",
    "wiki/_meta/index.md",
    "wiki/_meta/log.md",
}


class BootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="Repo Docs 한글 ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_cli(self, script: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-S", str(script), "--repo-root", str(self.root), *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )

    def checked_output(self, result: subprocess.CompletedProcess[str]) -> dict:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def snapshot(self) -> dict[str, bytes | None]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in self.root.rglob("*")
        }

    def write(self, path: str, content: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_full_bootstrap_validates_and_derived_retrieval_is_usable(self) -> None:
        utc_dates = {datetime.now(timezone.utc).date().isoformat()}
        report = self.checked_output(self.run_cli(BOOTSTRAP))
        utc_dates.add(datetime.now(timezone.utc).date().isoformat())
        expected = MINIMAL_FILES | FULL_ONLY_DOCS | RETRIEVAL_FILES | MANIFESTS.keys()
        self.assertEqual(set(report["created"]), expected)
        self.assertEqual({path for path, body in self.snapshot().items() if body is not None}, expected)
        self.assertEqual(report["post_validation"]["summary"]["errors"], 0)
        self.assertEqual(report["post_validation"]["errors"], [])
        self.assertEqual(report["skipped_existing"], [])
        self.assertNotIn("agents_workflow_snippet", report)

        agents = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(agents.splitlines()), 45)
        self.assertNotIn("<!--", agents)

        for path, collection in MANIFESTS.items():
            text = (self.root / path).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("metadata:\n"))
            self.assertIn("  purpose:", text)
            self.assertIn(f"\n{collection}: []\n", text)
        self.assertTrue(any(
            f"last_updated: {today}" in (self.root / "docs/README.md").read_text(encoding="utf-8")
            for today in utc_dates
        ))
        for file in RETRIEVAL_FILES:
            expected_contents = (SKILL / file).read_bytes()
            if file.endswith(".sh"):
                expected_contents = expected_contents.replace(b"\r\n", b"\n")
            self.assertEqual((self.root / file).read_bytes(), expected_contents)
        self.assertFalse((self.root / "state").exists())

        validation = self.checked_output(self.run_cli(VALIDATOR, "--format", "json"))
        self.assertEqual(validation["summary"]["errors"], 0)
        retrieval = self.root / "scripts/repo_docs_retrieval.py"
        rebuild = self.checked_output(self.run_cli(retrieval, "rebuild"))
        self.assertEqual(rebuild["state"], "ready")
        doctor = self.checked_output(self.run_cli(retrieval, "doctor"))
        self.assertEqual(doctor["state"], "ready")
        self.assertEqual(doctor["freshness"], "content")

    def test_bootstrap_normalizes_crlf_shell_wrapper_to_lf(self) -> None:
        with tempfile.TemporaryDirectory(prefix="repo-docs-skill-") as temporary:
            skill = Path(temporary) / "한글 스킬"
            shutil.copytree(SKILL, skill)
            wrapper = Path("scripts/repo_docs_query.sh")
            expected = (skill / wrapper).read_bytes().replace(b"\r\n", b"\n")
            (skill / wrapper).write_bytes(expected.replace(b"\n", b"\r\n"))
            report = self.checked_output(self.run_cli(skill / BOOTSTRAP.relative_to(SKILL)))
        self.assertIn(wrapper.as_posix(), report["created"])
        self.assertEqual(report["repo_root"], str(self.root.resolve()))
        self.assertEqual((self.root / wrapper).read_bytes(), expected)

    def test_minimal_profile_defaults_to_no_intelligence(self) -> None:
        report = self.checked_output(self.run_cli(BOOTSTRAP, "--profile", "minimal"))
        self.assertEqual(set(report["created"]), MINIMAL_FILES | RETRIEVAL_FILES)
        self.assertEqual(report["intelligence"], "off")
        self.assertEqual(report["post_validation"]["summary"]["errors"], 0)
        self.assertFalse((self.root / "intelligence").exists())
        self.assertIn("../../docs/repo-map/README.md", (self.root / "wiki/_meta/index.md").read_text(encoding="utf-8"))
        for file in FULL_ONLY_DOCS:
            self.assertFalse((self.root / file).exists())

    def test_full_profile_with_retrieval_and_intelligence_disabled(self) -> None:
        report = self.checked_output(self.run_cli(BOOTSTRAP, "--retrieval", "off", "--intelligence", "off"))
        self.assertEqual(set(report["created"]), MINIMAL_FILES | FULL_ONLY_DOCS)
        self.assertEqual(report["post_validation"]["summary"]["errors"], 0)
        self.assertFalse((self.root / "scripts").exists())
        self.assertFalse((self.root / "intelligence").exists())

    def test_minimal_with_intelligence_enabled_and_validation_skipped(self) -> None:
        report = self.checked_output(self.run_cli(
            BOOTSTRAP, "--profile", "minimal", "--intelligence", "on", "--retrieval", "off", "--skip-validate",
        ))
        self.assertEqual(set(report["created"]), MINIMAL_FILES | MANIFESTS.keys())
        self.assertIsNone(report["post_validation"])

    def test_dry_run_reports_same_file_plan_as_real_run(self) -> None:
        original = self.write("AGENTS.md", "# Existing rules\n")
        before = self.snapshot()
        mtime = original.stat().st_mtime_ns
        args = ("--profile", "minimal", "--retrieval", "off")
        dry_run = self.checked_output(self.run_cli(BOOTSTRAP, *args, "--dry-run"))
        self.assertEqual(dry_run["status"], "planned")
        self.assertEqual(dry_run["planned"], sorted(MINIMAL_FILES - {"AGENTS.md"}))
        self.assertEqual(dry_run["created"], [])
        self.assertEqual(dry_run["skipped_existing"], ["AGENTS.md"])
        self.assertIsNone(dry_run["post_validation"])
        snippet = dry_run["agents_workflow_snippet"]
        self.assertEqual(len(snippet.splitlines()), 3)
        self.assertTrue(snippet.startswith("## Workflow (Repo Docs CLI)\n"))
        template_lines = (SKILL / "assets" / "AGENTS.template.md").read_text(encoding="utf-8").splitlines()
        heading = template_lines.index("### Workflow (Repo Docs CLI)")
        self.assertEqual(snippet.splitlines(), [template_lines[heading][1:], *template_lines[heading + 2:heading + 4]])
        self.assertIn('python3 -S "<SKILL_DIR>/scripts/repo_docs.py"', snippet)
        for command in ("orient", "impact", "verify --impacted", "gate --finalize", "--help"):
            self.assertIn(f"repo_docs.py {command}", snippet)
        self.assertNotIn("<!--", snippet)
        text = self.run_cli(BOOTSTRAP, *args, "--dry-run", "--format", "text")
        self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
        self.assertIn("Would create:", text.stdout)
        self.assertIn("- AGENTS.md", text.stdout)
        self.assertIn(snippet, text.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(original.stat().st_mtime_ns, mtime)

        applied = self.checked_output(self.run_cli(BOOTSTRAP, *args))
        self.assertEqual(applied["created"], dry_run["planned"])
        self.assertEqual(applied["agents_workflow_snippet"], snippet)
        self.assertEqual(original.read_bytes(), before["AGENTS.md"])
        self.assertEqual(original.stat().st_mtime_ns, mtime)

    def test_preserves_existing_files_and_reports_initial_legacy(self) -> None:
        originals = {
            "AGENTS.md": "# Existing rules\n[[memory]]\n",
            "docs/ADR_001.md": "# Legacy decision\n[[other|alias]]\n",
            "docs/OLD_PLAN.md": "# Old plan\n",
            "intelligence/manifests/actions.yaml": "actions: []\n",
            "intelligence/legacy.json": "{}\n",
            "intelligence/NOTES.MD": "# Legacy notes\n[[contract]]\n",
            "scripts/repo_docs_query.sh": "# Existing wrapper\n",
            "wiki/sources/first.md": "# Prior notes\n[[memory#heading]]\n",
        }
        for path, contents in originals.items():
            self.write(path, contents)
        mtimes = {path: (self.root / path).stat().st_mtime_ns for path in originals}

        report = self.checked_output(self.run_cli(BOOTSTRAP, "--skip-validate"))
        self.assertEqual(report["skipped_existing"], [
            "AGENTS.md", "intelligence/manifests/actions.yaml", "scripts/repo_docs_query.sh",
        ])
        self.assertEqual(report["detected_legacy"], {
            "flat_adrs": ["docs/ADR_001.md"],
            "flat_plans": ["docs/OLD_PLAN.md"],
            "intelligence_files": [
                "intelligence/NOTES.MD", "intelligence/legacy.json", "intelligence/manifests/actions.yaml",
            ],
            "wikilinks": 4,
        })
        self.assertFalse((self.root / "wiki/sources/.gitkeep").exists())
        repeated = self.checked_output(self.run_cli(BOOTSTRAP, "--skip-validate"))
        self.assertEqual(repeated["created"], [])
        for path, contents in originals.items():
            with self.subTest(path=path):
                self.assertEqual((self.root / path).read_text(encoding="utf-8"), contents)
                self.assertEqual((self.root / path).stat().st_mtime_ns, mtimes[path])

    def test_post_validation_reports_existing_errors_without_overwriting(self) -> None:
        content = "# Existing docs with missing metadata\n"
        target = self.write("docs/CURRENT_STATE.md", content)
        execution = self.run_cli(BOOTSTRAP, "--retrieval", "off")
        self.assertEqual(execution.returncode, 1, execution.stdout + execution.stderr)
        report = json.loads(execution.stdout)
        self.assertIn("docs/CURRENT_STATE.md", report["skipped_existing"])
        self.assertIn("docs.missing_metadata", [error["code"] for error in report["post_validation"]["errors"]])
        self.assertEqual(target.read_text(encoding="utf-8"), content)

    @unittest.skipUnless(os.name == "posix", "requires POSIX modes")
    def test_copied_entrypoints_are_executable(self) -> None:
        self.assertTrue(BOOTSTRAP.stat().st_mode & stat.S_IXUSR)
        self.checked_output(self.run_cli(BOOTSTRAP, "--skip-validate"))
        for name in ("repo_docs_query.sh", "repo_docs_retrieval.py"):
            self.assertEqual(stat.S_IMODE((self.root / "scripts" / name).stat().st_mode), 0o755)

    @unittest.skipUnless(os.name == "posix", "requires POSIX modes")
    def test_failed_file_creation_can_be_retried(self) -> None:
        create_file = runpy.run_path(str(BOOTSTRAP))["create_file"]
        target = self.root / "new-file"
        with patch("os.fchmod", side_effect=OSError("could not set mode")):
            with self.assertRaisesRegex(OSError, "could not set mode"):
                create_file(target, b"first write", executable=True)
        self.assertFalse(target.exists())
        self.assertTrue(create_file(target, b"retry", executable=True))
        self.assertFalse(create_file(target, b"existing", executable=True))
        self.assertEqual(target.read_bytes(), b"retry")

    @unittest.skipUnless(os.name == "posix", "requires symbolic links")
    def test_outside_directory_and_dangling_file_symlinks_are_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            outside_root = Path(outside)
            (self.root / "docs").symlink_to(outside_root, target_is_directory=True)
            failed = self.run_cli(BOOTSTRAP, "--skip-validate")
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertEqual(list(outside_root.iterdir()), [])
            self.assertFalse((self.root / "AGENTS.md").exists())

            (self.root / "docs").unlink()
            target = self.root / "AGENTS.md"
            absent = outside_root / "never-create"
            target.symlink_to(absent)
            report = self.checked_output(self.run_cli(BOOTSTRAP, "--skip-validate"))
            self.assertIn("AGENTS.md", report["skipped_existing"])
            self.assertTrue(target.is_symlink())
            self.assertFalse(absent.exists())

    def test_invalid_repository_root_is_rejected(self) -> None:
        for root in (SKILL, SKILL / "scripts", self.root / "missing"):
            with self.subTest(root=root):
                result = subprocess.run(
                    [sys.executable, "-S", str(BOOTSTRAP), "--repo-root", str(root), "--dry-run"],
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("--repo-root", result.stderr)


if __name__ == "__main__":
    unittest.main()
