---
name: repo-docs-intelligence-bootstrap
description: Use when a repository needs one lightweight repository memory profile that evolves with the codebase to reduce drift, prevent structural mistakes, and keep current repository truth plus durable working context explicit. Trigger for requests to refresh current-state or architecture docs from live code, classify or archive older docs, create or update a root AGENTS.md, introduce or maintain minimal glossary/manifests/handlers/policies/schemas/capabilities, or preserve analysis/plans/reviews in a small wiki memory layer without rewriting the runtime.
---

# Repo Docs + Intelligence Bootstrap

Use this skill to keep an existing repository's code, current documentation,
machine contracts, and durable working context aligned. A structural change
should leave the next agent able to locate the live entrypoint, its contract,
the reason for the change, and the evidence for its current state.

## Scope and references

Choose the workflow by impact. **Fast path** covers discovery, tests, and local
fixes that preserve documented behavior, entrypoints, architecture, and contracts.
Run focused tests and lint for edits. Use read-only validation and retrieval
`status`, `search`, or `doctor` as needed. Skip scaffolding and receipts.
**Full gate** covers bootstrapping, structural, entrypoint or contract changes,
and milestone closeout. Sync affected surfaces and finalize after the last edit.

- For discovery checklists, change-to-file mappings, validator invocations, and
  the handoff format, read the [workflow guide](references/workflow-guide.md).
- For SQLite setup, retrieval commands, scripts, and ready-to-adapt templates,
  use the [retrieval and template catalog](references/retrieval-and-templates.md).
- The target repository owns its naming and layout. Bundled files are starting
  points for an initial scaffold or a missing document.

Bootstrap the target with one command. `<SKILL_DIR>` is the directory containing
this `SKILL.md`.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_repo_docs.py" --repo-root <path> --profile full --retrieval on --intelligence on
```

The command creates only missing files and runs read-only validation afterward.
Use `--profile minimal` for the core scaffold or `--dry-run` to preview writes.

## Unified profile contract

Maintain the following surfaces together. Extend existing files and keep their
stable identities.

| Surface | Responsibility |
| --- | --- |
| Root `AGENTS.md` | Working rules, reading order, documentation expectations, and definition of done |
| `docs/` | Current architecture, boundaries, integration guidance, decisions, and verification records |
| `intelligence/` | Machine-readable terms, actions, datasets, policies, schemas, and capability bindings |
| `wiki/` | Derived analyses, source notes, decisions, open questions, and cross-session reading routes |

Discover the actual package root, scripts, registrations, live imports, tests,
CI, contracts, and memory before writing guidance. Keep root `AGENTS.md` a
50–70-line router pairing project tests, lint, and benchmarks with the Repo Docs
gate. Route `docs/`, `wiki/`, and `intelligence/` to their source files from
the root. Do not create folder-specific `AGENTS.md` files there. Reserve nested
`AGENTS.md` for independent operating roots with their own build, test, deploy,
or safety boundary. Map other important directories in the repo map.

## Documentation Authority Lifecycle

Resolve disagreements in the following order.

1. live code, registered entrypoints, and tests establish what runs
2. current canonical docs and accepted ADRs explain structure and decisions
3. intelligence contracts define terms, actions, datasets, schemas, and bindings
4. implementation plans, evidence, and reviews record intentions, verification, and findings
5. wiki decisions, analyses, and sources preserve derived explanations
6. derived search indexes select files to read

Check the higher authority and resolve or record the discrepancy in the same
task. An implementation plan does not establish completion. A review records
its disposition. A wiki decision links to the canonical decision and keeps
`source_of_truth: false`.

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

Add a single maintenance entrypoint when operators need a stable order for
existing scripts. Keep execution in their owning modules. Update the affected
ADR or plan, implementation, evidence, current docs, derived memory, and
impact summary as the change progresses.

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

Run the repository-local validator when available. Otherwise run the
bundled skill validator at `"<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py"`
against the target repository with `--repo-root`. Supply a changed-file list
when it can be derived. Report warnings and errors. If neither validator runs,
report the cause and describe the scope of the manual check.

Validation checks Python entrypoints in `pyproject.toml` and performs lightweight
target and documentation checks for root `package.json` `bin` and `Cargo.toml`
`[[bin]]` registrations. It checks Python symbol exposure for `intelligence/`
`implementation` links with the AST. Lifecycle checks cover the scaffold,
portal links, record IDs, statuses, supersession, implementation evidence,
canonical decision sources, and plan next actions. Read the code and records
to assess what the evidence supports.

For the full gate, run the selected validator after the last intended change.
The following commands use the bundle.

```bash
python3 "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root . --changed-files <path-list> --finalize
python3 "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root . --changed-files <path-list> --verify-finalized
```

Use a normalized, duplicate-free, newline-delimited list matching tracked and
untracked Git changes, excluding the list itself and the receipt. Name every
changed path under `## Changed` in `docs/IMPACT_SUMMARY.md`. Fill its required
sections and resolve warnings before finalization.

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
