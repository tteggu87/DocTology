# AGENTS.md

## Reading order

1. Read `AGENTS.md`, then `docs/README.md`, then `docs/CURRENT_STATE.md`.
2. Read `wiki/_meta/index.md` and relevant entries in `wiki/_meta/log.md`.
3. Follow relevant local links at most 2 additional hops and read at most 12 pages total.

Keep `repo_docs_retrieval.py` non-blocking. Use `status` when available and reopen source Markdown before relying on results.
Use CodeGraph, LSP, or `rg` for code navigation.

## Invariants & authority order

1. Live code, registered entrypoints, and tests.
2. Current canonical docs and accepted ADRs.
3. Intelligence contracts.
4. Plans, evidence, and reviews.
5. Derived `wiki/` memory.
6. Derived search indexes.

- Use YAML for contracts, SQL for schemas, policy files for gates, and application code for execution.
- Mark `wiki/` memory `source_of_truth: false`. Use descriptive relative Markdown links to canonical sources and keep existing wikilinks readable.
- Maintain index READMEs for the complete Repo Docs scaffold. Do not create placeholder ADRs, plans, evidence, reviews, or decisions.
- Add nested guidance only at independent operating roots with their own build, test, deploy, or safety boundary.
- Do not add folder-specific `AGENTS.md` files under `docs/`, `wiki/`, or `intelligence/`.

## Two-gear workflow

**Fast path** covers discovery and local fixes that preserve contracts, entrypoints, and architecture. Run focused tests and lint for edits.
**Full gate** covers structural, entrypoint, contract, or milestone changes. Sync affected docs, `docs/IMPACT_SUMMARY.md`, and `wiki/_meta/log.md`.

### Workflow (Repo Docs CLI)

- Use `python3 -S "<SKILL_DIR>/scripts/repo_docs.py"` from the repository root (`python` on Windows). Replace `<SKILL_DIR>` with the installed skill directory. Run `repo_docs.py orient` before edits and `repo_docs.py impact` afterward.
- Follow `next_actions` to `repo_docs.py verify --impacted` for configured checks. For full-gate changes, run `repo_docs.py gate --finalize` after the last edit. Use `repo_docs.py --help` for options.

## Verification harness (Done when)

- Run `<replace with project test, lint, and benchmark commands>` for the selected workflow.
- Require zero validator errors and warnings. Use the repository-local validator or the bundled skill validator.
- For the full gate, name every changed path under `## Changed` in the impact summary. Run `--finalize` after the last edit and confirm the receipt with `--verify-finalized`.
