---
name: llm-wiki-query
description: Strictly read-only query, comparison, graph traversal, and citation-verified evidence lookup over an existing LLM Wiki (raw/ and wiki/). Use when answering questions, comparing multiple wiki concepts/entities, finding link paths between pages, or verifying source excerpts without modifying any file. Do not use to scaffold a new wiki (use llm-wiki-bootstrap) or ingest/mutate wiki pages (use llm-wiki-loop).
---

# LLM Wiki Query

Use this skill as the dedicated **read-only query and evidence verification** operator for an existing DocTology LLM Wiki.

Resolve `SKILL_DIR` to the directory containing this loaded `SKILL.md`. Always invoke `"<SKILL_DIR>/scripts/wiki_query.py"` explicitly with `--repo-root <vault_root>`, regardless of the current working directory.

## Truth & Grounding Contract

1. **Strict Read-Only**: Never create, edit, or delete files under `raw/`, `wiki/`, or `state/`.
2. **No Unread Citation**: Cite only document paths backed by an actual `receipt` returned by `ask` or `evidence` in the current turn.
3. **Honest Abstention**: When `metadata.missingEntities` is non-empty, explicitly tell the user which requested entities were not found or fell below the coverage threshold in the vault.
4. **Graph Bridges**: Candidates marked `origin: "graph_bridge"` were discovered via local PageRank over `.md` / `[[wikilink]]` connections; inspect their `receipt` before citing them as supporting context.

## Subcommands

- `status`: Probe read-only SQLite FTS indexes and ONNX semantic readiness (`packages`, `modelConfigured`, `modelPresent`, `vectorsRows`).
- `ask`: Default entry point. Combines lexical scan, optional ONNX vectors, Sleek v3 (Mean-IDF Adaptive Gate + Vector-Backbone + Local PPR Bridge), and SCR-Lite multi-anchor coverage, returning ranked candidates plus SHA-256 `ReadReceipt` excerpts.
- `neighbors`: List 1-hop inbound and outbound `.md` / `[[wikilink]]` neighbors of a given page.
- `path`: Find the shortest 1-to-3 hop link path connecting two wiki pages.
- `evidence`: Read exact excerpts and verify SHA-256 digests for specific `wiki/` or `raw/` paths.

See `references/query_modes.md` for choosing between `ask`, `neighbors`, `path`, and `evidence`.
