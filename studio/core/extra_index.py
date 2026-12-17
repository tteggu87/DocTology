"""Local Studio vectors for eligible Markdown outside the canonical wiki schema."""
from __future__ import annotations

import argparse
from collections.abc import Collection
import hashlib
from contextlib import ExitStack, closing
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from studio.core.model_preferences import disabled
from studio.core.extractors import extraction_issues
from studio.core.passage_index import (
    INDEX as LONG_INDEX, _checked_rows, _hash, _identity, _path, _reader, _write_windows,
)

INDEX = "studio_extra_vectors.sqlite"
_WINDOWS = os.name == "nt"
_ERRORS = (ValueError, TypeError, KeyError, OSError, OverflowError, sqlite3.Error)


def _eligible(relative):
    return relative.startswith(("wiki/", "raw/")) and not relative.startswith("wiki/_meta/")


def _canonical(relative, mod):
    parts = relative.split("/")
    return len(parts) >= 3 and parts[0] == "wiki" and parts[1] in mod.indexer.PAGE_TYPE_BY_DIR


def _read(engine, relative, file):
    if file != engine.workspace_root / relative or not engine._is_safe_regular_file(file):
        raise ValueError("Source no longer safe")
    data = file.read_bytes()
    if not data.strip() or b"\0" in data:
        return None
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return None
    if not text.strip() or (relative.startswith("raw/") and extraction_issues(engine.workspace_root, relative)):
        return None
    return text


def _inputs(engine, mod, inventory):
    for relative, file in inventory.items():
        if _eligible(relative) and not _canonical(relative, mod):
            text = _read(engine, relative, file)
            if text is not None:
                yield relative, text


def _stamp(path):
    st = path.stat(follow_symlinks=False)
    return "/".join(str(x) for x in (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.DOTALL)
_OUTLOOK_SOURCE_RE = re.compile(r'(?m)^source:\s*"?outlook"?\s*$')
_EMAIL_BODY_HEADING_RE = re.compile(r"(?m)^##[ \t]+본문[ \t]*\r?\n")


def _email_body_start_char(relative: str, text: str) -> int:
    """Start Outlook email embeddings at the actual body while preserving source byte offsets."""
    fm = _FRONTMATTER_RE.match(text)
    if not fm:
        return 0
    if not (relative.startswith("raw/outlook/") or _OUTLOOK_SOURCE_RE.search(fm.group(1))):
        return 0
    heading = _EMAIL_BODY_HEADING_RE.search(text, fm.end())
    if not heading:
        return 0
    idx = heading.end()
    while idx < len(text) and text[idx] in " \t\r\n":
        idx += 1
    if idx >= len(text):
        return 0
    remaining = text[idx:].strip()
    if not remaining or remaining == "(본문 없음)":
        return 0
    return idx


def _source_rows(engine, items, dimensions, snapshot):
    for relative, text in items:
        digest = _hash(text.encode())
        snapshot[relative] = (digest, _stamp(engine.workspace_root / relative))
        start_char = _email_body_start_char(relative, text)
        yield dict(id=relative, content_hash=digest, content=text, dimensions=dimensions, start_char=start_char)


def _key(provider, overflow):
    return f"extra-v2:{int(overflow)}:{_identity(provider)}"


def _primary_dimensions(conn, provider, mod):
    row = conn.execute("""SELECT dimensions FROM chunk_embeddings WHERE model_identity=?
                          AND tokenizer_identity=? AND preprocessing_identity=? LIMIT 1""",
                       (provider.model_identity, provider.tokenizer_identity,
                        provider.preprocessing_identity)).fetchone()
    if row is None and mod.count_semantic_chunks(conn):
        raise mod.IndexStateError("Rebuild the primary ONNX index first")
    return row[0] if row is not None else None


def _check_extra_paths(file):
    if file.is_symlink() or file.parent.is_symlink():
        raise ValueError("Unsafe secondary index")


def _local_state_identity(file):
    if file.parent.resolve(strict=True) != file.parent:
        raise ValueError("Unsafe secondary state directory")
    state = file.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(state.st_mode):
        raise ValueError("Unsafe secondary state directory")
    return state.st_dev, state.st_ino


def _regular_stage_stat(path):
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Unsafe staged secondary index")
    return info


def _write_extra_stage(tmp, engine, provider, mod, file, dimensions, identity, overflow, on_progress):
    snapshot = {}
    with closing(sqlite3.connect(tmp)) as out, out:
        items = _inputs(engine, mod, engine.inventory())
        progress = {}
        if on_progress is not None:
            items = list(items)
            progress = {"on_progress": on_progress, "total_docs": len(items)}
        rows = _source_rows(engine, items, dimensions, snapshot)
        info = _write_windows(out, provider, mod, file, rows, dimensions, identity, "extra",
                              include_first=True, overflow=overflow, **progress)
        out.execute("INSERT INTO metadata VALUES ('overflow',?)", (int(overflow),))
        out.execute("CREATE TABLE sources(path TEXT PRIMARY KEY,hash TEXT,stamp TEXT)")
        out.executemany("INSERT INTO sources VALUES (?,?,?)",
                        ((p, sha, stamp) for p, (sha, stamp) in snapshot.items()))
        out.execute("INSERT INTO metadata VALUES ('manifest',?)", (_manifest(out)[0],))
    return info, snapshot


def refresh_extra(root: Path, *, overflow: bool | None = None, on_progress=None, background: bool = False) -> dict:
    """Rebuild after explicit indexing, uploads, note promotion or wiki ingest."""
    from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding

    root = root.resolve(strict=True)
    if disabled(root):
        return {"status": "off"}
    engine = UnifiedRetrieval(root)
    file = root / "state" / INDEX
    _check_extra_paths(file)
    mod = WikiBootstrapBinding._load_module(root)
    if not mod or not (file.parent / "wiki_index.sqlite").is_file():
        return {"status": "off"}
    if background:
        from studio.core.onnx_config import _check_index_paths

        _check_index_paths(root)
    with ExitStack() as writer:
        writer.enter_context(mod.indexer.sqlite_write_lock(root))
        automatic_overflow = overflow is None
        if automatic_overflow:
            overflow = overflow_enabled(root)
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        if not config.model_path or not config.tokenizer_path or (background and disabled(root)):
            return {"status": "off"}
        if background:
            _check_index_paths(root)
            _check_extra_paths(file)
            state_identity = _local_state_identity(file)
            previous_stamp = _stamp(file) if file.exists() else None
        tmp = original_stage = None
        try:
            with ExitStack() as primary, ExitStack() as embedding:
                conn = primary.enter_context(closing(mod.open_current_index(root)))
                provider = embedding.enter_context(closing(mod.provider_from_config(config)))
                conn.execute("BEGIN")
                if not file.exists() and not any(_eligible(p) and not _canonical(p, mod) for p in engine.inventory()):
                    return {"status": "empty", "documents": 0, "windows": 0}
                if background:
                    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".extra-vectors-")
                    try:
                        original_stage = os.fstat(fd)
                    finally:
                        os.close(fd)
                    # Only the private staging file is writable during model work.
                    writer.close()
                identity = _key(provider, overflow)
                indexed_dimensions = _primary_dimensions(conn, provider, mod)
                if background:
                    schema = mod.metadata(conn)["schema_fingerprint"]
                    primary.close()
                dimensions = indexed_dimensions if indexed_dimensions is not None else len(provider.embed_query("index"))
                if tmp is None:
                    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".extra-vectors-")
                    os.close(fd)
                elif (_local_state_identity(file) != state_identity
                      or not os.path.samestat(original_stage, _regular_stage_stat(Path(tmp)))):
                    raise ValueError("Staging path changed during secondary indexing")
                info, snapshot = _write_extra_stage(tmp, engine, provider, mod, file, dimensions,
                                                    identity, overflow, on_progress)
                if background:
                    _check_index_paths(root)
                    writer.enter_context(mod.indexer.sqlite_write_lock(root))
                    _check_index_paths(root)
                    _check_extra_paths(file)
                    if (_local_state_identity(file) != state_identity
                            or not os.path.samestat(original_stage, _regular_stage_stat(Path(tmp)))
                            or (_stamp(file) if file.exists() else None) != previous_stamp):
                        raise ValueError("Secondary index paths changed during indexing")
                    if (disabled(root) or mod.resolve_onnx_config(root, argparse.Namespace()) != config
                            or automatic_overflow and overflow_enabled(root) != overflow):
                        raise ValueError("Secondary index configuration changed during indexing")
                    with closing(mod.open_current_index(root)) as current_index:
                        current_index.execute("BEGIN")
                        if (mod.metadata(current_index)["schema_fingerprint"] != schema
                                or _primary_dimensions(current_index, provider, mod) != indexed_dimensions):
                            raise ValueError("Primary index changed during secondary indexing")
                current = {p: (_hash(s.encode()), _stamp(root / p))
                           for p, s in _inputs(engine, mod, engine.inventory())}
                if current != snapshot:
                    raise ValueError("Studio sources changed during indexing")
                provider.verify_artifacts(before_use=True)
                if file.is_symlink() or file.parent.is_symlink():
                    raise ValueError("Unsafe secondary destination")
                os.replace(tmp, file)
        finally:
            if tmp is not None:
                try:
                    if (not background or (original_stage is not None and _local_state_identity(file) == state_identity
                            and os.path.samestat(original_stage, _regular_stage_stat(Path(tmp))))):
                        Path(tmp).unlink(missing_ok=True)
                except (FileNotFoundError, ValueError):
                    pass
    return dict(info, status="ready", overflow=overflow)


def overflow_enabled(root):
    if (root / "state" / LONG_INDEX).is_file():
        return True
    try:
        with _reader(root / "state" / INDEX) as db:
            return dict(db.execute("SELECT key,value FROM metadata"))["overflow"] == "1"
    except _ERRORS:
        return False


def _manifest(db):
    digest = hashlib.sha256()
    docs = {}
    for path, sha, stamp in db.execute("SELECT path,hash,stamp FROM sources ORDER BY path"):
        if not all(isinstance(field, str) for field in (path, sha, stamp)):
            raise ValueError("Invalid secondary source")
        digest.update(f"{path}\0{sha}\0{stamp}\n".encode())
        docs[path] = (sha, stamp)
    return digest.hexdigest(), docs


def _verified_sources(db, meta):
    digest, docs = _manifest(db)
    counts = dict(db.execute("SELECT chunk_id,count(*) FROM passages GROUP BY chunk_id"))
    if (digest != meta["manifest"] or set(counts) != set(docs)
            or sum(counts.values()) != int(meta["windows"])
            or len(docs) != int(meta.get("documents", len(docs)))):
        raise ValueError("Incomplete secondary index")
    return docs, counts


def _current(engine, inv, rel, source):
    digest, stamp = source
    if rel not in inv or not _eligible(rel):
        return False
    try:
        if _stamp(inv[rel]) != stamp:
            return False
        if _WINDOWS:
            # Reuse the stored hash without changing the on-disk stamp format.
            text = _read(engine, rel, inv[rel])
            return text is not None and _hash(text.encode()) == digest
        return not (rel.startswith("raw/") and extraction_issues(engine.workspace_root, rel))
    except (OSError, ValueError):
        return False


def _open_meta(db, provider):
    meta = dict(db.execute("SELECT key,value FROM metadata"))
    if meta["overflow"] not in {"0", "1"} or meta["identity"] != _key(provider, meta["overflow"] == "1"):
        raise ValueError("Secondary vectors need a refresh")
    return meta


def extra_blocks(conn, provider, dimensions, block_size, scope, *, allowed_paths: Collection[str] | None = None):
    """Read only admitted, unchanged sources. Reject a partial or corrupt index as a unit."""
    from studio.core.retrieval import UnifiedRetrieval

    primary = _path(conn)
    if not primary:
        return
    file = primary.with_name(INDEX)
    if not file.exists() and not file.is_symlink():
        return
    engine = UnifiedRetrieval(file.parent.parent)
    inv = engine.inventory()
    with _reader(file) as db:
        meta = _open_meta(db, provider)
        if int(meta["dimensions"]) != dimensions:
            raise ValueError("Secondary vector dimension mismatch")
        digest, docs = _manifest(db)
        if digest != meta["manifest"]:
            raise ValueError("Corrupt source manifest")
        checked = {}
        seen_first: set[str] = set()
        block = []
        for row in _checked_rows(db, meta):
            rel = row["chunk_id"]
            if not _eligible(rel) or not engine._in_scope(rel, scope):
                continue
            if allowed_paths is not None and rel not in allowed_paths:
                continue
            if rel not in checked:
                checked[rel] = docs[rel][0] if _current(engine, inv, rel, docs[rel]) else None
            if checked[rel] != row["chunk_hash"]:
                continue
            first = rel not in seen_first
            seen_first.add(rel)
            block.append(dict(page_id=("studio", rel), path=rel, title=inv[rel].stem,
                              chunk_id=rel, chunk_index=row["start"], byte_start=row["start"],
                              byte_end=row["stop"], passage_hash=None if first else row["text_hash"],
                              extra_source=True, input_hash=row["text_hash"], embeds_text=True, vector=row["vector"],
                              vector_fingerprint=row["vector_fingerprint"]))
            if len(block) >= block_size:
                yield block
                block = []
        if block:
            yield block


def _cached_current(engine, inv, rel, source, current_cache):
    if current_cache is None:
        return _current(engine, inv, rel, source)
    key = (rel, source)
    if key not in current_cache:
        current_cache[key] = _current(engine, inv, rel, source)
    return current_cache[key]


def extra_status(root, provider, *, only_extra=False, mode="wiki", engine=None, inventory=None, current_cache=None):
    path = root / "state" / INDEX
    if not path.exists() and not path.is_symlink():
        return {"state": "off"}
    try:
        with _reader(path) as db:
            meta = _open_meta(db, provider)
            from studio.core.retrieval import UnifiedRetrieval
            docs, counts = _verified_sources(db, meta)
            if engine is None:
                engine = UnifiedRetrieval(root, mode=mode)
            inv = engine.inventory() if inventory is None else inventory
            visible = {p for p in docs if mode == "wiki" or p.startswith("wiki/")}
            current = {p for p in visible if _cached_current(engine, inv, p, docs[p], current_cache)}
            # Metadata probes never materialize primary bodies or vectors. If
            # this is the only lane, verify that it can actually serve results.
            if only_extra:
                for _ in _checked_rows(db, meta):
                    pass
            return {"state": "indexed" if visible == current else "stale", "documents": len(current),
                    "windows": sum(counts[p] - 1 for p in current),
                    "extendedChunks": sum(counts[p] > 1 for p in current), "overflow": meta["overflow"] == "1"}
    except _ERRORS:
        return {"state": "stale"}


def vector_coverage(engine, inv, status, *, current_cache=None):
    """Report documents separately from vectors. Do not return file names or contents."""
    from studio.core.retrieval import WikiBootstrapBinding

    root = engine.workspace_root
    mod = WikiBootstrapBinding._load_module(root)
    primary, extra = set(), {}
    exclusions = dict(metadata=0, instructions=0, other=0)
    eligible = set()
    stale = status.get("state") == "stale"
    extra_status_info = status.get("extra", {})
    if mod and status.get("modelConfigured"):
        try:
            with closing(mod.open_index(root)) as conn:
                if status["available"]:
                    primary = {row[0] for row in conn.execute("""
                        SELECT DISTINCT p.path FROM pages p JOIN documents d ON p.id=d.page_id
                        JOIN chunks c ON c.document_id=d.id JOIN chunk_embeddings e
                        ON e.chunk_id=c.id AND e.chunk_hash=c.content_hash""")}
        except (mod.IndexStateError, *_ERRORS):
            stale = True
    if extra_status_info.get("documents") and status["available"]:
        try:
            with _reader(root / "state" / INDEX) as db:
                digest, docs = _manifest(db)
                if digest == db.execute("SELECT value FROM metadata WHERE key='manifest'").fetchone()[0]:
                    extra = {rel: source for rel, source in docs.items()
                             if engine.mode == "wiki" or rel.startswith("wiki/")}
        except _ERRORS:
            stale = True
    indexed = set()
    for rel, path in inv.items():
        if rel.startswith("wiki/_meta/"):
            exclusions["metadata"] += 1
        elif rel == "AGENTS.md":
            exclusions["instructions"] += 1
        elif not _eligible(rel):
            exclusions["other"] += 1
        elif rel in primary or (rel in extra and _cached_current(engine, inv, rel, extra[rel], current_cache)):
            eligible.add(rel)
            indexed.add(rel)
        else:
            try:
                text = _read(engine, rel, path)
            except (OSError, ValueError):
                text = None
            if text is None:
                exclusions["other"] += 1
                continue
            eligible.add(rel)
    stale |= (extra_status_info.get("state") == "stale" or bool(set(extra) - indexed)
              or status.get("passages", {}).get("state") == "stale")
    primary_count = status.get("vectorsRows", 0) if primary and status["available"] else 0
    additional_count = len(indexed - primary)
    passages = status.get("passages", {})
    tails = passages.get("windows", 0) if status["available"] else 0
    missing = len(eligible - indexed)
    state = ("off" if status.get("disabled") or not status.get("modelConfigured") else "stale" if stale else
             "unavailable" if not status["available"] else "partial" if missing else "current")
    def subset(prefix):
        return {"eligible": sum(p.startswith(prefix) for p in eligible),
                "indexed": sum(p.startswith(prefix) for p in indexed)}
    return dict(state=state, eligible=len(eligible), indexed=len(indexed), missing=missing,
                excluded=sum(exclusions.values()), exclusions=exclusions, raw=subset("raw/"),
                wiki=subset("wiki/"), primaryVectors=primary_count, additionalVectors=additional_count,
                passageVectors=tails, totalVectors=primary_count + additional_count + tails)
