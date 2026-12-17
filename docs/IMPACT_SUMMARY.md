---
status: Active
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Impact summary

## Changed

Weekly tracker regression fixes keep unapproved borderline semantic links out of the ledger and qualify follow-up evidence using raw similarity and reception times. The activity cache releases its lock during retrieval and discards writes from invalidated searches. The Action Radar counts its five risk buckets, the monthly timeline uses report dates, and a refresh removes agenda IDs absent from the returned items. [Operator guide](../studio/README.md#주간-트래커) · [Data flow](repo-map/DATA_FLOW.md) · [Regression checks](FEATURES.md)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/DATA_FLOW.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/README.md`
- `studio/core/retrieval.py`
- `studio/core/tracker_projection.py`
- `studio/core/tracker_risks.py`
- `studio/core/weekly_tracker.py`
- `studio/web/styles.css`
- `studio/web/tracker.js`
- `tests/studio_tracker_frontend.mjs`
- `tests/test_studio_v2_weekly_tracker.py`
- `wiki/_meta/log.md`

## Previous Studio v2 Weekly Action Radar and Timeline

Studio v2's weekly tracker decouples parallel report extraction from local action clustering and retains original evidence lines, quarantined-item warnings, and user decisions in SQLite. The Action Radar surfaces silent drops, copy-paste stalls, due-date slip, and unreviewed actions. The Weekly Timeline tracks their source evidence and department handoffs. A read-only cross-check looks for later mail or wiki activity outside the report folders. [Operator guide](../studio/README.md#주간-트래커) · [Data flow](repo-map/DATA_FLOW.md) · [Verification commands](FEATURES.md)

- `docs/CURRENT_STATE.md`
- `docs/FEATURES.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/DATA_FLOW.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/README.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `intelligence/policies/harness.yaml`
- `packaging/build_backend.py`
- `studio/README.md`
- `studio/api/routes_tracker.py`
- `studio/api/server.py`
- `studio/core/store.py`
- `studio/core/tracker_projection.py`
- `studio/core/tracker_risks.py`
- `studio/core/weekly_tracker.py`
- `studio/web/app.js`
- `studio/web/index.html`
- `studio/web/styles.css`
- `studio/web/tracker.js`
- `tests/studio_tracker_frontend.mjs`
- `tests/test_studio_desktop_packaging.py`
- `tests/test_studio_v2_weekly_tracker.py`
- `wiki/_meta/log.md`

## Previous Studio v2 chat turn promotion

Studio v2 saves a single chat answer and its question or a selection of completed turns to `raw/chat-notes/`. Saved and streamed message IDs connect the browser selection to the conversation promotion API. The raw note preserves message order and citations, and the existing draft flow can start from its path. Requests without a message selection keep the existing full-conversation export. [Usage](../studio/README.md#대화에서-위키-만들기) · [API and stream checks](../tests/test_studio_v2_chat_promotion.py) · [Browser controller checks](../tests/studio_chat_promotion_frontend.mjs)

- `docs/CURRENT_STATE.md`
- `docs/FEATURES.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/DATA_FLOW.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/README.md`
- `studio/api/documents.py`
- `studio/api/routes_graphs.py`
- `studio/core/store.py`
- `studio/graphs/chat_graph.py`
- `studio/web/app.js`
- `studio/web/chat.js`
- `studio/web/index.html`
- `studio/web/ingest.js`
- `studio/web/intake.js`
- `studio/web/styles.css`
- `tests/studio_chat_promotion_frontend.mjs`
- `tests/test_studio_v2_agentic_lanes.py`
- `tests/test_studio_v2_chat_lint_ux.py`
- `tests/test_studio_v2_chat_promotion.py`
- `tests/test_studio_v2_ui_layout_and_tree.py`
- `wiki/_meta/log.md`

## Previous Studio v2 chat presentation and Outlook import

Studio v2 uses compact verified citation chips and question-specific answer layouts. Outlook import preserves workspace-wide duplicate detection, newest-first folder grouping and cancellation while adding chunked export, progress totals, index checkpoints, progressive preview and background vector refresh. [Usage](../studio/README.md) · [Outlook frontend checks](../tests/studio_outlook_frontend.mjs) · [Chat evidence checks](../tests/test_studio_v2_evidence_check.py)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/README.md`
- `studio/api/documents.py`
- `studio/api/intake.py`
- `studio/api/routes_outlook.py`
- `studio/api/server.py`
- `studio/core/extra_index.py`
- `studio/core/onnx_config.py`
- `studio/core/outlook_mail.py`
- `studio/core/retrieval_refresh.py`
- `studio/graphs/chat_graph.py`
- `studio/web/app.js`
- `studio/web/index.html`
- `studio/web/markdown.js`
- `studio/web/outlook.js`
- `studio/web/styles.css`
- `tests/studio_outlook_frontend.mjs`
- `tests/test_outlook_to_markdown.py`
- `tests/test_studio_v2_evidence_check.py`
- `tests/test_studio_v2_markdown.py`
- `tests/test_studio_v2_outlook_tab.py`
- `tests/test_studio_v2_passages.py`
- `tests/test_studio_v2_web_ui.py`
- `wiki/_meta/log.md`

## Previous Classic Outlook packaging fix

Fixed Classic Outlook email import in packaged Tauri Windows builds by adding `html2text` and Windows-only `pywin32` to [Studio requirements](../requirements-studio.txt), bundling their hidden imports and metadata in [build_backend.py](../packaging/build_backend.py), preloading and verifying them in [studio_sidecar.py](../packaging/studio_sidecar.py) and [smoke_backend.py](../packaging/smoke_backend.py), and hardening [outlook_mail.py](../studio/core/outlook_mail.py) with live DLL import probing, `win32com.client.dynamic.Dispatch` fallback, detailed COM error surfacing, and reparse-tag filtering so OneDrive cloud-synced `Documents` folders are not misclassified as symlinks/junctions. [Packaging regressions](../tests/test_studio_desktop_packaging.py) · [Outlook regressions](../tests/test_outlook_to_markdown.py)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `packaging/README.md`
- `packaging/build_backend.py`
- `packaging/smoke_backend.py`
- `packaging/studio_sidecar.py`
- `requirements-studio.txt`
- `studio/core/outlook_mail.py`
- `tests/test_outlook_to_markdown.py`
- `tests/test_studio_desktop_packaging.py`
- `wiki/_meta/log.md`

## Previous Studio v2 multi-turn and SCR-Lite carryover

Studio v2 chat carries scoped referential follow-up subjects (stopping at scope-filtered boundaries) into 1st-round Sleek search, bipartite PPR, evidence checks, and checkpointed Lane 3 bulk aggregation; forwards boundary-checked unresolved SCR-Lite `missingEntities` to `plan_followup`; preserves `readPaths` in `StudioStore.chat_context`; and passes sanitized prior conversation turns in `<conversation_context>` across bulk and resumed runs. [Graph regressions](../tests/test_studio_v2_agentic_lanes.py)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `studio/core/chat_tools.py`
- `studio/core/store.py`
- `studio/graphs/chat_agent_lanes.py`
- `studio/graphs/chat_graph.py`
- `tests/test_studio_v2_agentic_lanes.py`
- `wiki/_meta/log.md`

## Studio v2 LangGraph 1.x Agentic Engine hardening

Studio v2 LangGraph chat validates and recovers interrupted runs, invalidates deleted conversations, prioritizes topic hits in bulk selections, and cancels stalled upstream responses. Investigation tools bound file reads and preserve verified evidence windows. The planner uses document IDs, the citation verifier checks every direct quote, and the browser keeps scope retry and read-path state in sync. [API and browser regressions](../tests/test_studio_v2_agentic_ui_and_api.py) · [Graph regressions](../tests/test_studio_v2_agentic_lanes.py) · [Investigation tool regressions](../tests/test_studio_v2_chat_tools_and_ppr.py)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-17-studio-v2-langgraph-agentic-engine-design.md`
- `docs/plans/2026-12-17-studio-v2-langgraph-agentic-engine-master-plan.md`
- `docs/plans/README.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/api/routes_graphs.py`
- `studio/api/server.py`
- `studio/core/chat_tools.py`
- `studio/core/checkpoint.py`
- `studio/core/citations.py`
- `studio/core/extractors.py`
- `studio/core/llm.py`
- `studio/core/retrieval.py`
- `studio/core/sleek_ranking.py`
- `studio/core/store.py`
- `studio/graphs/chat_agent_lanes.py`
- `studio/graphs/chat_graph.py`
- `studio/graphs/state.py`
- `studio/web/chat.js`
- `studio/web/styles.css`
- `tests/test_studio_v2_adaptive_react_chat.py`
- `tests/test_studio_v2_agentic_lanes.py`
- `tests/test_studio_v2_agentic_ui_and_api.py`
- `tests/test_studio_v2_chat_recovery_and_legacy_scope.py`
- `tests/test_studio_v2_chat_tools_and_ppr.py`
- `tests/test_studio_v2_citations.py`
- `tests/test_studio_v2_llm_settings.py`
- `tests/test_studio_v2_prompt_cache.py`
- `wiki/_meta/log.md`

## Previous adaptive chat hardening

Studio v2 chat supports bounded Auto and Deep retrieval while Fast preserves the five-stage path. Post-review hardening restricts `expanded_match` to newly read round-2+ excerpts, enforces direct-quote presence inside the cited window (`quote_not_found`), retries planner HTTP 400/422 reasoning rejections without `reasoning_effort`, tracks tried re-read focuses across rounds, accumulates multi-round retrieval flags, and displays search mode badges and section re-read labels in the live and reopened trace. Verified with unit tests and real headless Chromium (`1440×900` and `390×844`, 0px overflow, 0 console/CSP errors); live corporate gateway latency remains unverified. [Implementation plan](plans/2026-12-17-studio-v2-adaptive-react-chat.md) · [Regression tests](../tests/test_studio_v2_adaptive_react_chat.py)

- `docs/CURRENT_STATE.md`
- `docs/FEATURES.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-17-studio-v2-adaptive-react-chat.md`
- `docs/plans/README.md`
- `docs/repo-map/DATA_FLOW.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/README.md`
- `studio/api/routes_graphs.py`
- `studio/core/citations.py`
- `studio/core/evidence_check.py`
- `studio/core/retrieval.py`
- `studio/core/store.py`
- `studio/graphs/chat_graph.py`
- `studio/graphs/state.py`
- `studio/web/app.js`
- `studio/web/chat.js`
- `studio/web/index.html`
- `studio/web/styles.css`
- `tests/test_studio_v2_adaptive_react_chat.py`
- `tests/test_studio_v2_chat_dag_trace.py`
- `tests/test_studio_v2_raw_refresh.py`
- `wiki/_meta/log.md`

## Repo Docs CLI

The [Repo Docs CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py)
groups command help by workflow and connects the [feature map](FEATURES.md) to
change impact and drift. Targeted verification records local evidence. The
loop stops on repeated blockers or exhausted budgets. Output capping retains
the head and tail of redacted check output without splitting masking markers.
`loop step` emits `turn.end` continuation decisions and yields without
consuming a round or synthetic turn when user input is waiting. `loop steer`
records redacted human guidance and restores a stuck loop when budgets allow.
Existing loop files load with defaults for the new fields.
The review packet collects affected invariants, check summaries,
and a redacted diff. Bootstrap provides a small root router for new repositories
and a workflow snippet when preserving an existing `AGENTS.md`. See the
[design](plans/2026-12-15-repo-docs-pstack-cli-and-slim-agents.md).

## Repo Docs CLI rollout files

- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/plans/2026-12-15-repo-docs-pstack-cli-and-slim-agents.md`
- `docs/plans/README.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `intelligence/policies/harness.yaml`
- `scripts/bench_studio_v2.py`
- `studio/README.md`
- `studio/api/intake.py`
- `studio/core/extra_index.py`
- `studio/core/retrieval.py`
- `studio/core/retrieval_refresh.py`
- `studio/core/sleek_ranking.py`
- `studio/core/vector_search.py`
- `studio/graphs/chat_graph.py`
- `studio/web/outlook.js`
- `tests/test_distribution.py`
- `tests/test_repo_docs_bootstrap.py`
- `tests/test_repo_docs_cli.py`
- `tests/test_repo_docs_intelligence_validator.py`
- `tests/test_studio_v2_ingest_v2_phase3.py`
- `tests/test_studio_v2_raw_citations.py`
- `tests/test_studio_v2_raw_coverage.py`
- `tests/test_studio_v2_raw_matching.py`
- `tests/test_studio_v2_raw_refresh.py`
- `wiki/_meta/log.md`

## Studio v2 Outlook multi-folder import

Added multi-folder search, sorting, and selection to the [Outlook tab](../studio/web/outlook.js), backed by UTC MAPI table previews, direct item lookup with folder-scan fallback, and stamp-verified destination indexes. See [the implementation plan and verification record](plans/2026-12-17-studio-v2-outlook-multifolder-and-optimization.md), [user usage](../studio/README.md#windows-classic-outlook-메일-가져오기), and [data flow](repo-map/DATA_FLOW.md).

### Changed files (Studio v2 Outlook multi-folder import)

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-17-studio-v2-outlook-multifolder-and-optimization.md`
- `docs/plans/README.md`
- `docs/repo-map/DATA_FLOW.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `studio/README.md`
- `studio/api/routes_outlook.py`
- `studio/core/outlook_mail.py`
- `studio/web/app.js`
- `studio/web/index.html`
- `studio/web/outlook.js`
- `studio/web/styles.css`
- `tests/studio_outlook_frontend.mjs`
- `tests/test_outlook_to_markdown.py`
- `tests/test_studio_v2_outlook_tab.py`
- `wiki/_meta/log.md`

## Studio v2 ingest prompt cache files

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/core/llm.py`
- `studio/graphs/ingest_graph.py`
- `studio/graphs/state.py`
- `studio/web/ingest.js`
- `tests/test_studio_v2_incremental.py`
- `tests/test_studio_v2_ingest_cancel.py`
- `tests/test_studio_v2_ingest_graph.py`
- `tests/test_studio_v2_prompt_cache.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The [Outlook exporter](../studio/core/outlook_mail.py) already supplies report metadata in its Markdown frontmatter. The tracker uses those files and the existing [model client](../studio/core/llm.py).

The [distribution entrypoint](../scripts/manage_skills.py) installs three
skills.

## Remaining Drift

The reprojection and warm state response targets are 100 ms and 50 ms. The maintenance log records the tracker architecture change. [Maintenance log](../wiki/_meta/log.md)

Native Windows execution is outside the local macOS verification environment.
The [Windows CI matrix](../.github/workflows/ci.yml) defines CP949 and UTF-8 jobs.

## Validator Summary

The full gear checks the skills inventory, Repo Docs tests, Studio v2 smoke test,
offline lexical recall, and repository documentation. Receipt verification
compares the exact final change list and file contents. See the
[verification workflow](../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md#agent-cli).
Impacted verification also runs the [tracker regressions](../tests/test_studio_v2_weekly_tracker.py), [frontend checks](../tests/studio_tracker_frontend.mjs), and [desktop asset checks](../tests/test_studio_desktop_packaging.py). A synthetic macOS arm64 fixture (Python 3.12.13, local SQLite) used 32 weekly reports, 380 observations, 48 items, and four silent drops. Twenty alias updates including reprojection took a median of 8.18 ms and a maximum of 19.26 ms. Thirty direct state calls alternating date and status filters after warming the activity and inventory caches took a median of 2.39 ms and a maximum of 2.64 ms. A separate fixture with 100 similar titles across four departments took up to 38 ms to reproject 1,800 observations across five runs.

## Studio v2 ingest prompt cache

The [regression tests](../tests/test_studio_v2_prompt_cache.py) use simulated upstream responses to check shared prompt prefixes, dispatch order, endpoint fallback, usage accounting and checkpoint resume.

## Studio v2 raw Outlook search

[Outlook intake fixtures](../tests/test_studio_v2_raw_refresh.py) cover 451 saved messages, late-date FTS discovery and recovery of missing or stale vector indexes. [Matching fixtures](../tests/test_studio_v2_raw_matching.py) exercise Korean queries and all four source-scope cells. [Coverage fixtures](../tests/test_studio_v2_raw_coverage.py) use local ONNX and verify capped scans and evidence from long mail.

On the [bundled 40-query benchmark](../scripts/bench_studio_v2.py) at k=5, the lexical profile reached 0.94167 recall and 0.91875 MRR, up from 0.93333 and 0.91458. Top-1 remained 0.9.

## Studio v2 Step 3 search evaluation

Studio v2 Step 3 adopted broader Korean–English technical vocabulary, length
normalization for translated matches on full scans, and E5 cosine calibration
for `ko_technical` and `ko_precision`. The local co-occurrence bonus and fusion
weight change were evaluated together and rolled back. The composite is the
arithmetic mean of `top1`, `recallAtK`, `mrr`, `allEntityRecall`,
`evidenceRecall`, and `allEvidenceRecall`.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `studio/core/retrieval.py`
- `studio/core/technical_terms.py`
- `tests/test_studio_v2_precision.py`
- `wiki/_meta/log.md`

| Training candidate, 61 questions | Composite before | Candidate composite | Decision |
| --- | ---: | ---: | --- |
| Korean–English vocabulary | 0.63741 | 0.69677 | Adopted |
| Length normalization and E5 calibration | 0.69677 | 0.77727 | Adopted |
| Local co-occurrence and lexical weight | 0.77727 | 0.77135 | Rolled back |

The final holdout ran once on the pinned 48-document corpus with 48 questions,
the local `model_O4.onnx` bundle, and reranking disabled. Both profiles returned
the same metrics.

| Top 1 | Recall@5 | MRR | All-entity recall | Evidence recall | All-evidence recall | Composite |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0.66667 | 0.83333 | 0.73438 | 0.81250 | 0.81034 | 0.81250 | 0.77829 |

The sealed [scale evaluator](../scripts/bench_studio_scale.py) normally loads
both splits to check their disjointness. The train runs intercepted that loader
in memory and guarded the held-out path against reads. The final unmodified CLI
validated both splits and scored the holdout. Sealed-file hashes passed before
each round and after the final run. Across all candidates and both final
profiles, false verifications stayed at zero and 22 of 40 unanswerable probes
were classified as insufficient. The other 18 were classified as uncertain.
Full per-round metrics are stored locally in `state/step3-loop-ledger.json`.

The sealed manifest covered five label and audit files and four evaluation
scripts. The [search profile definitions](../studio/core/search_profiles.py)
matched the starting commit after the Round 3 rollback. The full gate passed
before each training benchmark in advisory mode, which reports a missing
changed-file list. The [focused regressions](../tests/test_studio_v2_precision.py)
exercised translated matching, length normalization, and cosine calibration.
The evaluation measured the pinned corpus at size 0. Larger-scale results
and a separate baseline holdout measurement were outside this evaluation.

## Previous DocTology harness activation

The [active DocTology harness](../intelligence/policies/harness.yaml) runs project
checks with the interpreter selected by the Repo Docs CLI. The
[feature verification map](FEATURES.md) lists eight workflows and the commands
that exercise them. A new offline smoke test follows an approved ingest through
wiki search, verified citation and workspace reopen.

- `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `docs/CURRENT_STATE.md`
- `docs/FEATURES.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/README.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `intelligence/policies/harness.yaml`
- `tests/test_repo_docs_cli.py`
- `tests/test_studio_v2_e2e_smoke.py`
- `wiki/_meta/index.md`
- `wiki/_meta/log.md`

## Previous Repo Docs hardening

Repo Docs hardening makes receipt verification read-only, aligns structural
drift checks, tightens harness and retrieval boundaries, and protects the
previous skill copy during failed installation. The affected code, regression
tests, and documentation are listed below.

- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_query.ps1`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `scripts/manage_skills.py`
- `tests/test_distribution.py`
- `tests/test_repo_docs_cli.py`
- `tests/test_repo_docs_intelligence_validator.py`
- `tests/test_repo_docs_retrieval.py`
- `wiki/_meta/log.md`

## Previous Studio v2 Vision OCR

[Studio v2 Vision OCR](plans/2026-12-15-studio-v2-vision-llm-ocr.md) adds dedicated or inherited model credentials and shared rate limits for matching connections. Intake and Outlook use the selected provider. Wiki transcriptions can be reused from the local cache. Extraction checks include the active engine.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-15-studio-v2-vision-llm-ocr.md`
- `docs/plans/README.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `studio/README.md`
- `studio/__main__.py`
- `studio/api/documents.py`
- `studio/api/intake.py`
- `studio/api/routes_outlook.py`
- `studio/api/routes_settings.py`
- `studio/api/server.py`
- `studio/core/extractors.py`
- `studio/core/llm.py`
- `studio/core/local_ocr.py`
- `studio/core/safe_files.py`
- `studio/core/vision_ocr.py`
- `studio/web/app.js`
- `studio/web/index.html`
- `studio/web/outlook.js`
- `studio/web/styles.css`
- `tests/test_studio_v2_llm_settings.py`
- `tests/test_studio_v2_vision_ocr.py`
- `wiki/_meta/log.md`

## Previous Studio v2 source planning

Studio v2 now plans whole documents up to 64 KiB and uses the same byte limit for change previews. Large documents retain per-source draft positions and bounded outlines. Multiple drafts for one page trigger semantic synthesis. See the [implementation plan and test results](plans/2026-12-15-studio-v2-coarse-ingest-units.md).

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-15-studio-v2-coarse-ingest-units.md`
- `docs/plans/README.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/core/impact.py`
- `studio/core/units.py`
- `studio/graphs/ingest_graph.py`
- `tests/test_outlook_to_markdown.py`
- `tests/test_studio_v2_incremental.py`
- `tests/test_studio_v2_ingest_cancel.py`
- `tests/test_studio_v2_ingest_graph.py`
- `tests/test_studio_v2_ingest_onnx_retrieval.py`
- `tests/test_studio_v2_loom_stream.py`
- `tests/test_studio_v2_multiformat.py`
- `tests/test_studio_v2_source_impact.py`
- `tests/test_studio_v2_source_status.py`
- `tests/test_studio_v2_structure.py`
- `wiki/_meta/log.md`

## Previous Repo Docs CLI work

Option C adds the [standard-library Repo Docs Agent CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py) for context compilation, change classification, drift detection, and completion gates. The bundled [optional harness](../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml) supplies checks and benchmark examples for projects to adapt. The CLI delegates scaffold, retrieval, validation and dogfood behavior to the owning scripts. The existing validator continues to own the completion receipt. The [CLI regression suite](../tests/test_repo_docs_cli.py) runs commands with Python site packages disabled. The [maintenance log](../wiki/_meta/log.md) records the new workflow.

- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `tests/test_distribution.py`
- `tests/test_repo_docs_cli.py`
- `wiki/_meta/log.md`
