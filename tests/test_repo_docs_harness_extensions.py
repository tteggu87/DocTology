from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap" / "scripts" / "repo_docs.py"


class RepoDocsHarnessExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, relative: str, content: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def run_cli(self, *args: str, code: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-S", str(CLI_PATH), "--repo-root", str(self.root), *args],
            cwd=self.root,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_verify_reports_regressed_checks_against_prior_valid_record(self) -> None:
        self.run_cli("bootstrap", "--retrieval", "off")
        self.write("state/flag.txt", "ok\n")
        self.write(
            "intelligence/policies/harness.yaml",
            "metadata:\n"
            "  status: Active\n"
            "feature_checks:\n"
            "  - name: toggle-check\n"
            "    feature: intake\n"
            "    paths: [\"src/\"]\n"
            "    cmd: \"{python} -c \\\"import pathlib, sys; sys.exit(0 if pathlib.Path('state/flag.txt').read_text().strip() == 'ok' else 1)\\\"\"\n"
            "  - name: always-fail\n"
            "    feature: intake\n"
            "    paths: [\"src/\"]\n"
            "    cmd: \"{python} -c \\\"import sys; sys.exit(1)\\\"\"\n",
        )
        first = self.run_cli("verify", "--all", code=4)["data"]
        self.assertEqual(first["regressed_checks"], [])

        dry = self.run_cli("verify", "--all", "--dry-run")["data"]
        self.assertEqual(dry["regressed_checks"], [])

        self.write("state/flag.txt", "broken\n")
        second = self.run_cli("verify", "--all", code=4)["data"]
        self.assertEqual(len(second["regressed_checks"]), 1)
        self.assertEqual(second["regressed_checks"][0]["name"], "toggle-check")
        self.assertEqual(second["regressed_checks"][0]["previous_status"], "passed")
        self.assertEqual(second["regressed_checks"][0]["current_status"], "failed")

        self.write("state/repo_docs_verification.json", "{corrupt\n")
        third = self.run_cli("verify", "--all", code=4)["data"]
        self.assertEqual(third["regressed_checks"], [])

    def test_review_packet_reports_completeness_gaps(self) -> None:
        self.run_cli("bootstrap", "--retrieval", "off")
        self.write("src/documents/intake.py", "def ingest():\n    return 1\n")
        self.write("tests/test_intake.py", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
        self.write(
            "docs/FEATURES.md",
            "| Feature | Entrypoint | Owner | Verify | Invariant |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| Document intake `intake` | CLI | [Intake](../src/documents/intake.py) | `python -m unittest tests/test_intake.py` | Keep originals. |\n",
        )
        self.write(
            "intelligence/policies/harness.yaml",
            "metadata:\n"
            "  status: Active\n"
            "feature_checks:\n"
            "  - name: intake-check\n"
            "    feature: intake\n"
            "    paths: [\"src/documents/\"]\n"
            "    cmd: \"{python} -m unittest tests/test_intake.py\"\n",
        )
        self.write("state/changed.txt", "src/documents/intake.py\nintelligence/policies/harness.yaml\n")
        packet_before = self.run_cli("review-packet", "--changed-files", "state/changed.txt")["data"]
        gaps = packet_before["completeness_gaps"]
        self.assertNotIn("intelligence/", gaps["missing_doc_surfaces"])
        self.assertIn("docs/CURRENT_STATE.md", gaps["missing_doc_surfaces"])
        self.assertEqual(
            gaps["unverified_features"],
            [{"id": "intake", "name": "Document intake", "reason": "no_verification_record"}],
        )
        self.assertEqual(
            gaps["untouched_test_signals"],
            [{"id": "intake", "name": "Document intake", "expected_test_paths": ["tests/test_intake.py"]}],
        )

        self.run_cli("verify", "--impacted", "--changed-files", "state/changed.txt")
        packet_verified = self.run_cli("review-packet", "--changed-files", "state/changed.txt")["data"]
        self.assertEqual(packet_verified["completeness_gaps"]["unverified_features"], [])

        self.write("src/documents/extra.py", "X = 2\n")
        self.write("state/changed2.txt", "src/documents/intake.py\nsrc/documents/extra.py\ntests/test_intake.py\n")
        packet_stale = self.run_cli("review-packet", "--changed-files", "state/changed2.txt")["data"]
        self.assertEqual(
            packet_stale["completeness_gaps"]["unverified_features"],
            [{"id": "intake", "name": "Document intake", "reason": "stale_for_changed_files"}],
        )
        self.assertEqual(packet_stale["completeness_gaps"]["untouched_test_signals"], [])

        # Explicit feature verification without --changed-files must not false-trigger stale_for_changed_files.
        self.run_cli("verify", "--feature", "intake")
        packet_feature_verified = self.run_cli("review-packet", "--changed-files", "state/changed2.txt")["data"]
        self.assertEqual(packet_feature_verified["completeness_gaps"]["unverified_features"], [])

    def test_loop_extracts_verified_lessons_and_supports_legacy_state(self) -> None:
        self.run_cli("bootstrap", "--retrieval", "off")
        self.write("state/gate_ok.txt", "no\n")
        self.write("src/documents/intake.py", "X = 1\n")
        self.write(
            "docs/FEATURES.md",
            "| Feature | Entrypoint | Owner | Verify | Invariant |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| Document intake `intake` | CLI | [Intake](../src/documents/intake.py) | `python -m unittest tests/test_intake.py` | Keep originals. |\n",
        )
        self.write(
            "intelligence/policies/harness.yaml",
            "metadata:\n"
            "  status: Active\n"
            "fast_checks:\n"
            "  - name: flag-check\n"
            "    cmd: \"{python} -c \\\"import pathlib, sys; sys.exit(0 if pathlib.Path('state/gate_ok.txt').read_text().strip() == 'yes' else 1)\\\"\"\n",
        )
        self.write("state/changed.txt", "src/documents/intake.py\n")
        self.run_cli("loop", "start", "--goal", "verify lessons")

        r1 = self.run_cli("loop", "step", "--gear", "fast", "--changed-files", "state/changed.txt", code=4)["data"]
        self.assertEqual(r1["verified_lessons"], [])
        self.assertEqual(r1["history"][0]["feature_ids"], ["intake"])

        self.run_cli("loop", "steer", "--note", "toggle state/gate_ok.txt to yes")
        self.write("state/gate_ok.txt", "yes\n")
        r2 = self.run_cli("loop", "step", "--gear", "fast", "--changed-files", "state/changed.txt")["data"]
        self.assertEqual(r2["loop_state"], "ready_to_finalize")
        self.assertEqual(len(r2["verified_lessons"]), 1)
        lesson = r2["verified_lessons"][0]
        self.assertEqual(lesson["scope"], "domain")
        self.assertEqual(lesson["suggested_target"], "intelligence/policies/lessons.yaml")
        self.assertEqual(lesson["resolved_at_round"], 2)
        self.assertEqual(lesson["steer_note"], "toggle state/gate_ok.txt to yes")
        self.assertEqual(lesson["feature_ids"], ["intake"])

        loop_file = self.root / "state/repo_docs_loop.json"
        legacy = json.loads(loop_file.read_text(encoding="utf-8"))
        for entry in legacy["history"]:
            entry.pop("blockers", None)
            entry.pop("feature_ids", None)
        loop_file.write_text(json.dumps(legacy), encoding="utf-8")
        status = self.run_cli("loop", "status")["data"]
        self.assertEqual(len(status["verified_lessons"]), 1)
        self.assertEqual(status["verified_lessons"][0]["scope"], "invariant")
        self.assertEqual(status["verified_lessons"][0]["suggested_target"], "intelligence/policies/harness.yaml")

        # Recurring active blocker (fp_A -> fp_B -> fp_A) must NOT emit fp_A as a resolved lesson.
        recurring = json.loads(loop_file.read_text(encoding="utf-8"))
        recurring["round"] = 3
        recurring["loop_state"] = "running"
        recurring["blocker_fingerprint"] = "sha256:aaa"
        recurring["consecutive_repeats"] = 1
        recurring["history"] = [
            {"round": 1, "status": "gate_blocked", "blocker_fingerprint": "sha256:aaa", "consecutive_repeats": 1, "origin": "synthetic", "continuation_allowed": True, "reason": "retry_blockers"},
            {"round": 2, "status": "gate_blocked", "blocker_fingerprint": "sha256:bbb", "consecutive_repeats": 1, "origin": "synthetic", "continuation_allowed": True, "reason": "retry_blockers"},
            {"round": 3, "status": "gate_blocked", "blocker_fingerprint": "sha256:aaa", "consecutive_repeats": 1, "origin": "synthetic", "continuation_allowed": True, "reason": "retry_blockers"},
        ]
        recurring["audit_log"] = []
        loop_file.write_text(json.dumps(recurring), encoding="utf-8")
        recurring_status = self.run_cli("loop", "status")["data"]
        self.assertEqual(
            [item["blocker_fingerprint"] for item in recurring_status["verified_lessons"]],
            ["sha256:bbb"],
        )

    def test_optional_dormant_lessons_yaml_matching_and_warning(self) -> None:
        self.run_cli("bootstrap", "--retrieval", "off")
        self.write("src/merge/engine.py", "def merge(): pass\n")
        self.write("src/other/util.py", "def util(): pass\n")
        self.write("state/changed.txt", "src/merge/engine.py\n")

        orient_absent = self.run_cli("orient", "--paths", "src/merge/engine.py")
        self.assertNotIn("matched_lessons", orient_absent["data"])
        self.assertNotIn("lessons_warning", orient_absent["diagnostics"])
        impact_absent = self.run_cli("impact", "--changed-files", "state/changed.txt")
        self.assertNotIn("matched_lessons", impact_absent["data"])

        self.write(
            "intelligence/policies/lessons.yaml",
            "metadata:\n"
            "  status: Active\n"
            "lessons:\n"
            "  - id: merge-hash-guard\n"
            "    scope: domain\n"
            "    paths: [\"src/merge/\"]\n"
            "    rule: \"Verify file hash before merge write.\"\n"
            "    verified_by: \"tests/test_merge.py\"\n"
            "    status: active\n"
            "  - id: retired-merge-rule\n"
            "    scope: domain\n"
            "    paths: [\"src/merge/\"]\n"
            "    rule: \"Old retired rule.\"\n"
            "    status: retired\n",
        )
        orient_hit = self.run_cli("orient", "--paths", "src/merge/engine.py")["data"]
        self.assertEqual([item["id"] for item in orient_hit["matched_lessons"]], ["merge-hash-guard"])
        orient_miss = self.run_cli("orient", "--paths", "src/other/util.py")["data"]
        self.assertEqual(orient_miss["matched_lessons"], [])

        impact_hit = self.run_cli("impact", "--changed-files", "state/changed.txt")["data"]
        self.assertEqual([item["id"] for item in impact_hit["matched_lessons"]], ["merge-hash-guard"])

        packet_hit = self.run_cli("review-packet", "--changed-files", "state/changed.txt")["data"]
        self.assertEqual([item["id"] for item in packet_hit["matched_lessons"]], ["merge-hash-guard"])

        self.write(
            "intelligence/policies/lessons.yaml",
            "lessons:\n  - id: bad\n    scope: invalid_scope\n    paths: [\"src/\"]\n    rule: \"x\"\n",
        )
        orient_bad = self.run_cli("orient", "--paths", "src/merge/engine.py")
        self.assertNotIn("matched_lessons", orient_bad["data"])
        self.assertIn("lessons_warning", orient_bad["diagnostics"])
        self.assertIn("scope", orient_bad["diagnostics"]["lessons_warning"])

        # Escaping or absolute paths in lessons.yaml are rejected with a non-blocking warning.
        for bad_path in ("../outside.py", "/etc/passwd"):
            self.write(
                "intelligence/policies/lessons.yaml",
                f"lessons:\n  - id: escape\n    paths: [\"{bad_path}\"]\n    rule: \"reject\"\n",
            )
            res = self.run_cli("orient", "--paths", "src/merge/engine.py")
            self.assertNotIn("matched_lessons", res["data"])
            self.assertIn("lessons_warning", res["diagnostics"])
            self.assertIn("inside the repository", res["diagnostics"]["lessons_warning"])

    def test_orient_active_plans_limit_and_newest_first(self):
        for day in range(1, 13):
            self.write(
                f"docs/plans/2026-12-{day:02d}-plan-{day:02d}.md",
                f"---\nstatus: active\nplan_id: PLAN-{day:02d}\ntitle: Plan {day:02d}\n---\n# Plan {day:02d}\n",
            )
        # Frontmatter last_updated overrides an undated filename so newer updates sort first.
        self.write(
            "docs/plans/PLAN-UPDATED.md",
            "---\nstatus: in_progress\nplan_id: PLAN-UPD\nlast_updated: 2026-12-20\ntitle: Updated\n---\n# Updated\n",
        )

        default_res = self.run_cli("orient")
        default_ids = [item["plan_id"] for item in default_res["data"]["active_plans"]]
        self.assertEqual(len(default_ids), 10)
        self.assertEqual(default_ids[0], "PLAN-UPD")
        self.assertEqual(default_ids[1], "PLAN-12")
        self.assertEqual(default_ids[-1], "PLAN-04")
        self.assertEqual(default_res["diagnostics"]["active_plans_limited"], {"shown": 10, "total": 13})

        limited_res = self.run_cli("orient", "--active-plans", "2")
        self.assertEqual([item["plan_id"] for item in limited_res["data"]["active_plans"]], ["PLAN-UPD", "PLAN-12"])
        self.assertEqual(limited_res["diagnostics"]["active_plans_limited"], {"shown": 2, "total": 13})

        zero_res = self.run_cli("orient", "--active-plans", "0")
        self.assertEqual(zero_res["data"]["active_plans"], [])
        self.assertEqual(zero_res["diagnostics"]["active_plans_limited"], {"shown": 0, "total": 13})

        all_res = self.run_cli("orient", "--active-plans", "20")
        self.assertEqual(len(all_res["data"]["active_plans"]), 13)
        self.assertNotIn("active_plans_limited", all_res["diagnostics"])


if __name__ == "__main__":
    unittest.main()
