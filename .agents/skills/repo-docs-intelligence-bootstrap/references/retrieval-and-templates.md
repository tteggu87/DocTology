# Retrieval and bundled files

Use this reference when installing the retrieval tools, choosing a retrieval
command, or locating a template. Run example commands in the target repository.
The links in the catalog resolve from this reference to files in the skill.

The bundled [Agent CLI](../scripts/repo_docs.py) exposes retrieval and the
maintenance workflow under `repo-docs-cli/v1`. See the [command and exit-code
tables](workflow-guide.md#agent-cli) or run `repo_docs.py --help-json` for
machine-readable help. Use the retrieval script directly for `search-batch`.

## Retrieval commands

Include the dependency-light retrieval script in the Repo Docs scaffold. Keep
its SQLite index disposable and non-blocking: a missing or stale index never
changes documentation truth or validator completion.

Install retrieval with `bootstrap_repo_docs.py --retrieval on` or copy the
bundled `scripts/repo_docs_retrieval.py`, `repo_docs_query.sh`,
`repo_docs_query.ps1`, `repo_docs_search.sql`, and `repo_docs_traverse.sql` into
the target repository's `scripts/` directory. Keep the POSIX wrapper executable.
The Python entrypoint remains the dependency-light portable owner of rebuild,
status, exact doctor, search, batch search, and traversal. The optional native
wrappers call `sqlite3`/`sqlite3.exe` directly and share the same SQL files; they
own no canonical truth or index mutation. The indexer reads only root `AGENTS.md`,
`docs/**/*.md`, and `wiki/**/*.md`; it never indexes source-code bodies. Its
heading chunks, relative Markdown-link edges, fingerprints, token FTS5 rows,
and default contentless trigram rows live in the atomically replaced
`state/repo_docs_index.sqlite` derived index.

Typical commands are:

```bash
python scripts/repo_docs_retrieval.py --repo-root . rebuild
python scripts/repo_docs_retrieval.py --repo-root . status
python scripts/repo_docs_retrieval.py --repo-root . search "runtime boundary"
python scripts/repo_docs_retrieval.py --repo-root . search --mode literal "literal text"
python scripts/repo_docs_retrieval.py --repo-root . search-batch "runtime boundary" "storage owner"
python scripts/repo_docs_retrieval.py --repo-root . search-batch --mode literal "literal text" "storage owner"
python scripts/repo_docs_retrieval.py --repo-root . traverse docs/README.md --hops 2 --limit 12
python scripts/repo_docs_retrieval.py --repo-root . doctor
scripts/repo_docs_query.sh --repo-root . search "literal text"
scripts/repo_docs_query.sh --repo-root . search --terms "strict token terms"
```

`rebuild` is the only mutating command and publishes through atomic replacement.
It checks the Markdown snapshot again at the publication boundary so a failed or
concurrent rebuild preserves the prior index. `status` uses a cheap path/size/
mtime fingerprint; `doctor` performs the explicit content-exact, row, payload,
and SQLite-integrity check. `search`, `search-batch`, and `traverse` deliberately
return `freshness: unchecked` candidates without hashing Markdown. Run `status`
before substantial discovery and `doctor` when exact proof is required; a stale
index may still select canonical Markdown to open and verify.

The default rebuild includes a contentless trigram index for literal substring
discovery. Use `rebuild --no-trigram` to keep a compact token FTS index, especially
for multi-gigabyte repositories. SQLite builds without the trigram tokenizer
automatically use the compact index.

Python `search` and `search-batch` default to `--mode terms` for strict
quoted-token AND matching, equivalent to the native wrapper's `--terms` option.
Python `--mode literal` shares the trigram and fallback semantics of
`repo_docs_search.sql`. Queries of three or more characters use trigram substring
matching when enabled and token phrase matching otherwise. Shorter queries use
token prefix matching. Delete the database at any time and rebuild it entirely
from Markdown.

Retrieval refresh failure must be reported separately but must not block canonical
docs or the validator completion gate.

`status`, `search`, `search-batch`, `traverse`, and `doctor` are read-only. Search
returns exactly one best chunk per document with source line ranges, so a long
document cannot consume the candidate set. Use `search-batch` for related queries
that benefit from one connection and cross-query attribution. Search and link
results are discovery candidates, not truth or validator evidence.

Keep CodeGraph, LSP, and `rg` responsible for code navigation. This derived
surface is lexical document retrieval plus bounded Markdown-link traversal
only; do not add embeddings, rank-fusion layers, approximate-neighbor indexes,
canonical JSONL truth stores, workflow engines, or runtime databases to this profile.

## Bundled Templates

Adapt the template for the corresponding document or contract in the target repository.
The root AGENTS template routes Fast Path and Full Gate work. Use the
[workflow guide](workflow-guide.md) for detailed Full Gate checks.

- [assets/AGENTS.template.md](../assets/AGENTS.template.md)
- [assets/docs/README.template.md](../assets/docs/README.template.md)
- [assets/docs/CURRENT_STATE.template.md](../assets/docs/CURRENT_STATE.template.md)
- [assets/docs/ARCHITECTURE.template.md](../assets/docs/ARCHITECTURE.template.md)
- [assets/docs/LAYERS.template.md](../assets/docs/LAYERS.template.md)
- [assets/docs/SKILLS_INTEGRATION.template.md](../assets/docs/SKILLS_INTEGRATION.template.md)
- [assets/docs/ROADMAP.template.md](../assets/docs/ROADMAP.template.md)
- [assets/docs/IMPACT_SUMMARY.template.md](../assets/docs/IMPACT_SUMMARY.template.md)
- [assets/docs/repo-map/README.template.md](../assets/docs/repo-map/README.template.md)
- [assets/docs/repo-map/ENTRYPOINTS.template.md](../assets/docs/repo-map/ENTRYPOINTS.template.md)
- [assets/docs/repo-map/MODULES.template.md](../assets/docs/repo-map/MODULES.template.md)
- [assets/docs/repo-map/DATA_FLOW.template.md](../assets/docs/repo-map/DATA_FLOW.template.md)
- [assets/docs/repo-map/SYMBOL_GRAPH.template.md](../assets/docs/repo-map/SYMBOL_GRAPH.template.md)
- [assets/docs/adr/README.template.md](../assets/docs/adr/README.template.md)
- [assets/docs/plans/README.template.md](../assets/docs/plans/README.template.md)
- [assets/docs/evidence/README.template.md](../assets/docs/evidence/README.template.md)
- [assets/docs/reviews/README.template.md](../assets/docs/reviews/README.template.md)
- [assets/docs/archive/README.template.md](../assets/docs/archive/README.template.md)
- [assets/wiki/decisions/README.template.md](../assets/wiki/decisions/README.template.md)
- [assets/wiki/_meta/index.template.md](../assets/wiki/_meta/index.template.md)
- [assets/wiki/_meta/log.template.md](../assets/wiki/_meta/log.template.md)
- [assets/wiki/analyses/analysis.template.md](../assets/wiki/analyses/analysis.template.md)
- [assets/docs/adr/ADR.template.md](../assets/docs/adr/ADR.template.md)
- [assets/docs/plans/IMPLEMENTATION_PLAN.template.md](../assets/docs/plans/IMPLEMENTATION_PLAN.template.md)
- [assets/docs/evidence/EVIDENCE.template.md](../assets/docs/evidence/EVIDENCE.template.md)
- [assets/docs/reviews/REVIEW.template.md](../assets/docs/reviews/REVIEW.template.md)
- [assets/wiki/decisions/decision.template.md](../assets/wiki/decisions/decision.template.md)
- [assets/intelligence/glossary.template.yaml](../assets/intelligence/glossary.template.yaml)
- [assets/intelligence/actions.template.yaml](../assets/intelligence/actions.template.yaml)
- [assets/intelligence/entities.template.yaml](../assets/intelligence/entities.template.yaml)
- [assets/intelligence/datasets.template.yaml](../assets/intelligence/datasets.template.yaml)
- [assets/intelligence/handler.template.yaml](../assets/intelligence/handler.template.yaml)
- [assets/intelligence/policy.template.yaml](../assets/intelligence/policy.template.yaml)
- [assets/intelligence/harness.template.yaml](../assets/intelligence/harness.template.yaml) provides opt-in checks and benchmark thresholds for `gate`. Copy it to `intelligence/policies/harness.yaml` and adapt it to the project.
- [assets/intelligence/lessons.template.yaml](../assets/intelligence/lessons.template.yaml) provides optional path-scoped verified lessons surfaced by `orient --paths`, `impact`, and `review-packet`. Copy it to `intelligence/policies/lessons.yaml` and adapt it to the project.
- [assets/intelligence/capabilities.template.yaml](../assets/intelligence/capabilities.template.yaml)
- [assets/intelligence/schema.template.sql](../assets/intelligence/schema.template.sql)

## Bundled Scripts

- [scripts/repo_docs.py](../scripts/repo_docs.py) (standard-library Agent CLI for orientation, impact, drift, gates, and sibling dispatch)
- [scripts/bootstrap_repo_docs.py](../scripts/bootstrap_repo_docs.py) (non-destructive scaffold and retrieval script installer)
- [scripts/validate_repo_docs_intelligence.py](../scripts/validate_repo_docs_intelligence.py)
- [scripts/repo_docs_retrieval.py](../scripts/repo_docs_retrieval.py) (derived Markdown retrieval only)
- [scripts/repo_docs_query.sh](../scripts/repo_docs_query.sh) and [scripts/repo_docs_query.ps1](../scripts/repo_docs_query.ps1) (optional native SQLite readers)
- [scripts/repo_docs_search.sql](../scripts/repo_docs_search.sql) and [scripts/repo_docs_traverse.sql](../scripts/repo_docs_traverse.sql) (shared native query contract)
- [scripts/repo_docs_dogfood.py](../scripts/repo_docs_dogfood.py) (read-only compatibility inventory and validation, with `standard_adrs` counts and default build-directory exclusions in the fingerprint. Use `--include-build-dirs` to include them.)
