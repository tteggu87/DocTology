---
status: Active
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Impact summary

## Changed

Option C adds the [standard-library Repo Docs Agent CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py) for context compilation, change classification, drift detection, and completion gates. The bundled [optional harness](../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml) supplies checks and benchmark examples for projects to adapt. The CLI delegates scaffold, retrieval, validation and dogfood behavior to the owning scripts. The existing validator continues to own the completion receipt. The [CLI regression suite](../tests/test_repo_docs_cli.py) runs commands with Python site packages disabled. The [maintenance log](../wiki/_meta/log.md) records the new workflow.

- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `tests/test_distribution.py`
- `tests/test_repo_docs_cli.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The [portal](README.md) routes to the [current state](CURRENT_STATE.md) and the [repository map](repo-map/README.md). The [distribution manager](../scripts/manage_skills.py) installs the three complete skill trees. The [retrieval implementation](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py) owns SQLite indexing and queries. The [wiki reading index](../wiki/_meta/index.md) links to canonical docs.

## Remaining Drift

Flat ADRs and other documented legacy locations remain supported. Derived retrieval candidates still require a canonical Markdown read. Drift detection covers registered entrypoints, local Markdown links in current-state and repo-map docs, module coverage, and recorded live legacy dependencies. The harness template is available for project adoption.

## Validator Summary

Verification covers the distribution inventory, the Repo Docs and distribution tests, the full unit suite, and the read-only dogfood inventory. The live CLI checks exercise orientation, drift detection, and the finalization and receipt-verification pair. The exact Git change list is supplied to the validator, which requires zero errors and warnings for finalization and verifies the receipt against the final file contents.
