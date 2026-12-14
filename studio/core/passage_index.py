"""Optional, disposable Studio extension for overflow beyond the main ONNX input."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import hashlib
import json
from itertools import chain
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from time import monotonic

from studio.core.model_preferences import disabled
from studio.core.passage_windows import token_windows
from studio.core.retrieval_lock import preflight_publish_lock, studio_write_lock

INDEX = "studio_passages.sqlite"
_VERSION = "studio-passages-v1:relative:overlap48"
_COLUMNS = "chunk_id, chunk_hash, start, stop, text_hash, tokens, vector_fingerprint, vector"


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _identity(provider) -> str:
    return _hash(json.dumps([_VERSION, provider.model_identity, provider.tokenizer_identity,
                             provider.preprocessing_identity]).encode())


def _cohort(conn: sqlite3.Connection) -> str:
    rows = dict(conn.execute("SELECT key,value FROM index_metadata WHERE key IN "
                             "('corpus_fingerprint','semantic_cohort_fingerprint')"))
    return _hash(json.dumps([rows['corpus_fingerprint'], rows['semantic_cohort_fingerprint']]).encode())


@contextmanager
def _reader(path: Path):
    if path.parent.is_symlink() or not stat.S_ISREG(path.stat(follow_symlinks=False).st_mode):
        raise ValueError("Unsafe or missing passage index")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        yield db


def _update(digest, fields):
    digest.update(json.dumps(fields, separators=(",", ":")).encode() + b"\n")


def _checked_rows(db, meta):
    """Validate the complete ordered manifest, including byte spans and checksums."""
    count = 0
    digest = hashlib.sha256()
    for row in db.execute(f"SELECT {_COLUMNS} FROM passages ORDER BY rowid"):
        if (_hash(row['vector']) != row['vector_fingerprint'] or
                len(row['vector']) != 4 * int(meta['dimensions']) or
                not 0 <= row['start'] < row['stop']):
            raise ValueError("Invalid passage record")
        _update(digest, row[:-1])
        count += 1
        yield row
    if count != int(meta["windows"]) or digest.hexdigest() != meta["digest"]:
        raise ValueError("Incomplete passage index")


def _invalid_cache(exc):
    """A bad schema or payload is replaceable. An inaccessible cache may still be valid."""
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        return code in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    return isinstance(exc, (ValueError, KeyError, TypeError, OverflowError))


def _previous_windows(path, identity, dimensions):
    try:
        with _reader(path) as previous:
            meta = dict(previous.execute("SELECT key,value FROM metadata"))
            if meta["identity"] == identity and int(meta["dimensions"]) == dimensions:
                yield from _checked_rows(previous, meta)
    except sqlite3.Error as exc:
        if not _invalid_cache(exc):
            raise
        raise ValueError("Invalid previous window index") from exc


def _existing(db, path, identity, dimensions, retain=None):
    """Cache reusable windows and copy explicitly retained sources in digest order."""
    db.executescript("""
        CREATE TEMP TABLE memo(hash TEXT PRIMARY KEY, vector BLOB);
        CREATE TEMP TABLE spans(parent TEXT, start INTEGER, stop INTEGER, hash TEXT, tokens INTEGER,
                                PRIMARY KEY(parent, start));
    """)
    if path is None or (retain is None and not path.is_file()):
        return
    try:
        digest = hashlib.sha256()
        counts = Counter()
        for r in _previous_windows(path, identity, dimensions):
            if retain and r["chunk_id"] in retain:
                if r["chunk_hash"] != retain[r["chunk_id"]]:
                    raise ValueError("Retained passage does not match its source")
                db.execute("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)", r)
                _update(digest, r[:-1])
                counts[r["chunk_id"]] += 1
                continue
            db.execute("INSERT OR IGNORE INTO memo VALUES (?,?)", (r["text_hash"], r["vector"]))
            db.execute("INSERT OR IGNORE INTO spans VALUES (?,?,?,?,?)",
                       (r["chunk_hash"], r["start"], r["stop"], r["text_hash"], r["tokens"]))
        if retain and counts.keys() != retain.keys():
            raise ValueError("Missing retained passages")
        return digest, counts
    except (sqlite3.Error, ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
        if retain or (retain is not None and isinstance(exc, (sqlite3.Error, OSError))):
            raise  # Never replace a retained cohort with a partial or empty copy.
        # A partial scan, including a digest mismatch on the final row,
        # must invalidate all earlier rows in this refresh.
        db.execute("DELETE FROM memo")
        db.execute("DELETE FROM spans")
        db.execute("DELETE FROM passages")


def _plan(text, tokenizer, prefix, limit, *, include_first=False):
    """Produce byte positions relative to a chunk so moving it does not break reuse."""
    previous_start = byte_start = 0
    for j, window in enumerate(token_windows(text, tokenizer, prefix, limit)):
        if not j and not include_first:
            continue  # Already represented by the primary vector.
        byte_start += len(text[previous_start:window.start].encode())
        previous_start = window.start
        part = text[window.start:window.end].encode()
        yield byte_start, byte_start + len(part), _hash(part), window.tokens


def _unrestricted(provider):
    from tokenizers import Tokenizer

    raw = Path(provider.tokenizer_path).read_bytes()
    if not provider.tokenizer_identity.endswith(":" + _hash(raw)):
        raise ValueError("Tokenizer changed while opening the index")
    tokenizer = Tokenizer.from_buffer(raw)
    padding = tokenizer.padding or {}
    if not provider._fixed_width and padding.get("direction") == "left":
        multiple = padding.get("pad_to_multiple_of") or 1
        width = max(padding.get("length") or 0, provider.max_sequence_length)
        if ((width + multiple - 1) // multiple) * multiple > provider.max_sequence_length:
            raise ValueError("Serialized left padding could truncate the final passage tokens")
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


def _build(conn, db, provider, mod, previous, *, on_progress=None):
    identity = _identity(provider)
    cohort = _cohort(conn)
    params = (provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity)
    rows = conn.execute("""
        SELECT c.id, c.content_hash, c.content, e.dimensions
        FROM chunks c JOIN chunk_embeddings e ON c.id=e.chunk_id AND c.content_hash=e.chunk_hash
        WHERE e.model_identity=? AND e.tokenizer_identity=? AND e.preprocessing_identity=?
        AND """ + mod.indexer.SEMANTIC_TEXT_SQL + " ORDER BY c.id", params)
    first = rows.fetchone()
    if not first:
        raise ValueError("Build the matching ONNX index before adding passage windows")
    dimensions = int(first['dimensions'])
    total_docs = mod.count_semantic_chunks(conn)
    info = _write_windows(db, provider, mod, previous, chain((first,), rows), dimensions, identity, cohort,
                          on_progress=on_progress, total_docs=total_docs)
    if info["documents"] != total_docs:
        raise ValueError("Incomplete primary vector cohort")
    return info


def _write_windows(db, provider, mod, previous, rows, dimensions, identity, cohort, *,
                   include_first=False, overflow=True, retain=None, on_progress=None, total_docs=None):
    """Write checked vectors for primary overflow or standalone Studio sources."""
    tokenizer = _unrestricted(provider)
    limit = provider._fixed_width or provider.max_sequence_length
    db.executescript("""
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE passages(chunk_id TEXT, chunk_hash TEXT, start INTEGER, stop INTEGER,
            text_hash TEXT, tokens INTEGER, vector_fingerprint TEXT, vector BLOB);
    """)
    digest, kept = _existing(db, previous, identity, dimensions, retain) or (hashlib.sha256(), {})
    batch = []
    embedded = 0
    windows = sum(kept.values())
    extended = sum(n > int(include_first) for n in kept.values())
    count = len(kept)

    def emit_progress():
        if on_progress is not None:
            on_progress(completed=count, total=total_docs, embedded=embedded, reused=windows - embedded)

    emit_progress()

    def flush():
        nonlocal embedded
        cached = {}
        for _, key, _ in batch:
            row = db.execute("SELECT vector FROM memo WHERE hash=?", (key,)).fetchone()
            if row:
                cached[key] = row[0]
        missing = {key: text for _, key, text in batch if key not in cached}
        if missing:
            vectors = provider.embed_documents(list(missing.values()))
            for key, vector in zip(missing, vectors, strict=True):
                if len(vector) != dimensions:
                    raise ValueError("Unexpected passage dimensions")
                cached[key] = mod.pack_vector(mod.normalize_vector(vector))
                db.execute("INSERT INTO memo VALUES (?,?)", (key, cached[key]))
                embedded += 1
        for record, key, _ in batch:
            packed = cached[key]
            fields = (*record, _hash(packed))
            _update(digest, fields)
            db.execute("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)", (*fields, packed))
        batch.clear()
        emit_progress()

    for row in rows:
        count += 1
        raw = row["content"].encode()
        if row["dimensions"] != dimensions or _hash(raw) != row["content_hash"]:
            raise ValueError("Corrupt canonical chunk")
        known = db.execute("SELECT start,stop,hash,tokens FROM spans WHERE parent=? ORDER BY start",
                           (row["content_hash"],)).fetchall()
        plan = known or _plan(row["content"], tokenizer, provider.document_prefix, limit,
                              include_first=include_first)
        for number, (start, stop, key, tokens) in enumerate(plan):
            part = raw[start:stop]
            if _hash(part) != key or stop > len(raw) or not 0 < tokens <= limit:
                raise ValueError("Passage no longer matches its source")
            extended += number == int(include_first)
            record = (row["id"], row["content_hash"], start, stop, key, tokens)
            batch.append((record, key, part.decode()))
            windows += 1
            if len(batch) >= provider.batch_size:
                flush()
            if not overflow:
                break
        if on_progress is not None and not batch and count % 16 == 0:
            emit_progress()
    flush()
    meta = dict(identity=identity, cohort=cohort, dimensions=dimensions, windows=windows,
                extended=extended, digest=digest.hexdigest())
    db.executemany("INSERT INTO metadata VALUES (?,?)", ((k, str(v)) for k, v in meta.items()))
    return dict(documents=count, windows=windows, extendedChunks=extended, embedded=embedded,
                reused=windows-embedded, tokenLimit=limit, dimensions=dimensions)


def build_passages(root: Path, *, on_progress=None) -> dict:
    """Publish only a complete index for the same locked source and embedding generation."""
    from studio.core.retrieval import WikiBootstrapBinding

    root = root.resolve(strict=True)
    if disabled(root):
        raise ValueError("Studio embeddings are disabled")
    path = root / "state" / INDEX
    if path.parent.is_symlink() or path.is_symlink() or not path.parent.is_dir():
        raise ValueError("Expected a local, indexed workspace")
    mod = WikiBootstrapBinding._load_module(root)
    if mod is None:
        raise ValueError("Wiki retrieval binding unavailable")
    started = monotonic()
    with studio_write_lock(mod, root):
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        with closing(mod.open_current_index(root)) as conn, closing(mod.provider_from_config(config)) as provider:
            conn.execute("BEGIN")
            fd, name = tempfile.mkstemp(dir=path.parent, prefix=".passages-")
            os.close(fd)
            try:
                with closing(sqlite3.connect(name)) as out, out:
                    info = _build(conn, out, provider, mod, path, on_progress=on_progress) if on_progress is not None else _build(conn, out, provider, mod, path)
                provider.verify_artifacts(before_use=True)
                with preflight_publish_lock(root):
                    status = mod.lightweight_health(root, conn)
                    # Windows already checked the exact corpus in lightweight_health.
                    # Preserve the specific failure and avoid hashing every page twice.
                    if "corpus_fingerprint" in status.get("stale_reasons", ()):
                        raise ValueError("Source contents changed during passage generation")
                    if status["state"] != "ready" or status["semantic_lane"] != "ready":
                        raise ValueError("Index changed during passage generation")
                    if status.get("readiness_check") != "metadata_and_markdown_content":
                        threshold = int(mod.metadata(conn)["chunk_threshold_bytes"])
                        if mod.indexer.corpus_fingerprint_from_disk(root, threshold) != status["corpus_fingerprint"]:
                            raise ValueError("Source contents changed during passage generation")
                    if path.is_symlink() or path.parent.is_symlink():
                        raise ValueError("Unsafe passage destination")
                    os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
    return dict(info, durationMs=round((monotonic()-started)*1000))


def _path(conn):
    # Use the open primary index's home. Never accept paths from index rows.
    name = conn.execute("PRAGMA database_list").fetchone()[2]
    return Path(name).with_name(INDEX) if name else None


def _active_metadata(conn, db, provider):
    meta = dict(db.execute("SELECT key,value FROM metadata"))
    if meta["identity"] != _identity(provider) or meta["cohort"] != _cohort(conn):
        raise ValueError("Passages belong to a different primary index or model")
    return meta


def passage_status(conn, provider):
    """Cheap metadata-only status. Payloads are checked during retrieval."""
    path = _path(conn)
    if path is None or not (path.exists() or path.is_symlink()):
        return {"state": "off"}
    try:
        with _reader(path) as db:
            meta = _active_metadata(conn, db, provider)
            return {"state": "indexed", "windows": int(meta["windows"]), "extendedChunks": int(meta["extended"])}
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, OverflowError):
        return {"state": "stale"}


def passage_blocks(conn, provider, dimensions, block_size):
    path = _path(conn)
    if path is None or not (path.exists() or path.is_symlink()):
        return
    with _reader(path) as db:
        meta = _active_metadata(conn, db, provider)
        if int(meta["dimensions"]) != dimensions:
            raise ValueError("Passage dimensions differ from query")
        parents = {row["chunk_id"]: row for row in conn.execute("""
            SELECT c.id chunk_id,c.content_hash,p.id page_id,p.path,p.title,c.chunk_index,
                   c.heading_path,c.byte_start,c.byte_end
            FROM chunks c JOIN documents d ON d.id=c.document_id JOIN pages p ON p.id=d.page_id
        """)}
        block = []
        for row in _checked_rows(db, meta):
            parent = parents[row["chunk_id"]]
            if (row["chunk_hash"] != parent["content_hash"]
                    or parent["byte_start"] + row["stop"] > parent["byte_end"]):
                raise ValueError("Passage is outside its indexed source")
            block.append(dict(parent, vector=row["vector"], vector_fingerprint=row["vector_fingerprint"],
                              embeds_text=True, byte_start=parent["byte_start"] + row["start"],
                              byte_end=parent["byte_start"] + row["stop"],
                              passage_hash=row["text_hash"]))
            if len(block) == block_size:
                yield block
                block = []
        if block:
            yield block
