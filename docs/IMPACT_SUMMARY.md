---
status: Active
source_of_truth: false
last_updated: 2026-12-04
superseded_by: N/A
---

# Impact summary

## Changed

The generated vault keeps blank Markdown chunks in the lexical index. Semantic
coverage and ranking use nonblank chunks. Refresh checks the model's input
bounds and runtime dependencies before reporting reusable vectors ready.
Inference uses verified temporary copies of the model, tokenizer and external
inference weights.
Token-level CLS pooling uses the first attended token and refreshes older
CLS vectors once.

SQLite mode changes and vault retrieval writers share a persistent lock.
Existing Markdown, wiki metadata and saved ONNX settings survive mode switches.
CI installs the ONNX dependencies in a separate job for synthetic regression tests.

- `.agents/skills/llm-wiki-bootstrap/SKILL.md`
- `.agents/skills/llm-wiki-bootstrap/references/scaffold-spec.md`
- `.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/raw_retrieval.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/reindex_sqlite_operational.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/vault_config_lock.py`
- `.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py`
- `.agents/skills/llm-wiki-loop/SKILL.md`
- `.github/workflows/ci.yml`
- `README.md`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `docs/reviews/2026-12-04-onnx-remediation-followup.md`
- `docs/reviews/README.md`
- `tests/test_wiki_sqlite_index.py`
- `tests/test_wiki_sqlite_retrieval.py`
- `tests/test_wiki_sqlite_semantic.py`
- `tests/test_wiki_workflow_gate.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The installer still distributes three skills. Existing SQLite schemas remain
compatible with the four updated helpers. Studio and wiki certification retain
their current entrypoints. Schema-free raw collections can still build a
standalone raw index.

## Legacy split

An existing vault can upgrade its retrieval helpers without overwriting
scaffold documents. Complete writes from older helpers before a mode switch.
External-data models rebuild their vectors once under the new artifact
identity. The stable lock file remains in place across on/off transitions.

## Wiki memory

The [maintenance log](../wiki/_meta/log.md) links to the
[follow-up review and patch verification](reviews/2026-12-04-onnx-remediation-followup.md).

## Remaining Drift

The transition and model checks ran on macOS. Windows concurrency and the
new job's remote CI execution remain unverified. Model and weight snapshots
consume local disk space during inference. A tokenizer that discards all the
tokens of nonblank Markdown still reports a semantic refresh error.

## Validator Summary

The isolated change set passed the Repo Docs final and receipt verification
checks. The full Python 3.12 suite with the local E5 model passed all 491 tests.
See the [patch verification](reviews/2026-12-04-onnx-remediation-followup.md#patch-verification)
for independent CLI results.
