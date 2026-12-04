---
title: Skills hardening and ONNX semantic search completion
type: implementation-plan
plan_id: PLAN-2026-12-04-SKILLS-ONNX-HARDENING
status: completed
source_of_truth: false
last_updated: 2026-12-04
decision_refs:
  - ../adr/ADR-0004-studio-runtime-separation.md
evidence_refs:
  - ../evidence/2026-12-04-skills-onnx-hardening.md
---

# PLAN-2026-12-04-SKILLS-ONNX-HARDENING: Skills hardening and ONNX semantic search completion

## Outcome

Complete the local ONNX semantic search workflow across DocTology's reusable skills and generated vault retrieval CLIs (Cogs 2–5), while hardening the three distributed skills under `.agents/skills/` (P0/P1: progressive disclosure for `repo-docs-intelligence-bootstrap`, `<SKILL_DIR>` path normalization and clean helper copying for `llm-wiki-bootstrap`, and removal of dead archived ontology/DuckDB files). All changes are split into two bounded execution stages so each worker run stays well within report and diff limits.

This plan coordinates work; it is not proof of implementation and does not replace an ADR.

## Scope

- **Stage 1 — ONNX semantic search cogs (Cogs 2, 3, 4, 5)**
  - `.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py`
  - `.agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py` (generated `AGENTS.md`, `README.md`, `.gitignore`)
  - `.agents/skills/llm-wiki-bootstrap/SKILL.md`
  - `.agents/skills/llm-wiki-loop/SKILL.md`
  - `tests/test_wiki_sqlite_semantic.py`, `tests/test_wiki_sqlite_index.py`
- **Stage 2 — P0/P1 skill hardening and documentation sync**
  - `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md` + `references/workflow-guide.md`, `references/retrieval-and-templates.md`
  - `.agents/skills/llm-wiki-bootstrap/SKILL.md`, `scripts/bootstrap_llm_wiki.py`, `scripts/reindex_sqlite_operational.py`, `scripts/wiki_retrieval.py`
  - Removal of dead legacy files in `.agents/skills/llm-wiki-bootstrap/` (`scripts/refresh_duckdb_analytics.py`, `scripts/verify_three_layer_drift.py`, `results.tsv`)
  - `tests/test_distribution.py`, `tests/test_wiki_sqlite_index.py`
  - Repo docs and memory sync (`docs/CURRENT_STATE.md`, `docs/SKILLS_INTEGRATION.md`, `docs/IMPACT_SUMMARY.md`, `wiki/_meta/log.md`)

## Non-Goals

- **Cog 1 (Wiki Studio read-only chat vector integration)** is explicitly deferred. Do not modify `runtime/` or `dashboard/`.
- Do not introduce RRF, score blending between lexical and semantic lanes, ANN databases, or background daemons.
- Do not restore archived ontology profiles (`llm-first-ontology`, `wiki-plus-ontology`) or copy Studio files into reusable skills or generated vaults.
- Do not modify unrelated pre-existing workspace files (e.g., `wiki/sources/2026-11-28-dram-hybrid-bonding.md`, `branding/`).

---

## Stages

### Stage 1: ONNX Semantic Search Cogs (Cogs 2–5)

#### 1.1 Cog 4 — Fix Internal Semantic Search Defects in `wiki_retrieval.py`

1. **Streaming SHA-256 + stat-cached artifact identity (`OnnxSemanticProvider._file_identity`)**
   - Replace `path.read_bytes()` with `1 MiB` chunked streaming reads via `path.open("rb")` so large ONNX models are never loaded wholly into RAM during identity hashing.
   - Cache digests in-process keyed by `(str(resolved_path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)`. Preserve `SemanticLaneUnavailable` on missing or unreadable files.
2. **Tokenizer-aware `pad_token_id` and optional `query_prefix` / `document_prefix`**
   - Extend `OnnxSemanticProvider.__init__` with `query_prefix: str = ""`, `document_prefix: str = ""`, and `pad_token_id: int | None = None`.
   - Resolve padding ID in `_embed_batch()` via `_resolve_pad_token_id()` instead of hardcoding `0`:
     1. explicit `self.pad_token_id` if provided
     2. `self._tokenizer.padding["pad_id"]` if `padding` is a dict containing an integer `pad_id`
     3. first integer match from `self._tokenizer.token_to_id(...)` for `"<pad>"`, `"[PAD]"`, `"<|endoftext|>"`
     4. fallback `0`
   - Add `embed_documents(texts)` (prepends `document_prefix` if non-empty) and `embed_query(text)` (prepends `query_prefix` if non-empty) while preserving `embed()` for existing `Embedder` callers.
   - Use `embed_documents` in `persist_embeddings()` (when present on embedder) and `embed_query` in `semantic_candidates()` / `command_semantic()` (when present on provider).
   - Keep `preprocessing_identity` byte-identical to `preprocess:max_sequence_length={...};output_index={...};pooling={...}` when prefixes are empty and `pad_token_id is None`; deterministically append compact SHA-256 prefix/pad metadata only when non-default values are configured.
3. **Page-level deduplication in `semantic_rows()`**
   - Retain all existing fail-closed cohort checks (`len(rows) != chunk_count`, fingerprint validation, finite non-zero check).
   - After sorting by `(-semantic_score, path, chunk_index)`, keep only the highest-scoring chunk per `page_id` before slicing `[:limit]` (matching `lexical_rows()`).
   - In `command_search()`, when running both lexical and semantic lanes, request `min(MAX_GRAPH_CAP, args.limit + len(lexical))` rows from `semantic_rows()` before cross-lane deduplication (`prepare_lane_rows()`), then slice semantic rows to `args.limit`.
4. **`--mode auto`, consistent `results` payload, and `--raw-fallback` behavior**
   - Add `"auto"` to `search --mode` choices: `("lexical", "semantic", "both", "auto")`, keeping default `"lexical"` for backward compatibility.
   - `--mode auto` runs lexical first, then checks on the same SQLite connection whether ONNX is configured (CLI / env / `state/retrieval_config.json`) **and** `chunk_embeddings` has at least one row. If both hold, runs the semantic lane with graceful degradation; otherwise skips ONNX and skips Markdown stat scans (`freshness: "unchecked"`).
   - Populate top-level `"results"` without blending scores:
     - `lexical` -> `lexical`
     - `semantic` -> `semantic`
     - `both` / `auto` -> `[*lexical, *semantic]` (items retain separate `lane`, `lane_rank`, `candidate_role`, and `lexical_score` / `semantic_score` keys)
   - Allow `--raw-fallback` with `mode in ("lexical", "both", "auto")` and invoke raw fallback only when `not lexical and not semantic`.
   - Use `getattr(args, ..., None)` for optional ONNX CLI flags so synthetic `argparse.Namespace` objects in unit tests remain compatible.

#### 1.2 Cog 3 — Vault-Local ONNX Config Persistence (`state/retrieval_config.json`)

1. Support optional gitignored config at `repo_root / "state" / "retrieval_config.json"`.
2. Enforce config precedence: **CLI flags > non-empty environment variables (`WIKI_ONNX_*`, `WIKI_TOKENIZER`) > `state/retrieval_config.json` > defaults**.
3. Resolve relative `model_path` / `tokenizer_path` in `state/retrieval_config.json` against `repo_root` and expand `~`. Malformed JSON raises `SemanticLaneUnavailable` without breaking lexical commands.
4. Update `refresh_retrieval()` to use the unified config resolver so `llm-wiki-loop`'s automatic `refresh` works without ambient environment variables.
5. Add `wiki_retrieval.py configure` subcommand (`--model-path`, `--tokenizer-path`, `--max-sequence-length`, `--batch-size`, `--output-index`, `--pooling`, `--query-prefix`, `--document-prefix`, `--show`, `--clear`) using atomic JSON writes and no `onnxruntime` import.
6. Add `state/retrieval_config.json` to generated `.gitignore` in `bootstrap_llm_wiki.py`, and document optional ONNX setup/configuration in `.agents/skills/llm-wiki-bootstrap/SKILL.md`.

#### 1.3 Cog 2 — Wire Agent Instructions

1. Update generated `AGENTS.md` (`## Query Workflow`, `## Derived Retrieval Lanes`) and `README.md` in `bootstrap_llm_wiki.py` to recommend `python scripts/wiki_retrieval.py --repo-root . search "<query>" --mode auto` (and `--mode auto --raw-fallback` on empty wiki results), while preserving all phrases verified by `tests/test_wiki_sqlite_index.py`.
2. Update `.agents/skills/llm-wiki-loop/SKILL.md` (`### 4. Register The Source Boundary`) to guide agents to use `wiki_retrieval.py search "<query>" --mode auto --raw-fallback` (or `--mode both`) while keeping lexical, semantic, and raw lanes separate.

#### 1.4 Cog 5 — Automated Tests

- Expand `tests/test_wiki_sqlite_semantic.py` with unit tests for:
  - streaming SHA-256 identity (asserting `Path.read_bytes` is unused) and stat cache reuse
  - tokenizer-derived non-zero `pad_token_id` resolution
  - `query_prefix` / `document_prefix` propagation and backward-compatible `preprocessing_identity`
  - page-level deduplication in `semantic_rows()`
  - `configure` (`--show`, `--clear`), config precedence, and `refresh` loading `state/retrieval_config.json`
  - `--mode auto` (unconfigured zero-stat-scan path vs. configured vector path vs. graceful degradation)
  - `command_search()` `results` output and `--raw-fallback` skipping when semantic hits exist
  - optional real-ONNX smoke test guarded by `@unittest.skipUnless`
- Update `tests/test_wiki_sqlite_index.py` to assert `state/retrieval_config.json` in generated `.gitignore` and `--mode auto` guidance.
- **Stage 1 acceptance condition**: `python3 scripts/manage_skills.py check` and `python3 -m unittest discover -s tests` pass completely; Stage 1 diff is reviewed and applied before starting Stage 2.

---

### Stage 2: P0/P1 Skill Hardening & Repo Docs Sync

#### 2.1 P0 — `repo-docs-intelligence-bootstrap/SKILL.md` Progressive Disclosure

- Compress `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md` from 776 lines to a concise core (~220–270 lines) and move detailed workflow checklists, reporting formats, retrieval CLI examples, and the 35-file template/script catalog into:
  - `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
  - `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- Strictly preserve all test-asserted phrases in `SKILL.md` (`tests/test_repo_docs_intelligence_validator.py`, `tests/test_repo_docs_retrieval.py`), including zero occurrences of `ONNX` or `RRF` after `## Derived Repo Docs Retrieval`.

#### 2.2 P0 — `llm-wiki-bootstrap` Path Convention & Helper Script Generation

- Replace `~/.codex/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py` in `.agents/skills/llm-wiki-bootstrap/SKILL.md` with `<SKILL_DIR>/scripts/bootstrap_llm_wiki.py` and add explicit `SKILL_DIR` resolution rules matching `llm-wiki-loop/SKILL.md`.
- Replace brittle `.replace("Path(__file__).resolve().parents[4]", ...)` rewriting in `generated_helper_script()` with a clean `_default_repo_root()` / `schema_path_for(repo_root)` helper in `reindex_sqlite_operational.py` and `wiki_retrieval.py` (preserving module-level `ROOT` and `SCHEMA_PATH` attributes).

#### 2.3 P1 — Remove Dead Archived Ontology Legacy from `llm-wiki-bootstrap`

- Delete unused files from `.agents/skills/llm-wiki-bootstrap/`:
  - `scripts/refresh_duckdb_analytics.py`
  - `scripts/verify_three_layer_drift.py`
  - `results.tsv`
- Remove dead archived profile generators (`wikiconfig_example_json`, `duckdb_analytical_schema_sql`, `ontology_agents_md`, `glossary_yaml`, `datasets_yaml`, `actions_yaml`, `llm_first_contract_files`, `llm_first_script_files`, `_scaffold_archived_profile_for_contract_tests`, and unreachable profile branches) from `scripts/bootstrap_llm_wiki.py`, while retaining `ACTIVE_PROFILE`, `ARCHIVED_PROFILES`, and `SystemExit` rejection when `profile != ACTIVE_PROFILE`.

#### 2.4 Distribution Tests & Documentation Synchronization

- Update `tests/test_distribution.py` to assert `<SKILL_DIR>` usage in `llm-wiki-bootstrap/SKILL.md`, absence of deleted DuckDB/`results.tsv` files, and complete installation of `repo-docs-intelligence-bootstrap/references/`.
- Update `docs/CURRENT_STATE.md`, `docs/SKILLS_INTEGRATION.md`, `docs/IMPACT_SUMMARY.md`, and `wiki/_meta/log.md`.
- **Stage 2 acceptance condition**: `manage_skills.py check`, full `unittest` suite, and `validate_repo_docs_intelligence.py --repo-root .` pass with zero errors and zero warnings.

## Current Next Action

None.

## Verification

The [verification record](../evidence/2026-12-04-skills-onnx-hardening.md) covers the real model runs, distribution checks, and review findings. The delivery checks were:

- `python3 scripts/manage_skills.py check`
- `python3 -m unittest discover -s tests`
- `python3 .agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py --repo-root . --changed-files <candidate-path-list> --finalize`
