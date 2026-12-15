from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap"
CLI = SKILL / "scripts" / "repo_docs.py"
FIXTURE = SKILL / "evals" / "files" / "fixture_repo_mapping_manifest_with_wiki"
STATUSES = ("ok", "error", "usage_error", "drift_detected", "gate_blocked", "stale_receipt")
COMMANDS = {"orient", "impact", "drift", "gate", "bootstrap", "search", "traverse", "index", "dogfood"}

SPEC = importlib.util.spec_from_file_location("repo_docs_cli_test_module", CLI)
assert SPEC is not None and SPEC.loader is not None
repo_docs = importlib.util.module_from_spec(SPEC)
with mock.patch.object(sys, "dont_write_bytecode", True):
    SPEC.loader.exec_module(repo_docs)


class RepoDocsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="repo-docs-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "repo with spaces 한글"
        self.root.mkdir()

    def run_cli(
        self,
        *args: str,
        code: int = 0,
        root: Path | None = None,
        root_first: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        common = ("--repo-root", str(root or self.root))
        arguments = (*common, *args) if root_first else (*args, *common)
        result = subprocess.run(
            [sys.executable, "-S", str(CLI), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def envelope(
        self,
        result: subprocess.CompletedProcess[str],
        command: str,
        safety: str,
    ) -> dict:
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data["schema_version"], "repo-docs-cli/v1")
        self.assertEqual(data["ok"], result.returncode == 0)
        self.assertEqual(data["status"], STATUSES[result.returncode])
        self.assertEqual(data["exit_code"], result.returncode)
        self.assertEqual(data["command"], command)
        self.assertEqual(data["safety"], safety)
        self.assertEqual(data["repo_root"], str(self.root))
        self.assertIsInstance(data["data"], dict)
        self.assertIsInstance(data["diagnostics"], dict)
        self.assertIsInstance(data["next_actions"], list)
        for action in data["next_actions"]:
            self.assertTrue(action["command"])
            self.assertTrue(action["intent"])
            self.assertIn(action["safety"], {"[R]", "[L]", "[M]"})
        if data["ok"]:
            self.assertNotIn("error", data)
        else:
            self.assertTrue(data["error"]["code"])
            self.assertTrue(data["error"]["message"])
        return data

    def write(self, path: str, body: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        return target

    def snapshot(self) -> dict[str, bytes]:
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, check=True)

    def commit_fixture(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("Git is needed for this fixture")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture")

    def populate_entrypoints(self) -> None:
        self.write("pyproject.toml", '[project.scripts]\npy-tool = "src.feature:run"\n')
        self.write("package.json", '{"bin": {"node-tool": "./bin/node-entry.js"}}\n')
        self.write(
            "Cargo.toml",
            '[[bin]]\nname = "cargo-tool"\npath = "src/runner.rs"\n',
        )
        self.write("src/feature.py", "import legacy_live\n\ndef run():\n    return 0\n")
        self.write("legacy_live.py", "VALUE = 1\n")
        self.write("bin/node-entry.js", "console.log('ready');\n")
        self.write("src/runner.rs", "fn main() {}\n")

    def test_help_works_without_repository_and_common_flags_work_on_either_side(self) -> None:
        missing = self.root / "does not exist"
        help_text = self.run_cli("--help", root=missing).stdout
        for item in (*COMMANDS, "[R]", "[L]", "[M]"):
            self.assertIn(item, help_text)
        self.assertIn("orient -> edit -> impact -> gate --finalize", help_text)
        self.assertIn("[R]", self.run_cli("orient", "--help", root=missing).stdout)

        for args in (("--help-json",), ("orient", "--help-json"), ("--help-json", "orient")):
            with self.subTest(args=args):
                help_data = json.loads(self.run_cli(*args, root=missing, root_first=False).stdout)
                self.assertEqual(help_data["schema_version"], "repo-docs-cli-help/v1")
                encoded = json.dumps(help_data)
                for key in ("safety", "summary", "recipe", "params", "exit_codes", "envelope_schema"):
                    self.assertIn(f'"{key}"', encoded)
                self.assertEqual(help_data["exit_codes"], {status: i for i, status in enumerate(STATUSES)})
                self.assertEqual(help_data["envelope_schema"]["schema_version"], "repo-docs-cli/v1")
                if args == ("--help-json",):
                    for name in COMMANDS:
                        self.assertIn(f'"{name}"', encoded)
                else:
                    self.assertIn("--max-chars", encoded)
                    self.assertIn("[R]", encoded)
        self.assertFalse(missing.exists())

        compact = self.run_cli("orient", "--compact", "--format", "json", root_first=False)
        self.assertEqual(len(compact.stdout.splitlines()), 1)
        self.envelope(compact, "orient", "[R]")
        human = self.run_cli("--format", "text", "orient").stdout
        with self.assertRaises(json.JSONDecodeError):
            json.loads(human)

    def test_usage_error_is_an_envelope_and_redacts_bad_argument_values(self) -> None:
        bad_value = "ghp_fixtureToken1234567890"
        result = self.run_cli("gate", "--gear", bad_value, "--compact", code=2)
        self.envelope(result, "gate", "[L]")
        self.assertNotIn(bad_value, result.stdout)
        self.assertIn("[REDACTED]", result.stdout)
        conflict = self.run_cli("gate", "--finalize", "--verify-finalized", code=2)
        self.envelope(conflict, "gate", "[L]")
        impossible = self.envelope(self.run_cli("orient", "--max-chars", "1", code=2), "orient", "[R]")
        self.assertEqual(impossible["error"]["code"], "max_chars_too_small")

    def test_common_flags_do_not_displace_missing_command_option_values(self) -> None:
        missing = self.envelope(
            self.run_cli("orient", "--task", "--repo-root", ".", "docs", code=2), "orient", "[R]",
        )
        self.assertIn("argument --task: expected one argument", missing["error"]["message"])
        self.envelope(self.run_cli("orient", "--task=--repo-root", root_first=False), "orient", "[R]")

    def test_windows_next_actions_use_cmd_commands(self) -> None:
        agents = self.write("한글 작업/AGENTS.md", "# Agent instructions\n")
        orient_args = argparse.Namespace(log_entries=0, task=None, search_limit=0, paths=None)
        impact_args = argparse.Namespace(changed_files="changed.txt", write_changed_list=None)
        self.write("한글 작업/changed.txt", "src/feature.py\n")
        with mock.patch.object(repo_docs, "os", SimpleNamespace(name="nt")):
            _, _, _, orient_actions = repo_docs.orient(agents.parent, orient_args)
            _, _, _, impact_actions = repo_docs.impact(agents.parent, impact_args)
        self.assertEqual(orient_actions[0]["command"], f'type "{agents}"')
        self.assertEqual(impact_actions[0]["command"], "python -m unittest <focused-tests>")

    def test_emit_text_uses_cp949_safe_separator(self) -> None:
        packet = repo_docs.envelope(
            "orient", "[R]", self.root, "ok",
            next_actions=[repo_docs.action('type "한글 경로"', "문서 읽기", "[R]")],
        )
        output = io.BytesIO()
        with io.TextIOWrapper(output, encoding="cp949", errors="strict") as stream:
            with redirect_stdout(stream):
                repo_docs.emit_text(packet)
            stream.flush()
            self.assertIn('  [R] type "한글 경로" - 문서 읽기', output.getvalue().decode("cp949"))

    def test_atomic_replace_retries_windows_permission_errors(self) -> None:
        source = self.write("replacement.txt", "new\n")
        destination = self.write("locked.txt", "old\n")
        replace = mock.Mock(side_effect=[PermissionError()] * 4 + [None])
        with mock.patch.object(repo_docs, "os", SimpleNamespace(name="nt", replace=replace)):
            with mock.patch.object(repo_docs.time, "sleep") as sleep:
                repo_docs.atomic_replace(source, destination)
        self.assertEqual(replace.call_args_list, [mock.call(source, destination)] * 5)
        self.assertEqual(sleep.call_args_list, [mock.call(delay) for delay in (0.02, 0.04, 0.08, 0.16)])

    def test_orient_compiles_read_only_context_and_respects_output_budget(self) -> None:
        self.populate_entrypoints()
        self.write("AGENTS.md", "# Agent instructions\n")
        self.write(
            "docs/README.md",
            "# Repository portal\n\n## Hand-off\n\n"
            + ("Unmistakable orientation needle and additional context. " * 35)
            + "\n",
        )
        self.write("docs/CURRENT_STATE.md", "# Current state\n")
        self.write("wiki/_meta/index.md", "# Memory\n")
        self.write(
            "wiki/_meta/log.md",
            "# Log\n\n## December changes\n\n- 2026-12-12 — Old event\n\nOld note.\n"
            "\n- 2026-12-14 — Recent event\n\n"
            + ("Recent workflow details. " * 60)
            + "\n",
        )
        self.write(
            "docs/adr/ADR-0001.md",
            "---\ndecision_id: ADR-0001\ndecision_status: accepted\n"
            "implementation_status: verified\ntitle: Live path\n---\n# Live path\n",
        )
        self.write("docs/adr/README.md", "# ADR index\n")
        self.write(
            "docs/plans/PLAN-FOLLOW-UP.md",
            "---\nstatus: paused\nnext_action: Reopen the ownership map\n---\n# Recheck\n",
        )
        self.write("docs/STALE_PLAN.md", "---\nstatus: completed\n---\n# Obsolete\n")
        self.write("intelligence/glossary.yaml", "terms:\n  - name: sample\n")
        self.envelope(self.run_cli("index", "rebuild"), "index", "[L]")
        before = self.snapshot()

        result = self.run_cli(
            "orient", "--task", "orientation needle", "--log-entries", "1", "--search-limit", "1",
            "--paths", "src/feature.py", "docs/README.md", "tests/missing.py", root_first=False,
        )
        packet = self.envelope(result, "orient", "[R]")
        data = packet["data"]
        self.assertEqual(data["reading_order"][:3], ["AGENTS.md", "docs/README.md", "docs/CURRENT_STATE.md"])
        self.assertEqual({row["name"] for row in data["entrypoints"]}, {"py-tool", "node-tool", "cargo-tool"})
        self.assertIn("legacy_live.py", data["live_legacy_dependencies"])
        self.assertEqual([row["decision_id"] for row in data["active_adrs"]], ["ADR-0001"])
        self.assertEqual([row["next_action"] for row in data["active_plans"]], ["Reopen the ownership map"])
        self.assertEqual(len(data["recent_log_entries"]), 1)
        self.assertIn("Recent event", data["recent_log_entries"][0])
        self.assertNotIn("Old event", data["recent_log_entries"][0])
        self.assertLess(len(data["recent_log_entries"][0]), 1520)
        self.assertEqual(data["intelligence_summary"]["files"], ["intelligence/glossary.yaml"])
        self.assertIn("pyyaml_unavailable", packet["diagnostics"])
        self.assertIn("ready", json.dumps(data["retrieval"]["status"]))
        hit, = data["retrieval"]["results"]
        self.assertEqual(hit["path"], "docs/README.md")
        self.assertIn("Hand-off", hit["heading_path"])
        self.assertIn("orientation needle", hit["snippet"])
        self.assertGreaterEqual(hit["line_start"], 1)
        self.assertGreaterEqual(hit["line_end"], hit["line_start"])
        self.assertEqual(hit["freshness"], "unchecked")
        context = {row["path"]: row for row in data["target_paths_context"]}
        self.assertEqual(context["src/feature.py"]["category"], "entrypoint")
        self.assertEqual(context["docs/README.md"]["category"], "docs")
        self.assertTrue(context["docs/README.md"]["exists"])
        self.assertEqual(context["tests/missing.py"]["category"], "test")
        self.assertFalse(context["tests/missing.py"]["exists"])
        self.assertTrue(packet["next_actions"])

        for option in ((), ("--compact",)):
            with self.subTest(option=option):
                budget = 1900
                limited = self.run_cli(
                    *option, "orient", "--task", "orientation needle", "--max-chars", str(budget),
                )
                self.assertLessEqual(len(limited.stdout), budget)
                self.assertTrue(self.envelope(limited, "orient", "[R]")["diagnostics"]["truncated"])
        self.assertEqual(self.snapshot(), before)

    def test_orient_excludes_superseded_and_rejected_adrs(self) -> None:
        for index, status in enumerate(("accepted", "Superseded", "REJECTED", "proposed"), 1):
            decision = f"ADR-{index:04}"
            self.write(
                f"docs/adr/{decision}.md",
                f"---\ndecision_id: {decision}\ndecision_status: {status}\n---\n# Decision\n",
            )
        data = self.envelope(self.run_cli("orient"), "orient", "[R]")["data"]
        self.assertEqual([row["decision_id"] for row in data["active_adrs"]], ["ADR-0001", "ADR-0004"])

    def test_impact_classifies_git_and_normalizes_changed_list(self) -> None:
        self.write("src/feature.py", "VALUE = 1\n")
        self.write("src/second.py", "VALUE = 1\n")
        self.write("docs/IMPACT_SUMMARY.md", "# Summary\n")
        self.commit_fixture()
        empty = self.envelope(self.run_cli("impact"), "impact", "[R]")["data"]
        self.assertEqual(empty["changed_files"], [])
        self.assertEqual(empty["recommended_gear"], "fast_path")

        self.write("src/feature.py", "VALUE = 2\n")
        self.write("src/second.py", "VALUE = 2\n")
        self.write("tests/test_feature.py", "# Local test\n")
        self.write("state/derived.txt", "Exclude local state\n")
        local = self.envelope(self.run_cli("impact", "--write-changed-list"), "impact", "[L]")["data"]
        self.assertEqual(local["recommended_gear"], "fast_path")
        self.assertTrue(local["reasons"])
        paths = ["src/feature.py", "src/second.py", "tests/test_feature.py"]
        self.assertEqual(local["changed_files"], paths)
        changed_path = self.root / "state/repo-docs-changed.txt"
        self.assertEqual(changed_path.read_text(encoding="utf-8").splitlines(), paths)
        self.assertTrue(str(local["changed_list_path"]).endswith("state/repo-docs-changed.txt"))

        for relative in ("src/third.py", "pkg/main.py", "package.json", "docs/README.md", "contract.yml"):
            with self.subTest(relative=relative):
                path = self.write(relative, "")
                full = self.envelope(self.run_cli("impact"), "impact", "[R]")["data"]
                self.assertEqual(full["recommended_gear"], "full_gate")
                self.assertTrue(full["reasons"])
                self.assertTrue(full["required_doc_surfaces"])
                path.unlink()

        self.write(
            "docs/IMPACT_SUMMARY.md",
            "# Summary\n\n## Changed\n\n- `src/feature.py`\n- `stale.md`\n"
            "\n## Remaining Drift\n\n- `src/second.py`\n",
        )
        self.write("state/declared.txt", "./src/second.py\nsrc/feature.py\nsrc/feature.py\n")
        result = self.envelope(
            self.run_cli(
                "impact", "--changed-files", "state/declared.txt",
                "--write-changed-list", "state/normalized.txt",
            ), "impact", "[L]",
        )["data"]
        self.assertEqual(result["changed_files"], ["src/feature.py", "src/second.py"])
        self.assertEqual(result["impact_summary_diff"]["missing_in_summary"], ["src/second.py"])
        self.assertEqual(result["impact_summary_diff"]["extra_in_summary"], ["stale.md"])
        self.assertEqual(
            (self.root / "state/normalized.txt").read_text(encoding="utf-8"),
            "src/feature.py\nsrc/second.py\n",
        )

    def test_drift_finds_real_targets_and_clears_resolved_findings(self) -> None:
        self.populate_entrypoints()
        self.write("bin/node-entry.js", "").unlink()
        self.write("extra/module.py", "VALUE = 1\n")
        self.write(".hidden/ignored.py", "VALUE = 1\n")
        self.write("docs/repo-map/MODULES.md", "# Modules\n\n- `src/`\n")
        self.write("docs/repo-map/ENTRYPOINTS.md", "# Entrypoints\n")
        self.write(
            "docs/repo-map/DATA_FLOW.md",
            "# Flow\n\n[Anchor](#flow) and [site](https://example.com/missing).\n",
        )
        self.write(
            "docs/CURRENT_STATE.md",
            "# Current state\n\n[Broken](missing.md#heading)\n"
            "\n```md\n[example](ignored.md)\n```\n"
            "\n> ```md\n> [quoted example](also-ignored.md)\n> ```\n"
            "\n- Nested example\n  - Code\n    ```md\n    [list example](again-ignored.md)\n    ```\n",
        )
        result = self.envelope(self.run_cli("drift", code=3), "drift", "[R]")["data"]
        self.assertIn("py-tool", {row["name"] for row in result["undocumented_entrypoints"]})
        self.assertEqual({row["name"] for row in result["unresolved_entrypoints"]}, {"node-tool"})
        self.assertEqual(len(result["ghost_references"]), 1)
        self.assertIn("missing.md", result["ghost_references"][0]["target"])
        self.assertIn("extra", {path.rstrip("/") for path in result["unmapped_directories"]})
        self.assertNotIn(".hidden", {path.rstrip("/") for path in result["unmapped_directories"]})
        self.assertIn("legacy_live.py", result["unrecorded_live_legacy"])

        self.write("docs/missing.md", "# Heading\n")
        self.write("bin/node-entry.js", "console.log('ready');\n")
        registrations = (
            "\n- `py-tool` = `src.feature:run`\n"
            "- `node-tool` = `bin/node-entry.js`\n- `cargo-tool` = `src/runner.rs`\n"
        )
        self.write("docs/repo-map/ENTRYPOINTS.md", "# Entrypoints\n" + registrations)
        modules = self.root / "docs/repo-map/MODULES.md"
        with modules.open("a", encoding="utf-8") as handle:
            handle.write("- [extra](../../extra)\n- `bin/`\n")
        current = self.root / "docs/CURRENT_STATE.md"
        with current.open("a", encoding="utf-8") as handle:
            handle.write(registrations + "\nLive transitional support uses `legacy_live.py`.\n")
        cleared = self.envelope(self.run_cli("drift", "--include-tests"), "drift", "[R]")["data"]
        for category in ("undocumented_entrypoints", "unresolved_entrypoints", "ghost_references",
                         "unmapped_directories", "unrecorded_live_legacy"):
            self.assertEqual(cleared[category], [], category)

    def test_drift_requires_each_entrypoint_surface_and_checks_reference_definitions(self) -> None:
        self.write("pyproject.toml", '[project.scripts]\npy-tool = "src.feature:run"\n')
        self.write("src/feature.py", "def run():\n    return 0\n")
        self.write("docs/with spaces.md", "# Existing destination\n")
        self.write(
            "docs/CURRENT_STATE.md",
            "# Current state\n\n- `py-tool` = `src.feature:run`\n\n"
            "[broken]: ./missing.md\n[valid]: <./with spaces.md>\n\n"
            "- > ```md\n  > [nested]: ./ignore-me.md\n  > ```\n",
        )
        mapping = self.write("docs/repo-map/ENTRYPOINTS.md", "# Entrypoints\n")
        data = self.envelope(self.run_cli("drift", code=3), "drift", "[R]")["data"]
        entry, = data["undocumented_entrypoints"]
        self.assertEqual(entry["name"], "py-tool")
        self.assertEqual(entry["missing_from"], ["docs/repo-map/ENTRYPOINTS.md"])
        self.assertEqual(data["ghost_references"], [{"source": "docs/CURRENT_STATE.md", "target": "./missing.md"}])
        mapping.unlink()
        missing = self.envelope(self.run_cli("drift", code=3), "drift", "[R]")["data"]
        self.assertEqual(missing["undocumented_entrypoints"][0]["missing_from"], entry["missing_from"])

    def configure_harness(self) -> Path:
        self.write(
            "checks/run.py",
            "import json\nfrom pathlib import Path\nimport sys\n"
            "action = sys.argv[1]\n"
            "if action == 'benchmark':\n"
            "    print(json.dumps({'metrics': {'ndcg_at_10': 0.85}}))\n"
            "elif action == 'failure':\n"
            "    print('Bearer fixtureBearer1234 sk-fixtureOpenAi1234 "
            "ghp_fixtureGithub1234 AIzafixtureGoogle1234')\n"
            "    print(\"TOKEN=fixtureToken1234 API_KEY='fixture API key'\", file=sys.stderr)\n"
            "    raise SystemExit(7)\n"
            "else:\n"
            "    assert Path.cwd().name == 'checks'\n"
            "    print(action + ': passed')\n"
            "    print('한글 하네스')\n",
        )
        commands = {}
        for name in ("fast", "full", "benchmark", "failure"):
            args = [sys.executable, "-S", "run.py", name]
            commands[name] = json.dumps(
                subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
            )
        return self.write(
            "intelligence/policies/harness.yaml",
            "metadata:\n  purpose: 'Fixture: checks and benchmark'\n"
            "fast_checks:\n"
            f"  - name: Fast check\n    cmd: {commands['fast']} # inline comment\n"
            "    cwd: checks\n    timeout_seconds: 10\n"
            "full_checks:\n"
            f"  - name: Full check\n    cmd: {commands['full']}\n    cwd: checks\n"
            f"  - name: Optional failure\n    cmd: {commands['failure']}\n    cwd: checks\n"
            "    required: false\n"
            "benchmarks:\n"
            f"  - name: Quality\n    cmd: {commands['benchmark']}\n    cwd: checks\n"
            "    expect_json_field: metrics.ndcg_at_10\n    min_value: 0.8\n    max_value: 1\n",
        )

    def test_gate_runs_harness_checks_and_blocks_benchmark_failures(self) -> None:
        self.envelope(
            self.run_cli("bootstrap", "--intelligence", "on", "--retrieval", "off"),
            "bootstrap", "[M]",
        )
        config = self.configure_harness()
        summary_path = self.root / "state/repo_docs_harness_last.json"

        fast = self.envelope(self.run_cli("gate", "--gear", "fast"), "gate", "[L]")["data"]
        self.assertEqual(fast["gear"], "fast")
        self.assertEqual([row["name"] for row in fast["harness"]["checks"]], ["Fast check"])
        self.assertIn("fast: passed", fast["harness"]["checks"][0]["stdout_tail"])
        self.assertIn("한글 하네스", fast["harness"]["checks"][0]["stdout_tail"])
        self.assertTrue(summary_path.is_file())

        result = self.run_cli("gate", "--gear", "full")
        full = self.envelope(result, "gate", "[L]")["data"]
        self.assertEqual(full["gear"], "full")
        rows = {row["name"]: row for row in full["harness"]["checks"]}
        self.assertEqual(set(rows), {"Fast check", "Full check", "Optional failure", "Quality"})
        self.assertIn("full: passed", rows["Full check"]["stdout_tail"])
        self.assertFalse(rows["Optional failure"]["required"])
        self.assertEqual(rows["Quality"]["metric"]["value"], 0.85)
        self.assertEqual(full["blockers"], [])

        for raw in (
            "fixtureBearer1234", "sk-fixtureOpenAi1234", "ghp_fixtureGithub1234",
            "AIzafixtureGoogle1234", "fixtureToken1234", "fixture API key",
        ):
            self.assertNotIn(raw, result.stdout)
            self.assertNotIn(raw, summary_path.read_text(encoding="utf-8"))
        self.assertIn("[REDACTED]", result.stdout)

        passing = config.read_text(encoding="utf-8")
        for passing_line, failing_line in (("min_value: 0.8", "min_value: 0.9"),
                                           ("max_value: 1", "max_value: 0.8")):
            with self.subTest(threshold=failing_line):
                config.write_text(passing.replace(passing_line, failing_line), encoding="utf-8")
                blocked = self.envelope(self.run_cli("gate", "--gear", "full", code=4), "gate", "[L]")
                self.assertTrue(blocked["next_actions"])
                self.assertTrue(any(row.get("name") == "Quality" for row in blocked["data"]["blockers"]))

        config.write_text(passing.replace("required: false", "required: true"), encoding="utf-8")
        blocked = self.envelope(self.run_cli("gate", "--gear", "full", code=4), "gate", "[L]")
        self.assertTrue(any(row.get("name") == "Optional failure" for row in blocked["data"]["blockers"]))
        rendered = json.dumps(blocked)
        self.assertIn("[REDACTED]", rendered)
        self.assertNotIn("fixtureToken1234", rendered)
        self.envelope(self.run_cli("gate", "--gear", "full", "--skip-harness"), "gate", "[L]")

    def test_harness_python_token_executes_spaced_interpreter_and_preserves_json(self) -> None:
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        python_environment = self.root.parent / "python environment"
        venv.create(python_environment, symlinks=os.name != "nt")
        interpreter = python_environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.assertTrue(interpreter.is_file())
        self.write("run.py", "import sys\nassert not sys.flags.no_site\nprint(sys.argv[1])\n")
        payload = '{"metrics": {"score": 1}}'
        args = ["run.py", payload]
        arguments = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        command = "{python} " + arguments
        self.write(
            "intelligence/policies/harness.yaml",
            f"benchmarks:\n  - name: JSON score\n    cmd: {json.dumps(command)}\n"
            "    expect_json_field: metrics.score\n    min_value: 1\n",
        )

        with mock.patch.object(sys, "executable", str(interpreter)):
            result = self.run_cli("gate", "--gear", "full")
        row, = self.envelope(result, "gate", "[L]")["data"]["harness"]["checks"]
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["metric"]["value"], 1)
        self.assertEqual(row["stdout_tail"].strip(), payload)

    def test_harness_python_token_uses_windows_command_line_quoting(self) -> None:
        interpreter = r"C:\Program Files\Python\python.exe"
        check = {
            "name": "Windows", "cmd": "{python} -m unittest", "cwd": ".",
            "required": True, "timeout_seconds": 10,
        }
        process = mock.Mock(returncode=0)
        process.communicate.return_value = ("", "")
        windows_os = SimpleNamespace(name="nt", environ=os.environ)
        with (
            mock.patch.object(repo_docs, "os", windows_os),
            mock.patch.object(sys, "executable", interpreter),
            mock.patch.object(subprocess, "list2cmdline", wraps=subprocess.list2cmdline) as quote,
            mock.patch.object(subprocess, "Popen", return_value=process) as launch,
        ):
            row = repo_docs.run_harness_check(self.root, "fast_checks", check)

        quote.assert_called_once_with([interpreter])
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args, (f'"{interpreter}" -m unittest',))
        self.assertTrue(launch.call_args.kwargs["shell"])
        self.assertEqual(row["status"], "passed")

    def test_gate_cwd_confined_and_validator_failure_structured(self) -> None:
        self.envelope(
            self.run_cli("bootstrap", "--intelligence", "on", "--retrieval", "off"),
            "bootstrap", "[M]",
        )
        config = self.configure_harness()
        config.write_text(
            config.read_text(encoding="utf-8").replace("cwd: checks", "cwd: '..'", 1),
            encoding="utf-8",
        )
        blocked = self.envelope(self.run_cli("gate", "--gear", "fast", code=4), "gate", "[L]")
        self.assertTrue(blocked["data"]["blockers"])
        self.assertNotIn("fast: passed", json.dumps(blocked["data"]["harness"]))
        (self.root / "docs/CURRENT_STATE.md").unlink()
        blocked = self.envelope(self.run_cli("gate", "--skip-harness", code=4), "gate", "[L]")
        self.assertTrue(any(row["source"] == "validator" for row in blocked["data"]["blockers"]))

    def test_gate_rejects_invalid_harness_sections_and_duplicate_keys(self) -> None:
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        for contents, message in (
            ("fast_check: []\n", "Unknown harness sections"),
            ("fast_checks: null\n", "must not be null"),
            ("full_checks: null\n", "must not be null"),
            ("metadata: null\n", "must not be null"),
            ("fast_checks: []\nfast_checks: []\n", "duplicate mapping key"),
            ('{"fast_checks": [], "fast_checks": []}\n', "duplicate mapping key"),
            ('metadata: {"owner": "a", "owner": "b"}\n', "duplicate mapping key"),
        ):
            with self.subTest(contents=contents):
                self.write("intelligence/policies/harness.yaml", contents)
                blocked = self.envelope(self.run_cli("gate", "--gear", "fast", code=4), "gate", "[L]")["data"]
                self.assertEqual(blocked["harness"]["checks"], [])
                issue, = blocked["blockers"]
                self.assertEqual(issue["code"], "harness.config_invalid")
                self.assertIn(message, issue["message"])
        self.assertFalse((self.root / "state/repo_docs_harness_last.json").exists())

    def test_gate_rejects_harness_paths_outside_repository(self) -> None:
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        external = self.root.parent / "outside-harness.yaml"
        external.write_text("fast_checks: []\n", encoding="utf-8")
        for location in (str(external), "../outside-harness.yaml"):
            with self.subTest(location=location):
                blocked = self.envelope(self.run_cli("gate", "--harness", location, code=4), "gate", "[L]")["data"]
                self.assertEqual(blocked["blockers"][0]["code"], "harness.config_invalid")
                self.assertEqual(blocked["harness"]["checks"], [])

        policy = self.root / "intelligence/policies/harness.yaml"
        policy.parent.mkdir(parents=True, exist_ok=True)
        try:
            policy.symlink_to(external)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        blocked = self.envelope(self.run_cli("gate", "--finalize", code=4), "gate", "[L]")["data"]
        self.assertEqual(blocked["blockers"][0]["code"], "harness.config_invalid")
        self.assertEqual(blocked["harness"]["checks"], [])

    def test_harness_timeout_stops_child_and_redacts_camel_case_and_lists(self) -> None:
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        self.write(
            "checks/child.py",
            "import os, signal, time\nfrom pathlib import Path\n"
            "if os.name != 'nt':\n    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path('child-started').touch()\ntime.sleep(2)\nPath('child-finished').touch()\n",
        )
        self.write(
            "checks/parent.py",
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-S', 'child.py'], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print('accessToken=fixtureAccess apiKey=fixtureApi tokens: [fixtureYamlList]', flush=True)\n"
            "print('{\"tokens\": [\"fixtureJsonList\", \"fixtureSecond\"]}', file=sys.stderr, flush=True)\n"
            "child.wait()\n",
        )
        args = [sys.executable, "-S", "parent.py"]
        command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        self.write(
            "intelligence/policies/harness.yaml",
            f"fast_checks:\n  - name: Wait for child\n    cmd: {json.dumps(command)}\n"
            "    cwd: checks\n    timeout_seconds: 1\n",
        )
        result = self.run_cli("gate", "--gear", "fast", code=4)
        data = self.envelope(result, "gate", "[L]")["data"]
        row, = data["harness"]["checks"]
        self.assertEqual((row["status"], row["code"]), ("timed_out", "harness.timeout"))
        self.assertTrue((self.root / "checks/child-started").exists())
        time.sleep(1.5)
        self.assertFalse((self.root / "checks/child-finished").exists())
        self.assertIn("accessToken=[REDACTED]", row["stdout_tail"])
        self.assertIn("apiKey=[REDACTED]", row["stdout_tail"])
        self.assertIn("tokens: [REDACTED]", row["stdout_tail"])
        self.assertIn('"tokens": [REDACTED]', row["stderr_tail"])
        summary = (self.root / "state/repo_docs_harness_last.json").read_text(encoding="utf-8")
        for secret in ("fixtureAccess", "fixtureApi", "fixtureYamlList", "fixtureJsonList", "fixtureSecond"):
            self.assertNotIn(secret, result.stdout)
            self.assertNotIn(secret, summary)
        keys = ("accessToken", "refreshToken", "apiKey", "privateKey", "clientSecret", "sessionKey")
        self.assertEqual(repo_docs.scrub_secrets(dict.fromkeys(keys, "fixture")), dict.fromkeys(keys, "[REDACTED]"))

    def test_gate_finalize_preserves_receipt_schema_and_detects_staleness(self) -> None:
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        self.write(".gitignore", "state/harness-ran\n")
        self.configure_harness()
        with (self.root / "checks/run.py").open("a", encoding="utf-8") as handle:
            handle.write("Path('../state/harness-ran').touch()\n")
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        self.commit_fixture()
        impact = self.root / "docs/IMPACT_SUMMARY.md"
        impact.write_text(
            impact.read_text(encoding="utf-8").replace(
                "Created the unified memory profile fixture.",
                "Updated `docs/IMPACT_SUMMARY.md` and `wiki/_meta/log.md`.",
            ),
            encoding="utf-8",
        )
        log = self.root / "wiki/_meta/log.md"
        log_content = log.read_text(encoding="utf-8") + "\n- Final gate fixture update.\n"
        log.write_text(log_content, encoding="utf-8")

        finalized = self.envelope(
            self.run_cli("gate", "--gear", "fast", "--finalize"), "gate", "[L]",
        )["data"]
        self.assertEqual(finalized["gear"], "full")
        self.assertEqual(finalized["validator"]["finalize"]["status"], "written")
        self.assertEqual(finalized["validator"]["summary"]["warnings"], 0)
        expected = ["docs/IMPACT_SUMMARY.md", "wiki/_meta/log.md"]
        changed_list = state / "repo-docs-changed.txt"
        self.assertEqual(changed_list.read_text(encoding="utf-8").splitlines(), expected)
        marker = state / "harness-ran"
        self.assertTrue(marker.is_file())
        marker.unlink()
        receipt_path = state / "repo_docs_finalize.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(set(receipt), {"version", "status", "finalized_at", "state_fingerprint", "changed_files"})
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["changed_files"], expected)
        with receipt_path.open("a", encoding="utf-8") as handle:
            handle.write("\n")
        changed_list.unlink()

        for list_contents in (None, "deliberately different\n"):
            with self.subTest(list_contents=list_contents):
                if list_contents is not None:
                    changed_list.write_text(list_contents, encoding="utf-8")
                before = self.snapshot()
                index = self.root / ".git/index"
                index_mtime = index.stat().st_mtime_ns
                with mock.patch.dict(os.environ, {"TMPDIR": str(state)}):
                    verified = self.envelope(self.run_cli("gate", "--verify-finalized"), "gate", "[R]")
                self.assertTrue(verified["diagnostics"]["ephemeral_changed_list"])
                self.assertNotIn("changed_list_path", verified["data"])
                self.assertEqual(verified["data"]["validator"]["finalize"]["status"], "verified")
                self.assertEqual(verified["data"]["harness"]["status"], "skipped")
                self.assertEqual(verified["data"]["harness"]["checks"], [])
                self.assertEqual(before, self.snapshot())
                self.assertEqual(index_mtime, index.stat().st_mtime_ns)

        changed_list.write_text("\n".join(expected) + "\n", encoding="utf-8")
        explicit = self.envelope(
            self.run_cli("gate", "--verify-finalized", "--changed-files", "state/repo-docs-changed.txt"),
            "gate", "[R]",
        )
        self.assertEqual(explicit["data"]["changed_list_path"], str(changed_list))
        self.assertNotIn("ephemeral_changed_list", explicit["diagnostics"])

        log.write_text(log_content + "\n- Changed after finalization.\n", encoding="utf-8")
        stale = self.envelope(
            self.run_cli("gate", "--verify-finalized", code=5), "gate", "[R]",
        )
        self.assertTrue(any(
            row["code"] == "finalize.receipt_stale" for row in stale["data"]["blockers"]
        ))
        self.assertEqual(receipt_path.read_bytes(), before["state/repo_docs_finalize.json"])

    def test_existing_commands_are_dispatched_in_stdlib_only_mode(self) -> None:
        preview = self.envelope(self.run_cli(
            "bootstrap", "--profile", "minimal", "--intelligence", "off",
            "--retrieval", "off", "--dry-run", "--skip-validate",
        ), "bootstrap", "[R]")["data"]
        self.assertTrue(preview["dry_run"])
        self.assertFalse(any(self.root.iterdir()))

        installed = self.envelope(self.run_cli(
            "bootstrap", "--profile", "full", "--retrieval", "off",
        ), "bootstrap", "[M]")["data"]
        self.assertEqual(installed["post_validation"]["summary"]["errors"], 0)
        self.assertFalse((self.root / "intelligence/policies/harness.yaml").exists())
        database = "state/custom.sqlite"
        self.envelope(
            self.run_cli("search", "Current State", "--database", database, code=1),
            "search", "[R]",
        )
        for action, badge in (("rebuild", "[L]"), ("status", "[R]"), ("doctor", "[R]")):
            with self.subTest(action=action):
                backend_args = ("--no-trigram",) if action == "rebuild" else ()
                index = self.envelope(self.run_cli(
                    "index", action, "--database", database, *backend_args,
                ), "index", badge)["data"]
                self.assertEqual(index["state"], "ready")

        search = self.envelope(self.run_cli(
            "search", "Current State", "--mode", "literal", "--limit", "2", "--database", database,
        ), "search", "[R]")["data"]
        self.assertEqual(search["mode"], "literal")
        self.assertIn("docs/CURRENT_STATE.md", {row["path"] for row in search["results"]})
        route = self.envelope(self.run_cli(
            "traverse", "docs/README.md", "--hops", "1", "--limit", "10", "--database", database,
        ), "traverse", "[R]")["data"]
        self.assertIn("docs/CURRENT_STATE.md", {row["path"] for row in route["results"]})
        report = self.envelope(self.run_cli(
            "dogfood", "--include-build-dirs", "--require-surface", "canonical_docs",
            "--allow-validator-error-code", "test.unused",
        ), "dogfood", "[R]")["data"]
        self.assertEqual(report["status"], "passed")
        self.assertTrue(report["read_only"])


if __name__ == "__main__":
    unittest.main()
