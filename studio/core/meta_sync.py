"""Deterministic, idempotent wiki/_meta/ synchronization for Studio v2 WikiIngestGraph."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable
import uuid

_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _ensure_safe_meta_path(workspace_root: Path, rel_posix: str) -> Path:
    root = Path(workspace_root).resolve()
    wiki_dir = root / "wiki"
    meta_dir = wiki_dir / "_meta"
    for candidate in (wiki_dir, meta_dir):
        if candidate.is_symlink():
            raise ValueError(f"Symlinked wiki meta directory is forbidden: {candidate}")
    target = root / rel_posix
    cur = root
    for part in PurePosixPath(rel_posix).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlinked wiki meta path is forbidden: {cur}")
    resolved_parent = target.parent.resolve()
    meta_root = meta_dir.resolve()
    if not (resolved_parent == meta_root or resolved_parent.is_relative_to(meta_root)):
        raise ValueError(f"Meta target escapes wiki/_meta/: {rel_posix}")
    return target


def _extract_title(workspace_root: Path, target_rel: str) -> str:
    abs_path = Path(workspace_root) / target_rel
    if abs_path.is_file():
        try:
            text = abs_path.read_text(encoding="utf-8")
            m = _H1_RE.search(text)
            if m:
                return m.group(1).strip()
        except OSError:
            pass
    return PurePosixPath(target_rel).stem


def _relative_from_meta(target_rel: str) -> str:
    """Convert 'wiki/concepts/foo.md' -> '../concepts/foo.md' for links inside wiki/_meta/."""
    rel = PurePosixPath(target_rel)
    parts = rel.parts
    if len(parts) >= 2 and parts[0] == "wiki":
        sub = "/".join(parts[1:])
        return f"../{sub}"
    return target_rel


def _relative_from_reports(target_rel: str) -> str:
    """Convert 'wiki/concepts/foo.md' -> '../../concepts/foo.md' for links inside wiki/_meta/ingest_reports/."""
    rel = PurePosixPath(target_rel)
    parts = rel.parts
    if len(parts) >= 2 and parts[0] == "wiki":
        sub = "/".join(parts[1:])
        return f"../../{sub}"
    return target_rel


def sync_wiki_meta(
    workspace_root: Path,
    *,
    run_id: str,
    source_paths: list[str],
    written_targets: list[str],
    coverage_receipts: list[dict[str, Any]],
    corpus_fingerprint: str,
    autonomous: bool = False,
    repair_attempts: int = 0,
    skipped_sources: list[str] | None = None,
    quarantined_targets: list[dict[str, Any]] | None = None,
    diff_summary: list[dict[str, Any]] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
    write_text: Callable[[Path, str], None] = _atomic_write_text,
) -> list[str]:
    """Deterministically sync wiki/_meta/index.md, log.md, and ingest_reports/<run_id>.md.

    Returns the list of workspace-relative POSIX paths created or updated.
    """
    root = Path(workspace_root).resolve()
    content_targets = [
        t for t in sorted(set(written_targets))
        if t.startswith("wiki/") and not t.startswith("wiki/_meta/")
    ]
    skipped = list(skipped_sources or [])
    quarantined = list(quarantined_targets or [])
    diffs = list(diff_summary or [])
    conflict_list = list(conflicts or [])
    updated_paths: list[str] = []
    today = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")
    now_iso = dt.datetime.now(dt.UTC).isoformat()

    # 1. Sync wiki/_meta/index.md (idempotent append for unindexed targets)
    index_rel = "wiki/_meta/index.md"
    index_abs = _ensure_safe_meta_path(root, index_rel)
    if index_abs.is_file():
        index_text = index_abs.read_text(encoding="utf-8")
    else:
        index_text = f"---\ntitle: Wiki Index\ntype: meta\nstatus: active\nupdated: {today}\n---\n\n# Wiki Index\n"

    missing_entries: list[str] = []
    for target in content_targets:
        rel_link = _relative_from_meta(target)
        if rel_link in index_text or target in index_text:
            continue
        title = _extract_title(root, target)
        missing_entries.append(f"- [{title}]({rel_link})")

    if missing_entries or not index_abs.is_file():
        new_index = re.sub(r"^updated:\s*\S+", f"updated: {today}", index_text, count=1, flags=re.MULTILINE)
        if missing_entries:
            block = "\n".join(missing_entries)
            if "## Pages" in new_index:
                new_index = new_index.rstrip() + "\n" + block + "\n"
            else:
                new_index = new_index.rstrip() + "\n\n## Pages\n\n" + block + "\n"
        else:
            new_index = new_index.rstrip() + "\n"
        write_text(index_abs, new_index)
        updated_paths.append(index_rel)

    # 2. Sync wiki/_meta/log.md (prepend dated entry)
    log_rel = "wiki/_meta/log.md"
    log_abs = _ensure_safe_meta_path(root, log_rel)
    if log_abs.is_file():
        log_text = log_abs.read_text(encoding="utf-8")
    else:
        log_text = f"---\ntitle: Maintenance Log\ntype: meta\nstatus: active\nupdated: {today}\n---\n\n# Maintenance Log\n"

    if run_id not in log_text:
        new_log = re.sub(r"^updated:\s*\S+", f"updated: {today}", log_text, count=1, flags=re.MULTILINE)
        target_links = ", ".join(
            f"[{_extract_title(root, t)}]({_relative_from_meta(t)})" for t in content_targets
        ) or "(no content targets)"
        src_summary = ", ".join(f"`{s}`" for s in sorted(set(source_paths))) or "(none)"
        entry = f"- {today} (`{run_id}`): Ingested {src_summary} -> {target_links}."
        h1_match = _H1_RE.search(new_log)
        if h1_match:
            insert_pos = h1_match.end()
            new_log = new_log[:insert_pos] + f"\n\n{entry}" + new_log[insert_pos:]
        else:
            new_log = new_log.rstrip() + f"\n\n{entry}\n"
        if not new_log.endswith("\n"):
            new_log += "\n"
        write_text(log_abs, new_log)
        updated_paths.append(log_rel)

    # 3. Write wiki/_meta/ingest_reports/<run_id>.md coverage receipt
    safe_run_id = re.sub(r"[^a-zA-Z0-9._-]+", "_", run_id).strip("_") or "run"
    report_rel = f"wiki/_meta/ingest_reports/{safe_run_id}.md"
    report_abs = _ensure_safe_meta_path(root, report_rel)
    lines = [
        "---",
        f"title: Ingest Coverage Receipt ({safe_run_id})",
        "type: meta",
        "status: partial" if quarantined else "status: verified",
        "verification_scope: studio_v2",
        f"run_id: {safe_run_id}",
        f"updated: {today}",
        "---",
        "",
        f"# Ingest Coverage Receipt: `{safe_run_id}`",
        "",
        f"- Studio v2 structural checks (UTC): `{now_iso}`",
        "- Full loop batch certification requires a separate llm-wiki-loop run.",
        f"- Execution Mode: `{'autonomous' if autonomous else 'standard'}`",
        f"- Auto-Repair Attempts: `{repair_attempts}`",
        f"- Auto-Merged Conflicts: `{len(conflict_list)}`",
        f"- Quarantined Targets: `{len(quarantined)}`",
        f"- Skipped Incremental Sources: `{len(skipped)}`",
        f"- Reused Units: `{sum(r.get('reusedUnits', 0) for r in coverage_receipts)}`",
        f"- Corpus Fingerprint: `{corpus_fingerprint}`",
        "",
        "## Source Coverage",
        "",
        "| Source | SHA-256 | Mode | Total | Projected | Omitted | Deferred |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for r in coverage_receipts:
        lines.append(
            f"| `{r.get('rawPath', '')}` | `{str(r.get('rawSha256', ''))[:19]}` | "
            f"{r.get('coverageMode', 'full')} | {r.get('totalUnits', 0)} | "
            f"{r.get('projectedUnits', 0)} | {r.get('omittedUnits', 0)} | {r.get('deferredUnits', 0)} |"
        )
    lines.extend(["", "## Written Wiki Targets", ""])
    if content_targets:
        diff_by_target = {str(d.get("targetPath") or ""): d for d in diffs}
        for t in content_targets:
            d = diff_by_target.get(t)
            if d:
                action = d.get("action", "updated")
                added = int(d.get("addedLines", 0))
                removed = int(d.get("removedLines", 0))
                lines.append(
                    f"- [{_extract_title(root, t)}]({_relative_from_reports(t)}) (`{t}`, {action}, `+{added}/-{removed}`)"
                )
            else:
                lines.append(f"- [{_extract_title(root, t)}]({_relative_from_reports(t)}) (`{t}`)")
    else:
        lines.append("- (none)")
    if skipped:
        lines.extend(["", "## Skipped Unchanged Sources (Incremental)", ""])
        for s in skipped:
            lines.append(f"- `{s}`")
    if quarantined:
        lines.extend(["", "## Quarantined Targets", ""])
        for q in quarantined:
            q_target = q.get("targetPath", "")
            q_errors = "; ".join(str(e) for e in (q.get("errors") or []))
            lines.append(f"- `{q_target}`: {q_errors}")
    lines.append("")
    write_text(report_abs, "\n".join(lines))
    updated_paths.append(report_rel)

    return updated_paths
