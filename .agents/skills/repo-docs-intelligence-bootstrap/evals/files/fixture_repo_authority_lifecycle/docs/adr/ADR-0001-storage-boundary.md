---
title: Storage boundary
type: adr
source_of_truth: true
decision_id: ADR-0001
decision_status: accepted
implementation_status: verified
date: 2026-12-01
last_updated: 2026-12-01
superseded_by: null
implementation_plan: docs/plans/2026-12-01-storage-migration.md
implementation_refs: [src/storage.py]
implementation_evidence: []
---

# ADR-0001 Storage boundary

Record files live in the `records/` directory under the caller's storage root. The [storage path helper](../../src/storage.py) builds that path. The [migration plan](../plans/2026-12-01-storage-migration.md) records the rollout.
