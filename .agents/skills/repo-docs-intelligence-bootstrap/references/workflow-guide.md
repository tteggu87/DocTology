# Repository maintenance workflow

Use these checklists when bootstrapping a repository, changing structure,
entrypoints, or contracts, or closing a milestone. For fast path
discovery and isolated edits that preserve documented behavior and contracts,
use focused checks and read-only discovery. Skip scaffolding and finalization.
For the authority order and reading limits, see the [skill](../SKILL.md).
Paths in the checklists refer to the target repository. Bundled asset and
script paths start at `<SKILL_DIR>`, the directory containing this skill's
`SKILL.md`.

## Agent CLI

Run `python3 -S "<SKILL_DIR>/scripts/repo_docs.py"` with `--repo-root <path>`
(default `.`). Start with `orient`, edit, then run `impact`. Use `drift` to
check structural docs and `gate --finalize` for full-gate changes. After the
last edit and successful finalization, run `gate --verify-finalized`.

| Command | Safety | Use |
| --- | --- | --- |
| `orient --task <text> --paths <path> ...` | `[R]` | Read canonical routes, live registrations, legacy dependencies, ADRs, plans, log entries, and available search candidates. Set `--max-chars` to bound the packet. |
| `impact --changed-files <file>` | `[R]` | Classify Git changes or read an explicit newline-delimited list. Compare it with the impact summary. |
| `impact --write-changed-list [path]` | `[L]` | Save the normalized list under `state/`, defaulting to `state/repo-docs-changed.txt`. |
| `drift --include-tests` | `[R]` | Check registration coverage and resolution, local Markdown links, module coverage, and recorded legacy. `--include-tests` is optional. |
| `gate --gear auto\|fast\|full` | `[L]` | Run the selected checks and bundled validator. Use `--skip-harness` for validator-only runs. |
| `gate --verify-finalized` | `[R]` | Verify the receipt and exact change set without running the harness or writing repository state. |
| `bootstrap --profile minimal\|full` | `[M]` or `[R]` with `--dry-run` | Delegate scaffold creation or preview to `bootstrap_repo_docs.py`. |
| `search <query> --mode terms\|literal` | `[R]` | Discover candidate Markdown passages from the derived index. |
| `traverse <start> --hops <n> --limit <n>` | `[R]` | Discover bounded link neighbors from the derived index. |
| `index status\|doctor\|rebuild` | `[R]` for `status` and `doctor`, `[L]` for `rebuild` | Check quick freshness, verify exact integrity, or rebuild under `state/`. |
| `dogfood` | `[R]` | Run the read-only compatibility inventory and validator. |

`[R]` is read-only, `[L]` permits local `state/` outputs, and `[M]` permits
repository file changes. Root `--help-json` and command-specific help such as
`orient --help-json` return `repo-docs-cli-help/v1` with parameters, recipes,
safety, exit codes and the envelope schema. Help works before the target exists.

Command results default to the `repo-docs-cli/v1` JSON envelope with `ok`,
`status`, `exit_code`, `command`, `safety`, `repo_root`, `data`, `diagnostics`,
and `next_actions`. An unsuccessful result adds `error.code` and `error.message`.
Use `--format text` for human-readable output or `--compact` for one-line JSON.

| Code | Status |
| --- | --- |
| `0` | `ok` |
| `1` | `error` |
| `2` | `usage_error` |
| `3` | `drift_detected` |
| `4` | `gate_blocked` |
| `5` | `stale_receipt` |

### Optional project harness

Adapt the [harness template](../assets/intelligence/harness.template.yaml) to
`intelligence/policies/harness.yaml` or pass `gate --harness <path>`. The file
must resolve inside the repository. The standard-library parser accepts the
optional `metadata`, `fast_checks`, `full_checks`, and `benchmarks` sections.
Duplicate keys, unknown sections, and explicit null sections block the gate.
Fast uses `fast_checks`. Full also runs `full_checks` and `benchmarks`.
Finalization and receipt verification select full gear. Each check runs in a
shell with the active environment and `PATH`. It can set a process-tree timeout,
a `cwd` inside the repository, and `required: false` for advisory failures.
Start Python commands with an unquoted `{python}` token inside the YAML string,
for example `cmd: "{python} -m unittest discover -s tests"`. The gate quotes the
current interpreter path for the platform and leaves other braces intact.
Interpreter flags belong in the check command itself. A gate launched with
`-S` still lets checks import packages from the selected virtual environment.
Benchmark stdout can be checked as JSON with a dot-separated `expect_json_field`
and inclusive `min_value` or `max_value` bounds.

For finalization or receipt verification, pass `--changed-files <file>` or let
the CLI derive the exact change list from Git. With an implicit list,
finalization saves `state/repo-docs-changed.txt` and receipt verification uses
a temporary file outside the repository. The validator owns the existing
`state/repo_docs_finalize.json` receipt. The latest executed harness report,
including redacted output tails, is saved in `state/repo_docs_harness_last.json`.

## Workflow

### 1. Detect The Live Change Surface

Start with registered commands in `pyproject.toml`, root `package.json`, and
root `Cargo.toml`, plus CLI modules, shell wrappers in `scripts/` or `bin/`,
live imports, tests, and CI. Compare them to existing docs, schemas, policies,
and wiki decisions. Identify

- what the real package root is
- whether an official CLI already exists
- where wrappers live
- what the current docs layout looks like
- whether note graph and ontology truth graph are distinct or still mixed
- whether a declarative layer already exists in any form
- which current concepts, datasets, handlers, policies, or schemas are affected
- which legacy paths still matter and why
- which wiki analyses, logs, plans, or review pages already explain related decisions
- which repo-map pages need real content now and which can remain concise indexes until the repository grows

### 2. Analyze Impact Before Editing

Before changing code, docs, contracts, handlers, or schemas:

1. identify the live entrypoints
2. identify the current source-of-truth artifacts
3. identify what layers and datasets are affected
4. identify what will remain intentionally legacy
5. identify likely drift points if the change is applied incompletely

Record the impact of structural changes and identify the still-live operator
commands and imports that the implementation must preserve.

### 3. Refresh Current Docs And Classify Existing Material

Use the bootstrap CLI to create missing scaffold files.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_repo_docs.py" --repo-root <path> --profile full --retrieval on --intelligence on
```

Add `--dry-run` to preview writes. Choose `--profile full|minimal`,
`--retrieval on|off`, and `--intelligence on|off` to control which files are
created. Retrieval installs the bundled search scripts and SQL. Intelligence
adds empty starter manifests. Existing files are preserved. The CLI reports
detected flat ADRs, flat plans, existing intelligence files, and legacy wikilinks,
and runs read-only validation after writing.

Create or refresh current docs from code, not memory:

- `docs/README.md`
- `docs/CURRENT_STATE.md`
- `docs/ARCHITECTURE.md`
- `docs/LAYERS.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/ROADMAP.md`
- `docs/IMPACT_SUMMARY.md`

Then classify older material by role without moving it merely to match this skill's preferred layout:

- keep durable decisions in the repository's existing active ADR location
- keep promoted review records in their existing review location
- keep experiments in their established location or use `docs/experiments/` when a dedicated experiment surface is useful
- move genuinely superseded material to `docs/archive/` only when archiving is warranted

Do not delete old docs unless they are obviously duplicated and the user explicitly wants deletion.

Create the standard role indexes under `docs/adr/`, `docs/plans/`,
`docs/evidence/`, `docs/reviews/`, `docs/repo-map/`, `docs/archive/`, and
`wiki/decisions/` as part of every Repo Docs bootstrap. Create actual ADRs,
plans, evidence, reviews, and decisions only when the work warrants them. If
the repository already uses flat or custom ADR and plan locations, preserve and
extend those locations instead of migrating them solely for layout consistency.

If a file goes to `docs/archive/`, prepend a status banner:

```md
> Status: Archived
> Source of Truth: No
> Last Updated: YYYY-MM-DD
> Superseded By: `docs/CURRENT_STATE.md`, `docs/ARCHITECTURE.md`
```

Always verify:

- official entrypoints
- package or script ownership
- schema authority
- whether legacy paths still exist
- default graph materializer and retrieval provider behavior
- whether imported legacy helpers are still on the live runtime path

If the repo is transitional, say so directly.
Do not archive, downplay, or relabel a still-imported path as historical just because it is no longer preferred.

### 4. Maintain The Repo Map

Always create the `docs/repo-map/` scaffold. Populate or refresh its focused
maps when entrypoints, module boundaries, data flow, or high-impact symbols
need more than a concise index to remain reconstructable.

Use registrations, tests, manifests, and code navigation to populate the maps.
Keep a claimed full call graph verifiable with a generated artifact and its
validator. Add a repo-map generator, AST database, or language plugin only when
the repository already uses that machinery or the user asks for it. The catalog
links the [bundled map templates](retrieval-and-templates.md#bundled-templates).

Minimum repo-map expectations:

- `README.md` links the four focused map files
- `ENTRYPOINTS.md` names canonical entrypoints and secondary wrappers
- `MODULES.md` maps major module responsibilities and still-live legacy modules
- `DATA_FLOW.md` summarizes primary flow, side effects, and gates
- `SYMBOL_GRAPH.md` lists only high-impact symbols with caller/callee/risk notes
- `wiki/_meta/index.md` links `docs/repo-map/README.md`

### 5. Maintain Small Wiki Memory

Create or refresh the small wiki memory scaffold:

- `wiki/_meta/index.md`
- `wiki/_meta/log.md`
- `wiki/analyses/`
- `wiki/sources/`
- `wiki/concepts/`
- `wiki/projects/`
- `wiki/decisions/`

Keep the `wiki/decisions/README.md` index in the standard scaffold. Add an
actual decision page only when a durable canonical decision benefits from a
derived explanation or resumption page. A wiki decision must link to its
canonical ADR or other canonical decision source and remain explicitly
non-canonical.

Use `wiki/_meta/index.md` as the durable reading map for future sessions.
Use `wiki/_meta/log.md` for chronological maintenance notes.
Use `wiki/analyses/` whenever the task produced reusable reasoning: plan review, architecture decision, drift analysis, refactor rationale, source comparison, or unresolved tradeoff.

Do not write every passing thought into the wiki.
Create a standalone concept, project, or source page when it is stable enough to be useful in a future session, appears across multiple canonical surfaces, or the user explicitly wants it preserved.
If a wiki page discusses current runtime behavior, cite the relevant code, docs, intelligence, or source page.
If a wiki claim conflicts with current docs or intelligence, mark the wiki page stale or open-question and update the canonical surface first.

Every claim-heavy wiki page should include enough provenance for the next agent to verify it.
Recommended frontmatter for analysis pages:

```yaml
---
title: Example Analysis
type: analysis
status: active
as_of_commit: SHORT_SHA
evidence_confidence: medium
canonical_sources:
  - docs/CURRENT_STATE.md
  - intelligence/manifests/actions.yaml
assumptions: []
unresolved_conflicts: []
---
```

Keep evidence confidence distinct from implementation readiness.
If context is thin, write the source register, assumption register, open questions, and recommended next checks instead of inventing certainty.

### 6. Maintain Minimal Intelligence Artifacts

Keep the intelligence layer minimal, current, and useful.
Update or extend only the artifacts needed to express the change clearly and reduce repeated confusion.

The minimum useful set is:

- `intelligence/glossary.yaml`
- `intelligence/manifests/actions.yaml`
- `intelligence/manifests/entities.yaml`
- `intelligence/manifests/datasets.yaml`
- `intelligence/handlers/*.yaml`
- `intelligence/policies/*.yaml`
- `intelligence/schemas/*.sql`
- `intelligence/registry/capabilities.yaml`

Recommended minimum pattern:

- glossary defines canonical terms, aliases, deprecations, and layer meanings
- entities define the named things the repository reasons about
- datasets define canonical data shapes, owners, and freshness expectations
- actions map reusable contracts to current Python callables
- handlers describe event chains and impact flow, even if they are documented-only
- policies describe repository rules, gates, and stopping conditions
- SQL files mirror current contract excerpts and point to the authoritative implementation
- capability bindings connect action keys to Python execution points
- if the repo already has multiple ontology/report scripts, add a single-entry pipeline contract instead of leaving operators to memorize command order

Do not expand the ontology for completeness alone.
Only add artifacts that reduce ambiguity, drift, or implementation mistakes.
When an action already has Python implementation but lacks schema-first context, prefer filling the missing glossary, dataset, policy, or schema contracts around that action instead of inventing a new runtime abstraction.

### 7. Keep Python Linking Minimal

If you add Python support, keep it small.

Good examples:

- a registry loader that reads the intelligence files
- a CLI command that describes actions, capabilities, or handlers
- a helper that resolves action keys to Python callables
- a capability binding that maps an action contract to a pure implementation function

Bad examples:

- replacing the whole runtime with a new manifest executor
- rewriting orchestration around YAML

Good repo-level maintenance additions:

- a thin `pipeline_refresh.py` that calls existing focused scripts in the canonical order
- a thin `sync_current_state.py` that regenerates current-state and impact docs from live artifacts

### 8. Synchronize Code, Docs, Guidance, And Memory In The Same Task

For the full gate, update affected docs and intelligence artifacts in the same task.

You must always check whether these files need updates:

- `docs/CURRENT_STATE.md` when behavior, entrypoints, providers, defaults, or runtime flow changes
- `docs/ARCHITECTURE.md` when component roles, data flow, or storage responsibilities change
- `docs/LAYERS.md` when boundaries between Raw/Core/Derived/Search/Graph/Serve change
- `docs/repo-map/ENTRYPOINTS.md` when entrypoints, scripts, routes, or wrappers change and a repo-map exists
- `docs/repo-map/MODULES.md` and `docs/repo-map/SYMBOL_GRAPH.md` when broad module ownership or high-impact symbols change and a repo-map exists
- `docs/SKILLS_INTEGRATION.md` when CLI, skill wrappers, or external entrypoints change
- `docs/IMPACT_SUMMARY.md` and `docs/CURRENT_STATE.md` when ontology/report/graph counts or canonical execution paths change
- `docs/ROADMAP.md` when phased cleanup or deferred drift changes materially
- `docs/IMPACT_SUMMARY.md` when structural changes or validator findings need explicit reporting
- `intelligence/glossary.yaml` when a new domain term or canonical concept is introduced or renamed
- `intelligence/manifests/actions.yaml` when an action is added, removed, renamed, or its contract changes
- `intelligence/manifests/entities.yaml` when the set of named entities changes
- `intelligence/manifests/datasets.yaml` when a canonical dataset or shape changes
- `intelligence/handlers/*.yaml` when event chains or orchestration flow changes
- `intelligence/policies/*.yaml` when gate, policy, or rule semantics change
- `intelligence/registry/capabilities.yaml` when Python capability bindings change
- `intelligence/schemas/*.sql` when canonical schema, views, or materialization logic changes
- `AGENTS.md` when working style, repository rules, or documentation expectations drift from current practice
- `wiki/_meta/index.md` when page inventory or durable reading routes change
- `wiki/_meta/log.md` when meaningful repo-docs maintenance, drift resolution, or plan/review work occurs
- `wiki/analyses/*.md` when the work produced reusable reasoning, decisions, rejected alternatives, unresolved conflicts, or source-backed findings
- the repository's active ADR location when durable structural, authority, or compatibility decisions change
- `docs/plans/*.md` when multi-stage implementation scope or the current next action changes
- `docs/evidence/*.md` when a verification or completion claim changes
- `docs/reviews/*.md` when a review target, finding, or disposition changes
- `wiki/decisions/*.md` when a derived decision summary needs to track its canonical source

Do not finish a refactor after updating code only.
If a repo already has current docs or intelligence artifacts, explicitly note which files were checked and intentionally left unchanged so the reader can distinguish stable truth from missed work.

### 9. Add Or Refresh AGENTS.md

Use the [root template](../assets/AGENTS.template.md) when creating or refreshing
`AGENTS.md`. Aim for 50–70 lines covering reading order, authority, workflow
selection, and verification. Route detailed checklists to the docs portal, the
repo map, and this guide.

Reserve nested `AGENTS.md` for independent operating roots with their own build,
test, deployment, or safety boundary. Route `docs/`, `wiki/`, and
`intelligence/` from the root to the relevant docs and contracts. Each
folder-specific `AGENTS.md` there would duplicate the root's rules and allow
the reading order or authority rules to drift across tasks.

| Workflow | Choose when | Required checks and records |
| --- | --- | --- |
| Fast path | Exploring, adding tests, or fixing a local bug with contracts, entrypoints, and architecture intact | Run focused project tests and lint for edits and read-only Repo Docs validation as needed. Skip unrelated docs, ADRs, and receipts. |
| Full gate | Bootstrapping, changing structure, entrypoints, or contracts, or closing a milestone | Assess impact and update the smallest canonical contract first. Sync affected docs and memory, update the impact summary and wiki log, then finalize and verify after the last edit. |

In the root verification harness, replace the project command placeholder with
the actual test, lint, and benchmark commands the repository uses. Pair those
commands with the Repo Docs gate, including the repository-local validator or
bundled fallback. Link to the [validator instructions](#10-run-the-validator-as-a-self-check)
for the exact file list and receipt verification.

### 10. Run The Validator As A Self-Check

Run the validator against the repository root after structural changes.
Prefer the repository-local validator when the target repository carries one:

```bash
python scripts/validate_repo_docs_intelligence.py --repo-root <path>
```

If the target repository does not have `scripts/validate_repo_docs_intelligence.py`, use this skill's bundled skill validator from the installed or source skill directory:

```bash
python3 "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root <path>
```

If you can derive a changed-file list from the environment, pass it with `--changed-files <path>`.
Do not claim success if the validator reports hard failures.
If the validator reports warnings, surface them under remaining drift or cautions.
If neither the repository-local validator nor the bundled skill validator can be run, say why and fall back to a manual drift check rather than implying validator-clean alignment.

For the fast path, ordinary validation remains read-only and advisory. Report relevant
drift when found. Run the full gate after the last intended change. The examples use the bundled
skill validator. If the repository has a local validator, use that path for both
commands.

```bash
python3 "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" \
  --repo-root <path> \
  --changed-files <newline-delimited-path-list> \
  --finalize
```

`--finalize` requires a normalized, duplicate-free changed-file list. In a Git repository, that list must exactly match the current tracked and untracked Git changes, excluding the list itself and the receipt. It also requires every validator warning to be resolved, non-placeholder required sections in `docs/IMPACT_SUMMARY.md`, and every changed path to be named under `## Changed`.

The successful gate writes one state-bound receipt at `state/repo_docs_finalize.json` by default. This is a completion receipt, not a workflow ledger. If any listed file changes after finalization, the receipt becomes stale. Check it without rewriting it with:

```bash
python3 "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" \
  --repo-root <path> \
  --changed-files <newline-delimited-path-list> \
  --verify-finalized
```

Do not finalize before the last docs or code mutation, do not hand-edit the receipt, and do not report completion when receipt verification is stale.

The validator checks Python registrations in `pyproject.toml` (`project.scripts`,
`project.gui-scripts`, and Poetry scripts). It also checks root `package.json`
`bin` and root `Cargo.toml` `[[bin]]` registrations for in-repository file targets.
Document command names and targets in `docs/CURRENT_STATE.md` and in
`docs/repo-map/ENTRYPOINTS.md` when that map exists. The registration check
validates targets independently and checks coverage only in documentation
files that exist. Keep secondary wrappers visible separately and use
registration evidence to identify canonical commands.

The validator uses the Python AST to check symbol exposure for `implementation`
links in `intelligence/`. Its changed-file checks detect drift across Python,
JavaScript, TypeScript, Rust, and Go sources as well as SQL and YAML contracts.

## Reporting Format

When you finish, report in this order:

1. repository analysis summary
2. docs structure changes
3. intelligence layer changes
4. wiki memory changes
5. legacy vs current split
6. validator summary
7. drift resolved vs remaining
8. cautions
9. next steps

Before ending the task, explicitly report:

1. which docs/intelligence files were updated
2. which were checked but did not need changes
3. which wiki memory files were updated or intentionally left unchanged
4. any remaining drift or legacy exceptions
5. validator errors or warnings, or why the validator was not run

Minimum impact summary content:

- changed files or newly created artifacts
- checked-but-unchanged files
- current vs intentional legacy split
- wiki memory pages created or refreshed
- remaining drift, warnings, or follow-up work
- validator status, including unresolved warnings

## Guardrails

Do not:

- claim a CLI or package surface exists if it does not
- claim wrappers are thin if they still own logic
- claim a wrapper is canonical when package metadata or direct imports show otherwise
- silently hide legacy paths still used in production
- archive or describe a still-imported path as dead, removed, or superseded
- create speculative manifests for runtime features that do not exist
- rename existing action, dataset, entity, glossary, or capability keys without code evidence
- overdesign the intelligence layer
- expand the ontology without a concrete ambiguity, drift, or reuse problem to solve
- ignore validator warnings and still report the repository as fully aligned
- treat `wiki/` as canonical runtime truth
- put a runtime, schema, or entrypoint claim only in `wiki/` without updating or citing the corresponding code, docs, or intelligence surface
- create nested `AGENTS.md` files from directory size alone
