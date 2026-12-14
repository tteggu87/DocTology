"""Local Studio vectors for eligible Markdown outside the canonical wiki schema."""
from __future__ import annotations

import argparse
import hashlib
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile

from studio.core.model_preferences import disabled
from studio.core.extractors import extraction_issues
from studio.core.retrieval_lock import preflight_publish_lock, studio_write_lock
from studio.core.passage_index import (
    INDEX as LONG_INDEX, _checked_rows, _hash, _identity, _invalid_cache, _path, _reader, _write_windows,
)

INDEX = "studio_extra_vectors.sqlite"
_WINDOWS = os.name == "nt"
_ERRORS = (ValueError, TypeError, KeyError, OSError, OverflowError, sqlite3.Error)


class ExtraReindexRequired(ValueError):
    """A wiki-only refresh cannot safely carry forward the raw cohort."""


def _eligible(relative):
    return relative.startswith(("wiki/", "raw/")) and not relative.startswith("wiki/_meta/")


def _canonical(relative, mod):
    parts = relative.split("/")
    return len(parts) >= 3 and parts[0] == "wiki" and parts[1] in mod.indexer.PAGE_TYPE_BY_DIR


def _read(engine, relative, file):
    if not engine._is_safe_regular_file(file, wiki_only=relative.startswith("wiki/")):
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


def _inputs(engine, mod, inventory, *, wiki_only=False):
    for relative, file in inventory.items():
        if wiki_only and not relative.startswith("wiki/"):
            continue
        if _eligible(relative) and not _canonical(relative, mod):
            text = _read(engine, relative, file)
            if text is not None:
                yield relative, text


def _stamp(path):
    st = path.stat(follow_symlinks=False)
    return "/".join(str(x) for x in (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


def _source_rows(engine, mod, dimensions, snapshot, *, wiki_only=False, items=None):
    source_items = items if items is not None else _inputs(engine, mod, engine.inventory(), wiki_only=wiki_only)
    for relative, text in source_items:
        digest = _hash(text.encode())
        snapshot[relative] = (digest, _stamp(engine.workspace_root / relative))
        yield dict(id=relative, content_hash=digest, content=text, dimensions=dimensions)


def _key(provider, overflow):
    return f"extra-v1:{int(overflow)}:{_identity(provider)}"


def _raw_snapshot(file, identity, dimensions, overflow):
    """Return original raw stamps, or None to reject the entire previous cache."""
    try:
        with _reader(file) as db:
            meta = dict(db.execute("SELECT key,value FROM metadata"))
            if (meta["identity"] != identity or int(meta["dimensions"]) != dimensions
                    or meta["overflow"] != str(int(overflow)) or meta["cohort"] != "extra"):
                return None
            docs, _ = _verified_extra(db, meta)
            return {p: source for p, source in docs.items() if p.startswith("raw/")}
    except ExtraReindexRequired:
        raise
    except FileNotFoundError:
        return None
    except _ERRORS as exc:
        if not _invalid_cache(exc):
            raise
        return None


def refresh_extra(root: Path, *, overflow: bool | None = None, wiki_only: bool = False, on_progress=None) -> dict:
    """Refresh Studio sources or keep compatible raw vectors untouched for wiki preflight."""
    from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding

    root = root.resolve(strict=True)
    if disabled(root):
        return {"status": "off"}
    engine = UnifiedRetrieval(root)
    file = root / "state" / INDEX
    if file.is_symlink() or file.parent.is_symlink():
        raise ValueError("Unsafe secondary index")
    mod = WikiBootstrapBinding._load_module(root)
    if wiki_only and mod and not file.exists() and not any(_inputs(engine, mod, engine.inventory(), wiki_only=True)):
        return {"status": "empty", "documents": 0, "windows": 0}
    if not mod or not (file.parent / "wiki_index.sqlite").is_file():
        return {"status": "off"}
    with studio_write_lock(mod, root):
        if overflow is None:
            overflow = overflow_enabled(root, strict=wiki_only)
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        if not config.model_path or not config.tokenizer_path:
            return {"status": "off"}
        with closing(mod.open_current_index(root)) as conn, closing(mod.provider_from_config(config)) as provider:
            conn.execute("BEGIN")
            if not wiki_only and not file.exists() and not any(
                    _eligible(p) and not _canonical(p, mod) for p in engine.inventory()):
                return {"status": "empty", "documents": 0, "windows": 0}
            identity = _key(provider, overflow)
            dims = conn.execute("""SELECT dimensions FROM chunk_embeddings WHERE model_identity=?
                                   AND tokenizer_identity=? AND preprocessing_identity=? LIMIT 1""",
                                (provider.model_identity, provider.tokenizer_identity,
                                 provider.preprocessing_identity)).fetchone()
            if not dims and mod.count_semantic_chunks(conn):
                raise ValueError("Rebuild the primary ONNX index first")
            dimensions = dims[0] if dims else len(provider.embed_query("index"))
            snapshot = {}
            raw = _raw_snapshot(file, identity, dimensions, overflow) if wiki_only else {}
            # An invalid manifest also disqualifies its vectors and spans for wiki reuse.
            previous = file if raw is not None else None
            raw = raw or {}
            fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".extra-vectors-")
            os.close(fd)
            try:
                with closing(sqlite3.connect(tmp)) as out, out:
                    items = list(_inputs(engine, mod, engine.inventory(), wiki_only=wiki_only)) if on_progress is not None else None
                    total_docs = (len(items) + len(raw)) if items is not None else None
                    rows = _source_rows(engine, mod, dimensions, snapshot, wiki_only=wiki_only, items=items)
                    extra_kw = {"on_progress": on_progress, "total_docs": total_docs} if on_progress is not None else {}
                    info = _write_windows(out, provider, mod, previous, rows, dimensions, identity, "extra",
                                          include_first=True, overflow=overflow,
                                          retain={p: sha for p, (sha, _) in raw.items()} if wiki_only else None,
                                          **extra_kw)
                    out.execute("INSERT INTO metadata VALUES ('overflow',?)", (int(overflow),))
                    if wiki_only:
                        out.execute("INSERT INTO metadata VALUES ('documents',?)", (info["documents"],))
                    out.execute("CREATE TABLE sources(path TEXT PRIMARY KEY,hash TEXT,stamp TEXT)")
                    out.executemany("INSERT INTO sources VALUES (?,?,?)",
                                    ((p, sha, stamp) for p, (sha, stamp) in snapshot.items()))
                    if raw:
                        out.executemany("INSERT INTO sources VALUES (?,?,?)",
                                        ((p, sha, stamp) for p, (sha, stamp) in raw.items()))
                    out.execute("INSERT INTO metadata VALUES ('manifest',?)", (_manifest(out)[0],))
                provider.verify_artifacts(before_use=True)
                with preflight_publish_lock(root):
                    current = {p: (_hash(s.encode()), _stamp(root / p))
                               for p, s in _inputs(engine, mod, engine.inventory(), wiki_only=wiki_only)}
                    if current != snapshot:
                        raise ValueError("Studio sources changed during indexing")
                    if file.is_symlink() or file.parent.is_symlink():
                        raise ValueError("Unsafe secondary destination")
                    os.replace(tmp, file)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return dict(info, status="ready", overflow=overflow)


def overflow_enabled(root, *, strict=False):
    if (root / "state" / LONG_INDEX).is_file():
        return True
    try:
        with _reader(root / "state" / INDEX) as db:
            return dict(db.execute("SELECT key,value FROM metadata"))["overflow"] == "1"
    except FileNotFoundError:
        return False
    except _ERRORS as exc:
        if strict and not _invalid_cache(exc):
            raise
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


def _verified_extra(db, meta, *, vectors=False):
    """Search consumes one ordered digest. A bad row invalidates the entire scan."""
    try:
        sources = _verified_sources(db, meta)
        if vectors:
            for _ in _checked_rows(db, meta):
                pass
        return sources
    except _ERRORS as exc:
        if _invalid_cache(exc) and db.execute("SELECT 1 FROM sources WHERE path GLOB 'raw/*' LIMIT 1").fetchone():
            raise ExtraReindexRequired("Full reindex required to rebuild raw vectors") from exc
        raise


def indexed_extra_wiki(engine, inventory, provider, *, overflow=None, dimensions=None):
    """Verify the same vectors as search without opening raw source files."""
    path = engine.workspace_root / "state" / INDEX
    if not path.exists() and not path.is_symlink():
        return set(), False
    try:
        with _reader(path) as db:
            meta = _open_meta(db, provider)
            if ((overflow is not None and meta["overflow"] != str(int(overflow)))
                    or (dimensions is not None and int(meta["dimensions"]) != dimensions)):
                return set(), True
            docs, _ = _verified_extra(db, meta, vectors=True)
            wiki = {p for p in docs if p.startswith("wiki/")}
        current = {p for p in wiki if _current(engine, inventory, p, docs[p])}
        return current, current != wiki
    except ExtraReindexRequired:
        raise
    except _ERRORS:
        return set(), True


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


def extra_blocks(conn, provider, dimensions, block_size, scope):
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
        block = []
        for row in _checked_rows(db, meta):
            rel = row["chunk_id"]
            if not _eligible(rel) or not engine._in_scope(rel, scope):
                continue
            if rel not in checked:
                checked[rel] = docs[rel][0] if _current(engine, inv, rel, docs[rel]) else None
            if checked[rel] != row["chunk_hash"]:
                continue
            first = row["start"] == 0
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


def extra_status(root, provider, *, only_extra=False, mode="wiki"):
    path = root / "state" / INDEX
    if not path.exists() and not path.is_symlink():
        return {"state": "off"}
    try:
        with _reader(path) as db:
            meta = _open_meta(db, provider)
            from studio.core.retrieval import UnifiedRetrieval
            docs, counts = _verified_sources(db, meta)
            engine = UnifiedRetrieval(root, mode=mode)
            inv = engine.inventory()
            visible = {p for p in docs if mode == "wiki" or p.startswith("wiki/")}
            current = {p for p in visible if _current(engine, inv, p, docs[p])}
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


def vector_coverage(engine, inv, status):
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
        elif rel in primary or (rel in extra and _current(engine, inv, rel, extra[rel])):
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
