"""Deterministic UTF-8 byte-range Markdown unit splitter for WikiIngestGraph."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import re
from typing import Any

_HEADING_RE = re.compile(rb"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*\r?\n?$")
_FENCE_RE = re.compile(rb"^[ \t]{0,3}(`{3,}|~{3,})")


@dataclass(frozen=True, slots=True)
class SourceUnit:
    """Pointer-only unit descriptor bound to a raw source SHA-256 and UTF-8 byte range."""

    unit_id: str
    source_path: str
    source_sha256: str
    heading_path: str
    start_byte: int
    end_byte: int
    content_sha256: str
    context_ranges: tuple[tuple[int, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "unitId": self.unit_id,
            "sourcePath": self.source_path,
            "sourceSha256": self.source_sha256,
            "headingPath": self.heading_path,
            "startByte": self.start_byte,
            "endByte": self.end_byte,
            "contentSha256": self.content_sha256,
            "contextRanges": [list(pair) for pair in self.context_ranges],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceUnit":
        return cls(
            unit_id=str(data["unitId"]),
            source_path=str(data["sourcePath"]),
            source_sha256=str(data["sourceSha256"]),
            heading_path=str(data.get("headingPath") or ""),
            start_byte=int(data["startByte"]),
            end_byte=int(data["endByte"]),
            content_sha256=str(data["contentSha256"]),
            context_ranges=tuple((int(a), int(b)) for a, b in data.get("contextRanges", ())),
        )


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _resolve_source_file(workspace_root: Path, source_path: str) -> tuple[Path, str]:
    root = Path(workspace_root).resolve()
    rel = Path(source_path)
    if rel.is_absolute():
        candidate = rel
    else:
        candidate = root / rel
    # Reject symlinks anywhere along the relative path inside the workspace
    cur = root
    try:
        rel_parts = candidate.relative_to(root).parts
    except ValueError:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Source path escapes workspace root: {source_path}")
        rel_parts = resolved.relative_to(root).parts
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlinked source path is not allowed: {source_path}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Source path escapes workspace root: {source_path}")
    if not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: {source_path}")
    return resolved, resolved.relative_to(root).as_posix()


def _split_utf8_safe(data: bytes, start: int, end: int, max_bytes: int) -> list[tuple[int, int]]:
    """Split [start, end) into <= max_bytes slices without breaking UTF-8 codepoints."""
    if end - start <= max_bytes:
        return [(start, end)]

    # 1. Try paragraph boundaries (\n\n or \r\n\r\n)
    segment = data[start:end]
    para_breaks: list[int] = []
    idx = 0
    while idx < len(segment):
        nl2 = segment.find(b"\n\n", idx)
        crlf2 = segment.find(b"\r\n\r\n", idx)
        candidates = [p for p in (nl2, crlf2) if p != -1]
        if not candidates:
            break
        pos = min(candidates)
        step = 4 if pos == crlf2 else 2
        para_breaks.append(start + pos + step)
        idx = pos + step

    if para_breaks:
        ranges: list[tuple[int, int]] = []
        chunk_start = start
        last_good = start
        for brk in para_breaks + [end]:
            if brk - chunk_start <= max_bytes:
                last_good = brk
                continue
            if last_good > chunk_start:
                ranges.append((chunk_start, last_good))
                chunk_start = last_good
                if brk - chunk_start <= max_bytes:
                    last_good = brk
                    continue
            # Single paragraph exceeds max_bytes; split it further
            ranges.extend(_split_by_lines_or_codepoints(data, chunk_start, brk, max_bytes))
            chunk_start = brk
            last_good = brk
        if chunk_start < end:
            ranges.append((chunk_start, end))
        return ranges

    return _split_by_lines_or_codepoints(data, start, end, max_bytes)


def _split_by_lines_or_codepoints(data: bytes, start: int, end: int, max_bytes: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    pos = start
    while pos < end:
        limit = min(pos + max_bytes, end)
        if limit == end:
            ranges.append((pos, end))
            break
        # Prefer splitting at a newline within the window
        nl = data.rfind(b"\n", pos, limit)
        if nl != -1 and nl >= pos:
            cut = nl + 1
        else:
            # Step back while landing on a UTF-8 continuation byte (0b10xxxxxx)
            cut = limit
            while cut > pos and (data[cut] & 0xC0) == 0x80:
                cut -= 1
            if cut == pos:
                # Single character larger than max_bytes (only if max_bytes < 4)
                cut = pos + 1
                while cut < end and (data[cut] & 0xC0) == 0x80:
                    cut += 1
        ranges.append((pos, cut))
        pos = cut
    return ranges


# Korean administrative outlines conventionally progress 1. → 가. → 1) → 가) → (1) → (가).
_OUTLINE = re.compile(
    r"^\s*(?:([0-9]{1,3}\.)|([가나다라마바사아자차카타파하]\.)|([0-9]{1,3}\))|"
    r"([가나다라마바사아자차카타파하]\))|(\([0-9]{1,3}\))|(\([가나다라마바사아자차카타파하]\)))\s+\S"
)
_TABLE_RULE = re.compile(rb"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*")
_CAPTION = re.compile(r"^(?:[<【\[(]?\s*(?:표\s*\d|표 병합 범위|단위\s*[:：]|Table\s+\d)|\*\*단위)", re.I)


def _context_ranges(lines: list[bytes], starts: list[int]) -> dict[int, tuple[tuple[int, int], ...]]:
    """Point to preceding context. Never duplicate source rows in coverage or checkpoint text."""
    pending = iter(starts)
    boundary = next(pending, None)
    contexts = {}
    parents: dict[int, tuple[int, int]] = {}
    table: tuple[tuple[int, int], ...] = ()
    caption = None
    fence = b""
    pos = 0
    for i, line in enumerate(lines):
        if boundary is None:
            break
        end = pos + len(line)
        marker = _FENCE_RE.match(line)
        if marker:
            if not fence:
                fence = marker[1]
                table, caption = (), None
            elif marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = b""
        elif not fence:
            if _HEADING_RE.match(line):
                parents.clear()
                table, caption = (), None
            elif b"|" in line and i + 1 < len(lines) and _TABLE_RULE.fullmatch(lines[i + 1]):
                table = ((caption,) if caption else ()) + ((pos, end),)
                caption = None
            elif not (table and b"|" in line):
                table = ()
                text = line[:512].decode("utf-8", errors="ignore").strip()
                item = _OUTLINE.match(text)
                if item and not re.match(r"^\d{1,2}\.\s*\d{1,2}\.", text):
                    depth = item.lastindex
                    parents = {level: ptr for level, ptr in parents.items() if level < depth}
                    parents[depth] = (pos, end)
                if text:
                    caption = (pos, end) if _CAPTION.match(text) else None
        while boundary is not None and boundary < end:
            refs = tuple((a, b) for a, b in (*parents.values(), *table) if b <= boundary)
            if refs:
                contexts[boundary] = refs
            boundary = next(pending, None)
        pos = end
    return contexts


def _headings(lines: list[bytes]) -> Iterator[tuple[int, int, str]]:
    """Yield byte offset, level and title for ATX headings outside fenced code."""
    offset = 0
    fence = b""
    for line in lines:
        if marker := _FENCE_RE.match(line):
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = b""
        elif not fence and (heading := _HEADING_RE.match(line)):
            yield offset, len(heading[1]), heading[2].decode("utf-8", errors="replace").strip()
        offset += len(line)


def extract_document_outline(
    workspace_root: Path, source_path: str, max_headings: int = 30, max_chars: int = 1500,
    *, expected_sha256: str | None = None,
) -> list[str]:
    """Collect prompt-only titles, counting the newlines between titles in the budget."""
    resolved, _ = _resolve_source_file(workspace_root, source_path)
    data = resolved.read_bytes()
    if expected_sha256 is not None and _sha256_bytes(data) != expected_sha256:
        raise ValueError(f"Stale source detected for {source_path} during outline extraction")
    titles = []
    for _, _, title in _headings(data.splitlines(keepends=True)):
        if len(titles) >= max_headings or max_chars <= 0:
            break
        titles.append(title[:max_chars])
        max_chars -= len(titles[-1]) + 1
    return titles


def _sections(lines: list[bytes], size: int) -> Iterator[tuple[str, int, int]]:
    stack: list[tuple[int, str]] = []
    start, path = 0, "(root)"
    for offset, level, title in _headings(lines):
        if offset > start:
            yield path, start, offset
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        start, path = offset, " > ".join(item[1] for item in stack)
    yield path, start, size


def _packed_ranges(data: bytes, lines: list[bytes], limit: int) -> Iterator[tuple[str, int, int]]:
    if len(data) <= limit:
        title = next((title for _, _, title in _headings(lines)), "(root)")
        yield title, 0, len(data)
        return

    pending = None
    for path, start, end in _sections(lines, len(data)):
        if pending:
            label, first, last = pending
            if end - first <= limit:
                pending = label, first, end
                continue
            yield label, first, last
            pending = None
        if end - start <= limit:
            pending = path, start, end
        else:
            # Keep the part series intact for impact comparison and structural context.
            parts = _split_utf8_safe(data, start, end, limit)
            for index, (left, right) in enumerate(parts, 1):
                yield f"{path} (part {index}/{len(parts)})", left, right
    if pending:
        yield pending


def split_source_units(
    workspace_root: Path,
    source_path: str,
    *,
    max_unit_bytes: int = 65536,
) -> list[SourceUnit]:
    """Deterministically split a Markdown/text source into UTF-8 byte-range units."""
    if max_unit_bytes < 64:
        raise ValueError("max_unit_bytes must be at least 64")

    resolved, rel_posix = _resolve_source_file(workspace_root, source_path)
    data = resolved.read_bytes()
    source_sha256 = _sha256_bytes(data)

    def unit_id(index: int, digest: str) -> str:
        # Multiple sources can have identical sections at the same position.
        # Mapping keys and draft filenames are shared by the entire run.
        identity = hashlib.sha256(f"{rel_posix}\0{digest}".encode("utf-8")).hexdigest()
        return f"u{index:04d}_{identity[:24]}"

    if not data:
        content_sha = _sha256_bytes(b"")
        return [
            SourceUnit(
                unit_id=unit_id(0, content_sha),
                source_path=rel_posix,
                source_sha256=source_sha256,
                heading_path="(empty)",
                start_byte=0,
                end_byte=0,
                content_sha256=content_sha,
            )
        ]

    lines = data.splitlines(keepends=True)
    units: list[SourceUnit] = []
    for label, start, end in _packed_ranges(data, lines, max_unit_bytes):
        content_sha = _sha256_bytes(data[start:end])
        units.append(SourceUnit(
            unit_id=unit_id(len(units), content_sha),
            source_path=rel_posix,
            source_sha256=source_sha256,
            heading_path=label,
            start_byte=start,
            end_byte=end,
            content_sha256=content_sha,
        ))

    if len(units) > 1:
        contexts = _context_ranges(lines, [u.start_byte for u in units[1:]])
        units = [replace(u, context_ranges=contexts[u.start_byte]) if u.start_byte in contexts else u
                 for u in units]
    return units


def read_unit_with_context(workspace_root: Path, unit: SourceUnit) -> tuple[str, str]:
    """Read a unit's exact byte slice from disk after verifying source and content hashes."""
    resolved, _ = _resolve_source_file(workspace_root, unit.source_path)
    data = resolved.read_bytes()
    live_source_sha = _sha256_bytes(data)
    if live_source_sha != unit.source_sha256:
        raise ValueError(
            f"Stale source detected for {unit.source_path}: expected {unit.source_sha256}, got {live_source_sha}"
        )
    chunk = data[unit.start_byte : unit.end_byte]
    live_content_sha = _sha256_bytes(chunk)
    if live_content_sha != unit.content_sha256:
        raise ValueError(
            f"Unit content hash mismatch for {unit.unit_id}: expected {unit.content_sha256}, got {live_content_sha}"
        )
    context = []
    for start, end in unit.context_ranges:
        if not 0 <= start < end <= unit.start_byte:
            raise ValueError("Invalid unit context boundaries")
        value = data[start:end].decode("utf-8").strip()
        if len(value) > 1024:
            value = value[:1023] + "…"
        context.append(value)
    return chunk.decode("utf-8"), "\n".join(context)


def read_unit_text(workspace_root: Path, unit: SourceUnit) -> str:
    return read_unit_with_context(workspace_root, unit)[0]
