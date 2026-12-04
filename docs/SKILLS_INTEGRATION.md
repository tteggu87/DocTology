---
status: Active
source_of_truth: true
last_updated: 2026-12-04
superseded_by: N/A
---

# Skills integration

Use `llm-wiki-bootstrap` once to create a wiki and choose SQLite on or off. Use
`llm-wiki-loop` for repeated source-to-wiki growth and certification. Its gate
runtime stays inside the loop skill and operates a target through `--repo-root`;
it does not install gate executables in the target. Use
`repo-docs-intelligence-bootstrap` for code repositories whose docs and durable
working context must evolve with implementation.

For multi-source wiki growth, keep every linked run at its pre-mutation boundary
while workers stage drafts, apply one merged writer result, record current
question receipts, and invoke `batch seal`. The seal writes review and run state
outside `wiki/`, performs one optional retrieval refresh, and certifies the same
unchanged corpus snapshot.

Install all three with `python3 scripts/manage_skills.py install`. Copying only a `SKILL.md` is unsupported because bootstrap and Repo Docs depend on sibling scripts, assets, references, or eval fixtures.

## Generated vault search

Use the directory containing the bootstrap skill's `SKILL.md` for
`<SKILL_DIR>`. Replace `/absolute/path/to/vault` with the new vault's location.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" "/absolute/path/to/vault" --sqlite on
cd "/absolute/path/to/vault"
```

For optional semantic search, activate the Python 3 environment used to run
`llm-wiki-loop`. Supply the ONNX model, its matching tokenizer and any external
weight files in the locations referenced by the model. Replace the example
paths below with yours. Paths saved by `configure` may be relative to the vault.
Include query and document prefixes if required by your model.

```bash
python3 -m pip install onnx onnxruntime tokenizers numpy
python3 scripts/wiki_retrieval.py configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json
python3 scripts/wiki_retrieval.py refresh
python3 scripts/wiki_retrieval.py search "your query" --mode auto
```

Check the JSON output. A completed embedding refresh reports
`semantic_status: ready`, and a query that ran semantic search reports
`semantic_lane: ready`. Auto mode can still return lexical results if semantic
search is unavailable. The loop's final refresh uses the same vault settings.

Raw fallback requires a separate index of the source Markdown under `raw/`.
Rebuild it after adding source files.

```bash
python3 scripts/raw_retrieval.py rebuild
python3 scripts/wiki_retrieval.py search "your query" --mode auto --raw-fallback
```

Raw candidates appear under `lanes.raw.anchors` only when all requested wiki
lanes are empty. To check a source directly, run
`python3 scripts/raw_retrieval.py search "your query"`. On older vaults, inspect
the local helper's `search --help` for supported modes. Updating the installed
skill leaves an existing vault's scripts on their original version. To upgrade
a SQLite-enabled vault, finish pending retrieval and configuration commands,
then copy `reindex_sqlite_operational.py`, `wiki_retrieval.py`,
`raw_retrieval.py`, and `vault_config_lock.py` together from the bootstrap
skill's `scripts/` into the vault's `scripts/`. Run `refresh` in the vault
to regenerate vectors under the new preprocessing version. This upgrade needs
no scaffold overwrite. Finish older configuration commands before the first
SQLite-off transition as well. They predate the shared transition lock.

## Skill references and repository retrieval

Repo Docs keeps its core workflow in the skill entrypoint. Consult the
[workflow guide](../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md)
for detailed checks and the [retrieval and template reference](../.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md)
for commands and packaged files.

The wiki skills use Obsidian wikilinks inside generated vaults. Repo Docs memory uses portable relative Markdown links.

SQLite-enabled wiki vaults expose raw heading `tree`, `ancestors`, and `subtree`
queries as optional planning aids. `llm-wiki-loop` reopens canonical Markdown
before synthesis and reads Markdown directly when derived structure is off,
unavailable, or stale. Tree leaves never become a second coverage ledger.

Repo Docs carries five cooperating retrieval files: the portable Python owner,
POSIX and PowerShell native SQLite readers, and shared search/traversal SQL.
Agents run cheap `status` before substantial discovery, use unchecked search or
traversal only to choose Markdown to open, and reserve exact hashing/integrity
proof for `doctor`. Default trigram literal indexing can be disabled at rebuild
time with `--no-trigram` for storage-sensitive multi-gigabyte corpora.
