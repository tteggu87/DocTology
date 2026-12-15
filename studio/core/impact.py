"""Read-only source comparison against the last complete Studio ingest manifest."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from pathlib import Path
import re
from typing import Any

from studio.core.extractors import TEXT_SOURCE_EXTS
from studio.core.gates import check_extraction, file_digest, validate_source_path
from studio.core.source_status import complete_receipt
from studio.core.store import StudioStore
from studio.core.units import split_source_units

_MAX_SECTIONS = 80
_MAX_TARGETS = 64
_MAX_HEADING = 240
_PART = re.compile(r" \(part (\d+)/(\d+)\)$")
# A split heading is a single section, possibly mapped to several wiki pages.
_Section = tuple[str, tuple[str, ...], set[str]]


def _sections(units: list[dict], targets: dict[str, str]) -> list[_Section]:
    sections = []
    position = 0
    while position < len(units):
        unit = units[position]
        heading = unit["headingPath"]
        span = 1
        match = _PART.search(heading)
        if match and match[1] == "1" and len(match[2]) < 9:
            # Do not strip a literal "(part 1/2)" unless the complete series exists.
            count = int(match[2])
            base = heading[:match.start()]
            if 1 < count <= len(units) - position and all(
                units[position + offset]["headingPath"] == f"{base} (part {offset + 1}/{count})"
                for offset in range(count)
            ):
                heading, span = base, count
        parts = units[position:position + span]
        hashes = tuple(part["contentSha256"] for part in parts)
        paths = {targets[part["unitId"]] for part in parts if part["unitId"] in targets}
        sections.append((heading, hashes, paths))
        position += span
    return sections


def _baseline(root: Path, store: StudioStore, path: str) -> tuple[str, str, list[_Section]] | None:
    for run in store.certified_ingest_runs(path):
        state = run["state"]
        if state.get("workspace_root") and state["workspace_root"] != str(root):
            continue
        digest = state["source_hashes"][path]
        receipt = next((r for r in state.get("coverage_receipts", []) if r.get("rawPath") == path), {})
        mappings = [m for m in state.get("unit_mappings", []) if m.get("sourcePath") == path]
        quarantined = {uid for q in state.get("quarantined_targets", []) for uid in q.get("unitIds", [])}
        if not complete_receipt(root, digest, receipt, mappings, quarantined, require_live_targets=False):
            continue
        units = [u for u in state.get("planned_units", []) if u.get("sourcePath") == path]
        if (not units or [u.get("unitId") for u in units] != receipt["unitIds"]
                or any(u.get("sourceSha256") != digest or not u.get("contentSha256")
                       or not isinstance(u.get("headingPath"), str) for u in units)):
            continue
        targets = {m["unitId"]: m["targetPath"] for m in mappings if m["status"] == "projected"}
        return run["id"], digest, _sections(units, targets)
    return None


def _changes(old: list[_Section], new: list[_Section]):
    # Match identical occurrences before pairing changed duplicate headings.
    # Position-based unit IDs alone would mark every section after an insertion.
    exact = Counter((heading, hashes) for heading, hashes, _ in old)
    added = []
    for heading, hashes, _ in new:
        if exact[heading, hashes]:
            exact[heading, hashes] -= 1
        else:
            added.append(heading)
    removed = defaultdict(deque)
    for heading, hashes, paths in old:
        if exact[heading, hashes]:
            exact[heading, hashes] -= 1
            removed[heading].append(paths)
    for heading in added:
        if removed[heading]:
            yield "changed", heading, removed[heading].popleft()
        else:
            yield "added", heading, set()
    for heading, entries in removed.items():
        for paths in entries:
            yield "deleted", heading, paths


def source_impact(root: Path, store: StudioStore, relative: str, *, max_unit_bytes: int = 65536) -> dict[str, Any]:
    """Bounded, advisory diff of headings and unit hashes. Never read prior draft bodies."""
    rel = Path(relative)
    if (not relative.startswith("raw/") or rel.as_posix() != relative or "\\" in relative
            or any(p.startswith(".") for p in rel.parts) or rel.suffix.lower() not in TEXT_SOURCE_EXTS):
        raise ValueError("Select a text source or its Markdown extraction under raw/")
    root = root.resolve()
    if store.workspace_root is not None and root != store.workspace_root:
        raise ValueError("Workspace root mismatch")
    path, _ = validate_source_path(root, relative)
    report: dict[str, Any] = {
        "path": relative, "status": "unavailable", "reason": "", "baselineRunId": None,
        "added": 0, "changed": 0, "deleted": 0, "sections": [], "affectedTargets": [],
        "truncated": False, "contentChanged": None,
    }
    if path.stat().st_size > 2_000_000:
        return {**report, "reason": "source_too_large"}
    if error := check_extraction(root, relative):
        return {**report, "reason": error[:512]}
    baseline = _baseline(root, store, relative)
    if baseline is None:
        return {**report, "status": "no_baseline", "reason": "no_complete_ingest"}
    run_id, previous_hash, previous = baseline
    report["baselineRunId"] = run_id
    if file_digest(path) == previous_hash:
        return {**report, "status": "compared", "contentChanged": False}

    units = split_source_units(root, relative, max_unit_bytes=max_unit_bytes)
    if file_digest(path) != units[0].source_sha256 or check_extraction(root, relative):
        return {**report, "reason": "source_changed_during_comparison"}
    current = _sections([unit.to_dict() for unit in units], {})
    affected = set()
    for kind, heading, paths in _changes(previous, current):
        report[kind] += 1
        affected.update(paths)
        if len(report["sections"]) >= _MAX_SECTIONS:
            report["truncated"] = True
            continue
        if len(heading) > _MAX_HEADING or len(paths) > _MAX_TARGETS:
            report["truncated"] = True
        report["sections"].append({
            "kind": kind, "heading": heading[:_MAX_HEADING], "targets": sorted(paths)[:_MAX_TARGETS],
        })
    report["affectedTargets"] = sorted(affected)[:_MAX_TARGETS]
    report["truncated"] |= len(affected) > _MAX_TARGETS
    return {**report, "status": "compared", "contentChanged": True}
