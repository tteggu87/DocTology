---
status: Active
source_of_truth: false
last_updated: 2026-12-14
superseded_by: N/A
---

# Impact summary

## Changed

Studio v2 prepares existing wiki candidates once for the remaining drafts. Body text and structural context reach only the semantic lookup. The search preflight reports wiki coverage and leaves raw documents and indexes unchanged.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/repo-map/MODULES.md`
- `docs/reviews/2026-12-14-ingest-onnx-retrieval.md`
- `docs/reviews/README.md`
- `studio/README.md`
- `studio/core/retrieval.py`
- `studio/core/vector_search.py`
- `studio/graphs/ingest_graph.py`
- `tests/test_studio_v2_ingest_onnx_retrieval.py`
- `wiki/_meta/log.md`

## Checked Not Changed

[Source units](../studio/core/units.py), [reuse keys](../studio/core/incremental.py), [supplemental vectors](../studio/core/extra_index.py) and [post-publication refresh](../studio/core/retrieval_refresh.py) keep their existing contracts. The three reusable skills, command entrypoints, checkpoint schema and intelligence registrations are unchanged.

## Legacy split

Existing callers can still supply one search string and a two-argument semantic callback. A draft with no cached result uses the live lookup. The [previous ONNX review](reviews/2026-12-04-onnx-remediation-followup.md) retains the earlier vault and deployment findings.

## Wiki memory

The [maintenance log](../wiki/_meta/log.md) points to the [ingest review](reviews/2026-12-14-ingest-onnx-retrieval.md). The [portal](README.md), [current state](CURRENT_STATE.md) and [memory index](../wiki/_meta/index.md) remain the reading route.

## Remaining Drift

Full discovery encounters the same loopback and process inspection restrictions as the baseline in this sandbox. Local CPU fixtures cover provider and session reuse. Live model quality, merge accuracy and Windows concurrency remain unmeasured.

## Validator Summary

The [ingest regression suite](../tests/test_studio_v2_ingest_onnx_retrieval.py) passed all 23 tests on Python 3.12. The three-skill check passed. Repo Docs reported zero errors and zero warnings for the changed paths. The [verification notes](reviews/2026-12-14-ingest-onnx-retrieval.md#verification) record the full-suite restriction and the baseline comparison.
