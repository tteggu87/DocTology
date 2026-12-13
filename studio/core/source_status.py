"""One interpretation of per-source Studio receipts for ingest, board and lint."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from studio.core.gates import file_digest, validate_wiki_target_path
from studio.core.store import StudioStore


@dataclass(frozen=True, slots=True)
class SourceOutcome:
    run_id: str
    sha256: str
    receipt: dict[str, Any]
    certified: bool

    def status(self, live_sha: str) -> str:
        if not self.certified:
            return "needs_review"
        return "certified" if self.sha256 == live_sha else "changed"


def complete_receipt(
    root: Path,
    digest: str,
    receipt: dict[str, Any],
    mappings: list[dict[str, Any]],
    quarantined: set[str],
    *,
    require_live_targets: bool = True,
) -> bool:
    # Quarantine restores a failed page and marks its units omitted. Unlike a
    # deliberate omission, it requires another attempt, even on a mixed source.
    if not digest or receipt.get("rawSha256") != digest or not mappings:
        return False
    unit_ids = {m.get("unitId") for m in mappings}
    receipt_ids = receipt.get("unitIds") or []
    if not all(unit_ids) or len(unit_ids) != len(mappings) or len(receipt_ids) != len(mappings):
        return False
    if unit_ids != set(receipt_ids) or unit_ids & quarantined:
        return False
    targets = set()
    projected = 0
    for mapping in mappings:
        if mapping.get("status") == "projected":
            projected += 1
            targets.add(str(mapping.get("targetPath") or ""))
        elif mapping.get("status") == "omitted":
            reason = str(mapping.get("reason") or "").strip()
            if not reason or reason.startswith("quarantined:"):
                return False
        else:
            return False
    if (
        receipt.get("totalUnits") != len(mappings)
        or receipt.get("deferredUnits") != 0
        or receipt.get("projectedUnits") != projected
        or receipt.get("omittedUnits") != len(mappings) - projected
    ):
        return False
    try:
        hashes = receipt.get("targetHashes")
        if hashes is not None and (not isinstance(hashes, dict) or set(hashes) != targets):
            return False
        for path in targets:
            target, _ = validate_wiki_target_path(root, path)
            if require_live_targets:
                if not target.is_file() or (hashes is not None and file_digest(target) != hashes[path]):
                    return False
        return True
    except (OSError, ValueError):
        return False


def source_outcomes(
    root: Path, store: StudioStore, paths: list[str] | None = None,
) -> dict[str, SourceOutcome]:
    """Project recorded batch outcomes onto each input without changing run history."""
    outcomes = {}
    for run in store.latest_ingest_runs(paths):
        state = run["state"]
        receipts = {r.get("rawPath"): r for r in state.get("coverage_receipts") or []}
        quarantined = {uid for q in state.get("quarantined_targets") or [] for uid in q.get("unitIds", [])}
        mappings = defaultdict(list)
        for mapping in state.get("unit_mappings") or []:
            mappings[mapping.get("sourcePath")].append(mapping)
        for path in run["paths"]:
            receipt = receipts.get(path, {})
            digest = state["source_hashes"][path]
            certified = run["status"] == "certified" and complete_receipt(
                root, digest, receipt, mappings[path], quarantined,
            )
            outcomes[path] = SourceOutcome(run["id"], digest, receipt, certified)
    return outcomes
