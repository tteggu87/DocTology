---
status: Active
source_of_truth: true
last_updated: 2026-12-17
superseded_by: N/A
---

# Current state

The [feature verification map](FEATURES.md) connects user workflows to
their entrypoints, code, checks, and failure or restart behavior.

## Studio v2 experiment

The wiki-mode weekly tracker opens on **액션 레이더** for Monday triage and offers **주간 타임라인** for cross-department history. Sync extracts changed Outlook reports in parallel, checks each quoted excerpt against the report, and records rejected items with source warnings. A separate local projection connects observations over time and across departments. The SQLite ledger retains source hashes, manual edits and status, pins, merge decisions, and deletion suppressions. Alias and lifecycle changes reuse cached observations. The board reports copy-paste stalls, slipped due dates, and missing actions. Department-relative report weeks prevent a late department report from triggering a silent-drop alert. For silent drops, a read-only search adds later activity from mail or wiki documents outside the selected report folders. [Operator guide](../studio/README.md#주간-트래커) · [Data flow](repo-map/DATA_FLOW.md) · [Regression checks](FEATURES.md)

The Action Radar total counts the five alert buckets, including stalled items. The monthly timeline uses report dates for the latest report markers and the dates that extend silent-drop tails. [Operator guide](../studio/README.md#주간-트래커)

In wiki mode, [Studio v2 chat](../studio/README.md#대화에서-위키-만들기) can save a single question and answer or a selection of completed turns as a raw source for the existing wiki draft flow. The browser suggests a contiguous selection using shared read paths and recorded follow-up context. The promotion API accepts optional `messageIds`. Selection writes a separate filename per ordered message set, and omitted or null `messageIds` keeps the legacy full-conversation save path.

[Studio v2 chat](../studio/graphs/chat_graph.py) defaults to Auto in the browser and HTTP API. Auto adds up to one follow-up search for weak or incomplete evidence (including comparison queries with fewer than two read documents or unresolved SCR-Lite missing entities), and Deep adds up to two when scope and budget allow; the store accepts `1..5` saved rounds for forward compatibility while the runtime caps at three. Fast and supported Auto requests without comparison/entity gaps run the five-stage path. Direct Python callers default to Fast. Short referential follow-ups without a new explicit subject inherit the nearest scoped prior subject anchor (stopping across scope-filtered turn boundaries) for 1st-round Sleek search, bipartite PPR, read focus, and evidence verification so unrelated products cannot pass on aspect words alone; `chat_context` includes `readPaths` so zero-citation allowed turns survive restricted scope checks. The planner receives scoped document IDs, outline coordinates, unread link IDs, unresolved query-grounded `missingEntities`, and evidence-check metadata, retrying once without `reasoning_effort` if the endpoint rejects the override with HTTP 400/422. Follow-up `expanded_match` upgrades require overlap in newly opened round-2+ excerpts and carry a caution; original identifiers still require exact evidence. The graph keeps individual read windows, tracks tried re-read focuses across rounds, drops old windows when a reread finds a new file hash, and verifies direct quotes within the cited window (`quote_not_found`). Verified citations retain the original read-window pointer alongside the display snippet. The chat trace shows the search mode badge, search rounds, query chips, section re-read markers and cumulative durations live and on reopen. [Studio v2 chat guide](../studio/README.md#검색과-대화)

Studio v2 routes aggregate and briefing requests through a checkpointed [Map-Reduce graph](../studio/graphs/chat_agent_lanes.py). It filters unavailable extractions before counting matches, carries scoped referential follow-up subjects into candidate selection and checkpoint state, passes bounded sanitized prior conversation context in an untrusted `<conversation_context>` block (with `[S#]` tags stripped) across initial and resumed runs, and reserves places for scoped topic hits before applying the 40-document limit. It orders the selected documents by date and abstains when a specific topic has no hits. For an interrupted run, the server validates the saved option in the same transaction that claims it. Restart recovery restores claimed runs with live conversations and cancels those without them. Deleting a conversation invalidates its chat runs and removes their checkpoints. Disconnects cancel upstream header and body waits and release the worker slots and conversation lock.

The [chat prompts](../studio/graphs/chat_graph.py) choose a direct answer, comparison table, timeline, or briefing layout from local query signals. Uncertain answers lead with confirmed facts and identify gaps separately. The [Markdown renderer](../studio/web/markdown.js) displays verified `출처` references as numbered superscripts that open the cited excerpt.

[Investigation tools](../studio/core/chat_tools.py) cap file and byte work, use Outlook provenance for legacy wiki targets, and verify extraction receipts against the bytes used for the excerpt. Evidence notebook dates use matching document hashes, and conflict detection keeps each read window separate. A cited window must contain every direct quote attached to the citation. Completion events carry the saved read paths so the live and reopened traces show the same documents. The scope-selection card supports retry after transport and server errors and marks expired or handled runs.

Studio v2 [intake](../studio/api/intake.py) and [retrieval refresh](../studio/core/retrieval_refresh.py) update `state/raw_index.sqlite` incrementally, admitting Outlook Markdown that the 400-file fallback scan would miss. When ONNX is configured, intake retries secondary vector refresh after rebuilding a missing or stale primary index and reports any remaining errors with the save result. When ONNX embeddings are disabled (`save_onnx_config(..., disabled=True)`), Studio immediately refreshes `state/raw_index.sqlite` and exposes `POST /api/v2/retrieval/refresh-fts` (UI **키워드 색인 갱신** in the status dialog) to rebuild lexical FTS indexes without ONNX. [Retrieval](../studio/core/retrieval.py) handles Korean particles, Unicode FTS prefixes, and bounded raw compound matching across both Hangul and attached alphanumeric terms (e.g., `삼성HBM4`, `PKG_DDR5`), while preserving live-file-verified FTS hits in `precise` (`FieldScores`) mode without surfacing stale SQLite ghosts. Incomplete raw vector coverage or rare matching terms preserve lexical ranking, and chat warns when the scan leaves raw documents outside both current vector and raw FTS coverage. See the [raw Outlook search checks](IMPACT_SUMMARY.md#studio-v2-raw-outlook-search).

Studio v2 supports [Vision LLM OCR](../studio/core/vision_ocr.py) and explicit local Tesseract in [API settings](../studio/README.md#이미지-ocr-설정). OCR defaults to off with the legacy `STUDIO_OCR=1` opt-in. Image intake, missing PDF text layers and opt-in Outlook exports use the selected engine. A different OCR endpoint receives the main key only with explicit consent. Matching endpoint and key share the main rate limiter. Wiki mode caches transcriptions by engine and image hash. Changing the endpoint or model invalidates affected extraction versions. See the [plan and verification](plans/2026-12-15-studio-v2-vision-llm-ocr.md).

[Studio v2 source planning](../studio/core/units.py) keeps each document up to 64 KiB in one draft unit, including multi-heading email and slide extractions. Larger sources pack adjacent Markdown sections in order. Only oversized sections split internally, with byte pointers to preceding list and table context. [Change previews](../studio/core/impact.py) and selective reuse operate at this coarser granularity. An edit within a packed unit can require redrafting the entire unit.

For a split source, [draft workers](../studio/graphs/ingest_graph.py) receive their position in the original plan and up to 30 heading titles within 1,500 characters. The outline stays in memory. Multiple drafts for one page trigger a semantic merge in source order, with a deterministic fallback if generation fails. Only different sources targeting the same page raise a cross-source conflict. See the [implementation and checks](plans/2026-12-15-studio-v2-coarse-ingest-units.md).

Ingest dispatches pending drafts in folder, source and chunk order. Drafts share system instructions and place the document outline before chunk-specific fields. Draft, merge and repair requests carry workspace-scoped cache keys. The client retries without the key if the endpoint rejects the field and omits it on later requests to that endpoint. The run record retains reported usage across resume. The completion summary shows positive cache hits using the reported prompt and cache counts. If the cached count exceeds the prompt count, the summary shows the cached count alone.

The usage summary takes the prompt count from `prompt_tokens` or `input_tokens`. Native Claude `input_tokens` excludes cache reads and writes, so a ratio using it has a different denominator from one using the full OpenAI prompt count. [Claude token breakdown](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance) · [OpenAI usage fields](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).

The [Classic Outlook importer](../studio/core/outlook_mail.py) powers the [standalone CLI](../scripts/outlook_to_markdown.py) and the Studio v2 **이메일** tab ([usage and fallback rules](../studio/README.md#windows-classic-outlook-메일-가져오기)). The tab supports folder search, sorting, empty-folder hiding, multi-folder selection, merged previews, and message filtering. [Outlook routes](../studio/api/routes_outlook.py) prefer UTC MAPI table previews (`0x0E060040`, `GetNextRow()`) and direct `EntryID`/`StoreID` export with folder-scan fallback, and preserve legacy parent-folder exports without duplication. Export indexes reuse stamp-verified filenames and re-read unindexed or modified Markdown headers. `outlook_availability()` verifies live `pythoncom`/`win32com.client` loading without crashing on DLL errors, `OutlookMailService` falls back to `win32com.client.dynamic.Dispatch` when frozen `gen_py` dispatch fails and includes COM exception details in diagnostics, and `_check_output_path()` distinguishes NTFS symlinks/junctions (`IO_REPARSE_TAG_SYMLINK`, `IO_REPARSE_TAG_MOUNT_POINT`) from non-link reparse points such as OneDrive cloud-synced `Documents` folders. [Studio v2](../studio/README.md) displays local images, exempts referenced raw assets from extraction checks, raises default JSON request body limits to 5 MiB, keeps the ingest view's visual and keyboard order aligned, and guards the API settings dialog during saves. Live Windows COM behavior still needs verification.

Large [Outlook imports](../studio/README.md#windows-classic-outlook-메일-가져오기) save in sequential batches of 500, checkpoint duplicate tracking every 100 new messages, and render the preview in steps of 200. The final batch or cancellation refreshes raw FTS synchronously. With ONNX active, saves of more than 50 messages queue vector refresh and expose its status alongside manual reindexing.

[Studio v2 ingest](../studio/graphs/ingest_graph.py) splits and validates sources, then sends pending units directly to parallel draft workers (default parallelism 3, selectable 1/2/3/4/6). [The OpenAI-compatible LLM client](../studio/core/llm.py) paces remote endpoints proactively to 45 RPM / 450k TPM by default (configurable via `STUDIO_LLM_MAX_RPM` / `STUDIO_LLM_MAX_TPM`, unthrottled on loopback) and retries HTTP 429/502/504 with `Retry-After` parsing, shared cross-worker cooldown, adaptive slowdown, and immediate cancel wakeups. Each worker shares one per-run non-meta wiki inventory snapshot and looks up existing wiki pages by heading and filename using bounded lexical search (`max_scan_files=48`), returning immediately without disk scans when no non-meta wiki pages exist. Planning and drafting skip ONNX checks, embedding and index updates. [Chat](../studio/graphs/chat_graph.py) still uses configured hybrid search. [Post-apply refresh](../studio/core/retrieval_refresh.py) and [manual reindexing](../studio/core/onnx_config.py) still update vectors. The settings dialog shows live reindex progress and estimated time remaining.

[Studio v2 document viewing](../studio/api/documents.py) opens Markdown previews in O(1) via `/api/v2/files/read?relations=0` (reading only the selected file without walking the workspace or rebuilding the link graph) and loads link relations asynchronously via `/api/v2/files/relations`. [Knowledge graph parsing](../studio/core/retrieval.py) keeps a bounded per-file cache (stat-keyed on POSIX, content-digest verified on Windows where Python 3.12+ `st_ctime_ns` is creation time) while always rechecking file safety and resolving links against the live inventory; `search(scope="wiki")` retains `docs/` and `AGENTS.md` and prioritizes filename/stem matches ahead of the `max_scan_files` cap in index-less baseline mode; [retrieval status](../studio/core/extra_index.py) deduplicates per-request digests and extra-vector checks without relaxing Windows restored-mtime detection; and `_build_raw_source_board` caches single-pass raw hashes plus companion/original extraction checks on POSIX (bypassing stat-only hits on Windows) with bounded eviction. The [HTTP server](../studio/api/server.py) delegates route handlers to `intake.py`, `documents.py`, `routes_graphs.py`, `routes_outlook.py`, and `routes_settings.py`, while the [browser shell](../studio/web/app.js) delegates domain logic to zero-build CSP-safe ES modules (`chat.js`, `ingest.js`, `intake.js`, `outlook.js`, `reader.js`, `layout_resize.js`).

[Studio v2 chat](../studio/graphs/chat_graph.py) accepts manual reasoning levels for private model aliases, uses `max_tokens=16384` across `LLMRequest` (filtering thinking/reasoning content blocks, deduplicating stream snapshots, supporting non-SSE JSON, settling fallback TPM usage, recovering empty streams with explicit off/low reasoning override, and failing without saving blank SQLite turns when still empty), and supports a 2×2 `sourceScope` toggle (`일반 자료`/`이메일` × `위키`/`원문`, persisted in SQLite `usage_json`, applying `allowed_paths` before top-K cutoffs across FTS/ONNX/extra/passage lanes, classifying legacy Outlook `wiki/sources/*` targets via `source_status.outlook_wiki_targets`, and filtering incompatible history and shared `wiki/_meta/` when restricted) while Outlook email ingests route under `wiki/outlook/` (including incremental re-routing of legacy email targets). Chat SSE streams per-node LangGraph timings (`durationMs` across executed nodes plus answer TTFT), live per-document read events, live `llm_status` notices (first-token wait, 429/pacing retries, empty-stream recovery), and per-channel retrieval timings (`inventory`, `onnx`, `fts`, `scan`, `fusion` via `SearchResult.channel_timings`, persisted in sanitized numeric form inside `usage_json.timings`); [chat.js](../studio/web/chat.js) renders an expanded live pipeline and channel-timing card while preparing an answer and auto-collapses it on the first answer token (preserving manual user toggles and saved timing breakdowns on reopen). In wiki mode, the left explorer lists only hierarchical `wiki/` and `raw/` trees (preserving folder collapse across search), `#chat-scope-bar` starts hidden until wiki session startup, `.reference-card` pins all text strictly to column 2 beside the citation index, the right-sidebar full knowledge graph (`#graph-tier`) can be collapsed (`doctology.v2.layout.graph-collapsed`) so `#inspector-references-section` expands to fill the inspector height, and chat reading width expands up to `1440px` as sidebars collapse. Read documents have turn-local source IDs. An explicit citation still needs a matching excerpt and current file hash. Raw-only wiki workspaces can show direct scan coverage and unverified reads separately from verified citations. Newly saved answers retain that distinction on reopen.

On Windows, [model verification](../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py) compares consistent path and handle metadata and retains content verification. Wiki query readiness checks the existing corpus digest. [Studio discovery](../runtime/wiki_dashboard_index.py), raw indexing, document caches and [supplemental vectors](../studio/core/extra_index.py) detect same-size edits with restored modification times. Older discovery stamps refresh on the next index update. The passive dashboard SQLite indicator still reports stat-level freshness.

The [Windows source launcher](../Studio-v2.bat) opens its own dynamically assigned loopback port unless overridden. Each server holds its launch-time UI files to avoid mixing API and browser versions during an update. [Browser startup](../studio/web/app.js) reads workspace identity and graph availability with the session token. Optional lint actions, engine probes and panel refreshes run separately. Essential startup failures offer a reload link. The [Windows browser check](../packaging/smoke_windows_launcher.py) exercises the BAT handoff to Edge.

[Studio v2](../studio/README.md) uses gateway metadata and model-specific reasoning controls for chat and drafting. Health findings can select unchanged, eligible sources on the wiki file tab. Drafting can stop before review and resume from validated unit drafts. Re-embedding with a configured local model prepares missing SQLite schema files and distinguishes an empty wiki from an inference failure.

[Windows desktop](../desktop/README.md) runs Studio through a Tauri 2 host and a local Python sidecar. Launching without `--root` reuses the saved last workspace or automatically initializes `wiki/` and `raw/` next to the portable executable (falling back to `Documents\DocTology Studio` for managed install directories such as `Program Files` or `AppData\Local\DocTology*`) so standalone builds open directly in full Wiki mode; the native **작업실** menu supports live folder switching, resetting to the default wiki folder, and opening the active workspace in the OS file manager. Studio v2's landing intro, top bar, and chat opening screen display the author credit (`만든 사람 · 황성환`). The [build](../packaging/README.md) bundles CPU ONNX Runtime, document parsing dependencies, `html2text`, and (on Windows) `pywin32` COM modules (`pythoncom`, `pywintypes`, `win32com.client`), verified by `--check-runtime` and `/api/v2/outlook/status` in [smoke checks](../packaging/smoke_backend.py). Model weights, tokenizers, credentials and workspaces stay outside the installer. The existing Python launcher remains available. Each wiki can keep named external ONNX presets, switch to lexical and link search, or [compare two models](../scripts/compare_studio_models.py) before switching. The [root Windows launcher](../Build-Studio-Windows.bat) builds an unsigned NSIS installer. The Windows workflow adds MSI and tests the installed NSIS backend. The [release build](../packaging/build_backend.py) compiles nine search and evidence modules with Cython, then verifies their Python implementations are absent from the PyInstaller archive. Other application code, helpers and public repository sources remain accessible.

[Live workspace verification](evidence/2026-12-13-studio-live-coverage.md) found 103 eligible Markdown documents among 107 inventory entries. Studio now keeps additional wiki and raw sources in a separate local index, refreshes them after intake and shows coverage by source. The local workspace selected `ko_mixed` after validation with reranking off. This choice and the indexes are local state. Other workspaces keep their existing settings.

[Long-document verification](evidence/2026-12-13-studio-passages.md) covers 2,431 documents. Rebuilding with optional overflow windows added 16,067 passages. Source context and passage indexing raised first hits from 178 to 185 on 244 previously evaluated questions and from 34 to 36 on 48 new questions. All 302 labeled quotes fit in model inputs, while 256 were actually read within the top five. Three new questions still proceeded without a caution despite incomplete evidence. The workspace retains its saved settings.

[First-result diagnostics](evidence/2026-12-13-studio-first-hit.md) compare the [previous work-document evaluation](evidence/2026-12-13-studio-work-search.md) with the revised `ko_precision` session profile. On 2,431 documents first hits increased from 89 to 145 across 196 development questions and from 31 to 33 across 48 new questions. The latter still had one missing source without a caution. Saved workspace choices stay in effect. The standalone wiki query CLI now recognizes current ONNX configuration keys.

[Real-document verification](evidence/2026-12-13-studio-real-search.md) compares 48 tracked documents with up to 9,952 synthetic distractors. The optional `ko_technical` policy expands Korean technical concepts to English terms. A session override leaves the saved policy unchanged and disables reranking. Retrieval validates vector blocks and current file excerpts. Chat with insufficient evidence skips generation. Partial matches remain advisory and can still reach the model.

The [Step 3 search evaluation](IMPACT_SUMMARY.md#studio-v2-step-3-search-evaluation) retained a broader [Korean–English vocabulary](../studio/core/technical_terms.py), document-length normalization for translated matches in full scans, and E5 cosine calibration for `ko_technical` and `ko_precision` [in retrieval](../studio/core/retrieval.py). The six-metric mean rose from 0.63741 to 0.77727 on 61 training questions. The single evaluation on 48 held-out questions yielded 0.77829 for both profiles, with 32 first hits, 40 top-five hits, and zero false verifications. These measurements use the pinned 48-document corpus at size 0.

Studio v2 can use an existing local E5 bundle with [index preparation](../scripts/prepare_studio_index.py). Post-ingest refresh reuses compatible vectors and embeds changed chunks. [Local search tuning](../scripts/tune_studio_search.py) compares seven policies without a reranker and validates the selected challenger against held-out document families. Only explicit application persists the winner in the evaluated workspace. See [measurements and limits](evidence/2026-12-13-studio-search-tuning.md).

The [document intake guide](../studio/README.md) covers optional kordoc 4.25.83 and local OCR. Extraction metadata, integrity, and completeness checks apply before incremental skips, during review and verification, and immediately before completion. An incomplete extraction cannot certify the original. Change previews use the last complete manifest. Reuse additionally checks the live target and the section's structural context. Deleted sections require review and never trigger automatic deletion.

Each citation records the claim, location and exact excerpt. Missing, ambiguous and unread anchors are excluded. Number discrepancies are advisory. Comparison queries share the read budget. The [offline evaluator](../scripts/bench_studio_v2.py) compares real retrieval profiles without changing runtime settings.

[Studio v2](../studio/README.md) runs separately from the Pi application.
It uses LangGraph and an OpenAI-compatible endpoint. The project mode keeps
chat, checkpoints and API setting changes in memory. Wiki mode uses a local
store and can apply reviewed or autonomous drafts. A failed apply restores
the files it changed while the writer lock is held. A concurrent external
change is preserved and reported. The undo records live in memory.

The board, incremental ingest and lint all use the latest outcome for each
source. Quarantined units and missing targets require attention even if the
run kept other pages. The API retains `certified` for Studio's structural
checks on retained output. A mixed report is marked `partial`. Formal batch
certification still belongs to `llm-wiki-loop`.

Search reads the generated wiki and raw FTS layouts, checks vector identity
against the configured ONNX artifacts and reports limited Markdown scans.
Follow-up questions can use up to three previous exchanges from the same
workspace and conversation. Citations require evidence reopened this turn.

## Wiki Studio and distribution

DocTology is a local Wiki Studio application plus exactly three reusable skills: `llm-wiki-bootstrap`, `llm-wiki-loop`, and `repo-docs-intelligence-bootstrap`. `runtime/` owns the Studio backend and launchers, `dashboard/` owns the UI, and `tests/dashboard/` owns Studio JavaScript evaluations. `scripts/manage_skills.py` still installs only the three skills.

The canonical management entrypoint is `python3 scripts/manage_skills.py`. `check` validates the source inventory; `install` synchronizes only the three reusable skills to a target skill root. Studio application files are not installed with a skill.

The three skills guide authors to place supporting links beside material claims and explain relevant evidence limits. This is writing and semantic-review guidance, not a new runtime gate or page schema; generated vaults retain their existing link conventions.

## Native Pi session experiment

Studio exposes persistent Pi RPC conversations through the chat mode settings dialog without a launch flag. Native Pi is the initial default for eligible wiki workspaces by explicit user decision. Existing conversations and explicit wiki-reading choices are preserved; project/read-only workspaces retain wiki mode. Choosing a mode creates a new conversation, and subsequent new conversations inherit that mode. The [native adapter](../runtime/wiki_dashboard_native.py) keeps one process per active conversation, uses Pi's own transcript and resumes only server-recorded sessions. The live session holds the existing writer lease; turn completion releases neither the process nor that lease. Native replies show generic tools and reported cache/context statistics. The derived [citation projection](../runtime/wiki_dashboard_native_citations.py) follows the active Pi entry branch, matches successful native read excerpts and explicit answer links against current Markdown, and feeds the existing references/graph. Read documents and cited documents remain distinct; excerpt matching is neither full-version nor semantic verification. Supported extension dialogs are forwarded; unsupported TUI interactions are cancelled visibly. Native file writes still require the existing loop gates for wiki certification.

See [operation and storage](../dashboard/README.md#pi-기본-세션-사용하기--실험). Local native and browser checks cover continuity, file writes, lifecycle, and interactions. Actual Windows terminal/RPC equivalence remains unverified; the user-selected default is not a parity claim.

## Verified Studio ownership migration

[ADR-0004](adr/ADR-0004-studio-runtime-separation.md) moves current Studio ownership to repository `runtime/` (backend, launchers, and loop adapter), `dashboard/` (UI), and `tests/dashboard/` (JavaScript evaluations). `llm-wiki-loop` retains reusable gates only, invoked by `runtime/wiki_loop_adapter.py`. Root `Wiki-Studio.command` and `Wiki-Studio.bat` forward to `runtime/start_dashboard.command` and `runtime/start_dashboard.bat`. This is implemented and verified: [migration evidence](evidence/2026-09-06-studio-runtime-separation.md). Earlier evidence retains its original paths, fingerprints, and observations; those records are historical, not verification of the new layout.

The repository has no active ontology operator, root ontology pipeline, workbench, canonical corpus, or tracked archive. Optional SQLite in generated wiki vaults is derived retrieval state owned by `llm-wiki-bootstrap`.

Verification uses `python3 -m unittest discover -s tests` and the validator bundled in `repo-docs-intelligence-bootstrap`.

The [Repo Docs Agent CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)
uses the Python standard library and the `repo-docs-cli/v1` JSON envelope.
Root help groups commands by workflow. Run `orient` before an edit, then use
`impact` to choose a gear and see affected workflows from the
[feature verification map](FEATURES.md). `drift` checks documented entrypoints,
links, and feature verification paths. `verify --impacted` runs applicable configured checks.
`loop step` can run those checks before the gate and returns a `turn.end`
continuation decision. Pass `--user-input-waiting` to stop before checks without
using a round or synthetic turn. Failed-round output retains the head and tail
of each redacted stream within 300 characters. Repeated blockers and exhausted
budgets stop the loop with exit code 6. `loop steer` records redacted human
guidance, clears the blocker fingerprint and counters, and resumes when both
budgets allow another round. Older loop state loads with default audit and
synthetic-turn fields. The read-only
`review-packet` gives a reviewer the change inventory, affected invariants,
saved check summaries, and a bounded, redacted diff of unstaged tracked edits.

Use `gate --finalize` and then `gate --verify-finalized` for full-gate closeout.
Receipt verification runs without the harness and can derive its change list
in temporary storage outside the repository. The CLI emits UTF-8 with ASCII
escapes in JSON. Windows checks run through `cmd.exe`, with a native encoding
fallback for child output using the configured or system Windows locale.
Atomic writes retry transient file-lock permission errors. Bootstrap normalizes
shell wrappers to LF, and the PowerShell SQLite reader binds UTF-8 hex over
stdin. The `windows-repo-docs` [CI matrix](../.github/workflows/ci.yml) defines
CP949 and UTF-8 jobs.

DocTology's [active harness](../intelligence/policies/harness.yaml) runs the skill
inventory and focused Repo Docs tests on the fast gear. Full gear also runs the
Repo Docs suite, the [Studio v2 smoke test](../tests/test_studio_v2_e2e_smoke.py),
and the offline lexical recall benchmark (accepted range 0.9–1.0).
Run the full gear with the Studio virtual environment's Python and `-S`.
The harness replaces each `{python}` token with the quoted path to that
interpreter, and the Studio child commands load its site packages.
The smoke fixture drafts and applies a page, checks metadata, retrieves and
verifies a citation, and reopens the same temporary wiki with fresh instances.
Optional `feature_checks` configure targeted verification separately from gate
checks. DocTology defines `repo-docs-harness` and `studio-v2-e2e`. The gate can
report the latest feature-check run from `state/repo_docs_verification.json`.
Other projects can start from the [optional harness template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml).
The standard-library parser rejects duplicate keys,
unknown sections, and explicit null sections. Policy files and check working
directories must resolve within the repository. Shell commands inherit the active
environment, timed-out checks terminate their process tree, and reported output
is redacted. Local harness results go to
`state/repo_docs_harness_last.json`. The validator owns the existing
`state/repo_docs_finalize.json` receipt and hashes repository-contained changes.
Skill installation retains the previous copy if both publication and rollback fail.

The Repo Docs [bootstrap CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py)
creates missing scaffold files, detects legacy records, and runs read-only
post-validation. The [AGENTS template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md)
keeps reading routes, authority rules, and project checks within 45 lines. If
`AGENTS.md` already exists, bootstrap preserves it and includes a workflow
snippet in the result. The [14 evaluations](../.agents/skills/repo-docs-intelligence-bootstrap/evals/evals.json)
include a local percentage boundary fix and a case where live code and tests supersede stale
configuration defaults in the docs and wiki.

The [validator](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py)
checks Python registrations in `pyproject.toml`, root `package.json` `bin`
and `Cargo.toml` `[[bin]]` targets. Registration coverage checks only existing
current-state and entrypoint-map files. The validator uses Python AST checks
for the symbols referenced by `intelligence/` `implementation` links. The
[dogfood report](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py)
counts `standard_adrs` when `docs/adr/` is a directory and excludes common build and dependency
directories from its read-only fingerprint by default. Use `--include-build-dirs`
to include them.

[Repo Docs retrieval](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py)
separates stat-based `status`, exact `doctor`, and unchecked discovery. Python
`search` and one-connection `search-batch` return one best heading chunk per
document for each query. `search --mode literal` and `search-batch --mode literal`
match the trigram and token fallback behavior of the optional native SQLite
wrappers for POSIX and PowerShell. Rebuild checks Markdown boundaries before
atomically publishing the index. Traversal accepts Windows path separators, and
the portable read-only SQLite connection supports UNC URIs. Rebuild uses
contentless trigram indexing by default and
keeps compact token FTS with `--no-trigram` or on builds without the tokenizer.

Generated LLM Wiki retrieval now uses the same operational split without copying
Repo Docs-specific trigram or native-wrapper policy: lexical search and bounded
wikilink traversal reuse one structural connection and return unchecked
candidates, `status` remains stat-based, and `doctor` remains content/vector
exact. Rebuilds stream page bodies, preserve compatible ONNX vectors in bounded
batches, correct peer-heading paths, and compare a streamed exact fingerprint
immediately before replacing the disposable index.

SQLite-enabled generated vaults also include `raw_retrieval.py`. It maintains a
separate incremental `state/raw_index.sqlite` over `raw/**/*.md`, stores chunk
metadata/offsets without a duplicate regular content column, uses lexical FTS
only, and reopens canonical raw byte ranges for results. Raw `status` is
stat-based, `search` is unchecked candidate discovery, and `doctor` is exact.
The generated CLI defaults to lexical search. Its recommended `search --mode auto`
runs lexical first and attempts semantic retrieval when ONNX is configured and
stored vectors exist. Otherwise it skips Markdown freshness scans. A stale
index or unavailable model leaves the lexical candidates usable. The combined
`results` array lists lexical candidates first, then the best semantic chunk
from each additional page. The semantic lane excludes lexical pages before
applying its own result limit. Each lane keeps its own rank and score.
`--raw-fallback` consults the separate raw index only when all requested wiki
lanes are empty.

Use `wiki_retrieval.py configure` to save model and tokenizer paths, optional
query/document prefixes, or other preprocessing settings in the vault's
gitignored `state/retrieval_config.json`. Explicit flags override non-empty
environment values, which override saved settings. The loop's existing
`refresh` reads this config and reuses compatible vectors. A semantic operation
identifies the model graph, its external inference weights, and the tokenizer
by content. Inference reads verified temporary copies of these files. Refresh
checks model input bounds and runtime dependencies even when all vectors can
be reused. Whitespace-only chunks stay in the lexical index, outside semantic
coverage and ranking. If a tokenizer returns zero tokens for nonblank content,
refresh reports the semantic failure and retains lexical search. The first
refresh replaces vectors from older padding or external-weight identity versions.
A document's input width is independent of its batch neighbors.
The provider groups equal-width encodings and fills unused rows for models with a
fixed batch shape. The next refresh with identical inputs can reuse those vectors.
For token-level model output, `cls` pooling selects the first token marked in
the attention mask. The first refresh after this change rebuilds older
`cls` vectors.

Writing settings requires a SQLite-enabled vault. A persistent
`state/retrieval.lock` coordinates configuration writes, rebuilds, and mode
switches. Switching SQLite off preserves Markdown, wiki metadata pages, and
the user's JSON settings. Re-enabling installs the retrieval helpers and
schema. See the [setup and readiness checks](SKILLS_INTEGRATION.md#generated-vault-search)
and [mode-switch procedure](SKILLS_INTEGRATION.md#switch-sqlite-on-or-off-in-an-existing-vault).

Generated wiki lint treats `_meta` navigation links and self-links as non-semantic for orphan detection. Orphans are advisory unless `lint --strict-orphans` is requested.

The raw index also stores a deterministic Markdown heading tree. `tree`,
`ancestors`, and `subtree` are read-only, checksum-checked navigation aids that
reopen canonical byte ranges; stale structure returns `rebuild --exact` guidance and no
structure or content. The wiki loop may use these paths when helpful, but direct
Markdown reading remains the fallback and the existing coverage receipt remains
the only source-accounting boundary.

The standalone LLM Wiki loop runtime uses `fcntl.flock` on Unix and
`msvcrt.locking` on Windows, preserving run-finalization and SQLite-refresh
serialization without adding a runtime dependency. It runs from
`llm-wiki-loop`, never installs gate files in a target vault, and records its
runtime identity plus contract digest in source runs.

Certified wiki ingest defaults to coverage-preserving `full` mode. The generated
base `AGENTS.md` routes full coverage, batch work, and `ready` completion to
`llm-wiki-loop`; the loop operates any compatible wiki-only target through its
own runtime. Explicit `summary` is the only reduced path. Full final review
requires one applied ingest receipt bound to the raw source hash, balanced
projected/omitted/deferred counts, and zero deferred units.

Multi-source ingest now has a snapshot seal path. All linked source runs stop
after their three pre-mutation stages while drafts remain under `state/`; one
writer applies the merged canonical files, question receipts bind to that
result, and `batch seal` records one state-only review, completes every source
run against the unchanged snapshot, refreshes retrieval once, and immediately
certifies. A post-apply mutation fails seal instead of forcing sequential
source-by-source revalidation. Seal prepares complete run payloads before live
state replacement; an interrupted commit is explicitly resumable, while a
stale prepared attempt restores the original source-run state. A pre-refresh
journal marker prevents an interrupted seal from running retrieval refresh more
than once and recovers its posture through a read-only status check. Batch
certification also enforces this boundary directly: multiple non-deferred
sources cannot certify without a current seal covering the exact run set. Public
batch help now shows the complete command order and subcommand purposes, while
read-only batch status returns a deterministic advisory `next_action` for
handoff and interruption recovery without adding an orchestration runtime.
Read-only batch list discovers recent or active manifests without repeated
corpus hashing, isolates malformed manifest metadata, and explicitly routes each
unchecked valid result through exact status.

The repository-owned Wiki Studio is an optional localhost application with conversation as
its primary surface. Its chat backend launches a separate Pi RPC process with
built-in tools and ambient extension, skill, context, and prompt loading disabled.
It explicitly loads one Studio-owned read-only extension, disables session
persistence, then waits for an authenticated loopback ready handshake before
sending a prompt. The main backend preserves Pi's ambient default model unless a
user explicitly chooses a model or provider. The chat extension exposes only
four root- and current-inventory-bound read tools: `wiki_list`, `wiki_search`,
`wiki_read`, and `wiki_links`. Project documents are supported by that same
read-only inventory. There are no general shell, write, or external-web tools.

The model independently chooses document, link, and content reads. A generic
overview begins with an inventory rather than a literal lexical search. Calls,
distinct documents read, and returned characters are capped, with a 64-call,
24-document, 160,000-character, 10,000-character-per-read, and 2 MB-per-file
boundary; truncation and budget pressure are surfaced in the UI. The UI shows
actual actions, calls, read count, and a bounded trace, but never model
reasoning. Actual Pi runs exercised a generic overview and linked-document
question; the bounded results and limits are in the [verification record](evidence/2026-09-05-wiki-dashboard.md).
Only actual reads become citation candidates, and only explicitly cited reads
appear as references. Changed evidence is invalidated at completion; opening
an old citation checks the current document hash. Cancellation remains responsive
during tool I/O, while transient polling failures retain the job and stop control.
Discovery is neither proof nor a read, and citations are not semantic certification.
Read-only chat and wiki writes run independently with separate cancellation;
only writers serialize. Concurrent reads are live, not a frozen whole-vault
snapshot, and the UI signals ongoing wiki work. Root switching remains blocked
while either locally owned lane is active.

Browser-local history and this read-only chat remain non-canonical. A user may
approve an exact ten-minute conversation preview as an unverified,
content-hashed raw source. The save path accepts at most 40 messages, 100,000
total supplied characters including references, and 24 references per message,
resolves only current approved document IDs, then queues the immutable record
for the existing full-coverage loop gates. It never writes conversation claims
directly into canonical wiki pages.

The same skill now owns an opt-in Markdown folder watcher and sequential queue.
Watching and `autoRun` are independent and both default off. The connected
`raw/` tree or one of its subfolders may be watched in place; an independent
external folder is copied into immutable `raw/inbox/watched/` snapshots without
modifying or deleting the external files. Scans cap Markdown at 2 MB per file
and 500 files, require two stable observations, and exclude existing files by
default. Explicit manual runs and approved conversation saves may dispatch while
watching is disabled. Queue completion still requires the current raw hash and
existing source-run and batch gates; interruptions never silently retry.
Disabling detection pauses automatic dispatch. Changed-folder rows require a
fresh manual request. Stale completion is demoted and restored passing gates
restore completion without another model call. The queue has bounded 100-row
pages; writer contention waits, and surviving persisted Pi runners exclude new
writes after a dashboard restart. Verification scope is recorded in the
[dashboard evidence](evidence/2026-09-05-wiki-dashboard.md).

The dashboard also connects this source repository in read-only project mode.
Its real wiki/meta, docs, root project documents, and skill references form one
document graph and library. No raw directory, ingest progress, or persisted
execution state is invented for a repository that only contains project
documentation. Read-only chat remains available, while watch and conversation
save are denied. Claude execution remains unimplemented. The localhost process
must remain running on the currently connected root; task agents use local
account permissions rather than a sandbox, and the selected Pi model may be a
cloud service. Generated vaults receive content and bounded state only, never a
copy of the Studio runtime or its automation/save modules. See
[usage](../dashboard/README.md) and
[the ownership decision](adr/ADR-0004-studio-runtime-separation.md).

For explicitly requested multi-source Wiki Studio work, the dashboard now
uses parallel source preparation inside the existing batch procedure. Batches
contain two to twelve sources, default to three preparation workers, and cap at
four; one source keeps the existing path. A source worker has only the four
inventory-bound reads plus source-owned `draft_write` and `draft_submit`, which
can write only its batch-state draft directory. The coordinator initially has
those reads and `wiki_prepare_batch`; built-in tools restore only after every
matching worker is prepared. Source hashes, complete required reads, draft
hashes, and per-source provenance bind a prepared draft, but preparation is not
canonical mutation or completion.

Existing batch plan/linking, three pre-mutation stages per source run, semantic conflict
reconciliation in state, one writer apply, question receipts, and snapshot seal
remain the sole completion authority. The supervisor persists under
`state/dashboard_jobs/parallel/`. Per-source stop/retry is explicit and
hash-bound; dashboard restart never resumes workers automatically. Applied or
stale batches cannot reprepare and must use their existing batch-status/recovery
path or a fresh batch. Auto queue grouping is limited to individually authorized
current-hash pending entries, preserves source provenance, and retains parallel
siblings on retry rather than falling back to legacy single-source writes.
Watching and `autoRun` remain independent opt-ins, default off. Read-only chat
remains independent, Pi keeps its ambient default unless explicitly overridden,
and a capability flag hides parallel controls when an older server does not
support them. The clean fixture proved concurrent first-attempt preparation, but
its integration reuse correctly stopped at a missing-index-link gate. Its original
batch remains blocked and unsealed; a new existing-runtime corrective batch
repaired only those links and certified through the existing procedure. This is
gate enforcement and fresh-batch repair, not a bypass. Current observations,
local deployment state, and limits are in the [parallel preparation
verification](evidence/2026-09-06-wiki-parallel-preparation.md).
For the dashboard workstream background, rejected/deferred alternatives,
review repairs, and the next verification priorities, read the
[derived handoff](../wiki/decisions/local-wiki-studio.md). This does not change
the runtime or its completion gates.

## Dashboard module boundaries

The dashboard entrypoint composes an injected document catalog, passive folder helpers, and an independent HTTP transport. Frontend history codecs, Markdown, graph logic, and retrieval presentation use explicit-input factories, while application state, storage, and asynchronous lifecycle guards stay in `dashboard/app.js`. HTML declares the deferred script order and admitted HTTP assets; external boot runs once. This preserves UI behavior and execution authority; the ownership migration is separately verified in the migration evidence. The [verification](evidence/2026-09-06-dashboard-refactor.md) records regression and live-browser checks. See the [maintenance map](../dashboard/README.md#유지보수와-확장-경계).

## Desktop launchers

Repository-root `Wiki-Studio.command` (macOS) and `Wiki-Studio.bat` (Windows) forward to `runtime/start_dashboard.command` and `runtime/start_dashboard.bat`. They check Python 3.11+, start the existing localhost server in unconnected example mode, and request the default browser. An occupied port selects the next available port without stopping any service; each port retains separate browser-local history. No installation, workspace creation, or model request is part of default startup. The direct Python CLI keeps its original defaults; `--open-browser` and `--auto-port` are explicit opt-ins. See [desktop startup](../dashboard/README.md#더블클릭으로-실행) and [launcher verification](evidence/2026-09-06-wiki-launchers.md). macOS shell startup/shutdown was exercised; Windows remains a static-contract check, not real-desktop validation.

If PATH has no eligible `python3`, the macOS Wiki Studio launcher checks `~/.local/bin/python3` before the fixed Homebrew paths so a Finder launch can use the account's Python default.

## Local folder selection

Wiki Studio connection supports native macOS/Windows folder selection and a bounded in-app folder browser when the desktop picker is unavailable. The in-app browser visits one directory at a time, returns only non-hidden non-symlink directory names and paths, and exposes truncation rather than implying an exhaustive listing. Picking a folder only fills the connection form; the original workspace validation, live-work guards, token, Host, and Origin checks remain authoritative. Manual path entry remains available. This changes neither canonical files nor watcher/model opt-ins. Native desktop limits and the verified click-only fallback are recorded in the [folder selection evidence](evidence/2026-09-06-wiki-folder-picker.md).

## Retrieval observability in Wiki Studio

Workspace badges expose passive SQLite configuration/stat freshness and server-environment ONNX package/artifact presence. The runtime adapter never executes target-vault code, loads a model, rebuilds an index, or writes SQLite sidecars. Unknown schemas, journals, changing databases, and bounded-check failures remain unknown. Stored vector rows are not semantic readiness.

Per-answer retrieval usage is aggregated independently of the visible event tail and saved with browser-local messages. Percentages describe successful search/link calls, not answer contribution, quality, coverage, or citations. Chat uses Studio SQLite discovery when prepared, with Python literal fallback and wiki-link discovery. The generated wiki index and vectors remain separate from chat. Older answers retain unknown usage. Existing model defaults, writer gates, and watcher opt-ins are unchanged. See the [retrieval observability verification](evidence/2026-09-06-wiki-retrieval-observability.md) for the real-index fixture, measured tool calls, current local state, and limits.

Windows workspace selection now starts the native folder dialog at This PC
and enumerates all assigned drive letters for the in-app fallback, rather than
offering only the current filesystem root. Drive shortcuts do not probe
removable or network media until selected. See the
[Windows folder guide](../dashboard/README.md#windows에서-다른-드라이브-선택).

Studio uses a larger reading scale at viewport widths of 1440px and above:
14–16px controls, 18px prose, and 12–13px secondary information at the default
16px root. Desktop sidebars and reading width expand alongside typography;
compact and mobile layouts retain their existing fallback sizes.

Studio assumes Pi is installed, authenticated, and working in its launch
environment. The Pi help dialog contains manual preparation instructions only;
it does not inspect models, launch a login console, or persist account/model
settings. Existing invocation/model overrides are unchanged. Missing-workspace
and missing-executable guidance remain distinct.

## Connection and read progress

Studio now prepares root connections in a cancellable background read job with
bounded stage/file/count events. The old root remains active until publication;
cancelled request IDs prevent delayed retries from restarting cancelled work.
Snapshot rebuilding runs outside the application lock, shares one in-flight
calculation, retains the prior view, and reuses unchanged stat inventories.
Reports are indexed once per snapshot; bulk run and batch status share exact
file hashes within an observation while retaining scalar gate semantics.
Queue reconciliation also computes outside the application lock and shares one
verification view per tick. Chat exposes actual Pi lifecycle and read-tool
progress, last signal age, search terms and current files; it never exposes
hidden reasoning. See [usage](../dashboard/README.md#연결과-응답-진행-확인).

Studio offers an explicitly confirmed settings reset for the current workspace.
It disables folder detection/automatic dispatch and restores the raw watch path
through the existing persisted configuration boundary, preserving queue records.
Browser model overrides, parallelism and view filters reset only after success.
Root identity and request authentication guard the action; wiki files, connection,
conversation history, Pi credentials and existing work are retained.

## Bounded read bridge and active Studio SQLite

The chat bridge enforces a 30-second server request deadline ahead of the
35-second extension timeout, detects disconnected clients, and rejects retry
queue buildup while an old OS read is still returning. Named-path admission
rechecks current read targets; receipt parsing is cached while relevant raw
hashes remain exact. Cancelled reads restore request-local candidate/budget
state, retaining earlier successful evidence. Document HTTP I/O runs outside
the app lock with root identity rechecked afterward.

Connection optionally prepares `state/studio_search.sqlite` (enabled in the
connection UI). This Studio-owned full-inventory trigram FTS index refreshes
changed files on search, uses stable rowid updates, and never executes target
vault scripts. It does not replace `wiki_index.sqlite` or completion gates.
FTS candidates are reopened as current Markdown; index errors use literal
fallback with explicit status. Separate Studio/legacy readiness avoids claiming
that a stored legacy index or vectors are used by chat. See [usage](../dashboard/README.md#sqlite-채팅-검색과-읽기-오류).

The [read-bridge verification](evidence/2026-09-07-studio-read-bridge.md) records
real Pi/browser observations, regression coverage and platform limits.

## Dependency-aware snapshot memoization

Studio caches parsed run records by file identity/stat and resolved symlink
identity. Project-status projections additionally depend on the selected source,
all wiki/AGENTS/optional warehouse files and the procedure-contract digest.
Only cache misses enter the existing bulk exact status calculation; the bounded
2048-entry runtime memo is never installed as a loop gate or canonical state.
Full coverage validation and batch certification status remain outside this memo.
The last graph is reused when its page signatures match, and batch membership
is indexed by source/run rather than rescanned for every raw row. Snapshot
freshness includes optional warehouse JSONL and internal symlink retargets.

See the [snapshot memoization audit](evidence/2026-09-07-snapshot-memoization.md)
for the four requested checks, measured incremental benefit and limitations.

Snapshot progress distinguishes routine freshness checks from confirmed rebuilding. Routine checks keep the current layout and update only the header; stalled checks, failures and interruptions remain visible. Stat progress identifies the current file, and absent optional warehouse directories no longer leave a misleading inventory label.
