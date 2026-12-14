#!/usr/bin/env python3
"""Scaffold an Obsidian-first LLM Wiki workspace."""

from __future__ import annotations

import argparse
import datetime as dt
import runpy
import shutil
import sys
from contextlib import closing
from pathlib import Path


def today() -> str:
    return dt.date.today().isoformat()


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def gitignore_text() -> str:
    return "\n".join((".venv/", "__pycache__/", "*.pyc", ".DS_Store", ".omx/",
                      ".gstack/", *RETRIEVAL_IGNORES, ""))


def sqlite_operational_schema_sql() -> str:
    return """-- sqlite_operational.schema.sql
-- Purpose: disposable Markdown-derived retrieval index. Rebuild from wiki/*.md.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pages (
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  page_type TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  checksum TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  page_id TEXT NOT NULL UNIQUE,
  path TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  checksum TEXT NOT NULL,
  byte_size INTEGER NOT NULL,
  FOREIGN KEY (page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS chunks (
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  heading_path TEXT NOT NULL,
  line_start INTEGER NOT NULL,
  line_end INTEGER NOT NULL,
  byte_start INTEGER NOT NULL,
  byte_end INTEGER NOT NULL,
  content TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (document_id, chunk_index),
  FOREIGN KEY (document_id) REFERENCES documents(id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
  chunk_id UNINDEXED,
  title,
  path,
  heading_path,
  content,
  tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS chunk_embeddings (
  chunk_id TEXT NOT NULL,
  chunk_hash TEXT NOT NULL,
  model_identity TEXT NOT NULL,
  tokenizer_identity TEXT NOT NULL,
  preprocessing_identity TEXT NOT NULL,
  dimensions INTEGER NOT NULL CHECK (dimensions > 0),
  vector BLOB NOT NULL,
  vector_fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (chunk_id, model_identity, tokenizer_identity, preprocessing_identity),
  FOREIGN KEY (chunk_id) REFERENCES chunks(id)
);

CREATE TABLE IF NOT EXISTS page_links (
  from_page_id TEXT NOT NULL,
  to_page_id TEXT,
  to_link_text TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('resolved', 'unresolved')),
  created_at TEXT NOT NULL,
  FOREIGN KEY (from_page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS page_sources (
  page_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  relation_type TEXT NOT NULL CHECK (relation_type IN ('primary', 'supporting', 'mentioned')),
  PRIMARY KEY (page_id, source_id, relation_type),
  FOREIGN KEY (page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS aliases (
  alias_text TEXT NOT NULL,
  target_type TEXT NOT NULL CHECK (target_type IN ('page', 'entity')),
  target_id TEXT NOT NULL,
  PRIMARY KEY (alias_text, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS tags (
  page_id TEXT NOT NULL,
  tag TEXT NOT NULL,
  PRIMARY KEY (page_id, tag),
  FOREIGN KEY (page_id) REFERENCES pages(id)
);

CREATE TABLE IF NOT EXISTS index_metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  memory_type TEXT NOT NULL CHECK (
    memory_type IN ('preference', 'active_context', 'agent_note', 'task_memory', 'working_fact')
  ),
  subject TEXT,
  content TEXT NOT NULL,
  source_ref TEXT,
  confidence REAL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  job_type TEXT NOT NULL CHECK (
    job_type IN ('register_source', 'reindex_sqlite', 'refresh_duckdb', 'extract_claims', 'audit_health')
  ),
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'success', 'failed')),
  started_at TEXT,
  finished_at TEXT,
  detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_pages_title ON pages(title);
CREATE INDEX IF NOT EXISTS idx_documents_page ON documents(page_id);
CREATE INDEX IF NOT EXISTS idx_chunks_document ON chunks(document_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_chunks_hash ON chunks(content_hash);
CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_identity
  ON chunk_embeddings(model_identity, tokenizer_identity, preprocessing_identity, dimensions);
CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_hash ON chunk_embeddings(chunk_hash);
CREATE INDEX IF NOT EXISTS idx_page_links_from ON page_links(from_page_id);
CREATE INDEX IF NOT EXISTS idx_page_links_to ON page_links(to_page_id);
CREATE INDEX IF NOT EXISTS idx_aliases_text ON aliases(alias_text);
CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""


def retrieval_contract(sqlite_enabled: bool = True) -> str:
    if not sqlite_enabled:
        return """

## Derived Retrieval

- SQLite retrieval was not enabled during bootstrap.
- Markdown remains the complete truth and reading surface.
- To enable retrieval, run the current `llm-wiki-bootstrap` script with `--force --sqlite on`. It installs the helpers and the SQL schema. Build the wiki index before searching.
- While the SQLite bundle is absent, workflow output reports retrieval as `not_enabled`. Canonical Markdown completion remains independent.
"""
    return """

## Derived Retrieval Lanes

- Markdown is the truth read by `scripts/wiki_retrieval.py`; `state/wiki_index.sqlite` is optional, disposable, and rebuilt with `rebuild`.
- `scripts/raw_retrieval.py` maintains a separate `state/raw_index.sqlite` for
  lexical discovery over `raw/**/*.md`. It stores offsets and one FTS copy,
  reopens raw bytes for results, and never adds raw vectors or blended ranking.
- Raw structure navigation is optional planning context. Use
  `raw_retrieval.py tree <raw-path>`, `ancestors <node-id>`, or
  `subtree <node-id>` when a heading path helps locate context, then reopen the
  canonical Markdown before synthesis. Structure nodes and tree leaves are not
  source units and do not create a second coverage ledger.
- Structure reads compare the indexed checksum with the current Markdown. A
  changed source returns `state: stale`, rebuild guidance, and no structure or
  subtree content. Read commands never rebuild implicitly; run `rebuild --exact`
  explicitly when desired, or fall back to reading Markdown directly.
- Pages at or below the default 64 KiB threshold stay whole. Larger pages split at Markdown headings, with paragraph fallback for oversized sections.
- `search --mode lexical` is the dependable default: exact title/path, FTS5, then bounded wikilinks.
- From the vault root, run `python3 scripts/wiki_retrieval.py rebuild` before the first wiki search. Then use `python3 scripts/wiki_retrieval.py --repo-root . search "<query>" --mode auto`. It reads lexical candidates first and attempts semantic retrieval when ONNX is configured and vectors exist.
- For raw fallback, build the wiki index first. Add Markdown under `raw/` and run `python3 scripts/raw_retrieval.py rebuild`. Add `--raw-fallback` to the wiki query to consult this separate index only when all requested wiki lanes are empty. Raw candidates retain their own rank.
- `search --mode semantic` is an optional local ONNX cosine-similarity candidate lane. Similarity candidates are not accepted evidence.
- `search --mode both` keeps lexical and semantic ranks separate, applies deterministic page/chunk deduplication, and still succeeds when ONNX or semantic vectors are unavailable.
- Run `refresh` once after the final canonical writer. It atomically rebuilds lexical state, reuses compatible vectors, and embeds only missing chunks when local model artifacts are configured.
- Save vault-local paths with `configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json`, then run `refresh`. Check `semantic_status` on refresh and `semantic_lane` on search. The README lists the optional Python packages and setup commands. Command-line options override environment variables such as `WIKI_ONNX_MODEL` and `WIKI_TOKENIZER`, which override saved settings. Local ONNX uses zero API tokens.
- Workflow completion reports `wiki_complete` separately from derived `retrieval_ready` and semantic status; optional retrieval failure never reverses canonical Markdown completion.
- The runtime uses no reciprocal-rank fusion (RRF), never compares BM25 with cosine, and never requires ONNX for ingest or query completion.
- Lexical search and wikilink traversal reuse one structurally compatible SQLite connection and return `freshness: unchecked` candidates; reopen the listed Markdown paths before relying on their content as evidence.
- `status` checks Markdown paths, sizes and mtimes. Windows also compares content fingerprints to catch same-size edits with restored timestamps. `doctor` performs exhaustive content and vector validation. The semantic lane requires a current index.
- This wiki-only profile has no `warehouse/jsonl/`; Markdown remains its complete truth surface.
"""


def retrieval_readme(sqlite_enabled: bool = True) -> str:
    if not sqlite_enabled:
        return """

## Retrieval

This workspace starts without the optional SQLite retrieval helpers. To enable
the helpers and schema, run the current `llm-wiki-bootstrap` script with `--force --sqlite on`
against this vault. Rebuild the wiki index before searching and build the raw
index separately for raw search. Workflow completion reports `not_enabled`
while the SQLite bundle is absent. Saved ONNX settings are used when SQLite
is enabled again.
"""
    return """

## Markdown-Derived Retrieval

From the vault root, use the loop's Python 3 executable for package installation
and retrieval. Examples use `python3`. Use `python` instead if that is the
executable in your activated environment. Add a page under `wiki/concepts/`
to try the search with known content.

```bash
python3 scripts/wiki_retrieval.py rebuild
python3 scripts/wiki_retrieval.py search "your query" --mode auto
```

To enable the semantic lane, supply a local ONNX model and matching tokenizer.
Keep inference weight files at the locations referenced by the model. Supply
your artifact paths to `configure`.

```bash
python3 -m pip install onnx onnxruntime tokenizers numpy
python3 scripts/wiki_retrieval.py configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json
python3 scripts/wiki_retrieval.py refresh
python3 scripts/wiki_retrieval.py search "your query" --mode both
```

When required by your model, include distinct query and document prefixes in
`configure`, for example `--query-prefix "query: " --document-prefix "passage: "`.
Check `semantic_status` in the refresh output and `semantic_lane` in the query
output. A query that ran semantic retrieval reports `semantic_lane: ready`.
Auto mode can return lexical results on its own.

For raw fallback, build the wiki index first. Build the raw index separately
after adding source Markdown under `raw/`.

```bash
python3 scripts/raw_retrieval.py rebuild
python3 scripts/wiki_retrieval.py search "your query" --mode auto --raw-fallback
python3 scripts/raw_retrieval.py search "source query"
```

Raw fallback runs only when all requested wiki lanes are empty.

`state/wiki_index.sqlite` and `state/raw_index.sqlite` are separate disposable
derived indexes. Raw rebuilds update only added, changed, or removed Markdown
files using stat identity and, on Windows, content checksums. Raw search returns labeled source candidates after
reopening the canonical byte range. Raw retrieval is lexical-only: it adds no
ONNX vectors, RRF, ANN, or daemon. Run `refresh` once after the final canonical
wiki writer: it atomically rebuilds lexical state, reuses compatible vectors,
and embeds only missing wiki chunks when local artifacts are configured. Local
ONNX uses zero API tokens and remains optional. Workflow output keeps
`wiki_complete`, `retrieval_ready`, and semantic status separate. By default, Markdown files up to
64 KiB remain one chunk; larger files split at headings and then paragraphs.
Wiki lane ranks stay separate, and BM25 is never compared with cosine. Wiki and
raw lexical results return `freshness: unchecked`; reopen their listed Markdown
paths before treating them as evidence. Run `status` for path/size/mtime
readiness and `doctor` for exhaustive content validation. On Windows, `status`
also checks content digests for same-size changes with restored mtimes. The `wiki-only` profile intentionally contains no `warehouse/jsonl/`.

The raw `tree <raw-path>`, `ancestors <node-id>`, and `subtree <node-id>`
commands are optional planning aids, not evidence or coverage units. Use their
heading paths or exact subtree ranges only when they help navigation, and reopen
canonical Markdown before synthesis.
These read commands never rebuild. If the current source checksum differs from
the index, they return `state: stale` with rebuild guidance and omit structure
and content; run `rebuild --exact` explicitly or continue by reading Markdown directly.
"""


def ensure_safe_target(target: Path, force: bool) -> None:
    if not target.exists():
        target.mkdir(parents=True, exist_ok=True)
        return

    has_entries = any(target.iterdir())
    if has_entries and not force:
        raise SystemExit(
            f"Refusing to scaffold into non-empty directory: {target}\n"
            "Use --force to install or remove retrieval helpers in an existing vault."
        )


ACTIVE_PROFILE = "wiki-only"
ARCHIVED_PROFILES = ("wiki-plus-ontology", "llm-first-ontology")
RETRIEVAL_HELPERS = (
    "reindex_sqlite_operational.py",
    "wiki_retrieval.py",
    "raw_retrieval.py",
    "vault_config_lock.py",
)
RETRIEVAL_IGNORES = (
    "state/*.sqlite",
    "state/retrieval_config.json",
    "state/retrieval.lock",
)


def wiki_only_agents_md(sqlite_enabled: bool = True) -> str:
    return """# AGENTS.md

This repository is an Obsidian-first LLM Wiki.

The human curates sources and asks questions.
The agent maintains the wiki.

<!-- LLM_WIKI_CONTRACT_START -->

## Mission

Maintain a persistent, high-signal markdown wiki that sits between raw sources and future reasoning.

Do not answer only in chat when the result belongs in the wiki.
Prefer to turn durable work into durable markdown pages.

## Architecture

There are three layers:

1. `raw/` contains immutable source material. Never modify source contents.
2. `wiki/` contains LLM-maintained pages. The agent may create, update, rename, merge, and cross-link these pages.
3. `AGENTS.md` defines the operating rules.

## Core Rules

1. Treat `raw/` as source of truth and `wiki/` as maintained synthesis.
2. Never edit files inside `raw/` unless the user explicitly asks.
3. Prefer many small linked pages over one giant dumping-ground page.
4. Use Obsidian wikilinks like `[[concept-name]]` whenever a stable concept, entity, person, project, or source page exists.
5. Preserve uncertainty. If a claim is weak, disputed, inferred, or contradicted, say so explicitly.
6. Cite the underlying source page beside the relevant claim or paragraph, using an existing section anchor when useful. Explain meaningful connections and preserve relevant source conditions and limits. Keep prose readable; do not require a citation per sentence or extra evidence sections.
7. When answering substantial questions, save the answer into `wiki/analyses/` unless the user asks for chat-only output.
8. Keep `wiki/_meta/index.md` and `wiki/_meta/log.md` current after meaningful work.

## Folder Semantics

- `wiki/sources/`: one page per source, including source metadata, summary, key claims, and links to affected pages
- `wiki/concepts/`: concepts, frameworks, recurring ideas, terminology
- `wiki/entities/`: organizations, products, systems, places, or domain objects
- `wiki/people/`: people and roles
- `wiki/projects/`: efforts, initiatives, cases, programs, or workstreams
- `wiki/timelines/`: chronological pages
- `wiki/analyses/`: saved answers, comparison memos, synthesis notes, decision memos
- `wiki/_meta/`: dashboard, index, log, and other operational pages

## Page Creation And Promotion Thresholds

- Create or refresh a `wiki/sources/` page for an explicit source that should remain verifiable or reusable.
- Create or promote a concept, entity, person, project, or timeline page only when it is stable enough for future reuse, appears across multiple sources or canonical surfaces, or the user explicitly asks to preserve it.
- A passing mention is not enough for a standalone page. Keep it in the source page until its scope becomes durable.
- Before creating a page, search for an existing page with overlapping scope. Extend or merge the existing page instead of creating a duplicate.
- Use `wiki/analyses/` for durable comparisons, decisions, synthesized answers, plan reviews, and unresolved tradeoffs.
- A thin stub is acceptable only when the page is required as a navigation or evidence path and its missing evidence is stated explicitly.

## Page Conventions

Every wiki page should start with YAML frontmatter when practical.

Recommended fields:

```yaml
---
title: Example Page
type: concept
status: active
created: 2026-04-08
updated: 2026-04-08
tags:
  - llm-wiki
sources:
  - "[[source-2026-04-08-example]]"
---
```

Guidelines:

- `title`: human-readable page title
- `type`: one of `source`, `concept`, `entity`, `person`, `project`, `timeline`, `analysis`, `meta`
- `status`: usually `active`, `draft`, `superseded`, or `open-question`
- `sources`: wikilinks to source pages, not raw file paths
- Keep sections crisp and scannable
- Use headings instead of long uninterrupted prose

## Certified Source Ingest

For raw source-to-wiki work that needs full coverage, batch processing, or a
`ready` completion claim, invoke the installed `llm-wiki-loop` skill before
semantic mutation. That skill owns the procedure, coverage, batch, and final
review runtime; it runs from its own skill directory and records only receipts
and state under this wiki.

If the loop skill is unavailable, you may make clearly labelled draft or manual
wiki edits, but do not claim `full` coverage or `ready` ingest completion.

## Source Ingest Workflow

When the user asks to ingest a source:

1. For certified ingest, invoke `llm-wiki-loop`; otherwise state that the work
   is an uncertified draft before editing.
2. Read the raw source from `raw/inbox/`, `raw/processed/`, or `raw/notes/`.
3. Locate the matching page in `wiki/sources/`. If it does not exist, create it.
4. Write or update:
   - concise overview plus coverage-preserving section synthesis
   - key facts
   - important claims
   - contradictions or uncertainties
   - open questions
   - links to affected wiki pages
5. Update every affected concept, entity, person, project, or timeline page.
6. Create missing pages when a concept or entity clearly deserves its own page.
7. Rebuild or refresh `wiki/_meta/index.md` if page inventory changed.
8. Append an entry to `wiki/_meta/log.md`.

## Query Workflow

When the user asks a question:

1. Read `wiki/_meta/index.md` first.
2. Identify likely relevant pages. When SQLite helpers exist, run `python3 scripts/wiki_retrieval.py --repo-root . search "<query>" --mode auto` from the vault root.
3. Read the smallest set of pages that can answer well.
4. Follow wikilinks. When a page you read contains `[[link-name]]` wikilinks relevant to the question, resolve and read those linked pages too. Wikilinks are not decoration; they are paths to evidence. For example, `[[concept-name]]` maps to `wiki/concepts/concept-name.md`, and `[[source-example]]` maps to `wiki/sources/source-example.md`.
5. Traverse recursively. If a linked page contains further relevant wikilinks, follow them to a reasonable depth of 2–3 hops. Stop when the question is answered or no more relevant links exist.
6. If wiki evidence is missing or too thin, or exact verification/coverage is
   needed, consult canonical `raw/`. When SQLite helpers exist, prefer
   `wiki_retrieval.py search "<query>" --mode auto --raw-fallback` for empty wiki results, or use
   `raw_retrieval.py search` directly for source planning. Keep raw candidates
   separate and reopen their listed byte ranges before use.
7. Synthesize an answer grounded in the wiki and any explicitly verified raw evidence.
8. If the answer is durable, save it into `wiki/analyses/`.
9. Cross-link that analysis page from relevant pages if appropriate.
10. Append a `query` log entry for substantial work.

## Link Traversal Rules

- **Minimum depth.** For any question involving two or more concepts, follow at least 2 hops of relevant wikilinks before answering. Do not stop at the first page.
- **Fan-out.** When a page links to multiple concepts relevant to the question, read all of those linked pages, not just the first.
- **Refuse when evidence is absent.** If, after traversing up to 3 hops, no evidence supports an answer, explicitly state that the evidence is absent. Do not fabricate an answer.
- **Track the path.** Before answering, list every page read in traversal order.

## New Thread Bootstrap

When a new agent opens this repository in a fresh conversation:

1. Read `AGENTS.md` first.
2. Read `wiki/_meta/index.md` before answering wiki questions.
3. Read `wiki/_meta/log.md` if recent work or unfinished threads may matter.
4. Treat this repository as a persistent wiki workspace, not a one-shot chat scratchpad.
5. Prefer updating `wiki/` pages over leaving durable synthesis only in chat.

Default startup assumptions:

- This repo-specific `AGENTS.md` is the primary operating contract for future agents working inside this project.
- The local CLI in `scripts/llm_wiki.py` is support tooling, not the source of truth.
- If a future agent can answer from existing wiki pages, it should avoid rereading the full raw corpus unless needed for verification or coverage.

## AGENTS Vs Skills

For this repository:

- Prefer `AGENTS.md` for repo-specific workflow, page conventions, ingest/query rules, and maintenance behavior.
- Prefer a reusable skill only if the behavior should work across many repositories or outside this specific vault.
- Do not assume a custom skill will auto-activate in future conversations unless the environment explicitly exposes and triggers that skill.
- Therefore, if reliability for the next agent is the goal, encode the rule here in `AGENTS.md` and keep examples in `README.md` or `wiki/_meta/`.
- Certified raw ingest is the explicit exception: it requires `llm-wiki-loop`.

## Lint Workflow

When the user asks for a health check:

Look for:

- broken wikilinks
- orphan pages
- duplicate pages with overlapping scope
- important concepts mentioned repeatedly but lacking pages
- stale summaries
- unsupported claims
- contradictions not yet surfaced

When possible, fix issues directly and record the pass in the log.

## Writing Style

- Be factual, compressed, and explicit
- Prefer synthesis over paraphrase
- Preserve provenance
- Use bullet lists when they make scanning easier
- Avoid hype language
- Distinguish fact, inference, and speculation

## Naming

- Use kebab-case filenames
- Keep names stable once linked widely
- Prefer descriptive filenames over cute ones

Examples:

- `wiki/sources/source-2026-04-08-karpathy-llm-wiki.md`
- `wiki/concepts/persistent-synthesis.md`
- `wiki/analyses/analysis-2026-04-08-rag-vs-llm-wiki.md`

## Maintenance Defaults

- If a new answer would be useful later, save it
- If a page is thin but necessary, create a stub instead of omitting it
- If a source changes the meaning of an older page, revise the older page
- If a source conflicts with earlier material, note the conflict explicitly

## Safe Boundaries

- Do not silently delete meaningful content
- If merging or renaming broad pages, preserve redirects or update all inbound links
- Do not overstate certainty
- Do not fabricate citations or source coverage

## Human Collaboration

Default assumption:

- The human wants the wiki to compound over time
- The agent should leave behind clean artifacts, not just temporary chat output

If unsure whether something belongs in the wiki, prefer asking:
`Should I save this as a wiki page?`

## Loop Runtime Boundary

Do not expect `scripts/wiki_workflow.py`, `scripts/wiki_batch.py`, or
`scripts/pipeline_check.py` in this repository. They are intentionally owned and
executed by `llm-wiki-loop`. The skill validates this wiki with its own runtime,
then writes only durable run state, receipts, and canonical wiki changes here.

<!-- LLM_WIKI_CONTRACT_END -->
""" + retrieval_contract(sqlite_enabled)


def readme(target: Path, sqlite_enabled: bool = True) -> str:
    root = target.resolve()
    return f"""# LLM Wiki for Obsidian

An Obsidian-first, agent-maintained wiki inspired by Andrej Karpathy's `LLM Wiki` idea:
[LLM Wiki gist](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)

This project gives you:

- A practical folder layout for raw sources and generated wiki pages
- A small local CLI for `ingest`, `reindex`, `lint`, `status`, and `log`
- An `AGENTS.md` file that tells Codex how to maintain the wiki
- Obsidian-friendly markdown pages, wikilinks, and stable metadata

## What This System Is

This is not a generic RAG chatbot.

It is a persistent knowledge base with three layers:

1. `raw/`: immutable source material you collect
2. `wiki/`: markdown pages the LLM creates and updates
3. `AGENTS.md`: the operating schema that tells the LLM how to work

You read and curate.
The LLM ingests, cross-links, updates, and keeps the wiki healthy.

## Folder Layout

```text
{root.name}/
├── AGENTS.md
├── README.md
├── raw/
│   ├── inbox/
│   ├── processed/
│   ├── assets/
│   └── notes/
├── scripts/
│   └── llm_wiki.py
├── templates/
│   └── source_page_template.md
└── wiki/
    ├── _meta/
    │   ├── dashboard.md
    │   ├── index.md
    │   └── log.md
    ├── analyses/
    ├── concepts/
    ├── entities/
    ├── people/
    ├── projects/
    ├── sources/
    └── timelines/
```

## Quick Start

### 1. Open This Folder As An Obsidian Vault

In Obsidian:

1. `Open folder as vault`
2. Select `{root}`

Recommended Obsidian settings:

- Files and Links -> `New link format`: `Relative path to file`
- Files and Links -> `Use [[Wikilinks]]`: enabled
- Files and Links -> `Attachment folder path`: `raw/assets`

Helpful plugins:

- `Dataview`
- `Web Clipper`
- `Templater` (optional)
- `Marp` (optional for decks)

### 2. Create A Virtual Environment

```bash
cd {root}
python3 -m venv .venv
source .venv/bin/activate
python scripts/llm_wiki.py status
```

No third-party Python packages are required.

### 3. Add Sources

Drop files into `raw/inbox/`.

Examples:

- Markdown clipped from a web article
- Notes exported from Obsidian or Apple Notes
- Meeting transcripts
- Research summaries
- Plain text files

If a source is a PDF, web page, or image-heavy document, keep the raw file in `raw/inbox/` and either:

- also save a companion markdown/text note into `raw/notes/`, or
- ask me to read the file directly and write the wiki updates

### 4. Register A Source

Run:

```bash
python scripts/llm_wiki.py ingest raw/inbox/my-source.md --title "My Source Title"
```

This does three things:

- creates a source page in `wiki/sources/`
- appends an ingest entry to `wiki/_meta/log.md`
- rebuilds `wiki/_meta/index.md`

This is source registration only.
It does not auto-summarize the source or perform ontology-backed ingest.
That is deliberate: the LLM through `llm-wiki-loop` should read the source and write the synthesis with context.

### 5. Ask Me To Maintain The Wiki

Use prompts like:

- `Read raw/inbox/my-source.md and fully ingest it into the wiki.`
- `Update the relevant concept, entity, and project pages based on the new source.`
- `Create any missing pages that should exist after this ingest.`
- `Run a wiki health check and fix broken or missing cross-links.`
- `Answer my question using the wiki, then save the answer under wiki/analyses/.`

The operating rules I should follow are in `AGENTS.md`.

## Daily Workflow

### Ingest One Source Carefully

1. Put a source into `raw/inbox/`
2. Register it with the CLI
3. Ask me to use `llm-wiki-loop` to process it into the wiki
4. Review the changed pages in Obsidian
5. Move the raw file into `raw/processed/` when you are happy

### Batch Ingest

1. Put many files into `raw/inbox/`
2. Register each source with the CLI
3. Ask me to use `llm-wiki-loop` to process them through the certified batch workflow
4. Ask me to run `lint` and clean up gaps afterward

The completion path is stricter than lint. `llm-wiki-loop` supplies the full
coverage receipt, source procedure, one-writer batch, structural check, and
certification runtime from the installed skill; this repository keeps only its
resulting state and Markdown artifacts.

## Commands

### Status

```bash
python scripts/llm_wiki.py status
```

Shows counts for raw files, wiki pages, log entries, and index entries.

### Rebuild Index

```bash
python scripts/llm_wiki.py reindex
```

Recreates `wiki/_meta/index.md` from the current wiki pages.

### Lint

```bash
python scripts/llm_wiki.py lint
```

Orphan pages are advisory by default. To make them fail the command, run:

```bash
python scripts/llm_wiki.py lint --strict-orphans
```

Checks for:

- broken wikilinks
- orphan pages not referenced by another non-meta page (`wiki/_meta/` navigation and self-links do not count)
- pages without YAML frontmatter

### Append A Log Entry

```bash
python scripts/llm_wiki.py log query "Compared two vendors and created a summary page."
```

## How To Have Me Maintain The Wiki Well

When you want me to work on this wiki, point me at this project root and say exactly what mode you want:

- `Ingest mode`: read a new source and integrate it
- `Query mode`: answer a question from the wiki and save the answer back
- `Lint mode`: inspect the wiki for health issues and fix them
- `Refactor mode`: improve page structure, naming, and linking without changing factual content

Good maintenance prompts:

- `Use AGENTS.md. Ingest raw/inbox/2026-04-08-openai-agents.md into the wiki.`
- `Use AGENTS.md. Treat python scripts/llm_wiki.py ingest as source registration only, then use llm-wiki-loop for certified ingest.`
- `Use AGENTS.md. Compare the two project pages and save the result under wiki/analyses/.`
- `Use AGENTS.md. Run a lint pass, fix broken links, and update the dashboard.`
- `Use AGENTS.md. Read the last five log entries and continue the unfinished threads.`

## Suggested Ingest Routine

For best results, ask me to do this sequence on each source:

1. Read the raw source
2. Update the source page summary and metadata
3. Update affected overview, concept, entity, person, project, or timeline pages
4. Add or revise cross-links
5. Note contradictions, open questions, and follow-up leads
6. Rebuild index if new pages were created
7. Append a clear log entry

## Scaling Later

This starter kit intentionally avoids heavier infrastructure.

When the wiki grows, you can add:

- local search over markdown
- vector search
- Dataview dashboards
- graph analytics
- git-based review workflows

Until then, `index.md`, `log.md`, and the folder structure are enough to run today.
""" + retrieval_readme(sqlite_enabled)


def source_template() -> str:
    return """---
title: "{{title}}"
type: source
status: inbox
created: "{{date}}"
updated: "{{date}}"
raw_path: "{{raw_path}}"
tags:
  - source
  - llm-wiki
---

# {{title}}

## Source Metadata

- Raw path: `{{raw_path}}`
- Registered: `{{date}}`

## Summary

TBD.

## Key Facts

- TBD

## Important Claims

- TBD

## Contradictions Or Uncertainty

- TBD

## Open Questions

- TBD

## Affected Pages

- TBD
"""


def dashboard_md(date: str) -> str:
    return f"""---
title: Dashboard
type: meta
status: active
created: {date}
updated: {date}
---

# Dashboard

## Current Focus

- Add sources to `raw/inbox/`
- Register them with `python scripts/llm_wiki.py ingest ...`
- Ask the LLM to integrate them into the wiki

## Useful Commands

```bash
python scripts/llm_wiki.py status
python scripts/llm_wiki.py reindex
python scripts/llm_wiki.py lint
```

## Review Rhythm

- After each ingest: inspect updated pages
- Weekly: run lint
- Monthly: refactor naming and archive stale work
"""


def index_md(date: str) -> str:
    return f"""---
title: "Index"
type: meta
status: active
created: {date}
updated: {date}
---

# Index

This file is rebuilt by `python scripts/llm_wiki.py reindex`.

## Meta

- [[dashboard]] - Add sources to `raw/inbox/`
- [[log]] - Created the Obsidian-first project structure
"""


def log_md(date: str) -> str:
    return f"""---
title: Log
type: meta
status: active
created: {date}
updated: {date}
---

# Log

## [{date}] setup | Initialized LLM Wiki scaffold

- Created the Obsidian-first project structure
- Added `AGENTS.md`, CLI tools, templates, and meta pages
"""


def llm_wiki_py() -> str:
    return """#!/usr/bin/env python3
\"\"\"Minimal local tooling for an Obsidian-first LLM Wiki.

The `ingest` command performs source registration only.
It does not run ontology-backed extraction or full wiki synthesis.
\"\"\"

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIKI_DIR = ROOT / "wiki"
META_DIR = WIKI_DIR / "_meta"
RAW_DIR = ROOT / "raw"
TEMPLATE_PATH = ROOT / "templates" / "source_page_template.md"

VALID_PAGE_DIRS = [
    "analyses",
    "concepts",
    "entities",
    "people",
    "projects",
    "sources",
    "timelines",
]


def today() -> str:
    return dt.date.today().isoformat()


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^0-9a-z가-힣ㄱ-ㅎㅏ-ㅣ]+", "-", value)
    value = re.sub(r"-{2,}", "-", value)
    return value.strip("-") or "untitled"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def iter_markdown_pages() -> list[Path]:
    return sorted(path for path in WIKI_DIR.rglob("*.md") if path.is_file())


def page_title_from_content(path: Path, content: str) -> str:
    match = re.search(r'^title:\\s*"?(.*?)"?\\s*$', content, re.MULTILINE)
    if match:
        return match.group(1).strip()
    heading = re.search(r"^#\\s+(.+)$", content, re.MULTILINE)
    if heading:
        return heading.group(1).strip()
    return path.stem.replace("-", " ").title()


def page_type_from_path(path: Path) -> str:
    try:
        return path.relative_to(WIKI_DIR).parts[0]
    except ValueError:
        return "unknown"


def extract_summary(content: str) -> str:
    lines = [line.strip() for line in content.splitlines()]
    for line in lines:
        if not line or line.startswith("---") or line.startswith("#") or line.startswith("title:"):
            continue
        if line.startswith("type:") or line.startswith("status:") or line.startswith("created:") or line.startswith("updated:"):
            continue
        if line.startswith("- "):
            return line[2:].strip()
        return line
    return "No summary yet."


def has_frontmatter(content: str) -> bool:
    return content.startswith("---\\n")


def wikilinks(content: str) -> list[str]:
    return re.findall(r"\\[\\[([^\\]|#]+)", content)


def page_lookup() -> dict[str, Path]:
    lookup: dict[str, Path] = {}
    for path in iter_markdown_pages():
        lookup[path.stem] = path
    return lookup


def rebuild_index() -> Path:
    pages_by_section: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for path in iter_markdown_pages():
        rel = path.relative_to(WIKI_DIR)
        content = read_text(path)
        if rel == Path("_meta/index.md"):
            continue
        title = page_title_from_content(path, content)
        summary = extract_summary(content)
        section = page_type_from_path(path)
        pages_by_section[section].append((path.stem, title, summary))

    lines = [
        "---",
        'title: "Index"',
        "type: meta",
        "status: active",
        f"created: {today()}",
        f"updated: {today()}",
        "---",
        "",
        "# Index",
        "",
        "This file is rebuilt by `python scripts/llm_wiki.py reindex`.",
        "",
    ]

    ordered_sections = ["_meta"] + VALID_PAGE_DIRS
    for section in ordered_sections:
        entries = sorted(pages_by_section.get(section, []), key=lambda item: item[1].lower())
        if not entries:
            continue
        heading = "Meta" if section == "_meta" else section.replace("-", " ").title()
        lines.extend([f"## {heading}", ""])
        for stem, title, summary in entries:
            lines.append(f"- [[{stem}]] - {summary}")
        lines.append("")

    out = META_DIR / "index.md"
    write_text(out, "\\n".join(lines).rstrip() + "\\n")
    return out


def append_log(kind: str, title: str, bullets: list[str]) -> Path:
    path = META_DIR / "log.md"
    existing = read_text(path) if path.exists() else "---\\ntitle: Log\\ntype: meta\\nstatus: active\\ncreated: {}\\nupdated: {}\\n---\\n\\n# Log\\n".format(today(), today())
    entry_lines = [
        "",
        f"## [{today()}] {kind} | {title}",
        "",
    ]
    for bullet in bullets:
        entry_lines.append(f"- {bullet}")
    entry_lines.append("")
    write_text(path, existing.rstrip() + "\\n" + "\\n".join(entry_lines))
    return path


def ingest_source(raw_path_str: str, title: str | None) -> int:
    raw_path = (ROOT / raw_path_str).resolve() if not Path(raw_path_str).is_absolute() else Path(raw_path_str).resolve()
    if not raw_path.exists():
        print(f"Source not found: {raw_path}", file=sys.stderr)
        return 1

    if ROOT not in raw_path.parents and raw_path != ROOT:
        print("Source path must live inside this project.", file=sys.stderr)
        return 1

    source_title = title or raw_path.stem.replace("-", " ").replace("_", " ").title()
    filename = f"source-{today()}-{slugify(source_title)}.md"
    source_page = WIKI_DIR / "sources" / filename
    relative_raw_path = raw_path.relative_to(ROOT).as_posix()

    template = read_text(TEMPLATE_PATH)
    content = (
        template.replace("{{title}}", source_title)
        .replace("{{date}}", today())
        .replace("{{raw_path}}", relative_raw_path)
    )

    if source_page.exists():
        print(f"Source page already exists: {source_page.relative_to(ROOT)}")
    else:
        write_text(source_page, content)
        print(f"Created source page: {source_page.relative_to(ROOT)}")

    append_log(
        "ingest",
        source_title,
        [
            f"Registered source at `{relative_raw_path}`",
            f"Created or reused `[[{source_page.stem}]]`",
            "Pending LLM synthesis and certified ingest with llm-wiki-loop",
        ],
    )
    rebuild_index()
    return 0


def lint_wiki(strict_orphans: bool = False) -> int:
    lookup = page_lookup()
    broken: list[tuple[Path, str]] = []
    orphans: list[Path] = []
    no_frontmatter: list[Path] = []
    inbound: dict[str, int] = defaultdict(int)

    for path in iter_markdown_pages():
        content = read_text(path)
        rel = path.relative_to(WIKI_DIR)
        is_meta_page = rel.parts[0] == "_meta"
        if not has_frontmatter(content):
            no_frontmatter.append(path)
        for link in wikilinks(content):
            if link in lookup:
                if not is_meta_page and lookup[link] != path:
                    inbound[link] += 1
            else:
                broken.append((path, link))

    for stem, path in lookup.items():
        rel = path.relative_to(WIKI_DIR)
        if rel.parts[0] == "_meta":
            continue
        if inbound.get(stem, 0) == 0:
            orphans.append(path)

    print("Lint results")
    print(f"- Broken wikilinks: {len(broken)}")
    print(f"- Orphan pages: {len(orphans)}")
    print(f"- Missing frontmatter: {len(no_frontmatter)}")
    print("")

    if broken:
        print("Broken wikilinks:")
        for path, link in broken:
            print(f"- {path.relative_to(ROOT)} -> [[{link}]]")
        print("")

    if orphans:
        print("Orphan pages:")
        for path in orphans:
            print(f"- {path.relative_to(ROOT)}")
        print("")

    if no_frontmatter:
        print("Pages missing frontmatter:")
        for path in no_frontmatter:
            print(f"- {path.relative_to(ROOT)}")
        print("")

    return 1 if broken or no_frontmatter or (strict_orphans and orphans) else 0


def status() -> int:
    markdown_pages = iter_markdown_pages()
    raw_files = [path for path in RAW_DIR.rglob("*") if path.is_file()]
    log_path = META_DIR / "log.md"
    index_path = META_DIR / "index.md"
    log_entries = 0
    index_entries = 0

    if log_path.exists():
        log_entries = len(re.findall(r"^##\\s+\\[", read_text(log_path), re.MULTILINE))
    if index_path.exists():
        index_entries = len(re.findall(r"^- \\[\\[", read_text(index_path), re.MULTILINE))

    print("LLM Wiki status")
    print(f"- Root: {ROOT}")
    print(f"- Raw files: {len(raw_files)}")
    print(f"- Wiki pages: {len(markdown_pages)}")
    print(f"- Log entries: {log_entries}")
    print(f"- Index entries: {index_entries}")
    return 0


def log_command(kind: str, title: str, bullets: list[str]) -> int:
    append_log(kind, title, bullets or ["No details recorded."])
    print(f"Appended {kind} entry to wiki/_meta/log.md")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local tooling for an Obsidian-first LLM Wiki. `ingest` is source registration only."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser(
        "ingest",
        help="Register a raw source and create a source page stub. This is not ontology-backed ingest.",
    )
    ingest.add_argument("path", help="Path to the raw source, absolute or relative to project root.")
    ingest.add_argument("--title", help="Human-readable title for the source page.")

    sub.add_parser("reindex", help="Rebuild wiki/_meta/index.md")
    lint_parser = sub.add_parser(
        "lint", help="Check for broken links, orphans, and missing frontmatter."
    )
    lint_parser.add_argument(
        "--strict-orphans",
        action="store_true",
        help="Return nonzero when orphan pages are found; by default they are advisory.",
    )
    sub.add_parser("status", help="Show counts and basic wiki health metrics.")

    log_parser = sub.add_parser("log", help="Append a structured log entry.")
    log_parser.add_argument("kind", help="Entry type such as ingest, query, lint, or refactor.")
    log_parser.add_argument("title", help="Short title for the log entry.")
    log_parser.add_argument(
        "details",
        nargs="*",
        help="Optional bullet items for the log entry.",
    )

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "ingest":
        return ingest_source(args.path, args.title)
    if args.command == "reindex":
        out = rebuild_index()
        print(f"Rebuilt {out.relative_to(ROOT)}")
        return 0
    if args.command == "lint":
        return lint_wiki(strict_orphans=args.strict_orphans)
    if args.command == "status":
        return status()
    if args.command == "log":
        return log_command(args.kind, args.title, args.details)

    parser.error("Unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
"""


def scaffold(
    target: Path,
    force: bool,
    profile: str = ACTIVE_PROFILE,
    sqlite_enabled: bool = True,
) -> None:
    if profile != ACTIVE_PROFILE:
        archived = ", ".join(ARCHIVED_PROFILES)
        raise SystemExit(
            f"profile={profile} is archived and unavailable in the active bootstrap "
            f"({archived}); create a wiki-only workspace instead"
        )
    ensure_safe_target(target, force)
    if not any(target.iterdir()):
        _write_scaffold(target, sqlite_enabled)
        _sync_retrieval(target, sqlite_enabled)
        return

    # The bootstrap can also be imported directly from this file. Load its own
    # lock helper without a dependency on the caller's import path.
    gate = runpy.run_path(str(Path(__file__).with_name("vault_config_lock.py")))
    with gate["retrieval_lock"](target):
        _retire_legacy_config_lock(target)
        _write_scaffold(target, sqlite_enabled)
        _sync_retrieval(target, sqlite_enabled)


def _retire_legacy_config_lock(target: Path) -> None:
    lock_path = target / "state" / "retrieval_config_lock.sqlite"
    if not lock_path.exists():
        return
    import sqlite3

    # Wait for old writers already using the legacy DB. Old tools still
    # awaiting admission must be stopped before switching to the new helpers.
    try:
        with closing(sqlite3.connect(lock_path)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.DatabaseError as exc:
        if exc.sqlite_errorcode not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
            raise OSError(f"cannot retire legacy retrieval lock {lock_path}: {exc}") from exc
    lock_path.unlink(missing_ok=True)


def _write_scaffold(target: Path, sqlite_enabled: bool) -> None:
    date = today()
    directories = [
        target / "raw" / "inbox",
        target / "raw" / "processed",
        target / "raw" / "assets",
        target / "raw" / "notes",
        target / "scripts",
        target / "templates",
        target / "wiki" / "_meta",
        target / "wiki" / "analyses",
        target / "wiki" / "concepts",
        target / "wiki" / "entities",
        target / "wiki" / "people",
        target / "wiki" / "projects",
        target / "wiki" / "sources",
        target / "wiki" / "timelines",
    ]

    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)

    scaffold_files = {
        "AGENTS.md": wiki_only_agents_md(sqlite_enabled),
        "README.md": readme(target, sqlite_enabled),
        ".gitignore": gitignore_text(),
        "scripts/llm_wiki.py": llm_wiki_py(),
        "templates/source_page_template.md": source_template(),
        "wiki/_meta/dashboard.md": dashboard_md(date),
        "wiki/_meta/index.md": index_md(date),
        "wiki/_meta/log.md": log_md(date),
    }
    for relative, content in scaffold_files.items():
        path = target / relative
        if not path.exists() and not path.is_symlink():
            write_text(path, content)

    ignore = target / ".gitignore"
    content = ignore.read_bytes()
    existing_lines = set(content.splitlines())
    rules = [line.encode() for line in RETRIEVAL_IGNORES]
    missing = [line for line in rules if line not in existing_lines]
    if missing:
        with ignore.open("ab") as stream:
            if content and not content.endswith(b"\n"):
                stream.write(b"\n")
            stream.write(b"\n".join(missing) + b"\n")


def _sync_retrieval(target: Path, sqlite_enabled: bool) -> None:
    schema = target / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
    if sqlite_enabled:
        for helper in RETRIEVAL_HELPERS:
            shutil.copyfile(Path(__file__).with_name(helper), target / "scripts" / helper)
        write_text(schema, sqlite_operational_schema_sql())
        return

    for database in ("wiki_index.sqlite", "raw_index.sqlite"):
        for suffix in ("", "-wal", "-shm", "-journal"):
            (target / "state" / f"{database}{suffix}").unlink(missing_ok=True)
    for helper in RETRIEVAL_HELPERS:
        (target / "scripts" / helper).unlink(missing_ok=True)
    schema.unlink(missing_ok=True)
    if schema.parent.is_dir() and not any(schema.parent.iterdir()):
        schema.parent.rmdir()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scaffold an Obsidian-first LLM Wiki workspace.")
    parser.add_argument("target", help="Target directory for the new workspace.")
    parser.add_argument(
        "--sqlite",
        choices=("on", "off"),
        help="Include the optional derived SQLite retrieval tools. Interactive runs ask when omitted; non-interactive runs default to on.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Install or remove retrieval helpers in an existing directory while preserving its Markdown.",
    )
    return parser


def resolve_sqlite_choice(explicit: str | None) -> bool:
    if explicit is not None:
        return explicit == "on"
    if not sys.stdin.isatty():
        return True
    answer = input(
        "Use the local SQLite retrieval index? "
        "Markdown remains canonical and SQLite is rebuildable. [Y/n] "
    ).strip().casefold()
    return answer not in {"n", "no"}


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    target = Path(args.target).expanduser().resolve()
    sqlite_enabled = resolve_sqlite_choice(args.sqlite)
    try:
        scaffold(
            target,
            args.force,
            profile=ACTIVE_PROFILE,
            sqlite_enabled=sqlite_enabled,
        )
    except OSError as exc:
        print(f"Wiki scaffold error: {exc}", file=sys.stderr)
        return 2
    sqlite_status = "on" if sqlite_enabled else "off"
    print(f"Scaffolded wiki-only LLM Wiki workspace at {target} with sqlite={sqlite_status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
