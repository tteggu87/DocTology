---
status: Active
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Impact summary

## Changed

Batch A added the non-destructive [Repo Docs bootstrap](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py) with profile, retrieval and intelligence options. The [validator](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py) now checks root Python, Node and Cargo registrations, uses Python AST symbol exposure for intelligence implementation links and detects drift across more source extensions. [Python retrieval](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py) supports literal searches with native SQL semantics. The [dogfood runner](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py) counts standard ADRs and prunes common build and dependency directories from its default fingerprint.

Batch B aligned the [skill contract](../.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md) and references, appended authority, finalization and retrieval fixtures to the [eval catalog](../.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json), and extended [installation coverage](../tests/test_distribution.py). The [current state](CURRENT_STATE.md), [integration guide](SKILLS_INTEGRATION.md), [module map](repo-map/MODULES.md) and [maintenance log](../wiki/_meta/log.md) record the resulting workflow.

Batch C condensed the [root AGENTS template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md) from 94 to 65 lines, with project checks and separate Fast path and Full gate criteria. The [workflow guide](../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md) carries the detailed decisions. Evals 13 and 14 cover a local percentage boundary fix and correction of stale configuration defaults using live code and tests. The dogfood inventory now guards standard ADR collection consistently with other optional surfaces.

- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_authority_lifecycle/FIXTURE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_authority_lifecycle/docs/adr/ADR-0001-storage-boundary.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_authority_lifecycle/docs/plans/2026-12-01-storage-migration.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_authority_lifecycle/src/storage.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_authority_lifecycle/wiki/decisions/storage-boundary.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_bootstrap_retrieval/FIXTURE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_bootstrap_retrieval/bin/tool.js`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_bootstrap_retrieval/docs/ADR_001_LEGACY.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_bootstrap_retrieval/package.json`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_code_truth_vs_stale_doc/FIXTURE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_code_truth_vs_stale_doc/docs/CURRENT_STATE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_code_truth_vs_stale_doc/src/config.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_code_truth_vs_stale_doc/tests/test_config.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_code_truth_vs_stale_doc/wiki/analyses/2026-10-01-config-defaults.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_finalize_gate/FIXTURE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_finalize_gate/docs/CURRENT_STATE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_finalize_gate/docs/IMPACT_SUMMARY.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_finalize_gate/docs/README.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_finalize_gate/src/service.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_small_fix_restraint/AGENTS.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_small_fix_restraint/FIXTURE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_small_fix_restraint/docs/CURRENT_STATE.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_small_fix_restraint/src/math_utils.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/evals/files/fixture_repo_small_fix_restraint/tests/test_math_utils.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/MODULES.md`
- `tests/test_distribution.py`
- `tests/test_repo_docs_bootstrap.py`
- `tests/test_repo_docs_dogfood.py`
- `tests/test_repo_docs_intelligence_validator.py`
- `tests/test_repo_docs_retrieval.py`
- `wiki/_meta/log.md`

## Checked Not Changed

Reviewed the [portal](README.md), [architecture](ARCHITECTURE.md), [layer boundaries](LAYERS.md), [entrypoint map](repo-map/ENTRYPOINTS.md), [data flow](repo-map/DATA_FLOW.md) and [wiki reading index](../wiki/_meta/index.md). Their distribution and ownership descriptions still apply. The [distribution manager](../scripts/manage_skills.py) already installs the three complete skill trees. The [shared native search SQL](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_search.sql) defines the literal semantics used by the Python search path.

## Remaining Drift

The documented Repo Docs workflow and its owning implementation are aligned in this change set. Legacy flat ADRs remain supported in place. SQLite builds with token FTS alone use the documented literal fallback. Search candidates still require a canonical Markdown read.

## Validator Summary

The verification set includes `python3 scripts/manage_skills.py check`, the Repo Docs and distribution tests, the full unit suite, and the read-only dogfood inventory. Dogfood's validator runs without a changed-file list, so it reports an advisory about limited drift checks.

The final gate uses the exact tracked and untracked Git paths in `state/repo-docs-changed.txt`. `--finalize` requires zero errors and warnings and writes `state/repo_docs_finalize.json`. `--verify-finalized` checks the receipt against the final contents of every listed path.
