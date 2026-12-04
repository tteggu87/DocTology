---
name: llm-wiki-bootstrap
description: Use this skill when the user wants to scaffold a new Obsidian-first LLM Wiki workspace, bootstrap Andrej Karpathy-style LLM Wiki structure, create raw/wiki/AGENTS.md layout in a fresh project, or standardize a markdown-first knowledge vault with scripts, templates, and meta pages. Trigger on requests to set up an LLM wiki, knowledge vault, research wiki, persistent markdown memory repo, or repo-local AGENTS-driven wiki workflow, and not for existing wiki analysis-only work or ingest one source into an existing wiki.
---

# LLM Wiki Bootstrap

## Overview

Create a fresh Markdown-first LLM Wiki workspace with repository-local instructions for the maintenance agent. The skill scaffolds the `wiki-only` folder structure, `AGENTS.md`, starter `README.md`, local CLI, templates, and meta pages.

Certified source ingest is intentionally owned by `llm-wiki-loop`, not this
scaffold. The generated `AGENTS.md` routes full-coverage or `ready` ingest to
that standalone skill; bootstrap does not install gate executables in the vault.

SQLite retrieval is an independent optional choice. It is disposable, derived from Markdown, and never changes the wiki-only truth boundary. The archived `llm-first-ontology` and `wiki-plus-ontology` profiles are not active bootstrap choices.

This is the recommended **start here** skill for DocTology-style wiki-first repos.

The generated repo-local `AGENTS.md` is the primary contract for future agents.
Do not introduce a competing top-level wiki schema file as a peer to `AGENTS.md`.

## When To Use

- The user wants a new project that behaves like an Obsidian-first LLM Wiki.
- The user wants `raw/`, `wiki/`, and repo-local `AGENTS.md` conventions set up quickly.
- The user wants a reusable bootstrap for future wiki-style projects instead of copying files by hand.
- The user wants a project-local operating contract that future agents can follow in new conversations.

Do not use this skill when the user only wants to ingest one source into an existing wiki. In that case, work inside the existing repo and follow its local `AGENTS.md`.

## Workflow

1. Confirm the target directory and whether it is new or already contains files.
2. For an existing vault, confirm the intended retrieval mode before using `--force`.
3. Ask whether to enable the optional local SQLite retrieval index. Recommend yes for large or growing vaults; choose no for the smallest pure-Markdown scaffold.
4. Run `python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" <target-dir> --sqlite on|off`. Interactive runs ask when the flag is omitted; non-interactive runs default to `on`.
5. Inspect the generated tree and verify that these exist:
   - `AGENTS.md`
   - `README.md`
   - `.gitignore`
   - `raw/`
   - `wiki/`
   - `scripts/llm_wiki.py`
   - `templates/source_page_template.md`
   - `wiki/_meta/index.md`, `dashboard.md`, `log.md`
   - when SQLite is enabled, also verify:
     - `scripts/reindex_sqlite_operational.py`
     - `scripts/wiki_retrieval.py`
     - `scripts/raw_retrieval.py`
     - `scripts/vault_config_lock.py`
     - `templates/llm-wiki-three-layer/sqlite_operational.schema.sql`
6. Spot-check the generated repo contract:
   - `AGENTS.md` includes a startup ritual for future agents
   - `AGENTS.md` keeps `wiki/_meta/index.md` and `wiki/_meta/log.md` central
   - `AGENTS.md` requires relevant wikilink traversal, bounded recursive fan-out, and an explicit reading path
   - `AGENTS.md` includes page-role, source-ingest, duplicate-avoidance, and page-promotion thresholds
   - the reusable wiki contract is enclosed by `<!-- LLM_WIKI_CONTRACT_START -->` and `<!-- LLM_WIKI_CONTRACT_END -->`
   - the scaffold contains no `warehouse/jsonl/` or `intelligence/` ontology layer
7. Tell the user what was created and what the next maintenance prompt should look like.

## Default Command

Resolve `SKILL_DIR` to the directory containing this loaded `SKILL.md`. Substitute its absolute path for `<SKILL_DIR>` in the commands below. The bootstrap accepts an explicit target directory from any working directory.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" /absolute/path/to/new-project
```

To make automation explicit:

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" /absolute/path/to/new-project --sqlite on
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" /absolute/path/to/new-project --sqlite off
```

For an existing vault, add `--force --sqlite on` or `--force --sqlite off` to
install or remove the retrieval bundle. Finish any active commands from older
helper versions before switching. The switch preserves existing Markdown and
saved ONNX settings. See the [scaffold specification](references/scaffold-spec.md)
for the files affected by a mode switch.

## What The Script Generates

- Obsidian-first folder layout
- repo-local `AGENTS.md`
- starter `README.md`
- minimal CLI for `ingest`, `reindex`, `lint`, `status`, `log`
- source-page template
- starter dashboard, index, and log pages
- optional Markdown-derived SQLite/FTS5 retrieval helpers
- an independent incremental lexical index for `raw/**/*.md` when SQLite is enabled; no raw vectors or blended ranking
- optional deterministic raw heading-tree navigation for planning; canonical Markdown remains the source read for synthesis
- explicit routing to `llm-wiki-loop` for certified full-coverage ingest, receipts, batch certification, and completion posture

## Three-Layer Follow-On Guidance

If the user wants to evolve the generated wiki into a longer-lived operating model, the next preferred path is:

1. keep Markdown canonical
2. enable or rebuild SQLite when retrieval scale requires it
3. add other analytical or ontology systems only as separate, evidence-backed products

For the archived ontology profiles, consult the [three-layer taxonomy](references/three-layer-taxonomy.md) and [historical file contract](references/three-layer-file-contract.md). The [scaffold specification](references/scaffold-spec.md) describes the current wiki-only layout.

## Optional ONNX search in a SQLite-enabled vault

From the vault root, run `python3 scripts/wiki_retrieval.py rebuild` before the
first wiki search. Add a wiki page to try the search with known content.

Use the loop's Python 3 executable for package installation and retrieval. The
examples use `python3`. Use `python` instead if that is the executable in your
activated environment. Supply a local ONNX model and its matching tokenizer.
Keep inference weight files in the locations referenced by the model. The
commands below assume the vault root and artifacts in `models/`.

```bash
python3 -m pip install onnx onnxruntime tokenizers numpy
python3 scripts/wiki_retrieval.py configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json
python3 scripts/wiki_retrieval.py refresh
python3 scripts/wiki_retrieval.py search "<query>" --mode auto
```

For models that require distinct query and document prefixes, pass
`--query-prefix "query: " --document-prefix "passage: "` to `configure`, using
the prefixes specified by your model. Check `semantic_status` after `refresh`
and `semantic_lane` after a search. Successful semantic execution reports
`semantic_lane: ready`. Auto mode can return lexical results on its own, and
deduplication can leave a successful semantic lane with no additional
candidates. For raw fallback, build the wiki index first. Add Markdown under
`raw/`, run `python3 scripts/raw_retrieval.py rebuild`, then add
`--raw-fallback` to the wiki query.

Paths saved in `state/retrieval_config.json` may be absolute or relative to the vault. Use `configure --show` to inspect them or `configure --clear` to clear them. Re-scaffolding with SQLite off preserves the saved settings for a future SQLite-enabled run.

## Generated Contract Expectations

- The scaffold should teach future agents to read `AGENTS.md`, `wiki/_meta/index.md`, and recent `wiki/_meta/log.md` before substantial work.
- The scaffold should teach future agents to treat relevant wikilinks as evidence paths, follow them recursively for 2–3 hops when needed, and report the pages read in traversal order.
- The generated writing guidance should place supporting links near material claims, preserve relevant conditions and limits, and avoid citation quotas or mandatory evidence sections.
- The scaffold should teach page-threshold discipline so passing mentions do not immediately become standalone pages.
- The scaffold should teach source registration before semantic promotion, overlapping-scope checks before page creation, and `wiki/_meta/index.md` plus `wiki/_meta/log.md` refresh after meaningful work.
- The generated wiki workflow must stay inside the `LLM_WIKI_CONTRACT` managed markers so later repository-guidance tools can preserve it.
- The generated contract must block source completion on missing/stale procedure stages and block batch completion on pending sources, unobserved writes, writer conflicts, or stale corpus/question fingerprints.
- The generated contract must route certified raw ingest to `llm-wiki-loop`; if it is unavailable, the agent must not claim full coverage or `ready` completion.
- The scaffold must describe Markdown as canonical and SQLite as optional derived state when enabled.
- With SQLite enabled, the scaffold must teach wiki-first lookup, explicit raw
  fallback only after all requested wiki lanes return empty, and direct raw search for
  thin-page verification or ingest coverage without blended ranking.
- With SQLite enabled, the scaffold must describe raw `tree`, `ancestors`, and
  `subtree` as optional navigation, require canonical Markdown reopening before
  synthesis, and explain explicit `rebuild --exact` or direct-reading fallback for stale
  structure state. Tree leaves are not coverage units or a second ledger.
- If a later wiki-local conventions page is ever added, it must remain subordinate to `AGENTS.md`.

## Customization Guidance

- If the user already has a preferred wiki policy, edit the generated `AGENTS.md` after bootstrap instead of bloating the bootstrap script with many flags.
- If another tool later updates an existing `AGENTS.md`, it must preserve the complete `LLM_WIKI_CONTRACT` managed block. Update that block only when the task explicitly changes wiki workflow.
- Keep the scaffold opinionated and small. This skill is for the first 80 percent, not every possible customization switch.
- Keep SQLite as the only first-run feature choice; do not reintroduce ontology profiles into the normal bootstrap.
- For details on generated files and safety boundaries, read `references/scaffold-spec.md`.

## Validation

After changes to this skill:

1. Run quick validation.
2. Run the bootstrap script in a temporary directory with `--sqlite on`.
3. Rebuild and query the generated SQLite index, including raw tree, ancestor,
   and subtree navigation against canonical Markdown.
4. Run the bootstrap script in a second temporary directory with `--sqlite off`.
5. Verify SQLite scripts/schema/database are absent in the off scaffold and ontology folders are absent in both.
6. Verify `--profile` and archived ontology profile names are not active CLI choices.
7. Spot-check `AGENTS.md`, `README.md`, and `scripts/llm_wiki.py`.
8. Verify a generated vault contains no loop gate executables and its `AGENTS.md` routes certified ingest to `llm-wiki-loop`.
9. Run the standalone loop runtime against that vault through its `preflight`, source procedure, and batch tests.
10. Confirm the generated wording does not imply markdown pages, SQLite, or DuckDB are canonical semantic truth.

Prefer deterministic script validation over vague chat-only claims.
