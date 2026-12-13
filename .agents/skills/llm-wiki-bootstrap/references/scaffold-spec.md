# Scaffold Spec

This skill bootstraps one small, opinionated `wiki-only` workspace. The former
`llm-first-ontology` and `wiki-plus-ontology` profiles are archived and are not
active CLI choices.

SQLite retrieval is the only first-run option:

- `--sqlite on`: include the Markdown-derived SQLite schema, rebuild tool, and retrieval CLI.
- The generated retrieval contract keeps wiki search primary and exposes raw
  search as a separate fallback/verification lane; it never blends scores.
- `--sqlite off`: create a Markdown wiki without the SQLite helpers or indexes.
- omitted in an interactive terminal: ask once, defaulting to yes.
- omitted outside a terminal: default to on without prompting.

For an existing vault, finish active commands from older helper versions,
then run the current bootstrap with `--force --sqlite on` or
`--force --sqlite off`. Enabling installs the four helpers and the SQL schema.
Disabling removes the bundle and both derived databases. Existing Markdown,
templates, and `state/retrieval_config.json` are preserved. The bootstrap
ignores `state/retrieval.lock` in Git and retains it for the next transition.
After enabling, rebuild the wiki index before searching, and build the raw
index separately if needed.

## Generated Tree

```text
<target>/
  AGENTS.md
  README.md
  raw/
    inbox/
    processed/
    assets/
    notes/
  scripts/
    llm_wiki.py
  templates/
    source_page_template.md
  wiki/
    _meta/
      dashboard.md
      index.md
      log.md
    analyses/
    concepts/
    entities/
    people/
    projects/
    sources/
    timelines/
```

With SQLite enabled, also generate:

```text
scripts/
  raw_retrieval.py
  reindex_sqlite_operational.py
  vault_config_lock.py
  wiki_retrieval.py
templates/llm-wiki-three-layer/
  sqlite_operational.schema.sql
```

## Design Intent

- `raw/` is immutable source storage.
- `wiki/` is maintained synthesis and the complete knowledge truth surface.
- `state/wiki_index.sqlite` is optional, disposable, and rebuildable from Markdown.
- `state/raw_index.sqlite` is a separate optional lexical index for immutable
  `raw/**/*.md`; it stores chunk metadata/offsets plus one FTS copy, reopens raw
  bytes for results, and does not add vectors or canonical truth.
- Lexical SQLite search and bounded wikilink traversal are candidate discovery only:
  they report unchecked freshness and callers reopen canonical Markdown before
  treating a result as evidence. `status` is the cheap stat gate; `doctor` is
  the exact content/vector gate.
- `AGENTS.md` is the repo-local contract for future agents.
- Certified source ingest is owned by `llm-wiki-loop`. The generated
  `AGENTS.md` routes full coverage, batch work, and `ready` completion to that
  standalone skill; its runtime remains inside the skill rather than being
  copied into the target repository.
- The reusable wiki workflow is enclosed by `LLM_WIKI_CONTRACT_START` and `LLM_WIKI_CONTRACT_END` markers.
- The scaffold contains no ontology JSONL, `intelligence/` contract layer, DuckDB, helper-model configuration, or proposal/review registry.
- The scaffold is usable without third-party Python dependencies.

## Safety Rules

- Use `--force` for directory targets that already contain files, with the
  user's approval. Existing scaffold text, user Markdown, and settings are
  preserved.
- Do not add ontology or analytical infrastructure by default.
- Do not assume embeddings or vector search are required.
- Do not treat SQLite as canonical semantic truth.
- Keep the generated README understandable for a human opening the repo for the first time.

## Suggested Follow-Up

1. Open the folder as an Obsidian vault.
2. Add the first source to `raw/inbox/`.
3. Ask the maintenance agent to follow the repo-local `AGENTS.md`.
4. Register the source, then invoke `llm-wiki-loop` for certified synthesis.
5. With SQLite enabled, run `python3 scripts/wiki_retrieval.py refresh` from
   the vault root. Use `python3 scripts/raw_retrieval.py rebuild` to index the
   source for raw search.
6. Add any future ontology system only through a separate, explicit product decision.

The optional CPU embedding path pools ordinary NumPy token tensors before converting them to Python. Masked means retain binary64 accumulation with scalar fallback for outlier columns. CLS still selects the first attended token. The model identity, tokenizer, prefix, padding and SQLite vector format are unchanged.
