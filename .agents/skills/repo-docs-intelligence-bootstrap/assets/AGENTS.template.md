# AGENTS.md

## Reading order

1. Read `AGENTS.md`, then `docs/README.md`, then `docs/CURRENT_STATE.md`.
2. Read `wiki/_meta/index.md`, then the relevant entries in `wiki/_meta/log.md`.
3. Follow relevant local links at most 2 additional hops and read at most 12 pages total.
   Stop when the live owner, affected contract, and needed checks are clear.

Keep derived retrieval non-blocking. When available, run
`python scripts/repo_docs_retrieval.py --repo-root . status` before searching or
traversing. Treat results as candidates and reopen the canonical Markdown before
relying on them. Use `doctor` for content-exact index verification.
Use CodeGraph, LSP, or `rg` for code navigation.

## Invariants & authority order

Resolve disagreements in this authority order.

1. Live code, registered entrypoints, and tests.
2. Current canonical docs and accepted ADRs.
3. Intelligence contracts.
4. Plans, evidence, and reviews.
5. Derived `wiki/` memory.
6. Derived search indexes.

- Keep YAML for contracts, SQL for schemas, policy files for gates, and Python
  or other application code for execution. Keep legacy paths visible and
  preserve them unless removal is authorized.
- Mark `wiki/` memory as derived with `source_of_truth: false` and link it to
  canonical sources. Use descriptive relative Markdown links in new or
  rewritten pages and continue to read existing `[[wikilinks]]`.
- Maintain the index READMEs for the complete Repo Docs scaffold.
  Do not create placeholder ADRs, plans, evidence, reviews, or decisions.
- Add a nested `AGENTS.md` only at an independent operating root with its own
  build, test, deployment, or safety boundary.
  Do not add folder-specific `AGENTS.md` files under `docs/`, `wiki/`, or `intelligence/`.
  Route from the root to the relevant docs and contracts.

## Two-gear workflow

Use the bundled `repo_docs.py orient` before edits and `impact` after edits.
`repo_docs.py gate` runs checks from the optional `intelligence/policies/harness.yaml` and validates Repo Docs.

**Fast path** covers exploration, tests, and local fixes that preserve contracts,
entrypoints, and architecture. Run focused code tests and lint for edits and use
read-only Repo Docs validation as needed. Skip unrelated docs and ADRs.
Reserve `--finalize` and receipts for the full gate.

**Full gate** covers structural, entrypoint, contract, or milestone changes.
Assess impact and sync the smallest affected canonical contract first. Use
`docs/README.md`, `docs/repo-map/README.md`, and the skill's
`references/workflow-guide.md` for detailed checklists. Update
`docs/IMPACT_SUMMARY.md` and `wiki/_meta/log.md`, then finalize and verify after
the last edit.

## Verification harness (Done when)

- **Code & domain checks** pass. Run `<replace with project test, lint, and benchmark commands>`
  using the scope of the selected workflow.
- **Repo Docs gate** uses the local `scripts/validate_repo_docs_intelligence.py`
  with `--repo-root .` or the bundled skill validator if the local copy is absent.
  For the full gate, pass `--changed-files <exact-list> --finalize` with a
  newline-delimited file of exact changed paths. Match tracked and untracked Git
  changes when available, omitting the list and receipt. Name every listed path
  under `## Changed` in the impact summary.
  Require zero warnings and errors, then run `--verify-finalized` with the
  same list to confirm `state/repo_docs_finalize.json` matches the final files.
