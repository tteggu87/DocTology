"""Reuse only live, previously checked wiki projections of unchanged source units."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
import hashlib

from studio.core.gates import canonical_digest, validate_source_path
from studio.core.retrieval import is_outlook_path
from studio.core.source_status import complete_receipt
from studio.core.store import StudioStore
from studio.core.units import SourceUnit


def manifest_units(root: Path, units: list[SourceUnit]) -> list[dict]:
    """Persist context hashes alongside exact unit hashes, never duplicate table or list text."""
    data = None
    result = []
    for unit in units:
        if unit.context_ranges and data is None:
            path, _ = validate_source_path(root, unit.source_path)
            data = path.read_bytes()
            if "sha256:" + hashlib.sha256(data).hexdigest() != unit.source_sha256:
                raise ValueError("Source changed during context capture")
        context = [hashlib.sha256(data[a:b]).hexdigest() for a, b in unit.context_ranges]
        result.append({**unit.to_dict(), "contextSha256": canonical_digest(context)})
    return result


def _key(unit: dict) -> tuple:
    return unit["sourcePath"], unit["headingPath"], unit["contentSha256"], unit.get("contextSha256")


def reusable_units(root: Path, store: StudioStore, planned: list[dict]) -> tuple[list[dict], list[str]]:
    """Never infer reuse from a path, a heading, or an obsolete success alone."""
    current = defaultdict(list)
    for unit in planned:
        current[unit["sourcePath"]].append(unit)
    reusable = []
    blocked = set()
    warnings = []
    for run in store.latest_ingest_runs(list(current)):
        if run["status"] != "certified":
            continue
        state = run["state"]
        if state.get("workspace_root") != str(root):
            continue
        receipts = {r["rawPath"]: r for r in state.get("coverage_receipts", [])}
        quarantined = {uid for q in state.get("quarantined_targets", []) for uid in q["unitIds"]}
        by_source = defaultdict(list)
        mappings = defaultdict(list)
        for unit in state.get("planned_units", []):
            by_source[unit["sourcePath"]].append(unit)
        for mapping in state.get("unit_mappings", []):
            mappings[mapping["sourcePath"]].append(mapping)
        for path in run["paths"]:
            previous = by_source[path]
            receipt = receipts.get(path, {})
            source_hash = state["source_hashes"][path]
            if (not previous or not isinstance(receipt.get("targetHashes"), dict)
                    or [u["unitId"] for u in previous] != receipt.get("unitIds")
                    or any(u["sourceSha256"] != source_hash for u in previous)
                    or not complete_receipt(root, source_hash, receipt, mappings[path], quarantined)):
                continue
            fresh = current[path]
            removed = Counter(u["headingPath"] for u in previous) - Counter(u["headingPath"] for u in fresh)
            if removed:
                warnings.append(f"removed_sections: {path} — 원문에서 사라진 단위 {removed.total()}개. "
                                "기존 위키 내용은 유지됩니다. 변경 영향을 확인하세요.")
            old_keys = Counter(map(_key, previous))
            new_keys = Counter(map(_key, fresh))
            by_key = {_key(u): u for u in fresh}
            links = {m["unitId"]: m for m in mappings[path]}
            for old in previous:
                mapping = links[old["unitId"]]
                if mapping["status"] != "projected":
                    continue
                target = mapping["targetPath"]
                if is_outlook_path(path) != is_outlook_path(target):
                    blocked.add(target)
                    continue
                key = _key(old)
                if not key[-1] or old_keys[key] != 1 or new_keys[key] != 1:
                    # Never reuse only part of a page touched by changed sections.
                    blocked.add(target)
                    continue
                reusable.append({
                    "sourcePath": path, "unitId": by_key[key]["unitId"], "status": "projected",
                    "targetPath": target, "draftPath": "", "reason": "",
                    "reusedFromRunId": run["id"], "reusedTargetSha256": receipt["targetHashes"][target],
                })
    return [m for m in reusable if m["targetPath"] not in blocked], warnings
