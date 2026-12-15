---
status: Active
source_of_truth: true
last_updated: 2026-12-15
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
Use `install --dry-run` to check synchronization. If replacement and rollback
both fail, the installer reports where it kept the previous copy.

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

Use the bundled [Repo Docs Agent CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)
from the source tree or installed skill. It runs under `python3 -S` and wraps
the existing scaffold, validator, retrieval, and dogfood commands in the
`repo-docs-cli/v1` JSON envelope. `<SKILL_DIR>` is the directory containing
the Repo Docs `SKILL.md`.
On Windows, use your active environment's `python` in place of `python3`.

```bash
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --help
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --repo-root . orient --task "review entrypoints"
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --repo-root . impact
python3 -S "<SKILL_DIR>/scripts/repo_docs.py" --repo-root . verify --impacted --dry-run
```

Use `<command> --help` for instructions and examples, or `<command> --help-json`
for the command schema. `features` reads the optional [feature map](FEATURES.md).
`verify` runs matching `feature_checks` from the harness and stores evidence
locally. The map's Markdown examples give agents manual commands to run.
`loop start` creates the bounded verification session. Use the `turn.end`
`continuation` from `loop step` to decide whether to retry. A retry includes a
redacted prompt and preserves both ends of truncated check output. Pass
`--user-input-waiting` to yield before checks without consuming a round or
synthetic turn. Use `loop steer --note <text>` to record human guidance in
`audit_log`, clear repeated blockers, and extend budgets when needed.
Use `review-packet` to give a fresh reviewer context and check summaries. See the
[CLI workflow and harness schema](../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md#agent-cli).

For a full gate, run `gate --finalize` and then `gate --verify-finalized` after
the last edit. Receipt verification skips the harness and derives any implicit
changed-file list in temporary storage outside the repository.
DocTology enables its [project harness](../intelligence/policies/harness.yaml)
with distribution and Repo Docs checks, a Studio ingest-to-citation smoke test
and an offline lexical recall threshold. Use the Studio environment's
interpreter for the full gate so the smoke test can load LangGraph.
The `{python}` token selects that interpreter with platform-specific quoting.
The child commands load site packages even when the Agent CLI runs with `-S`.
To integrate checks in another repository, adapt the [harness template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml)
to `intelligence/policies/harness.yaml`. Paths must resolve within the repository.
Checks inherit the shell environment and have process-tree timeouts and
redacted output.

The compact [Repo Docs AGENTS template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md)
sets the reading budget and authority order in one root router. Fill its
verification harness with the target project's test, lint, and benchmark commands.
Fast path uses focused checks and read-only validation for isolated edits and
discovery. Full gate covers changes to structure, entrypoints, or contracts and
milestone closeout. Update the impact summary and wiki log, then run `--finalize`
and `--verify-finalized` after the last edit. If passing `--changed-files`, use
the same exact list for both commands.
The [14 evaluations](../.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json)
include Fast path restraint and canonical-first correction of stale configuration defaults.

The [retrieval and template reference](../.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md)
describes retrieval commands and packaged files.

Run the [Repo Docs bootstrap CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py)
to create missing files and install the retrieval helpers in an existing
repository directory. Use `--dry-run` to preview the scaffold. If the root
`AGENTS.md` already exists, the result includes an `agents_workflow_snippet`
for optional manual use.

```bash
python3 "<SKILL_DIR>/scripts/bootstrap_repo_docs.py" --repo-root <path> --profile full --retrieval on --intelligence on
```

The wiki skills use Obsidian wikilinks inside generated vaults. Repo Docs memory uses portable relative Markdown links.

SQLite-enabled wiki vaults expose raw heading `tree`, `ancestors`, and `subtree`
queries as optional planning aids. `llm-wiki-loop` reopens canonical Markdown
before synthesis and reads Markdown directly when derived structure is off,
unavailable, or stale. Tree leaves never become a second coverage ledger.

Repo Docs ships a portable Python CLI, POSIX and PowerShell native SQLite
readers, and shared search and traversal SQL. The `repo_docs_query.ps1` reader
passes parameters to `sqlite3.exe` over UTF-8 stdin, preserving Korean text and
quotes on Windows PowerShell 5.1. It bypasses the user's SQLite startup file and
checks the command exit code and JSON before emitting results. Both `search` and `search-batch`
in `repo_docs_retrieval.py` support `--mode literal|terms`. The default `terms`
mode uses token search. The `literal` mode matches the native SQLite readers'
trigram and token fallback behavior. Use `status` for a quick freshness check,
reopen canonical Markdown for search and traversal candidates, and use `doctor`
for exact content and integrity checks. Rebuild skips Markdown symlinks outside
the repository. Use `rebuild --no-trigram` to retain
compact token FTS for storage-sensitive corpora.
