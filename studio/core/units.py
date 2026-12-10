"""Deterministic UTF-8 byte-range Markdown unit splitter for WikiIngestGraph."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

_HEADING_RE = re.compile(rb"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*\r?\n?$")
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "unitId": self.unit_id,
            "sourcePath": self.source_path,
            "sourceSha256": self.source_sha256,
            "headingPath": self.heading_path,
            "startByte": self.start_byte,
            "endByte": self.end_byte,
            "contentSha256": self.content_sha256,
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


def split_source_units(
    workspace_root: Path,
    source_path: str,
    *,
    max_unit_bytes: int = 16384,
) -> list[SourceUnit]:
    """Deterministically split a Markdown/text source into UTF-8 byte-range units."""
    if max_unit_bytes < 64:
        raise ValueError("max_unit_bytes must be at least 64")

    resolved, rel_posix = _resolve_source_file(workspace_root, source_path)
    data = resolved.read_bytes()
    source_sha256 = _sha256_bytes(data)

    if not data:
        content_sha = _sha256_bytes(b"")
        return [
            SourceUnit(
                unit_id=f"u0000_{content_sha.split(':', 1)[1][:8]}",
                source_path=rel_posix,
                source_sha256=source_sha256,
                heading_path="(empty)",
                start_byte=0,
                end_byte=0,
                content_sha256=content_sha,
            )
        ]

    # Scan line-by-line keeping exact byte offsets, respecting fenced code blocks
    sections: list[tuple[str, int, int]] = []
    heading_stack: list[tuple[int, str]] = []
    in_fence = False
    fence_char = b""
    fence_len = 0

    sec_start = 0
    sec_heading = "(root)"
    offset = 0
    lines = data.splitlines(keepends=True)

    for line in lines:
        line_len = len(line)
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[:1]
                fence_len = len(marker)
            elif marker[:1] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = b""
                fence_len = 0
        elif not in_fence:
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                if offset > sec_start:
                    sections.append((sec_heading, sec_start, offset))
                level = len(heading_match.group(1))
                title = heading_match.group(2).decode("utf-8", errors="replace").strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
                sec_heading = " > ".join(item[1] for item in heading_stack)
                sec_start = offset
        offset += line_len

    if offset > sec_start:
        sections.append((sec_heading, sec_start, offset))

    units: list[SourceUnit] = []
    unit_idx = 0
    for heading_path, start, end in sections:
        sub_ranges = _split_utf8_safe(data, start, end, max_unit_bytes)
        total_parts = len(sub_ranges)
        for part_idx, (s_byte, e_byte) in enumerate(sub_ranges, start=1):
            chunk = data[s_byte:e_byte]
            content_sha = _sha256_bytes(chunk)
            label = heading_path if total_parts == 1 else f"{heading_path} (part {part_idx}/{total_parts})"
            uid = f"u{unit_idx:04d}_{content_sha.split(':', 1)[1][:8]}"
            units.append(
                SourceUnit(
                    unit_id=uid,
                    source_path=rel_posix,
                    source_sha256=source_sha256,
                    heading_path=label,
                    start_byte=s_byte,
                    end_byte=e_byte,
                    content_sha256=content_sha,
                )
            )
            unit_idx += 1

    return units


def read_unit_text(workspace_root: Path, unit: SourceUnit) -> str:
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
    return chunk.decode("utf-8")
