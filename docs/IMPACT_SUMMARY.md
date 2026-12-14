---
status: Active
source_of_truth: false
last_updated: 2026-12-14
superseded_by: N/A
---

# Impact summary

## Changed

Studio v2 checks the remaining drafts and refreshes only the wiki indexes that need repair. The supplemental index retains compatible raw rows and their original source stamps. The graph reports lock contention, partial refresh and validated search profile fallback.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `docs/reviews/2026-12-14-ingest-onnx-retrieval.md`
- `studio/README.md`
- `studio/core/extra_index.py`
- `studio/core/passage_index.py`
- `studio/core/retrieval_lock.py`
- `studio/core/retrieval_refresh.py`
- `studio/graphs/ingest_graph.py`
- `tests/test_studio_v2_ingest_onnx_retrieval.py`
- `wiki/_meta/log.md`

## Checked Not Changed

[Writer lock](../studio/core/gates.py), [search profiles](../studio/core/search_profiles.py), [ONNX configuration](../studio/core/onnx_config.py) and [batch vector search](../studio/core/vector_search.py) keep their existing contracts. The three reusable skills, command entrypoints, checkpoint schema and intelligence registrations are unchanged.

## Legacy split

The graph accepts `preflight_refresh_wiki=False` for read-only inspection. Preflight holds the retrieval lock while calling the [bootstrap refresher's underlying implementation](../.agents/skills/llm-wiki-bootstrap/scripts/wiki_retrieval.py). Post-publication refresh and explicit re-embedding still use the public blocking operation and include eligible raw documents.

## Wiki memory

The [maintenance log](../wiki/_meta/log.md) points to the [ingest review](reviews/2026-12-14-ingest-onnx-retrieval.md). The [portal](README.md), [current state](CURRENT_STATE.md) and [memory index](../wiki/_meta/index.md) remain the reading route.

## Remaining Drift

The sandbox restricts loopback binding and process inspection. Full discovery and repository-wide Ruff retain the baseline errors. The [verification notes](reviews/2026-12-14-ingest-onnx-retrieval.md#verification) describe the in-process HTTP checks and remaining Windows and model quality limits.

## Validator Summary

All 38 [ingest retrieval tests](../tests/test_studio_v2_ingest_onnx_retrieval.py) passed on Python 3.12. The three-skill check, Ruff on changed files and Git whitespace checks passed. Repo Docs reported zero errors and zero warnings for the changed paths.
