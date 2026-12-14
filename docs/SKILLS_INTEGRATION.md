---
status: Active
source_of_truth: true
last_updated: 2026-12-14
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
Use the loop's Python 3 executable for package installation and retrieval.
Examples use `python3`. Use `python` instead if that is the executable in your
activated environment.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" "/absolute/path/to/vault" --sqlite on
cd "/absolute/path/to/vault"
```

Create a page under `wiki/concepts/` to try the search with known content.
Initialize the wiki index before any wiki search, including raw fallback.

```bash
python3 scripts/wiki_retrieval.py rebuild
python3 scripts/wiki_retrieval.py search "your query"
```

For optional semantic search, supply an ONNX model, its matching tokenizer,
and any inference weight files in the locations referenced by the model.
Replace the example paths with yours. Paths saved by `configure` may be
relative to the vault. Inference uses verified temporary copies, so the
temporary directory needs space for the model, inference weights, and tokenizer.

```bash
python3 -m pip install onnx onnxruntime tokenizers numpy
python3 scripts/wiki_retrieval.py configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json
python3 scripts/wiki_retrieval.py refresh
python3 scripts/wiki_retrieval.py search "your query" --mode auto
```

When the model requires distinct query and document prefixes, include flags
such as `--query-prefix "query: " --document-prefix "passage: "` in the
`configure` command. Use the prefixes specified by your model.

Check `semantic_status` in the refresh JSON and `semantic_lane` in the search
JSON. A search that ran semantic retrieval reports `semantic_lane: ready`.
The `status` and `doctor` commands report the recorded vector cohort and
Markdown index state. The search command exercises the configured runtime.
Auto mode can return lexical results on its own, and deduplication can leave
a successful semantic lane with no additional candidates. The loop's final
refresh uses the same vault settings.

On Windows the ONNX artifact key uses creation time when available to compare the path and its open handle. The selected model files are still verified by SHA-256 before use. Wiki query readiness also checks the stored corpus fingerprint. The separate passive dashboard indicator remains a bounded metadata check. Windows raw status and incremental rebuilds use content checksums even when size and modification time match. Rebuild an older raw index once after upgrading. Other platforms retain the fast stat check and support `rebuild --exact`.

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
skill's `scripts/` into the vault's `scripts/`. Add `state/retrieval.lock` to
the vault's `.gitignore`. For semantic search, run the package installation
command above in the loop's Python environment so it includes `onnx`. Run
`refresh` in the vault to rebuild the index and regenerate incompatible vectors.
The external-weight identity update rebuilds vectors for models with external
data on the first refresh.
The first refresh also rebuilds older vectors configured with `--pooling cls`.
For token-level output, this pooling mode selects the first token marked in the
attention mask, so left padding cannot occupy the selected position.

## Switch SQLite on or off in an existing vault

Finish any active commands from older versions of the retrieval helpers
before switching modes. Use the bootstrap from the current skill installation.
For example, replace the path below with the vault's location.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_llm_wiki.py" "/absolute/path/to/vault" --force --sqlite off
```

This removes the installed SQLite helpers, the schema, and the derived wiki
and raw databases. It preserves your Markdown, wiki index and log pages, and
saved ONNX settings. The bootstrap keeps `state/retrieval.lock` across mode
changes so retrieval writes and mode switches use the same lock. Keep this
file in place.

To re-enable retrieval, use `--force --sqlite on` against the same vault. Then
run the wiki rebuild or refresh and, for raw search, the separate raw rebuild.
The current mode is shown by the installed retrieval helpers and schema. An
existing vault's onboarding files may still describe the mode chosen at creation.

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
