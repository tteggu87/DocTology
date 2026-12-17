---
status: Active
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Modules

- The weekly tracker engine owns Outlook report discovery, pure parallel extraction, state computation, and follow-up drafts. The risk module compares report histories and retrieves later activity. Unified retrieval returns raw semantic similarity alongside the score used to order search results. The local projection links observations across reports and departments. StudioStore holds workspace-scoped observations, source warnings, projected items and mentions, and persistent user decisions. The routes validate requests, manage cancellable SSE, and serve the tracker views. The browser controller renders the Action Radar and Weekly Timeline. The desktop bundle includes the controller in its static resources. [Engine](../../studio/core/weekly_tracker.py) · [Projection](../../studio/core/tracker_projection.py) · [Risk module](../../studio/core/tracker_risks.py) · [Retrieval](../../studio/core/retrieval.py) · [Store](../../studio/core/store.py) · [Routes](../../studio/api/routes_tracker.py) · [UI](../../studio/web/tracker.js) · [Bundle](../../packaging/build_backend.py)

- The [chat controller](../../studio/web/chat.js) pairs stored messages into selectable turns and suggests a topic using read paths and stored follow-up context. The [browser intake controller](../../studio/web/intake.js) saves the selection and hands the raw path to the existing draft flow. The [ingest controller](../../studio/web/ingest.js) anchors the result card to the selected answer.

- [LLM client](../../studio/core/llm.py) owns URL-scoped cache key fallback and token usage normalization. [Ingest](../../studio/graphs/ingest_graph.py) accumulates usage in the [run state](../../studio/graphs/state.py), which the [completion summary](../../studio/web/ingest.js) reads.

- [Studio intake](../../studio/api/intake.py), [retrieval refresh](../../studio/core/retrieval_refresh.py), and [ONNX/lexical settings](../../studio/core/onnx_config.py) (`refresh_lexical_fts` and `save_onnx_config(..., disabled=True)`) call the bundled [raw FTS builder](../../.agents/skills/llm-wiki-bootstrap/scripts/raw_retrieval.py), with `POST /api/v2/retrieval/refresh-fts` exposed via [routes_settings.py](../../studio/api/routes_settings.py). [Vector search](../../studio/core/vector_search.py) tracks validated raw paths before ranking cuts the candidate list. [Unified retrieval](../../studio/core/retrieval.py) probes both Hangul and attached alphanumeric raw compounds (`_probe_raw_compounds`), preserves live-file-verified FTS hits in `precise` mode without returning stale SQLite ghosts, uses vector coverage for fusion, and checks the FTS coverage of raw paths skipped by the body scan.

- [LLM client](../../studio/core/llm.py) resolves inherited and dedicated OCR credentials and accounts for multimodal prompts. [Server](../../studio/api/server.py) selects [Vision OCR](../../studio/core/vision_ocr.py) or [local OCR](../../studio/core/local_ocr.py) for [intake](../../studio/api/intake.py) and [Outlook export](../../studio/api/routes_outlook.py). [Extractors](../../studio/core/extractors.py) include the engine in image and PDF versions and scope downstream freshness checks to the HTTP request. [Safe file operations](../../studio/core/safe_files.py) pin intake and OCR cache directories and bound regular-file reads. [Integration tests](../../tests/test_studio_v2_vision_ocr.py) cover the API, cache, document board and email paths.

- [Source units](../../studio/core/units.py) supplies the 64 KiB whole-document policy, greedy section packing, UTF-8 boundaries, structural context pointers and fenced-code-aware outline. [Source impact](../../studio/core/impact.py) uses the same byte limit. [Ingest](../../studio/graphs/ingest_graph.py) preserves source-relative positions through resume and collision redrafts, keeps outlines out of checkpoints, and synthesizes drafts per target. Only multiple sources sharing a target produce a conflict.

- [Studio v2 HTTP/SSE transport](../../studio/api/server.py) now delegates domain logic across [intake.py](../../studio/api/intake.py), [documents.py](../../studio/api/documents.py), [routes_graphs.py](../../studio/api/routes_graphs.py), [routes_outlook.py](../../studio/api/routes_outlook.py), and [routes_settings.py](../../studio/api/routes_settings.py); the browser frontend in [app.js](../../studio/web/app.js) delegates domain controllers to zero-build ES modules ([chat.js](../../studio/web/chat.js), [ingest.js](../../studio/web/ingest.js), [intake.js](../../studio/web/intake.js), [outlook.js](../../studio/web/outlook.js), [reader.js](../../studio/web/reader.js), and [layout_resize.js](../../studio/web/layout_resize.js)), all registered in `_STATIC_ASSETS` and [build_backend.py](../../packaging/build_backend.py).

- [Outlook mail import](../../studio/core/outlook_mail.py) connects to Windows Classic Outlook via thread-safe MAPI COM (with live `pywin32` availability probing, `win32com.client.dynamic.Dispatch` fallback, COM exception diagnostics, and OneDrive-safe NTFS reparse-tag filtering), filters mail folders with batched property counts, previews multi-folder metadata via UTC MAPI tables (`0x0E060040`, `GetNextRow()`) with `Items` fallback and Exchange sender caching, supports direct `EntryID`/`StoreID` export with folder-scan fallback and stamp-checked export indexes, rewrites `cid:` images into `assets/`, applies StoreID-scoped deduplication and optional OCR, routes ingested email wiki drafts under `wiki/outlook/`, and backs both Studio v2's **이메일** tab in [routes_outlook.py](../../studio/api/routes_outlook.py) / [outlook.js](../../studio/web/outlook.js) and the [CLI shim](../../scripts/outlook_to_markdown.py). Chat in [chat_graph.py](../../studio/graphs/chat_graph.py) supports 2×2 `sourceScope` filtering (`general`/`email` × `wiki`/`raw`) with pre-cutoff `allowed_paths` filtering across [retrieval.py](../../studio/core/retrieval.py), [vector_search.py](../../studio/core/vector_search.py), and [extra_index.py](../../studio/core/extra_index.py), legacy Outlook target classification via [source_status.py](../../studio/core/source_status.py), `max_tokens=16384`, empty-stream recovery/failure handling, and live LangGraph and per-channel timing SSE telemetry (`SearchResult.channel_timings`, `LLMRequest.status_callback`, sanitized numeric `timings` persistence in [store.py](../../studio/core/store.py), and the collapsible `.chat-dag-trace` card in [chat.js](../../studio/web/chat.js)).

- [WikiChatGraph](../../studio/graphs/chat_graph.py) owns the bounded follow-up loop, shares one scoped inventory across rounds, carries scoped referential follow-up subjects (breaking at scope-filtered boundaries) into 1st-round Sleek search, bipartite PPR, read focus, and evidence verification, forwards unresolved query-grounded SCR-Lite `missingEntities` to `plan_followup`, and passes sanitized `<conversation_context>` turns into bulk synthesis and resume. [Evidence checks](../../studio/core/evidence_check.py) preserve original-query identifiers and allow a cautious match on expanded terms. [Citations](../../studio/core/citations.py) match individual read windows and attach their pointers. [Conversation storage](../../studio/core/store.py) retains bounded search mode, rounds, terms and timings for the [chat trace](../../studio/web/chat.js) and preserves `readPaths` in restricted `chat_context` lookups.
- [Outlook controller](../../studio/web/outlook.js) paginates the DOM and combines sequential export responses. [Outlook routes](../../studio/api/routes_outlook.py) reconcile deferred refreshes after batch completion or cancellation. [Intake](../../studio/api/intake.py) updates raw FTS before queuing eligible vector work in the [ONNX reindex coordinator](../../studio/core/onnx_config.py).
- [Agentic lanes](../../studio/graphs/chat_agent_lanes.py) own planner tool dispatch, scope clarification, and parallel Map-Reduce (including checkpointed follow-up subjects and sanitized history context). [Chat tools](../../studio/core/chat_tools.py) bound file and link work, strip referential stop words from bulk query terms, classify legacy Outlook targets, and build receipt-backed notebook evidence. The [SQLite checkpointer](../../studio/core/checkpoint.py) persists interruptions and migrates reserved writes from legacy indices.


- [Ingest planning](../../studio/graphs/ingest_graph.py) checks source hashes, primes one shared wiki-only inventory snapshot per run, and dispatches unfinished units to parallel drafts. Drafts set `lexical_only=True` and `max_scan_files=48` on [wiki search](../../studio/core/retrieval.py), which prioritizes filename/stem matches ahead of the scan cap in baseline mode, preserves `docs/` and `AGENTS.md` in `scope="wiki"`, maintains a bounded per-file graph link cache (content-digest verified on Windows), and deduplicates per-request status digests across [extra_index.py](../../studio/core/extra_index.py). [Chat](../../studio/graphs/chat_graph.py) retains the default [semantic search](../../studio/core/vector_search.py) alongside lexical results. [Retrieval refresh](../../studio/core/retrieval_refresh.py) runs after apply or on request and reports primary, passage and supplemental progress to [ONNX settings](../../studio/core/onnx_config.py) during manual rebuilds.

- [Document stamps](../../runtime/wiki_dashboard_index.py) retain the five metadata fields and append a Windows-only SHA-256 digest. [Studio v2](../../studio/core/retrieval.py) checks the same format. [Raw indexing](../../.agents/skills/llm-wiki-bootstrap/scripts/raw_retrieval.py) compares source checksums on Windows and verifies the final manifest before commit.

- [Native compilation](../../packaging/compile_core.py) builds the search modules selected in [the sidecar builder](../../packaging/build_backend.py), which also bundles `html2text` and Windows `pywin32` COM hidden imports into [the frozen entrypoint](../../packaging/studio_sidecar.py). [Smoke checks](../../packaging/smoke_backend.py) verify runtime imports, `/api/v2/outlook/status`, local ONNX retrieval, and an answer citation in a disposable wiki.

- [Reasoning controls](../../studio/core/reasoning.py) separate server-advertised levels from explicit generic overrides and translate Studio choices for [model requests](../../studio/core/llm.py), which also enforce remote RPM/TPM pacing (45 RPM / 450k TPM default, `STUDIO_LLM_MAX_RPM` / `STUDIO_LLM_MAX_TPM` overrides), shared 429 cooldowns, `Retry-After` backoff, and cancellable waits. [ONNX settings](../../studio/core/onnx_config.py) validate the active artifacts and initialize missing search schemas.
- [Lint actions](../../studio/web/lint_actions.js) match [health reports](../../studio/graphs/lint_graph.py) with live source digests. The [ingest graph](../../studio/graphs/ingest_graph.py) coordinates stop requests, durable drafts and the final handoff to review or publication.

- [Model preferences](../../studio/core/model_preferences.py) keep named ONNX profiles and the Studio disable switch per wiki. [Model settings](../../studio/core/onnx_config.py) validate external artifacts, write the compatible active config, and refresh lexical FTS when ONNX is disabled or manually refreshed. The [Tauri host](../../desktop/src/main.rs) resolves standalone auto-workspaces (`wiki/` + `raw/` beside the portable exe or under `Documents\DocTology Studio` for managed installs) and handles live workspace switching via the native **작업실** menu, while the [Tauri child manager](../../desktop/src/sidecar.rs) owns backend startup, origin checks and shutdown.

- [Studio supplemental vectors](../../studio/core/extra_index.py) index additional eligible Markdown under `wiki/` and `raw/` without changing the canonical wiki schema. Primary and supplemental vectors share the token window and read verification logic. Retrieval applies raw or wiki scope before merging the two sources.

- [Token windows](../../studio/core/passage_windows.py) count the configured prefix and special tokens. [The optional passage index](../../studio/core/passage_index.py) tracks extra ONNX inputs in derived SQLite state. Its stored byte ranges are checked against current Markdown before a read.

- [Field scoring](../../studio/core/precision.py) weights nearby concepts and titles for the optional large-wiki search policy before [lexical and vector fusion](../../studio/core/sleek_ranking.py). It also locates compact read windows in the original Markdown. The [local wiki query operator](../../.agents/skills/llm-wiki-query/scripts/wiki_query.py) resolves the same saved ONNX configuration but uses its own ranking policy.

- [Technical concepts](../../studio/core/technical_terms.py) group Korean terms with English equivalents. [Unified retrieval](../../studio/core/retrieval.py) attenuates translated matches by document length on full scans for `ko_technical` and `ko_precision`. Both profiles enable E5 cosine calibration in [lexical and vector fusion](../../studio/core/sleek_ranking.py). [Blocked vector scoring](../../studio/core/vector_search.py) supplies semantic candidates, and [evidence checks](../../studio/core/evidence_check.py) assess live excerpts before generation. [Scale fixtures](../../scripts/studio_scale_corpus.py) build temporary evaluation workspaces.

- [Search policies](../../studio/core/search_profiles.py) and [term matching](../../studio/core/query_terms.py) feed local ranking. [Evaluation vectors](../../studio/core/eval_vectors.py) share one ONNX provider and query results within a benchmark split. [Post-ingest refresh](../../studio/core/retrieval_refresh.py) delegates to the canonical retrieval implementation.

- [Extractors](../../studio/core/extractors.py) emit versioned companions using [kordoc](../../studio/core/kordoc.py) and optional [OCR](../../studio/core/local_ocr.py). [Units](../../studio/core/units.py) track byte ranges for table and outline context.
- [Impact comparison](../../studio/core/impact.py) is read-only. [Incremental reuse](../../studio/core/incremental.py) requires matching content, context and current output. [Gates](../../studio/core/gates.py) check original and derived text before completion.
- [Citation resolution](../../studio/core/citations.py) matches distinct answer anchors to the current read window. [Evaluation](../../scripts/bench_studio_v2.py) checks paths, pages, tables and invalid anchors.

- [Studio v2 server](../../studio/api/server.py) serves [the UI](../../studio/web/index.html) and streams three [workflows](../../studio/graphs/registry.py).
- [Chat](../../studio/graphs/chat_graph.py) uses bounded [stored context](../../studio/core/store.py) and [retrieval](../../studio/core/retrieval.py) over current files.
- [Ingest](../../studio/graphs/ingest_graph.py) protects page and metadata changes inside the writer lock. [Per-source outcomes](../../studio/core/source_status.py) guide incremental runs, the board and [lint](../../studio/graphs/lint_graph.py).

- `runtime/`: repository-owned Wiki Studio backend, launchers, chat bridge,
  watcher/queue and conversation-save adapters, and `wiki_loop_adapter.py`.
- `dashboard/`: repository-owned static UI assets and its usage guide.
- `tests/dashboard/`: Studio JavaScript evaluations.
- `.agents/skills/llm-wiki-bootstrap/` generates the wiki-only vault. Its
  [indexer](../../.agents/skills/llm-wiki-bootstrap/scripts/reindex_sqlite_operational.py)
  selects the vault schema and rebuilds the derived index. Its
  [retrieval CLI](../../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py)
  owns saved ONNX settings and wiki search. Bootstrap copies these helpers into
  SQLite-enabled vaults.
- `.agents/skills/llm-wiki-loop/`: reusable agent-operated procedure, coverage,
  batch, receipt, seal, and certification gates. It has no Studio application
  copy after the approved migration.
- `.agents/skills/repo-docs-intelligence-bootstrap/` owns templates, validation,
  portable docs indexing, optional native SQLite readers, shared SQL, and dogfood tooling.
  [`repo_docs.py`](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)
  owns CLI help and envelopes, repository orientation, impact and drift,
  harness execution, feature verification evidence, loop state, and read-only
  review packets. The [feature map](../FEATURES.md) supplies verification routes
  and invariants. The [PowerShell SQLite reader](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_query.ps1)
  binds UTF-8 hex parameters over stdin with batch output isolated from user SQLite settings.
  [Python retrieval](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py)
  owns repository-bounded Markdown indexing and read-only SQLite access. The
  [validator](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py)
  owns the shared entrypoint-path classifier and receipt publication and verification.
  The [standard-library YAML parser](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py)
  reads [DocTology's active harness](../../intelligence/policies/harness.yaml)
  and the [template for other projects](../../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml).
  [`bootstrap_repo_docs.py`](../../.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py)
  creates missing scaffold files and installs optional retrieval helpers. When it
  preserves an existing root `AGENTS.md`, it returns a workflow snippet.
  Its [AGENTS template](../../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md)
  routes Fast Path and Full Gate work. Its [14 evaluations](../../.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json)
  include small-edit scope and entrypoint authority checks.
- `scripts/` contains operator launchers and maintenance helpers. `scripts/manage_skills.py` owns three-skill inventory validation and installation.
- `desktop/` owns the Tauri host and sidecar lifecycle. `packaging/` owns sidecar builds and smoke checks.
- `tests/`: application and distribution regression coverage. The [Studio v2
  smoke test](../../tests/test_studio_v2_e2e_smoke.py) joins the ingest and chat
  graphs, local retrieval and the SQLite store over one temporary wiki and
  checks the same evidence after reopening it.

The Studio runtime retains isolated read-only Pi chat with inventory-bound
`wiki_list`, `wiki_search`, `wiki_read`, and `wiki_links` tools. It delegates all
wiki completion authority to the loop gates through `runtime/wiki_loop_adapter.py`.
Frontend factories use explicit inputs; application state, storage, and lifecycle
guards remain in `dashboard/app.js`, with `dashboard/boot.js` as the single
startup entry. The [maintenance map](../../dashboard/README.md#유지보수와-확장-경계)
identifies extension points and test boundaries.

This map records approved ownership, not completed verification. Earlier
skill-relative paths and counts in historical plans and evidence remain prior
layout observations.

Studio read progress lives in `runtime/wiki_dashboard_progress.py`: bounded
in-memory events, cooperative cancellation and serialized result publication.
`wiki_dashboard.py` owns connection IDs, root generations and one background
snapshot, including separate checking/rebuilding phases; `wiki_dashboard_documents.py` owns report indexing and per-file stat progress. The UI keeps routine checks in the header and reserves the layout-changing notice for rebuilds, failures, interruptions and stalls. The loop's `project_status_many` and `batch_status_many` reuse exact
hash observations within a single call, without persisting them as gate truth.
The automation adapter shares one verification view per reconciliation tick.
Chat tools report active scans/reads; Pi lifecycle signals join them in the UI.

`runtime/wiki_dashboard_index.py` owns the disposable Studio FTS index covering
the admitted chat inventory. Connection preparation and search updates run
outside the app lock; the loop skill's index and gates retain their ownership.
`wiki_dashboard_chat_tools.py` owns request deadlines, cooperative cancellation,
current target admission and citation rollback; the JS extension waits beyond
the server deadline. The document catalog caches parsed receipts and limits
raw hash checks to relevant targets.

The document catalog owns bounded run JSON/status projection memoization and one
cached graph. Keys cover actual dependency file identities, resolved symlink
targets and the procedure contract; consumer copies isolate cached values.
The dashboard still computes outside its main lock and atomically publishes
only a current root/revision. Exact gate code remains in the loop skill.

The opt-in native path lives in `runtime/wiki_dashboard_native.py` and `dashboard/modules/native-pi.js`. It uses the native Pi RPC process and transcript instead of the four-tool chat bridge. The server owns conversation/turn identity, a thin derived registry and the live-session writer lease; the UI owns bounded activity cards and interaction controls. See [native operation](../../dashboard/README.md#pi-기본-세션-사용하기--실험).

`runtime/wiki_dashboard_native_citations.py` derives bounded read/citation display from the active native entry branch. `dashboard/modules/markdown.js` renders tables and linked citations; the graph draws cited nodes and labels after the background layers.
