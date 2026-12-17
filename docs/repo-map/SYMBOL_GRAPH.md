---
status: Active
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# High-impact symbols

- `sync_tracker` reads source digests, extracts atomic observations through `LLMClient`, and commits completed reports through StudioStore. The projection clusters chronological observations and preserves overrides when rebuilding items and mentions. `get_tracker_state` derives department-relative risk and timeline dates from report coverage, calls `observation_risks` for historical signals, and adds cached `TrackerAlibiSearch` results to silent drops. `TrackerAlibiSearch` uses `SearchCandidate.semantic_score` to qualify semantic matches. `build_followup_draft` creates the department checklist from the ledger. [Tracker engine](../../studio/core/weekly_tracker.py) · [Projection](../../studio/core/tracker_projection.py) · [Risk signals](../../studio/core/tracker_risks.py) · [Retrieval](../../studio/core/retrieval.py) · [StudioStore](../../studio/core/store.py) · [Model client](../../studio/core/llm.py)
- [`_stream_chat`](../../studio/api/routes_graphs.py) relays the IDs returned by [`StudioStore.append_turn_atomic`](../../studio/core/store.py). [`handle_conversation_promote`](../../studio/api/routes_graphs.py) passes optional `messageIds` to [`_promote_conversation_to_raw`](../../studio/api/documents.py), which validates the IDs and writes the selected messages in conversation order.
- [`WikiChatGraph._route_after_read` and `_route_after_plan`](../../studio/graphs/chat_graph.py) gate the retrieval loop using live evidence, mode, round and read budget. [`assess_evidence`](../../studio/core/evidence_check.py) permits an expanded-term match only after checking the original query identifiers. [`CitationIndex.resolve`](../../studio/core/citations.py) selects a matching original window and returns its pointer with the citation snippet.
- [`_response_layout_hint`](../../studio/graphs/chat_graph.py) supplies a local layout hint to the ordinary and bulk synthesis prompts. [`linkNode`](../../studio/web/markdown.js) opens the verified receipt from the numbered citation chip.
- [`_export_batches`](../../studio/api/routes_outlook.py) calls [`_refresh_after_intake`](../../studio/api/intake.py) after the final write or cancellation. [`queue_onnx_refresh`](../../studio/core/onnx_config.py) serializes vector refreshes with manual reindexing and publishes their status.
- [`handle_chat_resume`](../../studio/api/routes_graphs.py) claims an interrupted run through [`StudioStore.claim_interrupted_chat_run`](../../studio/core/store.py). [`WikiChatGraph.resume_stream`](../../studio/graphs/chat_graph.py) reads the saved selection in the checkpoint and dispatches the [bulk workers](../../studio/graphs/chat_agent_lanes.py). Turn persistence checks the claim in the same transaction that saves the answer. [`OpenAICompatibleClient`](../../studio/core/llm.py) polls for cancellation during HTTP response reads.


- [`WikiIngestGraph._route_fan_out_drafts`](../../studio/graphs/ingest_graph.py) orders pending units by folder, source and original chunk index. [`OpenAICompatibleClient._open_with_retry`](../../studio/core/llm.py) owns rejection detection and cache key fallback for the request's configured base URL.

- [`WikiBootstrapBinding.refresh_raw_fts_index`](../../studio/core/retrieval.py) rebuilds the derived raw FTS index after intake or reindexing. [`UnifiedRetrieval.search`](../../studio/core/retrieval.py) uses validated raw vector paths before the top-k cutoff and reports gaps when a capped scan omits raw paths without either index.

- [`split_source_units`](../../studio/core/units.py) defines the unit hashes and byte ranges shared by [ingest planning](../../studio/graphs/ingest_graph.py) and [`source_impact`](../../studio/core/impact.py). Both use a 64 KiB default so previews compare like units.
- [`WikiIngestGraph._merge_drafts`](../../studio/graphs/ingest_graph.py) synthesizes all drafts for a target in plan order. The caller determines conflict status from distinct sources, independently of how many chunks were merged.

- `scripts.manage_skills.SKILLS`: fixes the public inventory.
- `scripts.manage_skills.validate_source`: rejects missing or extra active skills.
- `scripts.manage_skills.install`: synchronizes each complete skill tree.
- `bootstrap_llm_wiki.scaffold`: creates downstream wiki workspaces.
- `wiki_loop.preflight`: validates a target wiki-only repository and reports
  legacy local gate files without installing or executing them.
- `wiki_loop.dispatch`: runs the loop-owned procedure, batch, or structural
  checker against the exact `--repo-root`, rejects nested root overrides, and
  relies on non-abbreviating child parsers so shortened flags cannot redirect
  the target after preflight.
- `wiki_loop.show_help`: forwards public lane and nested-command help to the
  skill-local parsers with public command names and without preflighting or
  touching a target repository.
- `wiki_workflow.start_run`: freezes `full` coverage by default or an explicit
  user-requested `summary` mode into the source run.
- `wiki_workflow.validate_full_coverage_receipt`: binds full final review to one
  applied raw-source receipt with balanced accounting and no deferred units.
- `wiki_workflow.prepare_batch_completion`: prepares the post-apply procedure and
  review stages for one preplanned source without mutating canonical wiki files.
- `wiki_batch.seal_batch`: validates one writer result, records a state-only
  batch review, completes every linked source run with one shared retrieval
  refresh, and immediately certifies the unchanged corpus fingerprint.
- `wiki_batch.batch_next_action`: maps current batch freshness and manifest state
  to one read-only operator hint without executing a transition.
- `wiki_batch.list_batches`: discovers output-bounded manifest summaries without
  corpus hashing or symlink traversal and routes valid results to exact batch
  status.
- `raw_retrieval.rebuild`: transactionally updates added, changed, or removed
  `raw/**/*.md` documents by stat identity; `--exact` also repairs checksum drift
  when file size and mtime were preserved.
- `reindex_sqlite_operational.structure_nodes_for_page`: deterministically maps
  fenced-code-aware Markdown headings to document, ancestor, and subtree ranges.
- `raw_retrieval.search`: queries raw FTS, then reopens the canonical source byte
  range and labels changed spans stale instead of returning stored text as truth.
- `raw_retrieval.tree`, `raw_retrieval.ancestors`, and `raw_retrieval.subtree`:
  expose checksum-checked optional structure context without implicit rebuilds.
- `raw_retrieval.doctor`: hashes raw documents and reconstructs chunk/FTS rows
  for exact derived-state verification.
- `wiki_retrieval.command_search` invokes `raw_fallback_lane` when raw fallback
  is requested and all requested wiki lanes are empty. Raw candidates appear
  separately in `lanes.raw.anchors`.
- `vault_config_lock.retrieval_lock` coordinates SQLite mode transitions and
  index and configuration writers through `state/retrieval.lock`.
- `reindex_sqlite_operational.sqlite_write_lock` rechecks that the vault's
  schema is installed after acquiring the lock.
- `reindex_sqlite_operational.rebuild`: streams generated-wiki page bodies,
  retains only page metadata, and checks exact source content before atomic
  publication.
- `reindex_sqlite_operational.carry_forward_embeddings`: preserves only valid
  current vectors from the prior disposable index without materializing its BLOBs.
- `wiki_retrieval.open_discovery_index`: opens one schema-compatible connection
  for unchecked lexical and wikilink candidate discovery.
- `wiki_retrieval.open_current_index`: adds stat readiness for semantic-only
  operations that require current Markdown-bound vectors.
- `wiki_retrieval.persist_embeddings`: batches missing ONNX embeddings while
  retaining a single valid vector cohort.
- `repo_docs_retrieval.rebuild`: creates and atomically publishes derived Repo Docs state.
- `repo_docs_retrieval.health`: owns shallow stat and deep exact verification.
- `repo_docs_retrieval.search_results`: enforces one best chunk per document.
- `repo_docs_retrieval.require_ready`: opens one schema-compatible query connection without source hashing.

This is a focused impact map, not a complete generated call graph.
