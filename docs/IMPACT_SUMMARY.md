---
status: Active
source_of_truth: false
last_updated: 2026-12-04
superseded_by: N/A
---

# Impact summary

## Changed

Generated vaults now bind semantic vector reuse to the full model contents
and deterministic preprocessing. Vault configuration updates and SQLite
transitions coordinate writers, and each search lane applies its result limit
after deduplication.

- `.agents/skills/llm-wiki-bootstrap/SKILL.md`
- `.agents/skills/llm-wiki-bootstrap/references/scaffold-spec.md`
- `.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/vault_config_lock.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py`
- `.agents/skills/llm-wiki-loop/SKILL.md`
- `README.md`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/evidence/2026-12-04-onnx-review-remediation.md`
- `docs/evidence/README.md`
- `docs/plans/2026-12-04-onnx-review-remediation.md`
- `docs/plans/README.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `docs/reviews/2026-12-04-skills-onnx-hardening.md`
- `docs/reviews/README.md`
- `tests/test_wiki_sqlite_index.py`
- `tests/test_wiki_sqlite_retrieval.py`
- `tests/test_wiki_sqlite_semantic.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The installer continues to distribute three skills. The loop uses the vault's
own retrieval CLI. Studio, the certification gates and the SQLite index schema
retain their existing interfaces.

## Legacy split

The first refresh after updating older helpers replaces their vectors. Finish
old configuration commands before deploying the cooperating helpers. Existing
user JSON survives an explicitly forced SQLite-off transition.

## Wiki memory

The [maintenance log](../wiki/_meta/log.md) points to the
[verification record](evidence/2026-12-04-onnx-review-remediation.md).

## Remaining Drift

The CPU checks ran on macOS. The Windows lock branch remains unverified on a
Windows host. Inspecting inline ONNX graph data adds peak memory and elapsed
time even for a refresh that can reuse all document vectors.

## Validator Summary

The verification record lists the repository suite, real model rerun and Repo
Docs result on the isolated candidate. Existing SQLite connection cleanup
warnings continue to appear in the Python tests.
