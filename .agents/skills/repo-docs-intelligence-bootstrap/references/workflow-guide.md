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
(default `.`). On Windows, call the active environment's `python`. Run
`--help` to choose a workflow group and `<command> --help` for options and
examples. Help works before the target exists.

1. Run `orient` before editing and `impact` afterward to identify affected
   documentation and any affected features in `docs/FEATURES.md`.
2. Use `verify --impacted --dry-run` to inspect feature checks. Run
   `verify --impacted` to execute them and `drift` to check structural docs
   and references to missing verification files.
3. For full-gate changes, run `gate --finalize` after the last edit, then
   confirm the exact change set and fingerprint with `gate --verify-finalized`.

`[R]` permits no CLI writes, `[L]` permits CLI outputs under `state/`, and
`[M]` permits CLI changes to repository files. Project checks execute as
ordinary shell processes with the caller's permissions.
Root `--help-json` returns the full
`repo-docs-cli-help/v1` command map and workflow groups. A command-specific call
such as `verify --help-json` returns its group, parameters, examples, safety,
exit codes, and the result envelope schema.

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
| `6` | `stuck_loop` |

### Verification rounds and review

Run `loop start --goal <text>` to initialize or restart the session. Run
`loop step` for one gate round, optionally adding `--verify-impacted` to run
feature checks first. When user input is queued, pass `--user-input-waiting`.
The step returns `ok` (0) before running checks, records `vetoed` in `audit_log`,
and consumes neither a round nor a synthetic turn. Its `turn.end`
`continuation` has `action="stop"`, `allowed=false`, and
`reason="vetoed_user_input_waiting"`. The envelope reports
`diagnostics.vetoed_by="user_input_waiting"`.

A failed round that can be retried returns `gate_blocked` (4). Its
`continuation` has `hook="turn.end"`, `action="session.continue"`,
`allowed=true`, `origin="synthetic"`, `reason="retry_blockers"`, and a bounded,
redacted `content` prompt for the caller. The accompanying `retry_context`
contains blocker details, corresponding feature invariants, and redacted check
output capped at 300 characters per stream with both ends retained when truncated.
The caller applies fixes before the next step.

The loop returns `stuck_loop` (6) with `continuation.action="stop"`
when the same blocker fingerprint reaches the consecutive-repeat limit, a
failing step uses the last round, or the elapsed time exceeds the budget. The
budget is checked before and after a round. While a check is running, its own
process timeout applies.

Run `loop steer --note <text>` to save redacted human guidance in `last_steer`
and `audit_log` and reset `consecutive_repeats`, `blocker_fingerprint`, and
`synthetic_turns_since_human`. Use `--add-rounds N` and `--add-seconds N` to
extend budgets as needed. The state returns to `running` when both budgets
allow another round. An exhausted budget keeps it `stuck` (6) with
`continuation.reason="budget_still_exhausted"`. Inspect state and remaining
budgets with `loop status`. `loop` outputs also include `verified_lessons`,
extracted deterministically from blockers resolved in later rounds or human
`steer` guidance followed by a passing round, classified as `invariant`
(promote to `intelligence/policies/harness.yaml`) or `domain` (promote to
`intelligence/policies/lessons.yaml`). The CLI never auto-edits canonical
policy files. Older state files missing the audit log, synthetic turn count,
or history blocker summaries load cleanly. Clear the saved session with
`loop reset`.

A round that passes within its budget returns `ready_to_finalize`. Use
`review-packet` for a separate reviewer, then run `gate --finalize` after
review and the last edit. The packet includes impact, feature invariants,
available check summaries, `completeness_gaps` (`missing_doc_surfaces`,
`unverified_features`, and `untouched_test_signals`), and a bounded Git patch.
It masks recognized secret patterns and makes no filesystem writes. By default,
the change inventory considers staged, unstaged, and untracked paths. The Git
patch and statistics show unstaged tracked changes. An explicit
`--changed-files` list selects the impact scope while the patch and statistics
still cover the repository. If Git cannot supply the diff, the packet reports
it in diagnostics.

### Optional project harness

Adapt the [harness template](../assets/intelligence/harness.template.yaml) to
`intelligence/policies/harness.yaml` or pass `--harness <path>`. The file
must resolve inside the repository. The standard-library parser accepts the
optional `metadata`, `fast_checks`, `full_checks`, `benchmarks`, and
`feature_checks` sections.
Duplicate keys, unknown sections, and explicit null sections block the gate.
Fast uses `fast_checks`. Full also runs `full_checks` and `benchmarks`.
Finalization and receipt verification select full gear. Configure commands from
trusted project policy. They run in the platform shell (`cmd.exe` by default
on Windows) with the active environment and `PATH`. Set a process-tree
timeout, a repository-local `cwd`, or `required: false` for advisory failures.
Start Python commands with an unquoted `{python}` token inside the YAML string,
for example `cmd: "{python} -m unittest discover -s tests"`. The gate quotes the
current interpreter path for the platform and leaves other braces intact.
Interpreter flags belong in the check command itself. The CLI runs with the
standard library under `-S`, and checks can use packages in the selected
environment. Captured output is decoded as UTF-8 first, with a Windows locale
encoding fallback. Benchmark stdout can be checked as JSON with a
dot-separated `expect_json_field` and inclusive `min_value` or `max_value` bounds.

### Feature map and check selection

`features` reads the optional Markdown table in `docs/FEATURES.md`.
The following row assigns a stable ID and links its owner.

```markdown
| Feature | Entrypoint | Owner | Verify | Invariant |
| --- | --- | --- | --- | --- |
| Import profile `import-profile` | Import from the project menu | [Importer](../src/importer.py) | `python -m unittest tests/test_importer.py` | Keep the current profile on failure. |
```

Use the same ID in `intelligence/policies/harness.yaml` to run a configured
check when the map's owner is affected. The optional `paths` list also
selects the check when a changed path matches a listed path or lies below it.

```yaml
feature_checks:
  - name: importer tests
    feature: import-profile
    paths: ["tests/test_importer.py"]
    cmd: "{python} -m unittest tests/test_importer.py"
```

Select checks with `verify --impacted`, `verify --feature <name>`, or
`verify --all`. Markdown commands are operator guidance. `verify` runs
selected harness commands, compares them against the prior valid
`state/repo_docs_verification.json` to report newly broken checks in
`regressed_checks`, and stores the updated results in
`state/repo_docs_verification.json`. A dry run or an empty selection leaves
the last evidence record in place and reports `regressed_checks: []`. The gate
shows a summary if the saved record passes integrity checks. The evidence
digest checks the stored record, and the gate determines completion from its
own check and validator results.

### Optional dormant lessons policy

Adapt the [lessons template](../assets/intelligence/lessons.template.yaml) to
`intelligence/policies/lessons.yaml` when verified lessons should surface only
for matching paths. When the file is absent, read-only commands omit
`matched_lessons` with zero context overhead. When present, `orient --paths`,
`impact`, and `review-packet` return only `status: active` entries whose
`paths` match the target or changed paths. Invalid YAML records
`diagnostics.lessons_warning` without failing read-only commands.

### Finalization inputs and outputs

For finalization or receipt verification, pass `--changed-files <file>` or let
the CLI derive the exact change list from Git. With an implicit list,
finalization saves `state/repo-docs-changed.txt` and receipt verification uses
a temporary file outside the repository. The validator owns the existing
`state/repo_docs_finalize.json` receipt. The latest executed harness report,
including redacted check output, is saved in `state/repo_docs_harness_last.json`.
Each captured stdout or stderr excerpt is capped at 1,000 characters using
head-and-tail truncation. Redaction runs first, and a cut never splits a
`[REDACTED]` token.

## Authority and conflict resolution

Check both **descriptive truth** (live code, registered entrypoints, and tests)
and **normative truth** (current canonical docs, accepted ADRs, intelligence
contracts, and policies) before editing. Never silently rewrite a normative
contract or policy to match a defective implementation.

| Discrepancy | Resolution |
| --- | --- |
| Code violates an accepted ADR, contract, or policy | Fix the code (or escalate if the constraint is obsolete) |
| Canonical docs lag verified live behavior | Update the affected canonical docs |
| Approved requirement changes an existing contract | Update the contract, ADR, and code together with explicit approval |
| Wiki analysis or decision note is outdated | Refresh or mark the wiki page stale (`source_of_truth: false`) |
| Unclear whether code or contract is authoritative | Do not guess; record the conflict and ask for a decision |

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
python3 -S "<SKILL_DIR>/scripts/bootstrap_repo_docs.py" --repo-root "<path>" --profile full --retrieval on --intelligence on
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
`AGENTS.md`. Keep the bundled template within 45 lines and route details to the
docs portal, repo map, this guide, and CLI help. Bootstrap preserves an existing
root file and reports an optional three-line `agents_workflow_snippet`.

`bootstrap_repo_docs.py` never writes outside `--repo-root`. If you want
consistent Repo Docs routing across repositories without repeating per-repo
setup, copy this pure snippet into your user-level `~/.claude/CLAUDE.md` or
`~/.codex/AGENTS.md` (or ask your agent to append it):

```markdown
## Repo Docs Workflow
- **Fast path** (single-file or local fix preserving contracts): skip Repo Docs scaffolding and run focused tests.
- **Full path** (multi-file, structural, entrypoint, or contract change):
  1. Before editing: if `repo_docs.py` is available, run `orient --paths` to inspect structure and `matched_lessons`.
  2. After editing: run `impact` and `verify --impacted` (use `loop` on repeated failures).
  3. Before done: inspect `review-packet` (`completeness_gaps`), then run `gate --finalize` and `gate --verify-finalized`.
```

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

Always prefer the CLI gate so project harness checks (`harness.yaml`), automatic
Git changed-file discovery, and Repo Docs validation run together:

```bash
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --repo-root "<path>" gate --finalize
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --repo-root "<path>" gate --verify-finalized
```

Direct validator invocation is a **fallback only** when the CLI cannot be used
or when project harness checks are executed separately. Direct invocation does
not run `harness.yaml` checks or refresh `state/repo_docs_harness_last.json`.
When using the fallback, prefer the repository-local validator when the
repository carries one:

```bash
python -S scripts/validate_repo_docs_intelligence.py --repo-root "<path>"
```

If the target repository does not have `scripts/validate_repo_docs_intelligence.py`, use this skill's bundled skill validator from the installed or source skill directory:

```bash
python3 -S "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root "<path>"
```

If you can derive a changed-file list from the environment, pass it with `--changed-files <path>`.
Do not claim success if the validator reports hard failures.
If the validator reports warnings, surface them under remaining drift or cautions.
If neither the repository-local validator nor the bundled skill validator can be run, say why and fall back to a manual drift check rather than implying validator-clean alignment.

For the fast path, ordinary validation remains read-only and advisory. Report
relevant drift. When using the direct-validator fallback for finalization,
complete the project checks after the last intended edit, then run the bundled
validator as shown below. If the repository has a local validator, use that
path for both direct invocations.

```bash
python3 -S "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root "<path>" --changed-files "<newline-delimited-path-list>" --finalize
```

`--finalize` requires a normalized, duplicate-free changed-file list. In a Git
repository, the list must match tracked and untracked changes after excluding the
list, receipt, and gate-generated change-list, harness, verification, and loop
state files. Resolve warnings, fill the required `docs/IMPACT_SUMMARY.md`
sections, and name every changed path under `## Changed`.

The successful gate writes one state-bound receipt at `state/repo_docs_finalize.json` by default. This is a completion receipt, not a workflow ledger. If any listed file changes after finalization, the receipt becomes stale. Check it without rewriting it with:

```bash
python3 -S "<SKILL_DIR>/scripts/validate_repo_docs_intelligence.py" --repo-root "<path>" --changed-files "<newline-delimited-path-list>" --verify-finalized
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
- rewrite normative contracts, ADRs, or policies to justify broken or non-compliant code
- treat `wiki/` as canonical runtime truth
- put a runtime, schema, or entrypoint claim only in `wiki/` without updating or citing the corresponding code, docs, or intelligence surface
- create nested `AGENTS.md` files from directory size alone
