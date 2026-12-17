---
status: Active
source_of_truth: false
last_updated: 2026-12-17
superseded_by: N/A
---

# Data flow

Weekly tracker sync discovers Markdown inside the configured Outlook report folders and processes new or changed SHA-256 digests in a four-worker pool. Stage A strips reply chains and signature blocks, then extracts each report independently. The ledger records validated atomic observations with original line numbers and source-level warnings. Stage B links observations chronologically across departments through local title and conversation matching. Semantic links with scores of at least 0.86 can be saved automatically. Borderline pairs need explicit approval from a bounded batch of model decisions during sync to be saved as links. Alias changes, report exclusion and restoration, and item merge, deletion and restoration regenerate the projection from the ledger with saved user decisions and zero model calls. [Engine](../../studio/core/weekly_tracker.py) · [Clustering](../../studio/core/tracker_projection.py) · [StudioStore](../../studio/core/store.py)

State queries calculate department-relative missing reports, copy-paste comparisons, and due-date movement. A report with accepted observations contributes coverage to their departments. A processed report with zero accepted observations contributes coverage to its inferred department. The monthly timeline uses actual dates for the latest report references and silent-drop tails. The alibi search checks for strictly later activity outside configured weekly report folders. It compares reception timestamps when available and uses raw cosine similarity for semantic matches. The workspace, revision, and item scope the activity result cache. Searches release the cache lock during retrieval and discard cache writes from before invalidation. Repeated viewport requests share the source inventory for two seconds. Follow-up drafts build a Markdown checklist from the local ledger. [Risk signals and retrieval](../../studio/core/tracker_risks.py) · [Routes](../../studio/api/routes_tracker.py) · [Operator guide](../../studio/README.md#주간-트래커)

[Chat](../../studio/graphs/chat_graph.py) gathers a scoped inventory, retrieves candidates and opens original excerpt windows. Evidence and remaining budget determine whether to synthesize or ask the metadata-only planner for up to three search queries and three scoped read targets. A follow-up can reopen a truncated file with a new focus. Source IDs follow first-read document order, and windows from earlier file hashes are dropped when a file changes on reread. [Citation verification](../../studio/core/citations.py) expands explicit IDs and checks heading, line and excerpt pointers against the current file. [Conversation storage](../../studio/core/store.py) persists search mode, rounds, expanded queries and cumulative timing alongside the assistant message.

[Chat streaming](../../studio/api/routes_graphs.py) returns both persisted message IDs on completion. [Conversation promotion](../../studio/api/documents.py) uses optional `messageIds` to serialize selected messages and their receipts in conversation order, with an ID-derived filename suffix. The browser can pass the resulting `raw/chat-notes/` path to the existing [intake and wiki draft flow](../../studio/web/intake.js).

[Studio v2](../../studio/README.md) checks the current source path, digest, extraction status and board status before transferring a health finding to the selection. The user starts drafting separately. A stop request waits for active calls and retains completed unit drafts. Resume validates inputs and regenerates merges. A successful publication refreshes any existing health report.

The [Outlook tab](../../studio/web/outlook.js) sends selected folder paths to the [Outlook API](../../studio/api/routes_outlook.py). [MAPI](../../studio/core/outlook_mail.py) reads UTC table rows (`0x0E060040`, `GetNextRow()`, falling back to `Items`) and merges previews by received time while checking both per-folder and legacy parent destination indexes. Export prefers direct `EntryID`/`StoreID` lookup (`GetItemFromID`, falling back to folder scan for unsupported providers or selections over 2,000 items), skips already-exported mail before extraction, and saves Markdown under each source folder's destination in `raw/outlook/`. One SSE stream reports cumulative progress across folders and triggers a single search refresh when at least one new file is written.

`source skill directories -> manage_skills install -> target skill root`

The installer copies whole skill trees and never installs the Studio application.
A downstream bootstrap may create a wiki repository, which owns its Markdown and
optional derived SQLite state. No downstream corpus flows back into DocTology.

For certified LLM Wiki ingest, reusable loop gates retain the executable path:

`target raw/wiki -> llm-wiki-loop gates --repo-root -> run/batch/receipt state + canonical wiki changes`

The Studio reaches that same path without copying it:

`Studio runtime -> runtime/wiki_loop_adapter.py -> repository loop skill root -> unchanged loop gates -> target raw/wiki/state`

Multi-source certification retains one publish boundary:

`source runs through semantic plan -> state-only drafts -> one writer apply -> current question receipts -> state-only batch seal -> certification`

The seal writes no wiki Markdown. No procedure, batch, or pipeline executable is
copied into the target vault.

The optional Studio paths remain separate:

`wiki-reading chat + bounded history -> authenticated loopback handshake -> isolated Pi RPC + four inventory reads -> actual-read citation subset -> browser history + graph highlighting`

`wiki-work request -> Studio runtime -> Pi RPC -> loop adapter -> reusable loop gates -> target raw/wiki/state`

`opt-in watched Markdown or approved conversation -> immutable/raw-bound queue item -> existing full loop -> current gate-derived status`

The wiki-reading chat remains read-only; its extension has no shell, write, network, or equivalent terminal capability. The native path is `conversation/turn ID -> persistent Pi RPC + native transcript -> generic activity and interaction UI`. It may write files, holds the existing writer lease for the live session, and resumes only server-recorded sessions. See [native operation](../../dashboard/README.md#pi-기본-세션-사용하기--실험). Process records remain operational
state, never a completion ledger. The [migration evidence](../evidence/2026-09-06-studio-runtime-separation.md) verifies the moved paths and preserved boundaries; earlier evidence retains the former skill-owned layout.
