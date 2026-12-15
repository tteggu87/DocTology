---
name: repo-docs-intelligence-bootstrap
description: Use when a repository needs one lightweight repository memory profile that evolves with the codebase to reduce drift, prevent structural mistakes, and keep current repository truth plus durable working context explicit. Trigger for requests to refresh current-state or architecture docs from live code, classify or archive older docs, create or update a root AGENTS.md, introduce or maintain minimal glossary/manifests/handlers/policies/schemas/capabilities, or preserve analysis/plans/reviews in a small wiki memory layer without rewriting the runtime.
---

# Repo Docs + Intelligence Bootstrap

Keep code, current docs, contracts, and durable context aligned so the next
agent can locate the live entrypoint, its contract, and supporting evidence.

## Scope and references

Choose the workflow by impact. **Fast path** covers discovery, tests, and local
fixes that preserve documented behavior, entrypoints, architecture, and contracts.
Run focused tests and lint for edits. Use read-only validation and retrieval
`status`, `search`, or `doctor` as needed. Skip scaffolding and receipts.
**Full gate** covers bootstrapping, structural, entrypoint or contract changes,
and milestone closeout. Sync affected surfaces and finalize after the last edit.

- Use the [workflow guide](references/workflow-guide.md) for checks, governance, and handoff.
- Use the [retrieval and template catalog](references/retrieval-and-templates.md) for SQLite and scaffold assets.

`<SKILL_DIR>` is the directory containing this `SKILL.md`. The CLI runs with
Python's standard library. On Windows, use your active environment's `python`.

```bash
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --help
```

Run `orient` before editing and `impact` afterward. Use `verify --impacted`
for configured feature checks, `loop start|step|steer` for bounded verification
rounds, and `drift` plus `gate --finalize` for full-gate changes.
Read the `loop step` continuation decision. Pass `--user-input-waiting` to yield
before running checks. Get scoped JSON help with `<command> --help-json`.

```bash
python3 -S "<SKILL_DIR>/scripts/bootstrap_repo_docs.py" --repo-root "<path>" --profile full --retrieval on --intelligence on
```

Bootstrap creates missing files and runs read-only validation. Use `--dry-run`
to preview changes. If `AGENTS.md` exists, the report offers an optional snippet.

## Unified profile contract

Maintain the following surfaces together. Extend existing files and keep their
stable identities.

| Surface | Responsibility |
| --- | --- |
| Root `AGENTS.md` | Working rules, reading order, documentation expectations, and definition of done |
| `docs/` | Current architecture, boundaries, integration guidance, decisions, and verification records |
| `intelligence/` | Machine-readable terms, actions, datasets, policies, schemas, and capability bindings |
| `wiki/` | Derived analyses, source notes, decisions, open questions, and cross-session reading routes |

Use the [root AGENTS template](assets/AGENTS.template.md) to route to project
checks and source files. Reserve nested `AGENTS.md` for independent operating
roots outside `docs/`, `wiki/`, and `intelligence/`.

## Documentation Authority Lifecycle

Separate **descriptive truth** (what runs) from **normative truth** (what must hold):

- **Descriptive:** live code, registered entrypoints, and tests establish current runtime behavior.
- **Normative:** current canonical docs and accepted ADRs, intelligence contracts, and policies define required structure, contracts, and rules.
- **Supporting / derived:** implementation plans, evidence, and reviews record work and verification; wiki pages preserve derived explanations (`source_of_truth: false`); derived search indexes only select files to read.

Do not rewrite normative contracts or docs to justify broken code. Fix code when
it violates a contract or policy; fix docs or wiki when they lag live behavior;
update contracts only with explicit approval; record unresolved conflicts and
ask when intent is unclear. An implementation plan does not establish completion,
a review records its disposition, and a wiki decision links to its canonical
decision. See the [workflow guide](references/workflow-guide.md#authority-and-conflict-resolution)
for the conflict resolution matrix.

The Repo Docs profile always creates the complete operating scaffold for a
new repository. Provide README indexes for `docs/adr/`, `docs/plans/`,
`docs/evidence/`, `docs/reviews/`, `docs/repo-map/`, `docs/archive/`, and
`wiki/decisions/`. The portal should expose the available roles. Create a
record when the work warrants it, and leave the index alone otherwise.

| Change or work shape | Durable record |
| --- | --- |
| Small behavior or wording change | Update the affected canonical doc when needed |
| Reusable investigation or comparison | Sourced analysis in `wiki/analyses/` |
| Durable structural, authority, or compatibility decision | ADR, optionally with a derived wiki explanation |
| Multi-stage or multi-file implementation | Plan with one current next action while active |
| Performance, security, compatibility, or completion claim | Evidence with commands, environment, results, limitations, and target fingerprint |
| Internal or external patch review | Reviewed target, findings, disposition, and supporting evidence |
| Entrypoint, module, or data-flow change | Focused repo-map update |

Existing flat ADR files such as `docs/ADR_*.md`, flat plans such as
`docs/*PLAN*.md`, and stable custom locations remain compatible legacy inventory.
Classify a document by role without moving it merely for layout consistency.
When extending existing records, do not migrate them or rename existing manifest keys
for cosmetic consistency. Standard locations and portable frontmatter identify
new records without a special activation marker.

Track decision governance separately from implementation progress. Decision
statuses are `proposed`, `accepted`, `implemented`, `superseded`, `rejected`,
and `deferred`. Implementation statuses are `not_started`, `in_progress`,
`verified`, and `partial`. Use `accepted` plus `verified` when both have
support. Preserve an established `implemented` decision status where used.

## Repo Memory Link Contract

Use portable Markdown links as the default in both `docs/` and `wiki/`. Link
to the canonical doc, manifest, schema, code, test, or source page with
descriptive text. Put supporting links beside the claim they support and
state the scope of the evidence when it affects the conclusion.

For a page in the target repository's `wiki/analyses/` directory, use paths such as these.

```markdown
[Current architecture](../../docs/ARCHITECTURE.md)
[Runtime implementation](../../src/runtime.py)
```

Treat existing Obsidian wikilinks as supported legacy input. Keep historical
links working. Use relative Markdown links for new or materially rewritten
Repo Docs memory pages. The separate Obsidian-first bootstrap uses wikilinks
in its generated vaults.

Before substantial work, read the target repository's `AGENTS.md`,
then `docs/README.md`, `docs/CURRENT_STATE.md`, `wiki/_meta/index.md`, and
the newest relevant entries in `wiki/_meta/log.md`, in that order. Follow
relevant local links for at most 2 additional hops, with at most 12 pages total.
Stop when links lead to unrelated, historical, or duplicate evidence. Record
the reading path in the handoff or maintenance log and verify wiki claims
against the linked canonical files.

## Implement a repository change

### Establish ownership

Identify the live entrypoints, source-of-truth files, affected datasets, and
legacy dependencies before editing. Resolve competing CLI claims from package
registration, callable targets, imports, and actual operator use. Document
delegating wrappers as secondary entrypoints.

Classify imported, delegated, or operator-required legacy paths as live
transitional support. For superseded material, record the archive status,
date, and replacement. Preserve existing active decision and review locations.
The workflow guide includes the archive banner and classification checklist.

### Update the smallest contract

Start from the glossary term, then its action or dataset contract, the policy
or SQL contract, and the Python implementation link. Extend existing keys and
capability names when they already express the intended meaning.

- YAML carries terms, relationships, and contracts.
- SQL describes schema or materialization and identifies its authority.
- Policies describe gates and stopping conditions.
- Python executes the behavior. A registry loader or thin command can link
  actions to existing functions.

### Refresh current docs and orientation

Use `docs/README.md` to route readers to the current state, architecture,
layers, integration guide, roadmap, and impact summary. Verify providers,
defaults, runtime paths, ownership, and schema against the live repository.
Use the [synchronization checklist](references/workflow-guide.md#8-synchronize-code-docs-guidance-and-memory-in-the-same-task)
to identify affected files and record which related surfaces were checked.

Populate `docs/repo-map/` to the depth the repository needs.

- `README.md` links the four focused maps.
- `ENTRYPOINTS.md` distinguishes canonical entrypoints and operator wrappers.
- `MODULES.md` identifies owners and still-live legacy modules.
- `DATA_FLOW.md` shows primary flow, side effects, and gates.
- `SYMBOL_GRAPH.md` records high-impact symbols, callers, callees, and risks.

Use live registrations, imports, tests, and code navigation to support the
map. A focused symbol summary should describe its coverage. Link the repo
map from `wiki/_meta/index.md`.

### Maintain durable memory

Use `wiki/_meta/index.md` for reading routes and `wiki/_meta/log.md` for
meaningful maintenance events and follow-ups. Keep source notes in
`wiki/sources/`. Create stable concepts and workstreams in `wiki/concepts/`
and `wiki/projects/` as needed. Keep analyses and derived decision summaries
traceable to their canonical sources.

When evidence is incomplete, record assumptions, unresolved conflicts, and
the next checks. Keep evidence confidence separate from implementation
readiness. Mark conflicting wiki claims stale or open and update the owning
canonical surface first.

## Validate and report

Use the CLI gate to run the harness and validator together. When running
project checks separately, use the repository-local validator if available
or the bundled skill validator at `"<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py"`.
Pass `--repo-root` and supply a changed-file list when available. Report
warnings and errors. If validation is unavailable, describe the cause and the
scope of the manual check.

Validation checks Python entrypoints in `pyproject.toml` and performs lightweight
target and documentation checks for root `package.json` `bin` and `Cargo.toml`
`[[bin]]` registrations. It checks Python symbol exposure for `intelligence/`
`implementation` links with the AST. Lifecycle checks cover the scaffold,
portal links, record IDs, statuses, supersession, implementation evidence,
canonical decision sources, and plan next actions. Read the code and records
to assess what the evidence supports.

After the last intended change, use `gate --finalize` and
`gate --verify-finalized`. When validating directly after separate project
checks, pass the receipt options to the validator.

```bash
python3 -S "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root . --changed-files "<path-list>" --finalize
python3 -S "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root . --changed-files "<path-list>" --verify-finalized
```

Use a normalized, duplicate-free, newline-delimited list matching tracked and
untracked Git changes after the [gate exclusions](references/workflow-guide.md#10-run-the-validator-as-a-self-check).
Name every changed path under `## Changed` in `docs/IMPACT_SUMMARY.md`, fill its
required sections, and resolve warnings before finalization.

The state-bound receipt defaults to `state/repo_docs_finalize.json`. Verify
the receipt against the final file contents. A later change to a listed
file requires running the gate again. Keep the receipt machine-written.

Report the changed docs, contracts, and memory pages, the related files
checked, intentional legacy, resolved and outstanding drift, and validator
results. Use the [handoff format](references/workflow-guide.md#reporting-format)
for the full report and impact summary.

## Derived Repo Docs Retrieval

Include the five bundled retrieval files in the target repository's `scripts/`
directory. Keep `repo_docs_query.sh` executable.

| File | Role |
| --- | --- |
| `repo_docs_retrieval.py` | Portable rebuild, status, doctor, search, batch search, traversal |
| `repo_docs_query.sh`, `repo_docs_query.ps1` | Optional native SQLite readers |
| `repo_docs_search.sql`, `repo_docs_traverse.sql` | Shared native search and traversal queries |

The disposable `state/repo_docs_index.sqlite` indexes root `AGENTS.md`,
`docs/**/*.md`, and `wiki/**/*.md`. Use CodeGraph, LSP, or `rg` for source
navigation. Keep retrieval non-blocking and report a failed refresh separately
from docs validation.

Run `status` before substantial discovery. Search and traversal return
`freshness: unchecked` candidates with source locations. Reopen the Markdown
before relying on it. Run `doctor` for content-exact verification.
Python `search` and `search-batch` support `--mode terms` (the default) and
`--mode literal`, which uses the same trigram and fallback semantics as the
native SQLite wrappers. Only `rebuild` writes the index. Use `rebuild --no-trigram`
when a compact token index is needed. See the [retrieval guide](references/retrieval-and-templates.md#retrieval-commands).
