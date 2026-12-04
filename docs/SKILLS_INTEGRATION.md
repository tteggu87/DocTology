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

Resolve `<SKILL_DIR>` from the bootstrap skill's own `SKILL.md` when invoking
its scaffold. A new SQLite-enabled vault gets local retrieval scripts and a
schema. To enable semantic lookup, run the following from the vault root with
the model's matching tokenizer:

```bash
python scripts/wiki_retrieval.py configure --model-path models/model.onnx --tokenizer-path models/tokenizer.json
python scripts/wiki_retrieval.py refresh
python scripts/wiki_retrieval.py search "your query" --mode auto --raw-fallback
```

The loop's final refresh reads the same vault configuration. With older generated
helpers, check `search --help` for supported modes. Skill installation updates
the skill directory, while the vault retains its own helper versions.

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
