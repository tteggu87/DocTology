from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = (
    ROOT
    / ".agents"
    / "skills"
    / "repo-docs-intelligence-bootstrap"
    / "scripts"
    / "validate_repo_docs_intelligence.py"
)


def load_validator_module():
    spec = importlib.util.spec_from_file_location("repo_docs_validator", VALIDATOR_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_doc(path: Path, title: str, body: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                "---",
                "status: Active",
                "source_of_truth: No",
                "last_updated: 2026-06-20",
                "superseded_by: N/A",
                "---",
                "",
                f"# {title}",
                "",
                body,
            ]
        ),
        encoding="utf-8",
    )


def write_lifecycle_doc(
    path: Path, frontmatter: str, title: str, body: str = ""
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\n{frontmatter.strip()}\n---\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )


class RepoDocsIntelligenceValidatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = load_validator_module()

    def run_validator(self, repo_root: Path) -> dict:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "--repo-root",
                str(repo_root),
                "--format",
                "json",
            ],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def run_validator_command(self, repo_root: Path, *args: str) -> tuple[int, dict]:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "--repo-root",
                str(repo_root),
                "--format",
                "json",
                *args,
            ],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        return result.returncode, json.loads(result.stdout)

    def copy_complete_fixture(self, destination: Path) -> None:
        source = (
            ROOT
            / ".agents"
            / "skills"
            / "repo-docs-intelligence-bootstrap"
            / "evals"
            / "files"
            / "fixture_repo_mapping_manifest_with_wiki"
        )
        shutil.copytree(source, destination, dirs_exist_ok=True)

    def test_repo_map_is_rejected_when_index_links_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_map = root / "docs" / "repo-map"
            write_doc(repo_map / "README.md", "Repo Map", "Only partial map.")
            write_doc(repo_map / "ENTRYPOINTS.md", "Entrypoints")
            write_doc(repo_map / "MODULES.md", "Modules")
            write_doc(repo_map / "DATA_FLOW.md", "Data Flow")
            write_doc(repo_map / "SYMBOL_GRAPH.md", "Symbol Graph")
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "- `docs/CURRENT_STATE.md`",
            )

            payload = self.run_validator(root)

        codes = {issue["code"] for issue in payload["errors"]}
        self.assertIn("repo_map.readme_missing_link", codes)
        self.assertIn("repo_map.wiki_index_missing", codes)

    def test_repo_map_is_valid_when_required_links_are_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_map = root / "docs" / "repo-map"
            write_doc(
                repo_map / "README.md",
                "Repo Map",
                "\n".join(
                    [
                        "- `docs/repo-map/ENTRYPOINTS.md`",
                        "- `docs/repo-map/MODULES.md`",
                        "- `docs/repo-map/DATA_FLOW.md`",
                        "- `docs/repo-map/SYMBOL_GRAPH.md`",
                    ]
                ),
            )
            write_doc(repo_map / "ENTRYPOINTS.md", "Entrypoints")
            write_doc(repo_map / "MODULES.md", "Modules")
            write_doc(repo_map / "DATA_FLOW.md", "Data Flow")
            write_doc(repo_map / "SYMBOL_GRAPH.md", "Symbol Graph")
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "- `docs/repo-map/README.md`",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_repo_map(root, report)

        self.assertEqual(report.errors, [])

    def test_skill_guidance_describes_bundled_validator_fallback(self) -> None:
        skill_path = (
            ROOT
            / ".agents"
            / "skills"
            / "repo-docs-intelligence-bootstrap"
            / "SKILL.md"
        )
        agents_template_path = (
            ROOT
            / ".agents"
            / "skills"
            / "repo-docs-intelligence-bootstrap"
            / "assets"
            / "AGENTS.template.md"
        )

        skill_text = skill_path.read_text(encoding="utf-8")
        agents_template_text = agents_template_path.read_text(encoding="utf-8")

        self.assertIn("repository-local validator", skill_text)
        self.assertIn("bundled skill validator", skill_text)
        self.assertIn("--finalize", skill_text)
        self.assertIn("--verify-finalized", skill_text)
        self.assertIn("bundled skill validator", agents_template_text)
        self.assertIn("--finalize", agents_template_text)

    def test_agents_template_is_a_slim_two_gear_router(self) -> None:
        agents_template = VALIDATOR_PATH.parents[1] / "assets" / "AGENTS.template.md"
        agents_text = agents_template.read_text(encoding="utf-8")

        self.assertLessEqual(len(agents_text.splitlines()), 70)
        self.assertLessEqual(len(agents_text.splitlines()), 45)
        self.assertNotIn("<!--", agents_text)
        self.assertNotIn("-->", agents_text)
        workflow = agents_text.partition("## Two-gear workflow\n")[2].split("\n## ", 1)[0]
        self.assertIn("**Fast path**", workflow)
        self.assertIn("**Full gate**", workflow)
        for command in ("orient", "impact", "verify --impacted", "gate --finalize", "--help"):
            self.assertIn(f"repo_docs.py {command}", workflow)
        self.assertIn("## Verification harness (Done when)", agents_text)
        self.assertIn("<replace with project test, lint, and benchmark commands>", agents_text)
        self.assertIn(
            "Do not add folder-specific `AGENTS.md` files under `docs/`, `wiki/`, or `intelligence/`.",
            " ".join(agents_text.split()),
        )

    def test_repo_memory_contract_prefers_portable_markdown_links(self) -> None:
        skill_root = (
            ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap"
        )
        skill_text = (skill_root / "SKILL.md").read_text(encoding="utf-8")
        agents_text = (skill_root / "assets" / "AGENTS.template.md").read_text(
            encoding="utf-8"
        )
        index_text = (
            skill_root / "assets" / "wiki" / "_meta" / "index.template.md"
        ).read_text(encoding="utf-8")
        log_text = (
            skill_root / "assets" / "wiki" / "_meta" / "log.template.md"
        ).read_text(encoding="utf-8")
        portal_text = (skill_root / "assets" / "docs" / "README.template.md").read_text(
            encoding="utf-8"
        )

        self.assertIn("Use portable Markdown links as the default", skill_text)
        self.assertIn("supported legacy input", skill_text)
        self.assertIn("at most 2 additional hops", skill_text)
        self.assertIn("at most 12 pages total", skill_text)
        self.assertIn("then `docs/README.md`, `docs/CURRENT_STATE.md`", skill_text)
        self.assertIn("descriptive relative Markdown links", agents_text)
        self.assertIn("[Current repository state]", index_text)
        self.assertNotIn("- `docs/CURRENT_STATE.md`", index_text)
        self.assertNotIn("](../../docs/repo-map/README.md)", index_text)
        self.assertNotIn("](../../intelligence/)", index_text)
        self.assertNotIn("](../../intelligence/)", log_text)
        self.assertIn("[Current repository state](CURRENT_STATE.md)", portal_text)

    def test_complete_document_authority_profile_and_templates(self) -> None:
        skill_root = (
            ROOT / ".agents" / "skills" / "repo-docs-intelligence-bootstrap"
        )
        skill_text = (skill_root / "SKILL.md").read_text(encoding="utf-8")
        agents_text = (skill_root / "assets" / "AGENTS.template.md").read_text(
            encoding="utf-8"
        )
        portal_text = (
            skill_root / "assets" / "docs" / "README.template.md"
        ).read_text(encoding="utf-8")
        template_paths = {
            "adr": skill_root / "assets" / "docs" / "adr" / "ADR.template.md",
            "plan": skill_root
            / "assets"
            / "docs"
            / "plans"
            / "IMPLEMENTATION_PLAN.template.md",
            "evidence": skill_root
            / "assets"
            / "docs"
            / "evidence"
            / "EVIDENCE.template.md",
            "review": skill_root
            / "assets"
            / "docs"
            / "reviews"
            / "REVIEW.template.md",
            "decision": skill_root
            / "assets"
            / "wiki"
            / "decisions"
            / "decision.template.md",
        }
        scaffold_indexes = [
            skill_root / "assets" / "docs" / role / "README.template.md"
            for role in ("adr", "plans", "evidence", "reviews", "repo-map", "archive")
        ] + [
            skill_root / "assets" / "wiki" / "decisions" / "README.template.md"
        ]

        for path in [*template_paths.values(), *scaffold_indexes]:
            self.assertTrue(path.is_file(), path)

        self.assertIn("Documentation Authority Lifecycle", skill_text)
        self.assertIn("live code, registered entrypoints, and tests", skill_text)
        self.assertIn("current canonical docs and accepted ADRs", skill_text)
        self.assertIn("implementation plans, evidence, and reviews", skill_text)
        self.assertIn("derived search indexes", skill_text)
        self.assertIn("always creates the complete operating scaffold", skill_text)
        self.assertIn("Existing flat ADR files", skill_text)
        self.assertIn("do not migrate", skill_text)
        self.assertIn("rename existing manifest keys", skill_text)
        self.assertNotIn(
            "Then classify older material into:\n\n- `docs/adr/`", skill_text
        )
        self.assertIn("without moving it merely", skill_text)
        self.assertIn("[Architecture decisions](adr/README.md)", portal_text)
        self.assertIn("[Reviews](reviews/README.md)", portal_text)
        self.assertIn("[Derived decision memory](../wiki/decisions/README.md)", portal_text)
        for trigger in (
            "Small behavior or wording change",
            "Reusable investigation or comparison",
            "Durable structural, authority, or compatibility decision",
            "Multi-stage or multi-file implementation",
            "Performance, security, compatibility, or completion claim",
            "Internal or external patch review",
        ):
            self.assertIn(trigger, skill_text)

        adr_text = template_paths["adr"].read_text(encoding="utf-8")
        for field in (
            "source_of_truth: true",
            "decision_id:",
            "decision_status:",
            "implementation_status:",
            "date:",
            "last_updated:",
            "superseded_by:",
            "implementation_plan:",
            "implementation_evidence:",
            "related:",
        ):
            self.assertIn(field, adr_text)
        self.assertIn("separate from `implementation_status`", adr_text)
        for status in (
            "proposed",
            "accepted",
            "implemented",
            "superseded",
            "rejected",
            "deferred",
            "not_started",
            "in_progress",
            "verified",
            "partial",
        ):
            self.assertIn(status, adr_text)

        evidence_text = template_paths["evidence"].read_text(encoding="utf-8")
        for evidence_contract in (
            "target_fingerprint:",
            "## Environment",
            "## Commands And Results",
            "## Limitations",
            "Do not copy large logs",
        ):
            self.assertIn(evidence_contract, evidence_text)

        decision_text = template_paths["decision"].read_text(encoding="utf-8")
        self.assertIn("source_of_truth: false", decision_text)
        self.assertIn("canonical_decision:", decision_text)
        self.assertIn("derived and non-canonical", decision_text)
        self.assertIn("authority order", agents_text)
        self.assertIn("complete Repo Docs scaffold", agents_text)
        self.assertIn("Do not create placeholder ADRs", agents_text)
        self.assertIn("compatible legacy inventory", skill_text)
        self.assertNotIn("lifecycle_schema", skill_text)
        for path in template_paths.values():
            self.assertNotIn("lifecycle_schema", path.read_text(encoding="utf-8"))

        lifecycle_section = skill_text.split(
            "## Documentation Authority Lifecycle", 1
        )[1].split("## Repo Memory Link Contract", 1)[0]
        lifecycle_contract = "\n".join(
            [
                lifecycle_section,
                agents_text,
                portal_text,
                *(path.read_text(encoding="utf-8") for path in template_paths.values()),
            ]
        )
        for domain_term in ("BUILD", "ASK", "CHECK", "Pack", "MCP", "ontology"):
            self.assertNotIn(domain_term, lifecycle_contract)

    def test_empty_repo_reports_missing_complete_profile_without_fake_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = self.validator.ValidationReport(root)

            self.validator.validate_document_lifecycle(root, report)

            result = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(VALIDATOR_PATH),
                    "--repo-root",
                    str(root),
                    "--format",
                    "json",
                ],
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
            )

        self.assertEqual(report.errors, [])
        self.assertTrue(report.warnings)
        self.assertEqual(
            {issue["code"] for issue in report.warnings},
            {"profile.scaffold_missing"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_standard_profile_scaffold_is_complete_without_placeholder_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in (
                "docs/adr/README.md",
                "docs/plans/README.md",
                "docs/evidence/README.md",
                "docs/reviews/README.md",
                "docs/repo-map/README.md",
                "docs/archive/README.md",
                "wiki/decisions/README.md",
            ):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"# {path.parent.name}\n", encoding="utf-8")
            portal = root / "docs" / "README.md"
            portal.write_text(
                "\n".join(
                    [
                        "[ADR](adr/README.md)",
                        "[Plans](plans/README.md)",
                        "[Evidence](evidence/README.md)",
                        "[Reviews](reviews/README.md)",
                        "[Repo map](repo-map/README.md)",
                        "[Archive](archive/README.md)",
                        "[Decisions](../wiki/decisions/README.md)",
                    ]
                ),
                encoding="utf-8",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_profile_scaffold(root, report)

        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

    def test_duckcrab_style_flat_records_are_compatible_without_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            wiki_decisions = root / "wiki" / "decisions"
            for directory in (
                docs / "evidence",
                docs / "reviews",
                docs / "archive",
                docs / "repo-map",
                wiki_decisions,
            ):
                directory.mkdir(parents=True, exist_ok=True)
            (docs / "ADR_RUNTIME_BOUNDARY.md").write_text("# ADR\n", encoding="utf-8")
            (docs / "RUNTIME_IMPLEMENTATION_PLAN.md").write_text("# Plan\n", encoding="utf-8")
            (docs / "evidence" / "proof.md").write_text("# Proof\n", encoding="utf-8")
            (docs / "reviews" / "review.md").write_text("# Review\n", encoding="utf-8")
            (docs / "archive" / ".gitkeep").write_text("", encoding="utf-8")
            (docs / "repo-map" / "README.md").write_text("# Map\n", encoding="utf-8")
            (wiki_decisions / "runtime.md").write_text("# Decision\n", encoding="utf-8")
            (docs / "README.md").write_text(
                "\n".join(
                    [
                        "[ADR](ADR_RUNTIME_BOUNDARY.md)",
                        "[Plan](RUNTIME_IMPLEMENTATION_PLAN.md)",
                        "[Evidence](evidence/)",
                        "[Reviews](reviews/)",
                        "[Archive](archive/)",
                        "[Repo map](repo-map/README.md)",
                        "[Decisions](../wiki/decisions/)",
                    ]
                ),
                encoding="utf-8",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_profile_scaffold(root, report)

        missing_scaffold = {
            issue["message"] for issue in report.warnings
            if issue["code"] == "profile.scaffold_missing"
        }
        self.assertEqual(missing_scaffold, set())

    def test_standard_records_cannot_hide_missing_role_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lifecycle_doc(
                root / "docs" / "evidence" / "proof.md",
                """
type: evidence
evidence_id: EVIDENCE-0001
""",
                "Proof",
            )
            write_lifecycle_doc(
                root / "docs" / "reviews" / "review.md",
                """
type: review
review_id: REVIEW-0001
""",
                "Review",
            )
            write_lifecycle_doc(
                root / "wiki" / "decisions" / "decision.md",
                """
type: decision
source_of_truth: false
""",
                "Decision",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_profile_scaffold(root, report)

        missing_paths = {
            issue["path"] for issue in report.warnings
            if issue["code"] == "profile.scaffold_missing"
        }
        self.assertIn("docs/evidence/README.md", missing_paths)
        self.assertIn("docs/reviews/README.md", missing_paths)
        self.assertIn("wiki/decisions/README.md", missing_paths)

    def test_template_shaped_records_cannot_bypass_missing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lifecycle_doc(
                root / "docs" / "evidence" / "proof.md",
                """
type: evidence
subject: Completion proof
target_fingerprint: abc123
""",
                "Proof",
            )
            write_lifecycle_doc(
                root / "docs" / "reviews" / "review.md",
                """
type: review
reviewed_target: abc123
target_fingerprint: abc123
""",
                "Review",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        error_codes = {issue["code"] for issue in report.errors}
        self.assertIn("lifecycle.evidence_id_missing", error_codes)
        self.assertIn("lifecycle.review_id_missing", error_codes)

    def test_mature_lifecycle_chain_and_portal_are_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            implementation = root / "src" / "runtime.py"
            implementation.parent.mkdir(parents=True)
            implementation.write_text("def run():\n    return True\n", encoding="utf-8")
            write_lifecycle_doc(
                root / "docs" / "plans" / "PLAN-0001.md",
                """
type: implementation-plan
plan_id: PLAN-0001
status: active
""",
                "Plan",
                "## Current Next Action\n\nRun the release verification.",
            )
            write_lifecycle_doc(
                root / "docs" / "evidence" / "EVIDENCE-0001.md",
                """
type: evidence
evidence_id: EVIDENCE-0001
target_fingerprint: abc123
""",
                "Evidence",
            )
            write_lifecycle_doc(
                root / "docs" / "reviews" / "REVIEW-0001.md",
                """
type: review
review_id: REVIEW-0001
status: resolved
""",
                "Review",
            )
            write_lifecycle_doc(
                root / "docs" / "adr" / "ADR-0001.md",
                """
type: adr
source_of_truth: true # canonical decision
decision_id: ADR-0001
decision_status: implemented
implementation_status: verified
superseded_by: null
implementation_plan: ../plans/PLAN-0001.md
implementation_refs:
  - ../../src/runtime.py
implementation_evidence:
  - ../evidence/EVIDENCE-0001.md
""",
                "Decision",
            )
            write_lifecycle_doc(
                root / "wiki" / "decisions" / "runtime.md",
                """
type: decision
source_of_truth: false
canonical_decision: ../../docs/adr/ADR-0001.md
implementation_status_mirror: verified
evidence_refs:
  - ../../docs/evidence/EVIDENCE-0001.md
""",
                "Decision summary",
            )
            write_doc(
                root / "wiki" / "decisions" / "index.md",
                "Decision Index",
                "[Runtime decision](runtime.md)",
            )
            write_doc(
                root / "docs" / "README.md",
                "Documentation Portal",
                "\n".join(
                    [
                        "- [ADRs](adr/ADR-0001.md)",
                        "- [Evidence](evidence/EVIDENCE-0001.md)",
                        "- [Reviews](reviews/REVIEW-0001.md)",
                        "- [Decision memory](../wiki/decisions/runtime.md)",
                    ]
                ),
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

            dependency_light = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(VALIDATOR_PATH),
                    "--repo-root",
                    str(root),
                    "--format",
                    "json",
                ],
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
            )

            adr_path = root / "docs" / "adr" / "ADR-0001.md"
            adr_path.write_text(
                adr_path.read_text(encoding="utf-8").replace(
                    "implementation_refs:\n  - ../../src/runtime.py",
                    "implementation_refs: []",
                ),
                encoding="utf-8",
            )
            plan_only_report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, plan_only_report)

        self.assertEqual(report.errors, [])
        self.assertEqual(
            dependency_light.returncode,
            0,
            dependency_light.stdout + dependency_light.stderr,
        )
        self.assertIn(
            "lifecycle.implemented_without_implementation",
            {issue["code"] for issue in plan_only_report.errors},
        )

    def test_transitional_flat_adrs_and_legacy_wikilinks_remain_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lifecycle_doc(
                root / "docs" / "ADR_OLD.md",
                """
type: adr
source_of_truth: true
decision_id: ADR-OLD
decision_status: superseded
implementation_status: partial
superseded_by: "[[ADR_NEW]]"
implementation_plan: null
implementation_evidence: []
""",
                "Old decision",
            )
            write_lifecycle_doc(
                root / "docs" / "ADR_NEW.md",
                """
type: adr
source_of_truth: true
decision_id: ADR-NEW
decision_status: accepted
implementation_status: not_started
superseded_by: null
implementation_plan: null
implementation_evidence: []
""",
                "New decision",
            )
            write_doc(
                root / "docs" / "README.md",
                "Documentation Portal",
                "[Flat ADR index](ADR_NEW.md)",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        self.assertEqual(report.errors, [])

    def test_mature_legacy_lifecycle_surfaces_are_inventory_not_implicit_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "evidence").mkdir(parents=True)
            (root / "docs" / "reviews").mkdir(parents=True)
            (root / "wiki" / "decisions").mkdir(parents=True)
            (root / "docs" / "ADR_LEGACY.md").write_text(
                "---\nstatus: Accepted\ndecision_id: ADR-LEGACY\n"
                "decision_status: accepted_with_local_suffix\n---\n# Legacy ADR\n",
                encoding="utf-8",
            )
            (root / "docs" / "evidence" / "legacy.md").write_text(
                "# Historical evidence\n", encoding="utf-8"
            )
            (root / "docs" / "reviews" / "legacy.md").write_text(
                "# Historical review\n", encoding="utf-8"
            )
            (root / "wiki" / "decisions" / "legacy.md").write_text(
                "---\nsource_of_truth: false\n---\n# Historical decision memory\n",
                encoding="utf-8",
            )

            report = self.validator.ValidationReport(root)
            documents = self.validator.collect_lifecycle_documents(root)
            self.validator.validate_document_lifecycle(root, report)

        self.assertTrue(all(not values for values in documents.values()))
        self.assertEqual(report.errors, [])

    def test_current_docs_validate_markdown_links_without_treating_code_as_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(root / "docs" / "TARGET.md", "Target")
            write_doc(
                root / "docs" / "CURRENT_STATE.md",
                "Current State",
                "`application/pdf` and `/api/items` are code-like facts.\n"
                "[Target](TARGET.md)\n[Missing](MISSING.md)",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_markdown_refs(
                root / "docs" / "CURRENT_STATE.md", root, report
            )

        broken = [
            issue for issue in report.errors if issue["code"] == "docs.broken_reference"
        ]
        self.assertEqual(len(broken), 1)
        self.assertIn("MISSING.md", broken[0]["message"])

    def test_lifecycle_drift_rejects_false_completion_and_stale_next_action(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("ADR_ONE.md", "ADR_TWO.md"):
                write_lifecycle_doc(
                    root / "docs" / "adr" / name,
                    """
type: adr
source_of_truth: true
decision_id: ADR-DUPLICATE
decision_status: implemented
implementation_status: partial
superseded_by: null
implementation_plan: null
implementation_evidence: []
""",
                    name,
                )
            write_lifecycle_doc(
                root / "docs" / "plans" / "PLAN-STALE.md",
                """
type: implementation-plan
plan_id: PLAN-STALE
status: completed
""",
                "Stale plan",
                "## Current Next Action\n\nShip the supposedly completed work.",
            )
            write_lifecycle_doc(
                root / "docs" / "plans" / "PLAN-MULTI.md",
                """
type: implementation-plan
plan_id: PLAN-MULTI
status: active
""",
                "Multiple next actions",
                "## Current Next Action\n\n-  First action.\n-  Second action.",
            )
            write_lifecycle_doc(
                root / "wiki" / "decisions" / "broken.md",
                """
type: decision
source_of_truth: true
canonical_decision: ../../docs/adr/MISSING.md
implementation_status_mirror: verified
evidence_refs: []
""",
                "Broken decision",
            )
            write_doc(root / "docs" / "README.md", "Documentation Portal")

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("lifecycle.decision_id_duplicate", codes)
        self.assertIn("lifecycle.implemented_without_implementation", codes)
        self.assertIn("lifecycle.implemented_without_verification", codes)
        self.assertIn("lifecycle.stale_plan_has_next_action", codes)
        self.assertIn("lifecycle.active_plan_multiple_next_actions", codes)
        self.assertIn("lifecycle.wiki_decision_canonical", codes)
        self.assertIn("lifecycle.wiki_decision_source_missing", codes)
        self.assertIn("lifecycle.wiki_decision_evidence_missing", codes)
        self.assertIn("lifecycle.portal_decision_index_missing", codes)
        self.assertIn("lifecycle.portal_wiki_decision_index_missing", codes)

    def test_conventional_lifecycle_files_cannot_bypass_missing_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adr = root / "docs" / "adr" / "ADR-0001.md"
            adr.parent.mkdir(parents=True)
            adr.write_text("# Missing frontmatter\n", encoding="utf-8")
            write_doc(
                root / "docs" / "README.md",
                "Documentation Portal",
                "[ADR](adr/ADR-0001.md)",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("lifecycle.decision_id_missing", codes)
        self.assertIn("lifecycle.decision_status_invalid", codes)

    def test_unrelated_flat_docs_do_not_activate_adr_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (docs / "ADRIAN.md").write_text("# Person named Adrian\n", encoding="utf-8")
            (docs / "ADRIFT.md").write_text("# Adrift notes\n", encoding="utf-8")

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        self.assertEqual(report.errors, [])

    def test_flat_adr_requires_a_direct_portal_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lifecycle_doc(
                root / "docs" / "ADR_FLAT.md",
                """
type: adr
source_of_truth: true
decision_id: ADR-FLAT
decision_status: accepted
implementation_status: not_started
""",
                "Flat ADR",
            )
            write_doc(root / "docs" / "CURRENT_STATE.md", "Current State")
            write_doc(
                root / "docs" / "README.md",
                "Documentation Portal",
                "[Current state](CURRENT_STATE.md)",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        self.assertIn(
            "lifecycle.portal_decision_index_missing",
            {issue["code"] for issue in report.errors},
        )

    def test_portal_must_link_existing_canonical_current_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_lifecycle_doc(
                root / "docs" / "CURRENT_STATE.md",
                """
status: active
source_of_truth: true
""",
                "Current State",
            )
            write_doc(root / "docs" / "README.md", "Documentation Portal")

            report = self.validator.ValidationReport(root)
            self.validator.validate_document_lifecycle(root, report)

        self.assertIn(
            "lifecycle.portal_current_docs_missing",
            {issue["code"] for issue in report.errors},
        )

    def test_wiki_markdown_links_resolve_relative_to_each_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(root / "docs" / "CURRENT_STATE.md", "Current State")
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "- [Current state](../../docs/CURRENT_STATE.md)\n"
                "- [Analysis](../analyses/runtime.md)",
            )
            write_doc(
                root / "wiki" / "analyses" / "runtime.md",
                "Runtime",
                "Legacy [[runtime-note]] remains readable.",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_wiki_memory(root, report)

        self.assertEqual(report.errors, [])

    def test_wiki_markdown_links_reject_broken_and_outside_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "- [Missing](../analyses/missing.md)\n"
                "- [Outside](../../../outside.md)",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_wiki_memory(root, report)

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("wiki.broken_markdown_link", codes)
        self.assertIn("wiki.markdown_link_outside_repo", codes)

    def test_wiki_link_scan_ignores_code_and_supports_parentheses_and_references(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(root / "docs" / "guide_(v2).md", "Guide")
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "\n".join(
                    [
                        "`[Inline example](../missing-inline.md)`",
                        "```markdown",
                        "[Fenced example](../missing-fenced.md)",
                        "```",
                        "[Guide](../../docs/guide_(v2).md)",
                        "[Missing reference][missing]",
                        "",
                        "[missing]: ../../docs/missing.md",
                    ]
                ),
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_wiki_memory(root, report)

        broken = [
            issue
            for issue in report.errors
            if issue["code"] == "wiki.broken_markdown_link"
        ]
        self.assertEqual(len(broken), 1)
        self.assertIn("../../docs/missing.md", broken[0]["message"])

    def test_wiki_link_scan_ignores_footnotes_and_indented_code_and_unescapes_paths(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(root / "docs" / "guide_(v3).md", "Guide")
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "\n".join(
                    [
                        "Claim.[^1]",
                        "",
                        "[^1]: Supporting prose, not a path.",
                        "",
                        "    [Indented example](../missing-indented.md)",
                        "",
                        r"[Escaped guide](../../docs/guide_\(v3\).md)",
                    ]
                ),
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_wiki_memory(root, report)

        self.assertEqual(report.errors, [])

    def test_reference_link_with_angle_delimiters_preserves_spaces(self) -> None:
        self.assertEqual(
            self.validator.scan_local_markdown_links('[guide]: <./my guide.md> "Guide"'),
            ["./my guide.md"],
        )

    def test_wiki_link_scan_checks_nested_lists_and_nested_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_doc(
                root / "wiki" / "_meta" / "index.md",
                "Repo Memory Index",
                "\n".join(
                    [
                        "- Sources:",
                        "    - [Missing nested](../missing-nested.md)",
                        "\t- [Missing tab](../missing-tab.md)",
                        "- [See [details]](../missing-details.md)",
                        "- Source:",
                        "",
                        "    [Missing continuation](../missing-continuation.md)",
                        "    > [Missing quote](../missing-quote.md)",
                        "1. Ordered source:",
                        "",
                        "    [Missing ordered](../missing-ordered.md)",
                    ]
                ),
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_wiki_memory(root, report)

        broken_targets = {
            target
            for issue in report.errors
            if issue["code"] == "wiki.broken_markdown_link"
            for target in (
                "../missing-nested.md",
                "../missing-tab.md",
                "../missing-details.md",
                "../missing-continuation.md",
                "../missing-quote.md",
                "../missing-ordered.md",
            )
            if target in issue["message"]
        }
        self.assertEqual(
            broken_targets,
            {
                "../missing-nested.md",
                "../missing-tab.md",
                "../missing-details.md",
                "../missing-continuation.md",
                "../missing-quote.md",
                "../missing-ordered.md",
            },
        )

    def test_finalize_requires_changed_files_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.copy_complete_fixture(root)

            returncode, payload = self.run_validator_command(root, "--finalize")

        self.assertEqual(returncode, 1)
        codes = {issue["code"] for issue in payload["errors"]}
        self.assertIn("drift.changed_files_missing", codes)

    def test_finalize_writes_and_verifies_state_bound_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.copy_complete_fixture(root)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(root), "config", "user.name", "Test"], check=True
            )
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(root), "commit", "-qm", "fixture"], check=True
            )
            changed_files = root / "changed-files.txt"
            changed_files.write_text(
                "docs/IMPACT_SUMMARY.md\nwiki/_meta/log.md\n",
                encoding="utf-8",
            )
            impact_path = root / "docs" / "IMPACT_SUMMARY.md"
            impact_path.write_text(
                impact_path.read_text(encoding="utf-8").replace(
                    "- Created the unified memory profile fixture.",
                    "- Updated `docs/IMPACT_SUMMARY.md`.\n- Updated `wiki/_meta/log.md`.",
                ),
                encoding="utf-8",
            )
            with (root / "wiki" / "_meta" / "log.md").open(
                "a", encoding="utf-8"
            ) as handle:
                handle.write("\n- final gate fixture update\n")

            returncode, payload = self.run_validator_command(
                root,
                "--changed-files",
                str(changed_files),
                "--finalize",
            )
            self.assertEqual(returncode, 0, payload)
            self.assertEqual(payload["finalize"]["status"], "written")
            receipt = root / "state" / "repo_docs_finalize.json"
            self.assertTrue(receipt.exists())

            returncode, payload = self.run_validator_command(
                root,
                "--changed-files",
                str(changed_files),
                "--verify-finalized",
            )
            self.assertEqual(returncode, 0, payload)
            self.assertEqual(payload["finalize"]["status"], "verified")

            with (root / "wiki" / "_meta" / "log.md").open(
                "a", encoding="utf-8"
            ) as handle:
                handle.write("\n- mutation after review\n")
            returncode, payload = self.run_validator_command(
                root,
                "--changed-files",
                str(changed_files),
                "--verify-finalized",
            )

        self.assertEqual(returncode, 1)
        codes = {issue["code"] for issue in payload["errors"]}
        self.assertIn("finalize.receipt_stale", codes)

    def test_finalize_rejects_unlisted_changed_file_in_impact_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.copy_complete_fixture(root)
            changed_files = root / "changed-files.txt"
            changed_files.write_text("wiki/_meta/log.md\n", encoding="utf-8")

            returncode, payload = self.run_validator_command(
                root,
                "--changed-files",
                str(changed_files),
                "--finalize",
            )

        self.assertEqual(returncode, 1)
        codes = {issue["code"] for issue in payload["errors"]}
        self.assertIn("finalize.impact_summary_changed_files_missing", codes)

    def test_finalize_receipt_write_failure_returns_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.copy_complete_fixture(root)
            changed_files = root / "changed-files.txt"
            changed_files.write_text("wiki/_meta/log.md\n", encoding="utf-8")
            impact_path = root / "docs" / "IMPACT_SUMMARY.md"
            impact_path.write_text(
                impact_path.read_text(encoding="utf-8").replace(
                    "- Created the unified memory profile fixture.",
                    "- Updated `wiki/_meta/log.md`.",
                ),
                encoding="utf-8",
            )
            receipt = root / "state" / "receipt.json"
            receipt.mkdir(parents=True)

            returncode, payload = self.run_validator_command(
                root, "--changed-files", str(changed_files),
                "--receipt", str(receipt), "--finalize",
            )

            self.assertEqual(returncode, 1)
            self.assertEqual(payload["finalize"]["status"], "failed")
            self.assertEqual(
                [issue["code"] for issue in payload["errors"]],
                ["finalize.receipt_write_failed"],
            )
            self.assertEqual(list(receipt.parent.iterdir()), [receipt])

    def test_impact_summary_path_coverage_is_exact_and_rejects_placeholders(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            impact = root / "docs" / "IMPACT_SUMMARY.md"
            write_doc(
                impact,
                "Impact Summary",
                "\n".join(
                    [
                        "## Changed",
                        "- Updated `ba.py`.",
                        "",
                        "## Checked Not Changed",
                        "TODO",
                        "",
                        "## Remaining Drift",
                        "- None recorded.",
                        "",
                        "## Validator Summary",
                        "- Expected pass.",
                    ]
                ),
            )
            report = self.validator.ValidationReport(root)
            self.validator.validate_finalize_contract(root, ["a.py"], report)

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("finalize.impact_summary_changed_files_missing", codes)
        self.assertIn("finalize.impact_summary_placeholder", codes)

    def test_registered_entrypoint_must_be_visible_in_repo_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir(parents=True)
            (root / "pkg" / "cli.py").write_text(
                "def main():\n    return 0\n", encoding="utf-8"
            )
            (root / "pyproject.toml").write_text(
                '[project]\nname = "sample"\nversion = "0.1.0"\n\n'
                '[project.scripts]\nsample = "pkg.cli:main"\n',
                encoding="utf-8",
            )
            write_doc(
                root / "docs" / "CURRENT_STATE.md",
                "Current State",
                "`sample = pkg.cli:main`",
            )
            write_doc(
                root / "docs" / "repo-map" / "ENTRYPOINTS.md",
                "Entrypoints",
                "No CLI listed.",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        codes = {issue["code"] for issue in report.warnings}
        self.assertIn("docs.entrypoint_registration_missing", codes)

    def test_registered_entrypoint_must_also_be_visible_in_current_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir(parents=True)
            (root / "pkg" / "cli.py").write_text(
                "def main():\n    return 0\n", encoding="utf-8"
            )
            (root / "pyproject.toml").write_text(
                '[project]\nname = "sample"\nversion = "0.1.0"\n\n'
                '[project.scripts]\nsample = "pkg.cli:main"\n',
                encoding="utf-8",
            )
            write_doc(
                root / "docs" / "CURRENT_STATE.md",
                "Current State",
                "No exact registration.",
            )
            write_doc(
                root / "docs" / "repo-map" / "ENTRYPOINTS.md",
                "Entrypoints",
                "Run `sample`; registration is `pkg.cli:main`.",
            )

            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        warning_paths = {issue.get("path") for issue in report.warnings}
        self.assertIn("docs/CURRENT_STATE.md", warning_paths)

    def test_entrypoint_docs_require_exact_command_and_target_evidence(self) -> None:
        text = "The application uses `pkg.cli:main` internally."
        self.assertFalse(
            self.validator.entrypoint_is_documented(text, "app", "pkg.cli:main")
        )
        self.assertTrue(
            self.validator.entrypoint_is_documented(
                "Run `app`; registration is `pkg.cli:main`.",
                "app",
                "pkg.cli:main",
            )
        )

    def test_package_json_bins_resolve_and_require_documentation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "package.json"
            target = root / "cli.mjs"
            target.write_text("", encoding="utf-8")
            current = root / "docs" / "CURRENT_STATE.md"
            repo_map = root / "docs" / "repo-map" / "ENTRYPOINTS.md"
            write_doc(current, "Current state", "`tool = cli.mjs`")
            write_doc(repo_map, "Entrypoints", "`tool` runs `./cli.mjs`.")

            for package in (
                {"name": "@team/tool", "bin": "./cli.mjs"},
                {"bin": {"tool": "./cli.mjs"}},
            ):
                with self.subTest(package=package):
                    manifest.write_text(json.dumps(package), encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_registered_entrypoints(root, report)
                    self.assertEqual(report.errors, [])
                    self.assertEqual(report.warnings, [])

            manifest.write_text(
                json.dumps({"bin": {"tool": "cli.mjs", "missing": "missing.js"}}),
                encoding="utf-8",
            )
            write_doc(current, "Current state", "`tool = cli.mjs`\n`missing = missing.js`")
            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        self.assertEqual(
            [(issue["code"], issue["path"]) for issue in report.errors],
            [("entrypoint.target_unresolved", "package.json")],
        )
        self.assertEqual(
            [(issue["code"], issue["path"]) for issue in report.warnings],
            [("docs.entrypoint_registration_missing", "docs/repo-map/ENTRYPOINTS.md")],
        )
        self.assertIn("`missing = missing.js`", report.warnings[0]["message"])

    def test_cargo_bins_use_explicit_and_inferred_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "main-cli"\nedition = "2021"\n'
                '[[bin]]\nname = "main-cli"\n'
                '[[bin]]\nname = "named-cli"\n'
                '[[bin]]\nname = "explicit"\npath = "src/custom.rs"\n'
                '[[bin]]\nname = "missing"\n',
                encoding="utf-8",
            )
            (root / "src" / "bin").mkdir(parents=True)
            for target in ("src/main.rs", "src/bin/named-cli.rs", "src/custom.rs"):
                (root / target).write_text("fn main() {}\n", encoding="utf-8")
            write_doc(
                root / "docs" / "CURRENT_STATE.md",
                "Current state",
                "\n".join(
                    [
                        "`main-cli = src/main.rs`",
                        "`named-cli = src/bin/named-cli.rs`",
                        "`missing = src/bin/missing.rs`",
                    ]
                ),
            )
            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        self.assertEqual(
            [(issue["code"], issue["path"]) for issue in report.errors],
            [("entrypoint.target_unresolved", "Cargo.toml")],
        )
        self.assertIn("`missing = src/bin/missing.rs`", report.errors[0]["message"])
        self.assertEqual(
            [(issue["code"], issue["path"]) for issue in report.warnings],
            [("docs.entrypoint_registration_missing", "docs/CURRENT_STATE.md")],
        )
        self.assertIn("`explicit = src/custom.rs`", report.warnings[0]["message"])

    def test_cargo_legacy_bin_can_fall_back_to_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "package"\n[[bin]]\nname = "cli"\n',
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
            write_doc(root / "docs" / "CURRENT_STATE.md", "Current state", "`cli = src/main.rs`")
            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

    def test_cli_reports_unresolved_node_entrypoint_and_missing_documentation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                '{"bin": {"tool": "missing.js"}}', encoding="utf-8"
            )
            (root / "pyproject.toml").write_text(
                '[project.scripts]\npython-tool = "python_cli:cli"\n', encoding="utf-8"
            )
            (root / "python_cli.py").write_text("def cli():\n    pass\n", encoding="utf-8")
            write_doc(
                root / "docs" / "CURRENT_STATE.md",
                "Current state",
                "`python-tool = python_cli:cli`",
            )
            payload = self.run_validator(root)

        target_errors = [
            issue for issue in payload["errors"] if issue["code"] == "entrypoint.target_unresolved"
        ]
        self.assertEqual([issue["path"] for issue in target_errors], ["package.json"])
        self.assertIn(
            ("docs.entrypoint_registration_missing", "docs/CURRENT_STATE.md"),
            [(issue["code"], issue.get("path")) for issue in payload["warnings"]],
        )

    def test_cli_checks_all_entrypoint_targets_without_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for manifest, contents in {
                "pyproject.toml": '[project.scripts]\npython-tool = "missing:cli"\n',
                "package.json": '{"bin": {"node-tool": "missing.js"}}',
                "Cargo.toml": '[[bin]]\nname = "rust-tool"\npath = "missing.rs"\n',
            }.items():
                (root / manifest).write_text(contents, encoding="utf-8")

            payload = self.run_validator(root)

        self.assertCountEqual(
            [
                issue["path"]
                for issue in payload["errors"]
                if issue["code"] == "entrypoint.target_unresolved"
            ],
            ["pyproject.toml", "package.json", "Cargo.toml"],
        )
        doc_warnings = [
            (issue["code"], issue["path"])
            for issue in payload["warnings"]
            if issue["code"].startswith("docs.")
        ]
        self.assertEqual(doc_warnings, [("docs.missing", "docs")])

    def test_all_entrypoints_check_only_existing_documentation_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registrations = {
                "pyproject.toml": (
                    '[project.scripts]\npython-tool = "python_cli:cli"\n',
                    "python_cli.py",
                    "def cli():\n    pass\n",
                ),
                "package.json": ('{"bin": {"node-tool": "cli.js"}}', "cli.js", ""),
                "Cargo.toml": (
                    '[[bin]]\nname = "rust-tool"\npath = "cli.rs"\n',
                    "cli.rs",
                    "fn main() {}\n",
                ),
            }
            for manifest, (contents, target, source) in registrations.items():
                (root / manifest).write_text(contents, encoding="utf-8")
                (root / target).write_text(source, encoding="utf-8")
            for surface in ("docs/CURRENT_STATE.md", "docs/repo-map/ENTRYPOINTS.md"):
                with self.subTest(surface=surface):
                    write_doc(root / surface, "Entrypoints", "No registrations listed.")
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_registered_entrypoints(root, report)
                    self.assertEqual(report.errors, [])
                    self.assertEqual(
                        [(issue["code"], issue["path"]) for issue in report.warnings],
                        [("docs.entrypoint_registration_missing", surface)] * 3,
                    )
                    (root / surface).unlink()

    def test_non_python_entrypoint_rejects_targets_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            root = parent / "repo"
            root.mkdir()
            (parent / "outside.js").write_text("", encoding="utf-8")
            (root / "package.json").write_text(
                '{"bin": {"tool": "../outside.js"}}', encoding="utf-8"
            )
            write_doc(root / "docs" / "CURRENT_STATE.md", "Current state")
            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        self.assertEqual(
            [issue["code"] for issue in report.errors], ["entrypoint.target_unresolved"]
        )
        self.assertEqual(
            [(issue["code"], issue["path"]) for issue in report.warnings],
            [("docs.entrypoint_registration_missing", "docs/CURRENT_STATE.md")],
        )

    def test_invalid_non_python_manifests_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for package, cargo in (
                ("{broken JSON", "[[broken TOML"),
                ("[]", "[bin]\nname = 1"),
                ('{"bin": {"tool": 42}}', "bin = [1, {}]"),
            ):
                with self.subTest(package=package, cargo=cargo):
                    (root / "package.json").write_text(package, encoding="utf-8")
                    (root / "Cargo.toml").write_text(cargo, encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_registered_entrypoints(root, report)
                    self.assertEqual(report.errors, [])
                    self.assertEqual(report.warnings, [])

    def test_implementation_links_follow_ast_visible_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "impl.py").write_text(
                "def fn():\n    pass\n", encoding="utf-8"
            )
            (root / "pkg" / "mod.py").write_text(
                '"""Documentation: def docstring_only(): pass"""\n'
                "# def comment_only(): pass\n"
                "from .impl import fn\n"
                "CALLABLE = lambda: None\n"
                "class Service:\n"
                "    async def run(self):\n"
                "        def nested_only():\n"
                "            pass\n",
                encoding="utf-8",
            )
            contract = root / "intelligence" / "manifests" / "actions.yaml"
            for symbol in ("Service.run", "fn", "CALLABLE"):
                with self.subTest(symbol=symbol):
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_implementation_link(
                        f"pkg.mod:{symbol}", report, contract
                    )
                    self.assertEqual(report.errors, [])

            for symbol in (
                "docstring_only", "comment_only", "nested_only", "Service.run.nested_only"
            ):
                with self.subTest(symbol=symbol):
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_implementation_link(
                        f"pkg.mod:{symbol}", report, contract
                    )
                    self.assertEqual(
                        [issue["code"] for issue in report.errors], ["impl.symbol_missing"]
                    )

    def test_empty_starter_manifests_do_not_require_pyyaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.validator, "yaml", None
        ):
            root = Path(tmp)
            manifest = root / "starter.yaml"
            metadata = (
                "metadata:\n"
                "  status: Active\n"
                "  source_of_truth: false\n"
                "  # A comment can be preserved from the template.\n"
                "  last_updated: 2026-12-15\n"
                '  purpose: "Starter manifest."\n'
            )
            for key in ("terms", "actions", "entities", "datasets", "capabilities"):
                with self.subTest(key=key):
                    manifest.write_text(f"{metadata}\n{key}: []\n", encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.assertEqual(
                        self.validator.load_list_section(manifest, key, report), []
                    )
                    self.assertEqual(report.errors, [])

            for payload in (
                f"{metadata}\nactions:\n  - key: real-action\n",
                f"{metadata}\nactions: []\nother: true\n",
                f"{metadata}\nactions: []\nactions: []\n",
                f"{metadata.replace('2026-12-15', '2026-99-99')}\nactions: []\n",
            ):
                with self.subTest(payload=payload):
                    manifest.write_text(payload, encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.assertIsNone(
                        self.validator.load_list_section(manifest, "actions", report)
                    )
                    self.assertEqual(
                        [issue["code"] for issue in report.errors], ["yaml.missing_dependency"]
                    )

    def test_multilanguage_changes_trigger_docs_and_code_map_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "repo-map").mkdir(parents=True)
            changed = root / "changed-files.txt"
            for extension in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go"):
                with self.subTest(extension=extension):
                    changed.write_text(f"src/source{extension}\n", encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_changed_files(root, changed, report)
                    self.assertEqual(
                        [issue["code"] for issue in report.warnings],
                        ["drift.docs_sync_missing"],
                    )

            changed.write_text(
                "app/site.js\nweb/worker.mjs\ncore/runtime.ts\nsrc/lib.rs\n", encoding="utf-8"
            )
            report = self.validator.ValidationReport(root)
            self.validator.validate_changed_files(root, changed, report)
            self.assertEqual(
                [issue["code"] for issue in report.warnings],
                ["drift.docs_sync_missing", "drift.repo_map_code_map_missing"],
            )

            changed.write_text(
                "schema.sql\nconfig.yml\ntests/test.js\nwiki/example.ts\n", encoding="utf-8"
            )
            report = self.validator.ValidationReport(root)
            self.validator.validate_changed_files(root, changed, report)
            self.assertEqual(
                [issue["code"] for issue in report.warnings], ["drift.docs_sync_missing"]
            )

    def test_changed_test_files_do_not_trigger_entrypoint_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "repo-map").mkdir(parents=True)
            changed = root / "changed-files.txt"
            for test_path in ("tests/test_repo_docs_cli.py", "test/main.py", "scripts/test_imports.py"):
                with self.subTest(path=test_path):
                    changed.write_text(f"{test_path}\n", encoding="utf-8")
                    report = self.validator.ValidationReport(root)
                    self.validator.validate_changed_files(root, changed, report)
                    codes = {issue["code"] for issue in report.warnings}
                    self.assertNotIn("drift.current_state_missing", codes)
                    self.assertNotIn("drift.repo_map_entrypoints_missing", codes)

    def test_finalize_reports_invalid_changes_and_fingerprints_only_repo_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            outside = root.parent / "outside.txt"
            outside.write_text("outside fixture\n", encoding="utf-8")
            (root / "inside.txt").write_text("inside fixture\n", encoding="utf-8")
            changed = root / "changed-files.txt"
            changed.write_text(
                f"inside.txt\n../outside.txt\n{outside.as_posix()}\nC:outside.txt\n",
                encoding="utf-8",
            )

            returncode, payload = self.run_validator_command(
                root, "--changed-files", str(changed), "--finalize",
            )

            self.assertEqual(returncode, 1)
            self.assertIn("drift.changed_files_invalid", {issue["code"] for issue in payload["errors"]})
            self.assertEqual(payload["finalize"]["changed_file_count"], 1)
            self.assertEqual(
                payload["finalize"]["state_fingerprint"],
                self.validator.state_fingerprint(root, ["inside.txt"]),
            )

    def test_fingerprint_ignores_paths_under_outside_symlink_ancestors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            outside = root.parent / "outside"
            outside.mkdir()
            (outside / "fixture.txt").write_text("outside fixture\n", encoding="utf-8")
            try:
                (root / "external").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("symlink privilege unavailable on Windows")
                raise

            expected = self.validator.state_fingerprint(root, [])
            with patch.object(Path, "read_bytes", side_effect=AssertionError("external file was read")):
                self.assertEqual(
                    self.validator.state_fingerprint(root, ["external/fixture.txt"]), expected,
                )

    def test_legacy_dependency_scan_prunes_build_and_hidden_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".fixture"
            root.mkdir()
            live = root / "legacy_live.py"
            live.write_text("", encoding="utf-8")
            (root / "legacy_ignored.py").write_text("", encoding="utf-8")
            (root / "entry.py").write_text("import legacy_live\n", encoding="utf-8")
            src = root / "src"
            src.mkdir()
            for directory in ("node_modules", "target", ".venv", ".hidden", "build"):
                ignored_dir = src / directory
                ignored_dir.mkdir()
                (ignored_dir / "importer.py").write_text(
                    "from legacy_ignored import unused\n", encoding="utf-8"
                )

            self.assertEqual(self.validator.collect_live_legacy_dependencies(root), [live])

    def test_poetry_table_gui_script_and_dotted_target_are_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "cli.py").write_text(
                "class Commands:\n    @staticmethod\n    def run():\n        return 0\n",
                encoding="utf-8",
            )
            (root / "pyproject.toml").write_text(
                "\n".join(
                    [
                        "[project]",
                        'name = "sample"',
                        'version = "0.1.0"',
                        "",
                        "[project.gui-scripts]",
                        'sample-gui = "pkg.cli:Commands.run"',
                        "",
                        "[tool.poetry.scripts]",
                        'sample-poetry = { reference = "pkg.cli:Commands.run", type = "console" }',
                    ]
                ),
                encoding="utf-8",
            )

            scripts = self.validator.extract_console_scripts(root)
            report = self.validator.ValidationReport(root)
            self.validator.validate_registered_entrypoints(root, report)

        self.assertEqual(
            scripts,
            [
                ("sample-gui", "pkg.cli:Commands.run"),
                ("sample-poetry", "pkg.cli:Commands.run"),
            ],
        )
        self.assertEqual(report.errors, [])

    def test_unprovable_imported_dotted_target_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cli.py"
            path.write_text("from somewhere import Commands\n", encoding="utf-8")
            self.assertFalse(
                self.validator.module_exposes_symbol(path, "Commands.nonexistent")
            )

    def test_fingerprint_tracks_symlink_target_and_dirty_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "one.txt").write_text("same\n", encoding="utf-8")
            (root / "two.txt").write_text("same\n", encoding="utf-8")
            link = root / "link.txt"
            try:
                link.symlink_to("one.txt")
                first_link = self.validator.state_fingerprint(root, ["link.txt"])
                link.unlink()
                link.symlink_to("two.txt")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("symlink privilege unavailable on Windows")
                raise
            second_link = self.validator.state_fingerprint(root, ["link.txt"])
            self.assertNotEqual(first_link, second_link)

            submodule = root / "submodule"
            subprocess.run(["git", "init", "-q", str(submodule)], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(submodule),
                    "config",
                    "user.email",
                    "test@example.com",
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(submodule), "config", "user.name", "Test"], check=True
            )
            (submodule / "state.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(submodule), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(submodule), "commit", "-qm", "fixture"], check=True
            )
            clean = self.validator.state_fingerprint(root, ["submodule"])
            (submodule / "state.txt").write_text("dirty\n", encoding="utf-8")
            dirty = self.validator.state_fingerprint(root, ["submodule"])
            self.assertNotEqual(clean, dirty)

    def test_receipt_schema_is_verified_before_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "state" / "repo_docs_finalize.json"
            receipt_path.parent.mkdir(parents=True)
            receipt_path.write_text(
                json.dumps(
                    {
                        "version": 999,
                        "status": "failed",
                        "finalized_at": "not-a-date",
                        "state_fingerprint": "fingerprint",
                        "changed_files": [],
                    }
                ),
                encoding="utf-8",
            )
            report = self.validator.ValidationReport(root)
            self.validator.verify_finalize_receipt(
                receipt_path, [], "fingerprint", report
            )

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("finalize.receipt_schema_invalid", codes)

    def test_receipt_timestamp_requires_timezone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "status": "passed",
                        "finalized_at": "2026-08-24T12:00:00",
                        "state_fingerprint": "fingerprint",
                        "changed_files": [],
                    }
                ),
                encoding="utf-8",
            )
            report = self.validator.ValidationReport(root)
            self.validator.verify_finalize_receipt(
                receipt_path, [], "fingerprint", report
            )

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("finalize.receipt_schema_invalid", codes)

    def test_finalize_changed_files_must_match_git_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(root), "config", "user.name", "Test"], check=True
            )
            (root / "a.txt").write_text("a\n", encoding="utf-8")
            (root / "b.txt").write_text("b\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(root), "add", "a.txt", "b.txt"], check=True
            )
            subprocess.run(
                ["git", "-C", str(root), "commit", "-qm", "fixture"], check=True
            )
            (root / "a.txt").write_text("changed a\n", encoding="utf-8")
            (root / "b.txt").write_text("changed b\n", encoding="utf-8")
            changed_files_path = Path(tmp).parent / f"{root.name}-changed-files.txt"
            changed_files_path.write_text("a.txt\n", encoding="utf-8")
            self.addCleanup(changed_files_path.unlink, missing_ok=True)

            report = self.validator.ValidationReport(root)
            self.validator.validate_git_changed_file_coverage(
                root,
                ["a.txt"],
                changed_files_path,
                root / "state" / "repo_docs_finalize.json",
                report,
            )

        codes = {issue["code"] for issue in report.errors}
        self.assertIn("finalize.changed_files_incomplete", codes)

    def test_git_coverage_supports_repo_profile_below_git_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="Repo Docs 한글 ") as tmp:
            git_root = Path(tmp)
            profile_root = git_root / "profile"
            profile_root.mkdir()
            subprocess.run(["git", "init", "-q", str(git_root)], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(git_root),
                    "config",
                    "user.email",
                    "test@example.com",
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(git_root), "config", "user.name", "Test"], check=True
            )
            (profile_root / "inside.txt").write_text("inside\n", encoding="utf-8")
            (git_root / "outside.txt").write_text("outside\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_root), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(git_root), "commit", "-qm", "fixture"], check=True
            )
            (profile_root / "inside.txt").write_text(
                "changed inside\n", encoding="utf-8"
            )
            (git_root / "outside.txt").write_text("changed outside\n", encoding="utf-8")

            observed, status = self.validator.collect_git_changed_files(profile_root)

        self.assertEqual(status, "ok")
        self.assertEqual(observed, {"inside.txt"})

    def test_collect_git_changed_files_includes_staged_diff_and_both_rename_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp) / "repo"
            (repo_root / "docs").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo_root)], check=True)
            subprocess.run(
                ["git", "-C", str(repo_root), "config", "user.email", "test@example.com"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(repo_root), "config", "user.name", "Test"],
                check=True,
            )
            settings = repo_root / "settings.yaml"
            settings.write_text("value: old\n", encoding="utf-8")
            note = repo_root / "docs" / "NOTE.md"
            note.write_text("# Canonical Note\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_root), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(repo_root), "commit", "-qm", "initial"],
                check=True,
            )

            # Stage a change and revert working copy to HEAD; --cached union must still report it.
            settings.write_text("value: new\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_root), "add", "settings.yaml"], check=True)
            settings.write_text("value: old\n", encoding="utf-8")

            # Rename a canonical doc; --no-renames must report both source and destination.
            subprocess.run(
                ["git", "-C", str(repo_root), "mv", "docs/NOTE.md", "NOTE.md"],
                check=True,
            )

            observed, status = self.validator.collect_git_changed_files(repo_root)

        self.assertEqual(status, "ok")
        self.assertEqual(observed, {"settings.yaml", "docs/NOTE.md", "NOTE.md"})

    def test_git_coverage_excludes_default_list_alias_only_under_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            default_list = root / self.validator.DEFAULT_CHANGED_LIST
            default_list.parent.mkdir(parents=True)
            temporary_list = root.parent / "changed-list.txt"
            temporary_list.write_text("guide.md\n", encoding="utf-8")
            for target, expected in (
                ("state/local-list.txt", []),
                ("extra.md", ["finalize.changed_files_incomplete"]),
            ):
                with self.subTest(target=target):
                    default_list.unlink(missing_ok=True)
                    (root / target).touch()
                    try:
                        default_list.symlink_to(root / target)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            self.skipTest("symlink privilege unavailable on Windows")
                        raise
                    report = self.validator.ValidationReport(root)
                    observed = {"guide.md", target, self.validator.DEFAULT_CHANGED_LIST}
                    with patch.object(self.validator, "collect_git_changed_files", return_value=(observed, "ok")):
                        self.validator.validate_git_changed_file_coverage(
                            root, ["guide.md"], temporary_list,
                            root / self.validator.DEFAULT_FINALIZE_RECEIPT, report,
                        )
                    self.assertEqual([issue["code"] for issue in report.errors], expected)


if __name__ == "__main__":
    unittest.main()
