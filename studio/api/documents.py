"""Workspace document reading, link relations, draft previews, source board, and listing."""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
import uuid

from studio.api.intake import (
    _ALLOWED_EXTS,
    _IGNORED_DIRS,
    _SLUG_RE,
    _extraction_details,
    _preview_content,
    _relative_path,
    _server_attr,
)
from studio.core.extractors import (
    CONVERTIBLE_SOURCE_EXTS,
    TEXT_SOURCE_EXTS,
    companion_extracted_relpath,
    extraction_identity,
    parse_original_source_meta,
)
from studio.core.gates import file_digest, validate_source_path
from studio.core.retrieval import (
    DocumentInventory,
    _MD_LINK_RE,
    _WIKI_LINK_RE,
    _file_stamp,
    _read_regular_snapshot,
    is_outlook_path,
)
from studio.core.source_status import source_outcomes

if TYPE_CHECKING:
    from studio.api.server import StudioServerApp

_PREVIEW_CHARS = 24_000
_RAW_BOARD_CACHE_MAX = 4096
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _trust_stat_only_cache() -> bool:
    """Python 3.12+ Windows st_ctime_ns is creation time, so stat tuples alone cannot detect restored-mtime edits."""
    return os.name != "nt"
_RAW_MIME = {
    ".hwp": "application/x-hwp",
    ".hwpx": "application/hwp+zip",
    ".hml": "text/plain; charset=utf-8",
    ".hwpml": "text/plain; charset=utf-8",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".rtf": "application/rtf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    **dict.fromkeys(TEXT_SOURCE_EXTS, "text/plain; charset=utf-8"),
}


_SNIPPET_MAX_CHARS = 180
_SUGGESTED_LIMIT = 3
_SUGGESTED_SCAN_FILES = 48
_BACKLINK_CACHE_MAX = 512
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BACKLINK_CACHE: dict[tuple[str, str, tuple[int, int, int, int, int]], dict[str, Any]] = {}


def _clean_snippet(text: str, limit: int = _SNIPPET_MAX_CHARS) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _mask_fenced_code(text: str) -> str:
    """Replace fenced code block contents with spaces while preserving char offsets and line breaks."""
    out: list[str] = []
    closing: re.Pattern[str] | None = None
    for part in text.splitlines(keepends=True):
        stripped = part.rstrip("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        ending = part[len(stripped):]
        if closing is not None:
            out.append(" " * len(stripped) + ending)
            if closing.match(stripped.strip()):
                closing = None
            continue
        match = _FENCE_OPEN_RE.match(stripped)
        if match:
            marker = match.group(1)
            closing = re.compile(rf"^{re.escape(marker[0])}{{{len(marker)},}}\s*$")
            out.append(" " * len(stripped) + ending)
            continue
        out.append(part)
    return "".join(out)


def _read_safe_text(app: "StudioServerApp", rel_path: str, inventory: DocumentInventory) -> str:
    fpath = inventory.get(rel_path)
    if fpath is None or not app.retrieval._is_safe_regular_file(fpath):
        return ""
    try:
        before = fpath.lstat()
        raw = _read_regular_snapshot(fpath, before)
    except (OSError, ValueError):
        return ""
    return raw.decode("utf-8", errors="replace")


def _extract_backlink_context(
    app: "StudioServerApp", source_path: str, target_path: str, inventory: DocumentInventory,
) -> dict[str, Any]:
    fpath = inventory.get(source_path)
    cache_key: tuple[str, str, tuple[int, int, int, int, int]] | None = None
    if fpath is not None and _trust_stat_only_cache():
        try:
            cache_key = (str(fpath), target_path, _file_stamp(fpath.lstat()))
            cached = _BACKLINK_CACHE.get(cache_key)
            if cached is not None:
                return dict(cached)
        except OSError:
            cache_key = None
    text = _read_safe_text(app, source_path, inventory)
    if not text:
        return {"snippet": "", "offset": 0, "line": 0}
    masked = _mask_fenced_code(text)
    matches: list[tuple[int, str, bool]] = []
    if "](" in masked:
        for match in _MD_LINK_RE.finditer(masked):
            raw_target = match.group(1).strip()
            if raw_target and not raw_target.startswith(("http://", "https://", "mailto:")):
                matches.append((match.start(), raw_target, True))
    if "[[" in masked:
        for match in _WIKI_LINK_RE.finditer(masked):
            raw_target = match.group(1).strip()
            if raw_target:
                matches.append((match.start(), raw_target, False))
    matches.sort(key=lambda item: item[0])
    result = {"snippet": "", "offset": 0, "line": 0}
    for pos, raw_target, is_md in matches:
        resolved = app.retrieval._resolve_raw_link_targets(
            source_path,
            (raw_target,) if is_md else (),
            () if is_md else (raw_target,),
            inventory,
        )
        if target_path in resolved:
            line_start = 0
            line_no = 1
            for br in _LINE_BREAK.finditer(text, 0, pos):
                line_start = br.end()
                line_no += 1
            next_br = _LINE_BREAK.search(text, pos)
            line_end = next_br.start() if next_br is not None else len(text)
            snippet = _clean_snippet(text[line_start:line_end])
            offset = pos if (pos - line_start) > (_PREVIEW_CHARS // 2) else line_start
            result = {"snippet": snippet, "offset": offset, "line": line_no}
            break
    if cache_key is not None:
        if len(_BACKLINK_CACHE) >= _BACKLINK_CACHE_MAX:
            _BACKLINK_CACHE.pop(next(iter(_BACKLINK_CACHE)))
        _BACKLINK_CACHE[cache_key] = dict(result)
    return result


def _first_content_snippet(text: str) -> str:
    body = re.sub(r"^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)", "", text)
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "```", "~~~", "---", "***", "___")):
            continue
        return _clean_snippet(line)
    return ""


def _build_suggestion_query(title: str, text: str) -> str:
    parts: list[str] = []
    if title:
        parts.append(title)
    body = re.sub(r"^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)", "", text)
    for raw_line in body.splitlines():
        m = _HEADING_RE.match(raw_line.strip())
        if m:
            heading = m.group(1).strip()
            if heading and heading not in parts:
                parts.append(heading)
            if len(parts) >= 4:
                break
    return " ".join(parts)[:300].strip()


def _suggested_relations(
    app: "StudioServerApp",
    path: str,
    *,
    title: str,
    raw_sources: set[str],
    excluded: set[str],
    titles: dict[str, str],
    inventory: DocumentInventory,
    limit: int = _SUGGESTED_LIMIT,
) -> list[dict[str, str]]:
    if path.startswith(("raw/", "wiki/_meta/")):
        return []
    target_is_outlook = is_outlook_path(path)
    seen = set(excluded) | {path}
    results: list[dict[str, str]] = []

    def _admit(cand_path: str) -> bool:
        if not cand_path or cand_path in seen or cand_path not in inventory:
            return False
        if cand_path.startswith(("raw/", "wiki/_meta/")):
            return False
        if is_outlook_path(cand_path) != target_is_outlook:
            return False
        return True

    if app.mode == "wiki" and raw_sources:
        for cand_path in app.store.ingest_targets_for_sources(
            sorted(raw_sources), exclude_target=path, limit=limit * 2,
        ):
            if not _admit(cand_path):
                continue
            seen.add(cand_path)
            snippet = _first_content_snippet(_read_safe_text(app, cand_path, inventory))
            results.append({
                "path": cand_path,
                "title": titles.get(cand_path) or Path(cand_path).stem,
                "reason": "같은 원문 공유",
                "snippet": snippet,
            })
            if len(results) >= limit:
                return results

    source_text = _read_safe_text(app, path, inventory)
    query = _build_suggestion_query(title, source_text)
    if not query:
        return results
    search_res = app.retrieval.search(
        query,
        lexical_only=True,
        limit=limit + len(seen) + 4,
        scope="wiki",
        max_scan_files=_SUGGESTED_SCAN_FILES,
        inventory=inventory,
    )
    for cand in search_res.candidates:
        if not _admit(cand.path):
            continue
        seen.add(cand.path)
        results.append({
            "path": cand.path,
            "title": cand.title or titles.get(cand.path) or Path(cand.path).stem,
            "reason": "유사 주제",
            "snippet": _clean_snippet(cand.snippet),
        })
        if len(results) >= limit:
            break
    return results


def _document_relations(
    app: "StudioServerApp", path: str, inventory: DocumentInventory | None = None,
) -> dict[str, list[dict[str, Any]]]:
    graph = app.retrieval.build_knowledge_graph(inventory=inventory)
    titles = {node["id"]: node["title"] for node in graph["nodes"]}
    outgoing, incoming, raw = set(), set(), set()
    for edge in graph["edges"]:
        if edge["source"] == path:
            outgoing.add(edge["target"])
            if edge.get("bidirectional"):
                incoming.add(edge["target"])
        if edge["target"] == path:
            incoming.add(edge["source"])
            if edge.get("bidirectional"):
                outgoing.add(edge["source"])
    raw.update(p for p in outgoing | incoming if p.startswith("raw/"))
    if app.mode == "wiki":
        raw.update(app.store.ingest_sources_for_target(path))
    inv = app.retrieval._request_inventory(inventory) if (incoming or not path.startswith(("raw/", "wiki/_meta/"))) else None
    incoming_items = []
    for p in sorted(incoming)[:24]:
        ctx = _extract_backlink_context(app, p, path, inv) if inv is not None else {"snippet": "", "offset": 0, "line": 0}
        incoming_items.append({
            "path": p,
            "title": titles.get(p) or Path(p).stem,
            "snippet": ctx["snippet"],
            "offset": ctx["offset"],
            "line": ctx["line"],
        })
    suggested_items = (
        _suggested_relations(
            app,
            path,
            title=titles.get(path) or Path(path).stem,
            raw_sources=raw,
            excluded=outgoing | incoming | raw,
            titles=titles,
            inventory=inv,
        )
        if inv is not None
        else []
    )
    return {
        "outgoing": [{"path": p, "title": titles.get(p) or Path(p).stem} for p in sorted(outgoing)[:24]],
        "incoming": incoming_items,
        "rawSources": [{"path": p, "title": titles.get(p) or Path(p).stem} for p in sorted(raw)[:24]],
        "suggested": suggested_items,
    }


def _draft_candidates(root: Path, run_dir: Path, state: dict[str, Any]):
    manifest = state.get("draft_manifest") or {}
    if isinstance(manifest, dict) and manifest:
        yield from manifest.items()
        return
    # Merged filenames are hashes. Recover their actual target from unit mappings.
    known = {}
    for mapping in state.get("unit_mappings", []):
        target = mapping.get("targetPath")
        if target:
            digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
            known[f"merged/{digest}.md"] = target
            known[str(mapping.get("draftPath", ""))] = target
    for directory, dirs, names in os.walk(run_dir):
        dirs.sort(key=lambda d: (d != "merged", d))
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() not in {".md", ".markdown"}:
                continue
            relative = path.relative_to(run_dir).as_posix()
            draft = path.relative_to(root).as_posix()
            target = known.get(relative) or known.get(draft)
            if not target:
                # Mirrored target layouts can also be previewed without a manifest.
                target = relative.removeprefix("drafts/").removeprefix("merged/")
                if re.fullmatch(r"(?:u\d+_[0-9a-f]+|[0-9a-f]{12})\.md", target):
                    continue
            yield target, draft


def _draft_previews(root: Path, run: dict[str, Any]) -> list[dict[str, Any]]:
    run_id = _relative_path(run["id"])
    if len(run_id.parts) != 1:
        raise ValueError("Invalid run id")
    run_dir = root / "state" / "studio_ingest" / run_id
    if run_dir.resolve() != run_dir:
        return []
    drafts = []
    seen = set()
    for target, draft in _draft_candidates(root, run_dir, run["state"]):
        try:
            live = _relative_path(target)
            if target in seen:
                continue
            staged = Path(draft)
            if staged.is_absolute() or staged.parts[:1] == ("state",):
                staged = (root / staged).relative_to(run_dir)
            staged = _relative_path(staged.as_posix())
            proposed = _preview_content(root, run_dir.relative_to(root) / staged)
            try:
                current = _preview_content(root, live)
                exists = True
            except FileNotFoundError:
                current, exists = "", False
        except (OSError, TypeError, ValueError):
            continue
        diff = difflib.unified_diff(
            current.splitlines(),
            proposed.splitlines(),
            fromfile=f"current/{target}",
            tofile=f"draft/{target}",
            lineterm="",
            n=3,
        )
        drafts.append(
            {
                "targetPath": target,
                "exists": exists,
                "currentContent": current,
                "draftContent": proposed,
                "diffLines": list(islice(diff, 400)),
            }
        )
        seen.add(target)
        if len(drafts) == 40:
            break
    return drafts


def _workspace_document(root: Path, path: str) -> Path:
    rel = _relative_path(path)
    if len(rel.parts) < 2 or rel.parts[0] not in {"raw", "wiki"}:
        raise ValueError("Document must be under raw/ or wiki/")
    absolute, _ = validate_source_path(root, rel.as_posix())
    if absolute != root / rel:
        raise ValueError("Symlinked document path is forbidden")
    return absolute


def _original_file(root: Path, path: str, meta: dict[str, Any]) -> dict[str, Any]:
    original = _workspace_document(root, path)
    if not path.startswith("raw/"):
        raise ValueError("Original source must be under raw/")
    fmt = original.suffix.lower().lstrip(".")
    url = "/api/v2/files/raw?" + urlencode({"path": path})
    return {
        "path": path,
        "format": fmt,
        "pageCount": meta.get("page_count", meta.get("slide_count")),
        "pageMode": meta.get("page_mode", "unknown"),
        "originalSha256": meta.get("original_sha256"),
        "inlinePreview": fmt == "pdf",
        "viewUrl": url,
        "downloadUrl": url + "&download=1",
    }


def _focused_preview(text: str, focus: int) -> tuple[str, int, int]:
    """Match the citation index's Unicode offsets and one-based splitlines numbering."""
    focus = min(focus, len(text) - 1)  # A previously cited file may have shrunk.
    start = max(0, min(focus - _PREVIEW_CHARS // 2, len(text) - _PREVIEW_CHARS))
    if not start:
        return text[:_PREVIEW_CHARS], 0, 1
    # Prefer a complete first line, retaining the focus even in a very long line.
    boundary = _LINE_BREAK.search(text, start - 1, focus)
    if boundary:
        start = boundary.end()
    line = 1 + sum(1 for _ in _LINE_BREAK.finditer(text, 0, start))
    return text[start : start + _PREVIEW_CHARS], start, line


def _resolve_document_target(
    app: "StudioServerApp", path: str,
) -> tuple[bool, str, dict[str, Any] | None, bool]:
    """Resolve a requested document path to its readable Markdown/original target.

    Returns (is_direct_convertible, target_relpath, original_info, has_companion).
    """
    root = app.workspace_root
    direct = path.startswith("raw/") and Path(path).suffix.lower() in CONVERTIBLE_SOURCE_EXTS
    if direct:
        original = _original_file(root, path, {})
        companion = companion_extracted_relpath(path)
        if not (root / companion).exists():
            return True, path, original, False
        _workspace_document(root, companion)
        return True, companion, original, True
    return False, path, None, True


def _read_document(
    app: "StudioServerApp", path: str, *, focus_offset: int = 0, include_relations: bool = True,
) -> dict[str, Any]:
    root = app.workspace_root
    direct, read_path, original, has_companion = _resolve_document_target(app, path)
    if direct and not has_companion:
        assert original is not None
        title = Path(path).name
        content = f"# {title}\n\n[Open original document]({original['viewUrl']})\n"
        result = {
            "path": path,
            "title": title,
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "content": content,
            "totalChars": len(content),
            "truncated": False,
            "offset": 0,
            "firstLine": 1,
            "originalFile": original,
        }
        if include_relations:
            result["relations"] = _document_relations(app, path)
        return result
    inventory = app.retrieval.inventory() if include_relations else None
    receipt = app.retrieval.read_document(
        read_path,
        limit=_PREVIEW_CHARS,
        inventory=inventory,
        resolve_links=include_relations,
    )
    meta = parse_original_source_meta(receipt.excerpt)
    content, offset, first_line = receipt.excerpt, 0, 1
    if receipt.truncated and focus_offset > _PREVIEW_CHARS // 2:
        text, reason = app.retrieval.verified_receipt_text(receipt)
        if text is None:
            raise ValueError(f"Document changed while loading preview: {reason}")
        content, offset, first_line = _focused_preview(text, focus_offset)
    if meta and companion_extracted_relpath(meta["original_source"]) == read_path:
        try:
            original = _original_file(root, meta["original_source"], meta)
        except (OSError, ValueError):
            pass
    result = {
        "path": path if direct else receipt.path,
        "title": receipt.title,
        "sha256": receipt.sha256,
        "totalChars": receipt.total_chars,
        "truncated": receipt.truncated,
        "content": content,
        "offset": offset,
        "firstLine": first_line,
    }
    if include_relations:
        result["relations"] = _document_relations(app, receipt.path, inventory)
    result.update(_extraction_details(root, read_path, meta, ocr_id=app.active_ocr_provider().identity if meta else None))
    if original:
        result["originalFile"] = original
    return result


def _read_document_relations(app: "StudioServerApp", path: str) -> dict[str, Any]:
    root = app.workspace_root
    direct, target_path, _, _ = _resolve_document_target(app, path)
    if not direct:
        norm = str(path).replace("\\", "/").lstrip("/")
        if not app.retrieval._admitted_relatives_for_path(norm):
            raise ValueError(f"Document is outside allowed {app.mode} surface: {path}")
        if not app.retrieval._is_safe_regular_file(root / norm):
            raise FileNotFoundError(f"Document not found or unsafe: {path}")
        target_path = norm
    return {"path": path if direct else target_path, "relations": _document_relations(app, target_path)}


def _open_native_file(abs_path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(abs_path))
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen(
            [command, str(abs_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _read_raw_meta_and_digest(fpath: Path) -> tuple[dict[str, Any] | None, str]:
    """Read a raw source file once to compute its SHA-256 and parse leading extraction metadata."""
    hasher = hashlib.sha256()
    head_parts: list[bytes] = []
    head_len = 0
    with fpath.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            if head_len < 24000:
                take = chunk[: 24000 - head_len]
                head_parts.append(take)
                head_len += len(take)
    head_text = b"".join(head_parts).decode("utf-8", errors="replace")
    return parse_original_source_meta(head_text), f"sha256:{hasher.hexdigest()}"


def _extraction_cache_key(
    root: Path, relative: str, *, ocr_id: str | None = None,
) -> tuple[tuple[int, int, int, int, int] | None, str] | None:
    """Stat + extractor-version key for a companion pair; None for plain raw files."""
    suffix = ".extracted.md"
    if not relative.lower().endswith(suffix):
        return None
    original = relative[: -len(suffix)]
    ext = Path(original).suffix.lower()
    if ext not in CONVERTIBLE_SOURCE_EXTS:
        return None
    parts = Path(relative).parts
    if not parts or parts[0] != "raw" or ".." in parts or "\\" in relative:
        return None
    cur = root
    for part in parts:
        cur /= part
        if cur.is_symlink():
            return None
    source = root / original
    orig_stat: tuple[int, int, int, int, int] | None = None
    try:
        if not source.is_symlink():
            info = source.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                orig_stat = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        orig_stat = None
    return orig_stat, extraction_identity(ext, ocr_id=ocr_id)


def _copy_details(details: dict[str, Any]) -> dict[str, Any]:
    copied = dict(details)
    if "extractionWarnings" in copied and isinstance(copied["extractionWarnings"], list):
        copied["extractionWarnings"] = list(copied["extractionWarnings"])
    if "extractionIssues" in copied and isinstance(copied["extractionIssues"], list):
        copied["extractionIssues"] = list(copied["extractionIssues"])
    return copied


def _build_raw_source_board(app: "StudioServerApp") -> dict[str, Any]:
    """Scan raw/ sources and correlate live SHA-256 with stored wiki_ingest runs."""
    if app.mode != "wiki":
        return {
            "sources": [],
            "summary": {"total": 0, "certified": 0, "needsAttention": 0, "progressPct": 0},
        }
    raw_dir = app.workspace_root / "raw"
    if not raw_dir.is_dir() or raw_dir.is_symlink():
        return {
            "sources": [],
            "summary": {"total": 0, "certified": 0, "needsAttention": 0, "progressPct": 0},
        }

    ocr_id = app.active_ocr_provider().identity
    outcomes_fn = _server_attr("source_outcomes", source_outcomes)
    read_meta_fn = _server_attr("_read_raw_meta_and_digest", _read_raw_meta_and_digest)
    outcomes = outcomes_fn(app.workspace_root, app.store)
    # Python 3.12+ Windows st_ctime_ns is creation time, not POSIX ctime; bypass stat-only hits on Windows.
    trust_stat_only = _trust_stat_only_cache()
    if trust_stat_only:
        with app._raw_board_cache_lock:
            cache_snapshot = dict(app._raw_board_cache)
    else:
        cache_snapshot = {}
    new_cache_entries: dict[
        str,
        tuple[
            tuple[int, int, int, int, int],
            tuple[tuple[int, int, int, int, int] | None, str] | None,
            dict[str, Any] | None,
            str,
            dict[str, Any],
        ],
    ] = {}
    seen_rels: set[str] = set()
    items: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(raw_dir, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink())
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = cur / fname
            if fpath.is_symlink() or fpath.suffix.lower() not in _ALLOWED_EXTS:
                continue
            rel = fpath.relative_to(app.workspace_root).as_posix()
            try:
                info = fpath.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    continue
                stat_key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                extra_key = _extraction_cache_key(app.workspace_root, rel, ocr_id=ocr_id) if trust_stat_only else None
                cached = cache_snapshot.get(rel) if trust_stat_only else None
                if cached is not None and cached[0] == stat_key:
                    _, cached_extra_key, cached_meta, live_sha, cached_details = cached
                    meta = dict(cached_meta) if cached_meta is not None else None
                    if cached_extra_key == extra_key:
                        details = _copy_details(cached_details)
                    else:
                        details = _extraction_details(app.workspace_root, rel, meta, ocr_id=ocr_id)
                        new_cache_entries[rel] = (
                            stat_key,
                            extra_key,
                            dict(meta) if meta is not None else None,
                            live_sha,
                            _copy_details(details),
                        )
                else:
                    meta, live_sha = read_meta_fn(fpath)
                    details = _extraction_details(app.workspace_root, rel, meta, ocr_id=ocr_id)
                    if trust_stat_only:
                        new_cache_entries[rel] = (
                            stat_key,
                            extra_key,
                            dict(meta) if meta is not None else None,
                            live_sha,
                            _copy_details(details),
                        )
                size = info.st_size
                seen_rels.add(rel)
            except OSError:
                continue

            outcome = outcomes.get(rel)
            board_status = outcome.status(live_sha) if outcome else "new"
            if details.get("extractionIssues"):
                board_status = "needs_review"
            receipt = outcome.receipt if outcome else {}
            original_info = {}
            if meta and companion_extracted_relpath(meta["original_source"]) == rel:
                try:
                    source = _original_file(app.workspace_root, meta["original_source"], meta)
                    original_info = {"sourceFormat": source["format"], "originalPath": source["path"]}
                except (OSError, ValueError):
                    pass
            items.append(
                {
                    **original_info,
                    **details,
                    "path": rel,
                    "size": size,
                    "sha256": live_sha,
                    "status": board_status,
                    "lastRunId": outcome.run_id if outcome else None,
                    "totalUnits": receipt.get("totalUnits", 0),
                    "projectedUnits": receipt.get("projectedUnits", 0),
                    "omittedUnits": receipt.get("omittedUnits", 0),
                }
            )

    with app._raw_board_cache_lock:
        if trust_stat_only:
            if new_cache_entries:
                for key, entry in new_cache_entries.items():
                    app._raw_board_cache.pop(key, None)
                    app._raw_board_cache[key] = entry
            stale_rels = [key for key in app._raw_board_cache if key not in seen_rels]
            for key in stale_rels:
                app._raw_board_cache.pop(key, None)
            while len(app._raw_board_cache) > _RAW_BOARD_CACHE_MAX:
                app._raw_board_cache.pop(next(iter(app._raw_board_cache)))
        else:
            app._raw_board_cache.clear()

    total = len(items)
    certified_count = sum(1 for item in items if item["status"] == "certified")
    needs_attention = total - certified_count
    progress_pct = int(round((certified_count * 100) / total)) if total > 0 else 0
    return {
        "sources": items,
        "summary": {
            "total": total,
            "certified": certified_count,
            "needsAttention": needs_attention,
            "progressPct": progress_pct,
        },
    }


def _promote_conversation_to_raw(
    app: "StudioServerApp", conv: dict[str, Any], *, title_override: str = "",
    message_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Export all or selected conversation messages atomically for later ingest."""
    messages = conv.get("messages") or []
    total_count = len(messages)
    title_default = str(conv.get("title") or "대화 노트")
    suffix = ""
    if message_ids is not None:
        if not isinstance(message_ids, list) or not message_ids or not all(
            isinstance(message_id, str) for message_id in message_ids
        ):
            raise ValueError("messageIds must be a non-empty list of strings")
        selected_ids = set(message_ids)
        messages = [msg for msg in messages if msg.get("id") in selected_ids]
        ordered_ids = [msg["id"] for msg in messages]
        if selected_ids.difference(ordered_ids):
            raise ValueError("messageIds must belong to the conversation")
        selection = json.dumps(ordered_ids, separators=(",", ":")).encode("utf-8")
        suffix = "-" + hashlib.sha256(selection).hexdigest()[:12]
        if not title_override:
            first_user = next((msg for msg in messages if msg.get("role") == "user"), messages[0])
            for msg in (first_user, messages[0]):
                first_line = str(msg.get("content") or "").strip().splitlines()
                if first_line:
                    title_default = first_line[0].strip()
                    break
    elif not messages:
        raise ValueError("Conversation has no messages to promote")

    raw_dir = app.workspace_root / "raw"
    notes_dir = raw_dir / "chat-notes"
    for check in (raw_dir, notes_dir):
        if check.is_symlink():
            raise ValueError("Target raw/ directory must not be a symlink")
    notes_dir.mkdir(parents=True, exist_ok=True)

    title = (title_override or title_default).strip()[:120]
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:48] or "chat-note"
    short_id = str(conv.get("id") or uuid.uuid4().hex[:8]).replace("conv_", "")[:8]
    date_str = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")
    target = notes_dir / f"{date_str}-{slug}-{short_id}{suffix}.md"
    if target.is_symlink():
        raise ValueError("Target raw file must not be a symlink")
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(raw_dir.resolve()):
        raise ValueError("Target path escapes raw/ directory")

    lines = [
        f"# {title}",
        "",
        f"- 출처 대화: `{conv.get('id')}`",
        f"- 저장 시각 (UTC): {dt.datetime.now(dt.UTC).isoformat()}",
    ]
    partial = len(messages) < total_count
    if partial:
        lines.append(f"- 포함 범위: 선택된 {len(messages)}개 메시지 (전체 {total_count}개 중)")
    lines.append("")
    for msg in messages:
        role_label = "질문" if msg.get("role") == "user" else "답변"
        lines.append(f"## {role_label}")
        lines.append("")
        lines.append(str(msg.get("content") or "").strip())
        lines.append("")
        receipts = msg.get("receipts") or []
        if receipts:
            lines.append("### 검증된 인용")
            for r in receipts:
                lines.append(f"- `{r.get('path')}` (`{str(r.get('sha256') or '')[:12]}`)")
            lines.append("")

    content = "\n".join(lines).strip() + "\n"
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    rel = target.relative_to(app.workspace_root).as_posix()
    result = {
        "path": rel,
        "sha256": file_digest(target),
        "bytes": len(content.encode("utf-8")),
        "conversationId": conv.get("id"),
    }
    if message_ids is not None:
        result.update(selectedMessageCount=len(messages), totalMessageCount=total_count, partial=partial)
    return result


def _list_workspace_files(
    workspace_root: Path, *, mode: str, offset: int = 0, limit: int = 500, query: str = "",
) -> dict[str, Any]:
    """Filter the entire visible inventory while keeping only a single page in memory."""
    import unicodedata

    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("offset must be non-negative and limit must be between 1 and 500")
    needle = unicodedata.normalize("NFC", query.strip()).casefold()
    root = Path(workspace_root).resolve()
    files: list[dict[str, Any]] = []
    group_totals: dict[str, int] = {}
    total = matched = 0
    if mode == "wiki":
        # In wiki workspaces, expose only the canonical wiki/ and raw/ trees
        # rather than cluttering the explorer with host repository/project docs.
        walk_roots = [
            candidate
            for name in ("wiki", "raw")
            if (candidate := root / name).is_dir() and not candidate.is_symlink()
        ]
    else:
        walk_roots = [root]

    for walk_root in walk_roots:
        for dirpath, dirnames, filenames in os.walk(walk_root, followlinks=False):
            cur_dir = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".") and not (cur_dir / d).is_symlink()
            )
            rel_dir = cur_dir.relative_to(root).as_posix() if cur_dir != root else ""
            is_outlook_dir = rel_dir == "raw/outlook" or rel_dir.startswith("raw/outlook/")
            for fname in sorted(filenames, reverse=is_outlook_dir):
                if fname.startswith("."):
                    continue
                fpath = cur_dir / fname
                if fpath.suffix.lower() not in _ALLOWED_EXTS:
                    continue
                try:
                    info = fpath.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                total += 1
                rel = fpath.relative_to(root).as_posix()
                if needle and needle not in unicodedata.normalize("NFC", rel).casefold():
                    continue
                matched += 1
                top = rel.split("/", 1)[0] if "/" in rel else "root"
                if mode == "wiki":
                    group = top if top in {"wiki", "raw"} else "other"
                else:
                    group = top if top in {"docs", "wiki"} else "project"
                group_totals[group] = group_totals.get(group, 0) + 1
                if matched <= offset or len(files) >= limit:
                    continue
                files.append({"path": rel, "group": group, "size": info.st_size})
    return {
        "files": files,
        "total": total,
        "matched": matched,
        "groupTotals": group_totals,
        "offset": offset,
        "limit": limit,
        "nextOffset": offset + limit if offset + limit < matched else None,
    }
