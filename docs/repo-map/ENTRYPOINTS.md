---
status: Active
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Entrypoints

- [Classic Outlook import](../../studio/core/outlook_mail.py) is available inside Studio v2's **이메일** tab and via the [CLI wrapper](../../scripts/outlook_to_markdown.py). Both `/api/v2/outlook/export` and `/api/v2/outlook/export/stream` accept an optional `skipRefresh` boolean for intermediate chunks and support multiple `folders`, direct-reference `items`, and the legacy single `folder`. `/api/v2/outlook/export/cancel` stops an active export. The [Windows instructions](../../studio/README.md#windows-classic-outlook-메일-가져오기) cover selection and fallback behavior.

- Outlook export requests with a shared `batchId` defer search refresh until the final chunk or cancellation. [Intake](../../studio/api/intake.py) reports index errors separately from the saved mail result. `GET /api/v2/onnx/reindex/status` reports background vector refresh and manual rebuild status.

- [Studio-v2.bat](../../Studio-v2.bat) starts the [source launcher](../../scripts/run_studio.py) on a free port. The [browser](../../studio/web/app.js) starts with `GET /api/v2/session` and supports older servers through health and graph discovery. [Windows startup verification](../../.github/workflows/studio-windows-startup.yml) drives the actual BAT and Edge.

- [Studio v2 API](../../studio/api/server.py) (dispatching to `intake.py`, `documents.py`, `routes_graphs.py`, `routes_outlook.py`, `routes_settings.py`, and wiring `store` into `WikiChatGraph` for legacy Outlook scoping) provides fast single-file Markdown reads at `GET /api/v2/files/read?relations=0` with deferred link lookup at `GET /api/v2/files/relations`, bounded/Windows-safe raw board and graph caches, 2×2 chat `sourceScope` filtering and validated `searchMode` (`auto` by default, `fast`, or `deep`) at `POST /api/v2/chat/stream`, local model controls at `POST /api/v2/llm/reasoning`, stops pre-publication work at `POST /api/v2/ingest/cancel` and resumes a stopped run at `POST /api/v2/ingest/resume/stream` without a review decision. The [browser shell](../../studio/web/app.js) loads feature controllers (`chat.js`, `ingest.js`, `intake.js`, `outlook.js`, `reader.js`, `layout_resize.js`) with explicit user-initiated wiki file and health actions. The ONNX settings use `POST /api/v2/onnx/reindex` for both first-time setup and subsequent rebuilds, and the status dialog provides `POST /api/v2/retrieval/refresh-fts` to rebuild lexical SQLite FTS indexes when ONNX embeddings are disabled.
- [Chat run routes](../../studio/api/routes_graphs.py) accept `POST /api/v2/chat/resume` for a persisted scope option. Use `continueFromRunId` and `drillDownId` with `POST /api/v2/chat/stream` to extend a completed answer in its live conversation. Conversation deletion at `POST /api/v2/conversations/{id}/delete` invalidates the associated chat runs and removes their checkpoints.


- [Desktop host](../../desktop/src/main.rs) automatically initializes a standalone wiki workspace (`wiki/` + `raw/` in the portable exe directory or `Documents\DocTology Studio` for managed installs, unless `--root` or a saved workspace is active), exposes a native **작업실** menu for live folder switching/reset/reveal, and starts [Studio](../../studio/__main__.py) with `--desktop` on an ephemeral loopback port. The [root Windows BAT](../../Build-Studio-Windows.bat) invokes the [Windows driver](../../packaging/build_windows.py) to create an NSIS installer from the verified [sidecar bundle](../../packaging/build_backend.py). The [Windows workflow](../../.github/workflows/studio-windows.yml) uses its `--ci` option to add MSI and then tests the NSIS installation. [Model comparison](../../scripts/compare_studio_models.py) evaluates local configurations in two temporary snapshots.

- [Work document staging](../../scripts/stage_studio_work.py) reads a private manifest of pinned Git folders. Use `--work-root` and optional `--questions` in the scale evaluator for aggregate reports on missed candidates, vector ranks and incomplete excerpts. Select `--search-profile ko_precision` for a session. [Source context](../../studio/core/source_context.py) weighs dates, editions, current status and directly linked topics in that policy.

- [Scale evaluation](../../scripts/bench_studio_scale.py) builds a disposable copy of the [pinned document set](../../benchmarks/studio_real/README.md). Use `--split train` before final validation. Studio accepts a session-only `--search-profile ko_technical` override.

- [Index setup](../../scripts/prepare_studio_index.py) initializes missing search schema and local retrieval state. Use `--passages` to opt into overlapping overflow windows, `--no-passages` to turn them off. The scale evaluator accepts `--token-coverage`. The Studio endpoint `GET /api/v2/retrieval/status` exposes per-source `vectorCoverage` and the active profile. Reindexing covers both wiki and raw Markdown. [Policy selection](../../scripts/tune_studio_search.py) accepts `--demo` or disjoint `--train` and `--holdout` files. `--apply` is available only for the latter.

- [Studio v2 document processing](../../studio/README.md) uses an optional [pinned parser](../../studio/package.json) installed with `npm ci --prefix studio --ignore-scripts`. The [launcher](../../studio/__main__.py) restores optional OCR settings. Use [API settings](../../studio/README.md#이미지-ocr-설정) or `POST /api/v2/llm/config` to select Vision LLM or Tesseract. `POST /api/v2/llm/models` accepts `target="ocr"` for a temporary connection check. `GET /api/v2/health` reports the active extraction identity. The legacy local OCR switch `STUDIO_OCR=1` and local reranker switch `STUDIO_RERANK=1` remain available.
- [Studio evaluation](../../scripts/bench_studio_v2.py) accepts `--root`, `--queries` and `--require-onnx`. The older [ranking benchmark](../../scripts/bench_wiki_query.py) uses injected semantic scores.

- [Studio v2](../../studio/README.md) runs with `python3 scripts/run_studio.py --root <workspace> --open` after installing [its dependencies](../../requirements-studio.txt). [macOS](../../Studio-v2.command) and [Windows](../../Studio-v2.bat) prefer the repository's local virtual environment. The original Wiki Studio launchers remain separate.

- [`scripts/manage_skills.py check|install`](../../scripts/manage_skills.py) validates and installs the three reusable skills. Failed replacement keeps the previous install available for rollback.
- Studio backend: `runtime/wiki_dashboard.py [--repo-root <vault>] [--port <available-port>]` serves the repository-owned UI and isolated wiki-reading Pi RPC adapter. The dashboard chat mode settings expose the experimental persistent native adapter without a launch flag; see [usage](../../dashboard/README.md#pi-기본-세션-사용하기--실험).
- Studio gate binding: `runtime/wiki_loop_adapter.py` resolves the repository loop skill root and delegates to its unchanged `wiki_loop.py` gates.
- Studio launchers: `runtime/start_dashboard.command` and `runtime/start_dashboard.bat`; root `Wiki-Studio.command` and `Wiki-Studio.bat` are thin compatibility forwarders.
- Skill entrypoints: each retained `.agents/skills/*/SKILL.md` and its documented sibling scripts.
- [Repo Docs Agent CLI](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py) runs with `python3 -S` or Windows `python -S`. Use `--help` for workflow groups and `<command> --help-json` for scoped metadata. Start with `orient` and `impact`, then use `verify --impacted` for targeted checks and `gate --finalize` followed by `gate --verify-finalized` for closeout.
- `features` reads the [feature map](../FEATURES.md), and `drift` checks its verification paths. `loop start|step|status|reset` manages a bounded verification session. `review-packet` returns read-only review context. See the [CLI workflow](../../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md#agent-cli).
- [DocTology's harness](../../intelligence/policies/harness.yaml) supplies the full gate and the `repo-docs-harness` and `studio-v2-e2e` feature checks. Launch the CLI with the Studio environment's Python and `-S` so `{python}` selects that interpreter for each check.
- Standalone LLM Wiki loop gates: `llm-wiki-loop/scripts/wiki_loop.py --repo-root <vault> preflight|workflow|batch|check` runs reusable gates without copying executables into the vault.
- Verification: `python3 -m unittest discover -s tests` and the bundled Repo Docs validator.

The Studio retains the authenticated loopback handshake and root-bound source
entry routes. Its read-only chat has no shell, write, or external-web tools.
Gate behavior remains owned by the loop skill. These paths are covered by [migration verification](../evidence/2026-09-06-studio-runtime-separation.md) and [ADR-0004](../adr/ADR-0004-studio-runtime-separation.md).
