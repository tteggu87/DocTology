---
status: Active
source_of_truth: false
last_updated: 2026-12-04
superseded_by: N/A
---

# Impact summary

## Changed

SQLite-enabled vaults can save ONNX settings, refresh vectors through the loop,
and query lexical and semantic candidates with `--mode auto`. Bootstrap copies
the portable retrieval helpers and generates only the wiki-only profile. The
three skills ship with their own instructions and supporting files.

- `.agents/skills/llm-wiki-bootstrap/SKILL.md`
- `.agents/skills/llm-wiki-bootstrap/references/three-layer-file-contract.md`
- `.agents/skills/llm-wiki-bootstrap/results.tsv`
- `.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/refresh_duckdb_analytics.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/reindex_sqlite_operational.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/verify_three_layer_drift.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py`
- `.agents/skills/llm-wiki-loop/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/evidence/2026-12-04-skills-onnx-hardening.md`
- `docs/evidence/README.md`
- `docs/plans/2026-12-04-skills-onnx-hardening.md`
- `docs/plans/README.md`
- `docs/repo-map/MODULES.md`
- `tests/test_distribution.py`
- `tests/test_wiki_sqlite_index.py`
- `tests/test_wiki_sqlite_semantic.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The installer still distributes exactly three skills. The existing loop calls
the vault's retrieval CLI after the canonical writer finishes. No new loop gate,
Studio backend, or dashboard change was required.

## Legacy split

Archived ontology profiles are rejected before scaffold writes. The three-layer
file contract now identifies its historical layout. Existing vaults retain
their copied scripts and can use the search modes in their local CLI.

## Wiki memory

The [maintenance log](../wiki/_meta/log.md) links to the
[verification record](evidence/2026-12-04-skills-onnx-hardening.md).

## Remaining Drift

Platform testing covered macOS arm64. The real-model checks used CPU inference
with local MiniLM and E5 artifacts. The Python suite still emits existing
SQLite connection cleanup warnings.

## Validator Summary

The bundled Repo Docs validator ran against the isolated commit candidate with
its changed-file list, `--finalize`, and `--verify-finalized`. Both checks
reported zero errors and zero warnings. The
[verification record](evidence/2026-12-04-skills-onnx-hardening.md) records the
self-contained skill checks and CLI results.
