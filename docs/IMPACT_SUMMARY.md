---
status: Active
source_of_truth: false
last_updated: 2026-12-14
superseded_by: N/A
---

# Impact summary

## Changed

[Ingest](../studio/graphs/ingest_graph.py) sends pending units to parallel draft workers immediately after planning. Workers request lexical wiki candidates using the heading path and source filename. Removing the preflight also removed its lock module, automatic wiki-only refresh, query batches and per-run candidate cache.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `docs/reviews/2026-12-14-ingest-onnx-retrieval.md`
- `studio/README.md`
- `studio/core/extra_index.py`
- `studio/core/passage_index.py`
- `studio/core/retrieval.py`
- `studio/core/retrieval_lock.py`
- `studio/core/retrieval_refresh.py`
- `studio/core/vector_search.py`
- `studio/graphs/ingest_graph.py`
- `tests/test_studio_v2_ingest_onnx_retrieval.py`
- `wiki/_meta/log.md`

## Checked Not Changed

[Chat](../studio/graphs/chat_graph.py) keeps hybrid search. [Manual reindexing](../studio/core/onnx_config.py) still reports progress and estimated time through the [server](../studio/api/server.py) and [settings dialog](../studio/web/app.js). The shared refresh updates primary, passage and supplemental vectors after apply. The three skills, intelligence contracts, UI layout, Outlook import and streaming endpoints are unchanged.

## Legacy split

The [Phase 1–2.5 review](reviews/2026-12-14-ingest-onnx-retrieval.md) records the previous design through `40476b5`. The default search in `c34c011` could still query ONNX, so drafts explicitly select lexical search. Source hash checks, path checks and the bootstrap SQLite write lock remain in effect.

## Wiki memory

The [portal](README.md), [current state](CURRENT_STATE.md), [module map](repo-map/MODULES.md), [memory index](../wiki/_meta/index.md) and [maintenance log](../wiki/_meta/log.md) distinguish the current graph from the historical review.

## Remaining Drift

The sandbox prohibits localhost TCP binding and process inspection. In-process HTTP checks exercise the handlers and streams without testing TCP binding. The Windows launcher requires a Windows host.

## Validator Summary

On macOS with Python 3.12, `pytest -q tests/test_studio_v2_*.py tests/test_outlook_to_markdown.py` reported 304 passes, 82 failures from denied TCP binding and one Windows skip. The same suite using in-process socket pairs passed 384 tests and 268 subtests with one Windows skip. The [ingest regression](../tests/test_studio_v2_ingest_onnx_retrieval.py) verifies that both draft prompts include a lexical wiki candidate without initializing ONNX or refreshing the index.

With a small CPU ONNX model, a stale wiki index and a mock drafting client, three runs of 20 units each reported under 1 ms in `plan_units`. All 60 draft prompts contained wiki candidates. There were no provider or refresh calls before review. This measures planning on the fixture only.

`python3 -m unittest discover -s tests` ran 911 tests with 159 errors and two skips. All 159 errors reproduced with matching test names and exceptions on the unmodified `a4de48a` sources. The three-skill check, Ruff on changed Python files, Git whitespace checks and Repo Docs validation passed.
