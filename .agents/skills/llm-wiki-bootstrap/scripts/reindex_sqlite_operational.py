#!/usr/bin/env python3
"""Rebuild the disposable SQLite retrieval index from Markdown wiki pages."""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import sqlite3
import struct
import sys
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


def schema_path_for(repo_root: Path) -> Path:
    return (
        repo_root / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
    )


def _default_repo_root() -> Path:
    scripts = Path(__file__).resolve().parent
    if schema_path_for(scripts.parent).is_file() or not (scripts / "bootstrap_llm_wiki.py").is_file():
        return scripts.parent  # A generated helper belongs to its own vault.

    cwd = Path.cwd()
    for candidate in (cwd, *cwd.parents):
        if schema_path_for(candidate).is_file():
            return candidate
    # Preserve the source checkout default, without treating an install as a vault.
    skill_root = scripts.parent
    for candidate in skill_root.parents:
        if (
            candidate / ".agents" / "skills" / skill_root.name == skill_root
            and (candidate / "scripts" / "manage_skills.py").is_file()
        ):
            return candidate
    return cwd


ROOT = _default_repo_root()
SCHEMA_PATH = schema_path_for(ROOT)
DEFAULT_CHUNK_THRESHOLD = 64 * 1024
SCHEMA_VERSION = "wiki-heading-index-v8"
STRUCTURE_SCHEMA_VERSION = "markdown-structure-v1"
FINITE_ATTESTATION_VERSION = "finite-nonzero-v2"
# Keep whitespace-only Markdown available to lexical retrieval and byte-range
# verification. It has no semantic content to embed or rank.
SEMANTIC_WHITESPACE = (
    " \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
SEMANTIC_TEXT_SQL = (
    "trim(c.content, char("
    + ",".join(str(ord(character)) for character in SEMANTIC_WHITESPACE)
    + ")) != ''"
)
PAGE_TYPE_BY_DIR = {
    "concepts": "concept",
    "entities": "entity",
    "people": "person",
    "projects": "project",
    "timelines": "timeline",
    "analyses": "analysis",
    "sources": "source",
}
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)\s*$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
SQLITE_HEADER = b"SQLite format 3\x00"
EMBEDDING_COLUMNS = {
    "chunk_id",
    "chunk_hash",
    "model_identity",
    "tokenizer_identity",
    "preprocessing_identity",
    "dimensions",
    "vector",
    "vector_fingerprint",
    "created_at",
}


class RebuildError(RuntimeError):
    """Raised when a rebuild cannot safely publish its derived index."""


@dataclass(frozen=True)
class Page:
    id: str
    path: str
    title: str
    page_type: str
    updated_at: str
    checksum: str
    text: str
    byte_size: int


@dataclass(frozen=True)
class PageMetadata:
    """The small page manifest retained while a rebuild streams page bodies."""

    id: str
    path: str
    title: str
    page_type: str
    updated_at: str
    checksum: str
    byte_size: int


@dataclass(frozen=True)
class Chunk:
    id: str
    document_id: str
    chunk_index: int
    heading_path: str
    line_start: int
    line_end: int
    byte_start: int
    byte_end: int
    content: str
    content_hash: str


@dataclass(frozen=True)
class MarkdownHeading:
    """One source-order ATX heading outside fenced code blocks."""

    ordinal: int
    parent_ordinal: int
    level: int
    title: str
    heading_path: str
    character_start: int


@dataclass(frozen=True)
class StructureNode:
    """Deterministic Markdown document or heading range."""

    node_id: str
    document_id: str
    parent_id: str | None
    ordinal: int
    depth: int
    title: str
    heading_path: str
    line_start: int
    line_end: int
    byte_start: int
    byte_end: int
    subtree_line_start: int
    subtree_line_end: int
    subtree_byte_start: int
    subtree_byte_end: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild state/wiki_index.sqlite from Markdown."
    )
    parser.add_argument(
        "--repo-root", required=True, help="Target wiki repository root."
    )
    parser.add_argument(
        "--chunk-threshold",
        type=int,
        default=DEFAULT_CHUNK_THRESHOLD,
        help="Maximum UTF-8 bytes per chunk (default: 65536).",
    )
    return parser.parse_args()


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def split_frontmatter(text: str) -> tuple[list[str], str]:
    if not text.startswith("---\n"):
        return [], text
    lines = text.splitlines()
    try:
        end = lines[1:].index("---") + 1
    except ValueError:
        return [], text
    return lines[1:end], "\n".join(lines[end + 1 :])


def frontmatter_value(text: str, key: str) -> str | None:
    for line in split_frontmatter(text)[0]:
        if line.startswith(f"{key}:"):
            return line.split(":", 1)[1].strip().strip('"')
    return None


def frontmatter_list(text: str, key: str) -> list[str]:
    lines = split_frontmatter(text)[0]
    values: list[str] = []
    collecting = False
    for line in lines:
        if collecting and line.strip().startswith("- "):
            values.append(line.strip()[2:].strip().strip('"'))
            continue
        if collecting and line.strip():
            break
        if line.startswith(f"{key}:"):
            collecting = True
            inline = line.split(":", 1)[1].strip().strip("[]")
            values.extend(
                item.strip().strip('"') for item in inline.split(",") if item.strip()
            )
    return values


def extract_title(path: Path, text: str) -> str:
    return next(
        (heading.title for heading in markdown_headings(text) if heading.level == 1),
        path.stem.replace("-", " ").title(),
    )


def fallback_page_id(relative_wiki_path: Path) -> str:
    original = relative_wiki_path.with_suffix("").as_posix()
    relative = unicodedata.normalize("NFKC", original).casefold()
    normalized = re.sub(
        r"[^\w]+",
        "-",
        relative,
    ).strip("-")
    normalized = normalized.replace("_", "-") or "wiki-page"
    return f"page-{normalized}-{sha256(original.encode('utf-8'))[:12]}"


def wiki_page_paths(repo_root: Path) -> list[Path]:
    """Return canonical page paths, excluding generated wiki metadata."""
    wiki_dir = repo_root / "wiki"
    if not wiki_dir.exists():
        return []
    paths: list[Path] = []
    for path in wiki_dir.rglob("*.md"):
        rel = path.relative_to(wiki_dir)
        if (
            not path.is_file()
            or not rel.parts
            or rel.parts[0] == "_meta"
            or rel.parts[0] not in PAGE_TYPE_BY_DIR
        ):
            continue
        paths.append(path)
    return sorted(paths)


def page_record(repo_root: Path, path: Path) -> Page:
    """Read one canonical page without retaining unrelated page bodies."""
    wiki_dir = repo_root / "wiki"
    rel = path.relative_to(wiki_dir)
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    page_id = frontmatter_value(text, "page_id") or fallback_page_id(rel)
    return Page(
        page_id,
        path.relative_to(repo_root).as_posix(),
        frontmatter_value(text, "title") or extract_title(path, text),
        frontmatter_value(text, "page_type")
        or frontmatter_value(text, "type")
        or PAGE_TYPE_BY_DIR[rel.parts[0]],
        frontmatter_value(text, "updated_at")
        or frontmatter_value(text, "updated")
        or "",
        sha256(raw),
        text,
        len(raw),
    )


def page_metadata(page: Page) -> PageMetadata:
    return PageMetadata(
        page.id,
        page.path,
        page.title,
        page.page_type,
        page.updated_at,
        page.checksum,
        page.byte_size,
    )


def page_metadata_records(repo_root: Path) -> list[PageMetadata]:
    """Build a metadata-only manifest for streaming rebuilds."""
    return [
        page_metadata(page_record(repo_root, path))
        for path in wiki_page_paths(repo_root)
    ]


def page_records(repo_root: Path) -> list[Page]:
    """Materialize pages only for deep doctor comparisons."""
    return [page_record(repo_root, path) for path in wiki_page_paths(repo_root)]


def link_candidates(pages: list[Page | PageMetadata]) -> dict[str, list[str]]:
    candidates: dict[str, list[str]] = {}
    for page in pages:
        relative_wiki_path = (
            Path(page.path).relative_to("wiki").with_suffix("").as_posix()
        )
        for key in {
            Path(page.path).stem.casefold(),
            relative_wiki_path.casefold(),
            page.title.casefold(),
        }:
            candidates.setdefault(key, []).append(page.id)
    return candidates


def link_records_for_page(
    page: Page, candidates: dict[str, list[str]], now: str
) -> list[tuple[str, str | None, str, str, str]]:
    rows = []
    for link in WIKILINK_RE.findall(split_frontmatter(page.text)[1]):
        matches = candidates.get(link.strip().casefold(), [])
        target = matches[0] if len(matches) == 1 else None
        rows.append(
            (
                page.id,
                target,
                link.strip(),
                "resolved" if target else "unresolved",
                now,
            )
        )
    return rows


def utf8_offsets(text: str) -> list[int]:
    offsets = [0]
    total = 0
    for character in text:
        total += len(character.encode("utf-8"))
        offsets.append(total)
    return offsets


def newline_offsets(text: str) -> list[int]:
    offsets = [0]
    total = 0
    for character in text:
        total += character == "\n"
        offsets.append(total)
    return offsets


def markdown_headings(text: str) -> list[MarkdownHeading]:
    """Parse source-order ATX headings while treating fenced code as opaque."""
    headings: list[MarkdownHeading] = []
    stack: list[MarkdownHeading] = []
    fence_marker: str | None = None
    fence_length = 0
    character_start = 0
    for source_line in text.splitlines(keepends=True):
        line = source_line.rstrip("\r\n")
        if fence_marker is not None:
            if re.fullmatch(
                rf" {{0,3}}{re.escape(fence_marker)}{{{fence_length},}}[ \t]*",
                line,
            ):
                fence_marker = None
                fence_length = 0
            character_start += len(source_line)
            continue

        fence = FENCE_OPEN_RE.match(line)
        if fence is not None:
            marker, info = fence.groups()
            if marker[0] != "`" or "`" not in info:
                fence_marker = marker[0]
                fence_length = len(marker)
                character_start += len(source_line)
                continue

        parsed = HEADING_RE.match(line)
        if parsed is not None:
            level = len(parsed.group(1))
            title = parsed.group(2).strip()
            while stack and stack[-1].level >= level:
                stack.pop()
            ordinal = len(headings) + 1
            heading = MarkdownHeading(
                ordinal=ordinal,
                parent_ordinal=stack[-1].ordinal if stack else 0,
                level=level,
                title=title,
                heading_path=" > ".join(
                    [*(item.title for item in stack), title]
                ),
                character_start=character_start,
            )
            headings.append(heading)
            stack.append(heading)
        character_start += len(source_line)
    return headings


def section_spans(text: str) -> list[tuple[int, int, str]]:
    headings = markdown_headings(text)
    if not headings:
        return [(0, len(text), "")]
    spans = (
        [(0, headings[0].character_start, "")]
        if headings[0].character_start
        else []
    )
    spans.extend(
        (
            heading.character_start,
            headings[index + 1].character_start
            if index + 1 < len(headings)
            else len(text),
            heading.heading_path,
        )
        for index, heading in enumerate(headings)
    )
    return spans


def _line_range(
    text: str, newline_counts: list[int], start: int, end: int
) -> tuple[int, int]:
    line_start = newline_counts[start] + 1
    line_end = max(
        line_start,
        newline_counts[end] + (0 if end and text[end - 1] == "\n" else 1),
    )
    return line_start, line_end


def structure_nodes_for_page(
    page: Page, *, schema_version: str = STRUCTURE_SCHEMA_VERSION
) -> list[StructureNode]:
    """Build a complete deterministic document/heading tree without thinning."""
    headings = markdown_headings(page.text)
    byte_offsets = utf8_offsets(page.text)
    newline_counts = newline_offsets(page.text)
    document_id = f"document-{page.id}"
    node_ids = {
        ordinal: "structure-node-"
        + sha256(f"{schema_version}\0{document_id}\0{ordinal}".encode())[:24]
        for ordinal in range(len(headings) + 1)
    }

    subtree_ends = [len(page.text)] * len(headings)
    open_headings: list[int] = []
    for index, heading in enumerate(headings):
        while (
            open_headings
            and headings[open_headings[-1]].level >= heading.level
        ):
            subtree_ends[open_headings.pop()] = heading.character_start
        open_headings.append(index)

    own_ends = [
        headings[index + 1].character_start
        if index + 1 < len(headings)
        else len(page.text)
        for index in range(len(headings))
    ]

    def build_node(
        *,
        ordinal: int,
        parent_ordinal: int | None,
        depth: int,
        title: str,
        heading_path: str,
        start: int,
        end: int,
        subtree_end: int,
    ) -> StructureNode:
        line_start, line_end = _line_range(page.text, newline_counts, start, end)
        subtree_line_start, subtree_line_end = _line_range(
            page.text, newline_counts, start, subtree_end
        )
        return StructureNode(
            node_id=node_ids[ordinal],
            document_id=document_id,
            parent_id=node_ids[parent_ordinal]
            if parent_ordinal is not None
            else None,
            ordinal=ordinal,
            depth=depth,
            title=title,
            heading_path=heading_path,
            line_start=line_start,
            line_end=line_end,
            byte_start=byte_offsets[start],
            byte_end=byte_offsets[end],
            subtree_line_start=subtree_line_start,
            subtree_line_end=subtree_line_end,
            subtree_byte_start=byte_offsets[start],
            subtree_byte_end=byte_offsets[subtree_end],
        )

    first_heading_start = headings[0].character_start if headings else len(page.text)
    nodes = [
        build_node(
            ordinal=0,
            parent_ordinal=None,
            depth=0,
            title=page.title,
            heading_path="",
            start=0,
            end=first_heading_start,
            subtree_end=len(page.text),
        )
    ]
    nodes.extend(
        build_node(
            ordinal=heading.ordinal,
            parent_ordinal=heading.parent_ordinal,
            depth=heading.level,
            title=heading.title,
            heading_path=heading.heading_path,
            start=heading.character_start,
            end=own_ends[index],
            subtree_end=subtree_ends[index],
        )
        for index, heading in enumerate(headings)
    )
    return nodes


def split_oversized(
    text: str,
    start: int,
    end: int,
    threshold: int,
    byte_offsets: list[int],
) -> list[tuple[int, int]]:
    """Prefer paragraph boundaries, then split an indivisible paragraph safely."""
    boundaries = [
        start + match.end() for match in re.finditer(r"\n[ \t]*\n", text[start:end])
    ] + [end]
    spans: list[tuple[int, int]] = []
    group_start = start
    last = start
    for boundary in boundaries:
        if byte_offsets[boundary] - byte_offsets[group_start] <= threshold:
            last = boundary
            continue
        if last > group_start:
            spans.append((group_start, last))
            group_start = last
        while byte_offsets[boundary] - byte_offsets[group_start] > threshold:
            cut = group_start
            while (
                cut < boundary
                and byte_offsets[cut + 1] - byte_offsets[group_start] <= threshold
            ):
                cut += 1
            if cut == group_start:
                raise ValueError("chunk threshold is smaller than one UTF-8 character")
            spans.append((group_start, cut))
            group_start = cut
        last = boundary
    if group_start < end:
        spans.append((group_start, end))
    return spans


def chunks_for_page(page: Page, threshold: int) -> list[Chunk]:
    if threshold <= 0:
        raise ValueError("chunk threshold must be positive")
    byte_offsets = utf8_offsets(page.text)
    newline_counts = newline_offsets(page.text)
    spans = [(0, len(page.text), "")]
    if page.byte_size > threshold:
        spans = []
        for start, end, heading in section_spans(page.text):
            split = (
                [(start, end)]
                if byte_offsets[end] - byte_offsets[start] <= threshold
                else split_oversized(page.text, start, end, threshold, byte_offsets)
            )
            spans.extend((a, b, heading) for a, b in split if a < b)
    chunks: list[Chunk] = []
    for index, (start, end, heading) in enumerate(spans):
        content = page.text[start:end]
        content_hash = sha256(content.encode("utf-8"))
        line_start, line_end = _line_range(page.text, newline_counts, start, end)
        chunks.append(
            Chunk(
                f"chunk-{sha256(f'{page.id}:{index}:{content_hash}'.encode())[:24]}",
                f"document-{page.id}",
                index,
                heading,
                line_start,
                line_end,
                byte_offsets[start],
                byte_offsets[end],
                content,
                content_hash,
            )
        )
    return chunks


def link_records(pages: list[Page]) -> list[tuple[str, str | None, str, str, str]]:
    candidates = link_candidates(pages)
    now = datetime.now(timezone.utc).isoformat()
    return [
        row for page in pages for row in link_records_for_page(page, candidates, now)
    ]


def source_and_tag_records_for_page(
    page: Page,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    sources = []
    for value in frontmatter_list(page.text, "sources"):
        match = WIKILINK_RE.search(value)
        if match:
            sources.append((page.id, match.group(1), "primary"))
    return sources, [(page.id, tag) for tag in frontmatter_list(page.text, "tags")]


def source_and_tag_records(
    pages: list[Page],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    sources: list[tuple[str, str, str]] = []
    tags: list[tuple[str, str]] = []
    for page in pages:
        page_sources, page_tags = source_and_tag_records_for_page(page)
        sources.extend(page_sources)
        tags.extend(page_tags)
    return sources, tags


def source_stat_fingerprint(repo_root: Path) -> str:
    rows = []
    for path in wiki_page_paths(repo_root):
        stat = path.stat()
        rows.append(
            f"{path.relative_to(repo_root).as_posix()}\0{stat.st_size}\0{stat.st_mtime_ns}"
        )
    return sha256("\n".join(rows).encode())


def corpus_fingerprint(pages: list[PageMetadata], threshold: int) -> str:
    material = "\n".join(
        [
            SCHEMA_VERSION,
            str(threshold),
            *(f"{page.path}\0{page.checksum}" for page in pages),
        ]
    )
    return sha256(material.encode())


def file_checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def corpus_fingerprint_from_disk(repo_root: Path, threshold: int) -> str:
    """Stream a content-exact final fingerprint without retaining page bodies."""
    material = [SCHEMA_VERSION, str(threshold)]
    for path in wiki_page_paths(repo_root):
        material.append(
            f"{path.relative_to(repo_root).as_posix()}\0{file_checksum(path)}"
        )
    return sha256("\n".join(material).encode())


def prepare_existing_index_for_replace(db_path: Path) -> None:
    """Quiesce an existing WAL database or fail before publishing a replacement."""
    if not db_path.is_file():
        return
    with db_path.open("rb") as handle:
        if handle.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
            # Disposable non-SQLite state cannot be busy. A validated temporary
            # index may replace it without opening it as a live database.
            return
    connection = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout = 0")
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
        if journal_mode.casefold() == "wal":
            busy, log_frames, checkpointed = connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            if busy or log_frames != checkpointed:
                raise sqlite3.OperationalError(
                    "active WAL state is busy; refusing to publish rebuilt index"
                )
            next_mode = str(
                connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
            )
            if next_mode.casefold() != "delete":
                raise sqlite3.OperationalError(
                    "could not safely exit WAL mode before index replacement"
                )
        connection.execute("BEGIN EXCLUSIVE")
        connection.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        raise sqlite3.OperationalError(
            f"existing derived index is busy; prior index was not replaced: {exc}"
        ) from exc
    finally:
        connection.close()


def carry_forward_embeddings(
    connection: sqlite3.Connection, existing_path: Path
) -> int:
    """Copy compatible current vectors without materializing prior vector BLOBs."""
    if not existing_path.is_file():
        return 0
    with existing_path.open("rb") as handle:
        if handle.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
            return 0
    source = sqlite3.connect(f"file:{existing_path}?mode=ro", uri=True, timeout=0)
    source.row_factory = sqlite3.Row
    try:
        columns = {
            row[1] for row in source.execute("PRAGMA table_info(chunk_embeddings)")
        }
        if columns != EMBEDDING_COLUMNS:
            return 0
        current_chunks = dict(
            connection.execute(
                f"SELECT c.id, c.content_hash FROM chunks c WHERE {SEMANTIC_TEXT_SQL}"
            )
        )
        cohort_dimensions: dict[tuple[str, str, str], set[int]] = {}
        for row in source.execute(
            """
            SELECT chunk_id, chunk_hash, model_identity, tokenizer_identity,
                   preprocessing_identity, dimensions
            FROM chunk_embeddings
            ORDER BY model_identity, tokenizer_identity,
                     preprocessing_identity, chunk_id
            """
        ):
            identity = (
                str(row["model_identity"]),
                str(row["tokenizer_identity"]),
                str(row["preprocessing_identity"]),
            )
            try:
                dimensions = int(row["dimensions"])
            except (TypeError, ValueError):
                continue
            if (
                all(identity)
                and dimensions > 0
                and current_chunks.get(row["chunk_id"]) == row["chunk_hash"]
            ):
                cohort_dimensions.setdefault(identity, set()).add(dimensions)

        compatible = 0
        batch: list[tuple[object, ...]] = []
        for row in source.execute(
            """
            SELECT chunk_id, chunk_hash, model_identity, tokenizer_identity,
                   preprocessing_identity, dimensions, vector,
                   vector_fingerprint, created_at
            FROM chunk_embeddings
            ORDER BY model_identity, tokenizer_identity,
                     preprocessing_identity, chunk_id
            """
        ):
            identity = (
                str(row["model_identity"]),
                str(row["tokenizer_identity"]),
                str(row["preprocessing_identity"]),
            )
            try:
                dimensions = int(row["dimensions"])
                vector = bytes(row["vector"])
            except (TypeError, ValueError):
                continue
            if (
                not all(identity)
                or dimensions <= 0
                or current_chunks.get(row["chunk_id"]) != row["chunk_hash"]
                or len(cohort_dimensions.get(identity, set())) != 1
                or len(vector) != dimensions * 4
                or sha256(vector) != row["vector_fingerprint"]
                or not usable_vector_payload(vector, dimensions)
            ):
                continue
            batch.append(
                (
                    row["chunk_id"],
                    row["chunk_hash"],
                    *identity,
                    dimensions,
                    vector,
                    row["vector_fingerprint"],
                    row["created_at"],
                )
            )
            if len(batch) == 128:
                connection.executemany(
                    """
                    INSERT INTO chunk_embeddings(
                      chunk_id, chunk_hash, model_identity, tokenizer_identity,
                      preprocessing_identity, dimensions, vector, vector_fingerprint, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                compatible += len(batch)
                batch.clear()
        if batch:
            connection.executemany(
                """
                INSERT INTO chunk_embeddings(
                  chunk_id, chunk_hash, model_identity, tokenizer_identity,
                  preprocessing_identity, dimensions, vector, vector_fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            compatible += len(batch)
        return compatible
    finally:
        source.close()


def semantic_cohort_fingerprint(connection: sqlite3.Connection) -> str:
    """Hash semantic row metadata without materializing vector BLOBs."""
    digest = hashlib.sha256()
    found = False
    for row in connection.execute(
        """
        SELECT chunk_id, chunk_hash, model_identity, tokenizer_identity,
               preprocessing_identity, dimensions, vector_fingerprint
        FROM chunk_embeddings
        ORDER BY model_identity, tokenizer_identity, preprocessing_identity,
                 chunk_id
        """
    ):
        found = True
        digest.update("\0".join(str(value) for value in row).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest() if found else "none"


def semantic_finite_attestation(connection: sqlite3.Connection) -> str:
    """Return the bounded metadata token written after full vector validation."""
    return f"{FINITE_ATTESTATION_VERSION}:{semantic_cohort_fingerprint(connection)}"


def usable_vector_payload(payload: bytes, dimensions: int) -> bool:
    """Accept only structurally valid, finite vectors with non-zero magnitude."""
    if dimensions <= 0 or len(payload) != dimensions * 4:
        return False
    try:
        values = struct.unpack(f"<{dimensions}f", payload)
    except struct.error:
        return False
    if any(not math.isfinite(value) for value in values):
        return False
    magnitude = math.hypot(*values)
    return math.isfinite(magnitude) and magnitude > 0


def attest_semantic_vectors(connection: sqlite3.Connection) -> str:
    """Validate every stored vector before minting a lightweight readiness token."""
    for dimensions, payload, fingerprint in connection.execute(
        "SELECT dimensions, vector, vector_fingerprint FROM chunk_embeddings"
    ):
        try:
            dimensions = int(dimensions)
            payload = bytes(payload)
        except (TypeError, ValueError):
            raise RebuildError(
                "semantic vector attestation found malformed data"
            ) from None
        if sha256(payload) != fingerprint or not usable_vector_payload(
            payload, dimensions
        ):
            raise RebuildError(
                "semantic vector attestation requires finite non-zero vectors"
            )
    return semantic_finite_attestation(connection)


@contextmanager
def sqlite_write_lock(repo_root: Path, *, allow_standalone_raw: bool = False):
    schema = schema_path_for(repo_root)
    spec = spec_from_file_location(
        "vault_config_lock", Path(__file__).with_name("vault_config_lock.py")
    )
    if spec is None or spec.loader is None:
        raise RebuildError("could not load the vault retrieval lock")
    gate = module_from_spec(spec)
    spec.loader.exec_module(gate)
    if allow_standalone_raw and not schema.is_file() and not gate.lock_path_for(repo_root).exists():
        # Raw discovery can also index an independent collection. A vault that
        # has switched off keeps its lock as evidence of the managed mode.
        yield
        return
    if not schema.is_file():
        raise RebuildError(f"write requires a SQLite-enabled wiki vault: {schema}")
    with gate.retrieval_lock(repo_root):
        if not schema.is_file():
            raise RebuildError(f"write requires a SQLite-enabled wiki vault: {schema}")
        yield


def rebuild(repo_root: Path, threshold: int) -> tuple[int, int, Path]:
    with sqlite_write_lock(repo_root):
        return rebuild_locked(repo_root, threshold)


def rebuild_locked(repo_root: Path, threshold: int) -> tuple[int, int, Path]:
    """Build the derived wiki index while the caller holds sqlite_write_lock."""
    if threshold <= 0:
        raise ValueError("chunk threshold must be positive")
    schema = schema_path_for(repo_root).read_text(encoding="utf-8")
    stat_fingerprint = source_stat_fingerprint(repo_root)
    pages = page_metadata_records(repo_root)
    corpus_fingerprint_value = corpus_fingerprint(pages, threshold)
    db_path = repo_root / "state" / "wiki_index.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".wiki_index.", suffix=".sqlite.tmp", dir=db_path.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    temporary_path.unlink()
    chunk_count = 0
    semantic_chunk_count = 0
    try:
        connection = sqlite3.connect(temporary_path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(schema)
            connection.executemany(
                "INSERT INTO pages VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (p.id, p.path, p.title, p.page_type, p.updated_at, p.checksum)
                    for p in pages
                ],
            )
            connection.executemany(
                "INSERT INTO documents VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (f"document-{p.id}", p.id, p.path, p.title, p.checksum, p.byte_size)
                    for p in pages
                ],
            )
            candidates = link_candidates(pages)
            now = datetime.now(timezone.utc).isoformat()
            for page_metadata_row in pages:
                page = page_record(repo_root, repo_root / page_metadata_row.path)
                if page_metadata(page) != page_metadata_row:
                    raise RebuildError(
                        "Markdown changed during rebuild; refusing to publish index"
                    )
                chunks = chunks_for_page(page, threshold)
                connection.executemany(
                    "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            chunk.id,
                            chunk.document_id,
                            chunk.chunk_index,
                            chunk.heading_path,
                            chunk.line_start,
                            chunk.line_end,
                            chunk.byte_start,
                            chunk.byte_end,
                            chunk.content,
                            chunk.content_hash,
                        )
                        for chunk in chunks
                    ],
                )
                connection.executemany(
                    "INSERT INTO chunk_fts VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            chunk.id,
                            page.title,
                            page.path,
                            chunk.heading_path,
                            chunk.content,
                        )
                        for chunk in chunks
                    ],
                )
                connection.executemany(
                    "INSERT INTO page_links VALUES (?, ?, ?, ?, ?)",
                    link_records_for_page(page, candidates, now),
                )
                sources, tags = source_and_tag_records_for_page(page)
                connection.executemany(
                    "INSERT OR IGNORE INTO page_sources VALUES (?, ?, ?)", sources
                )
                connection.executemany("INSERT OR IGNORE INTO tags VALUES (?, ?)", tags)
                chunk_count += len(chunks)
                semantic_chunk_count += sum(
                    bool(chunk.content.strip(SEMANTIC_WHITESPACE)) for chunk in chunks
                )
            carry_forward_embeddings(connection, db_path)
            connection.executemany(
                "INSERT INTO index_metadata VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("schema_fingerprint", sha256(schema.encode())),
                    ("corpus_fingerprint", corpus_fingerprint_value),
                    ("source_stat_fingerprint", stat_fingerprint),
                    (
                        "semantic_cohort_fingerprint",
                        semantic_cohort_fingerprint(connection),
                    ),
                    (
                        "semantic_finite_attestation",
                        attest_semantic_vectors(connection),
                    ),
                    ("chunk_threshold_bytes", str(threshold)),
                    ("semantic_chunk_count", str(semantic_chunk_count)),
                    ("truth_source", "markdown"),
                    ("rebuildable", "true"),
                ],
            )
            connection.commit()
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("temporary index failed SQLite quick_check")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.DatabaseError("temporary index failed foreign_key_check")
            counts = {
                "pages": connection.execute("SELECT count(*) FROM pages").fetchone()[0],
                "documents": connection.execute(
                    "SELECT count(*) FROM documents"
                ).fetchone()[0],
                "chunks": connection.execute("SELECT count(*) FROM chunks").fetchone()[
                    0
                ],
                "chunk_fts": connection.execute(
                    "SELECT count(*) FROM chunk_fts"
                ).fetchone()[0],
            }
            if counts != {
                "pages": len(pages),
                "documents": len(pages),
                "chunks": chunk_count,
                "chunk_fts": chunk_count,
            }:
                raise sqlite3.DatabaseError(f"temporary index is incomplete: {counts}")
            journal_mode = str(
                connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
            )
            if journal_mode.casefold() != "delete":
                raise sqlite3.DatabaseError(
                    "temporary index could not exit WAL mode before publication"
                )
        finally:
            connection.close()
        prepare_existing_index_for_replace(db_path)
        final_stat_fingerprint = source_stat_fingerprint(repo_root)
        if (
            corpus_fingerprint_value
            != corpus_fingerprint_from_disk(repo_root, threshold)
            or stat_fingerprint != final_stat_fingerprint
        ):
            raise RebuildError(
                "Markdown changed during rebuild; prior index was not replaced"
            )
        os.replace(temporary_path, db_path)
        Path(f"{db_path}-wal").unlink(missing_ok=True)
        Path(f"{db_path}-shm").unlink(missing_ok=True)
    finally:
        for path in (
            temporary_path,
            Path(f"{temporary_path}-wal"),
            Path(f"{temporary_path}-shm"),
        ):
            path.unlink(missing_ok=True)
    return len(pages), chunk_count, db_path


def main() -> int:
    args = parse_args()
    try:
        page_count, chunk_count, db_path = rebuild(
            Path(args.repo_root).resolve(), args.chunk_threshold
        )
    except (RebuildError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"wiki index rebuild error: {exc}", file=sys.stderr)
        return 2
    print(f"Rebuilt derived SQLite index: {db_path}")
    print(f"Indexed pages: {page_count}; chunks: {chunk_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
