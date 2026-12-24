"""Read-only unified retrieval across vault SQLite indexes, ONNX vectors, and canonical Markdown."""
from __future__ import annotations

import argparse
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from functools import cached_property
import hashlib
import importlib.util
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
import threading
import time
from typing import Any, Callable
import unicodedata

from studio.core.query_terms import expanded_terms, identifier_matches, identifier_span, particle_base
from studio.core.gates import WriterLock
from studio.core.extractors import extraction_issues
from studio.core.model_preferences import disabled, preferences
from studio.core.passage_windows import PassageRef
from studio.core.passage_index import INDEX as PASSAGE_INDEX, passage_status
from studio.core.precision import FieldScores, passage_offset
from studio.core.search_profiles import PROFILES, LocalScores, load_profile, term_hits
from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3
from studio.core.source_context import SourceContext
from studio.core.extra_index import extra_status, vector_coverage
from studio.core.technical_terms import concepts, concept_score
from studio.core.vector_search import semantic_candidates


MAX_FILE_BYTES = 2_000_000
_WINDOWS = os.name == "nt"
VALID_MODES = {"wiki", "project"}
# Bound each match attempt even on malformed runs of opening brackets.
_MD_LINK_RE = re.compile(r"\[[^\[\]\r\n]{1,1024}\]\(([^)#\s]{1,1024})(?:#[^)\r\n]{0,1024})?\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\[\]\r\n|#]{1,1024})(?:#[^\]\r\n|]{1,1024})?(?:\|[^\]\r\n]{1,1024})?\]\]")
_MAX_LINKS_PER_KIND = 128
_REPO_SKILL_RETRIEVAL = (
    Path(__file__).resolve().parent.parent.parent
    / ".agents"
    / "skills"
    / "llm-wiki-bootstrap"
    / "scripts"
    / "wiki_retrieval.py"
)
_LOADED_BOOTSTRAP_MODULES: dict[str, Any] = {}
_BOOTSTRAP_LOAD_LOCK = threading.Lock()
_RAW_FTS_REFRESH_LOCK = threading.Lock()
_INDEX_SPECS = (
    ("studio_search", "studio_fts"),
    ("wiki_index", "vault_wiki_fts"),
    ("raw_index", "vault_raw_fts"),
)
ReadHint = str | PassageRef | tuple[str, ...]


def _extract_raw_link_targets(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    md_targets: dict[str, None] = {}
    if "](" in text:
        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if target and not target.startswith(("http://", "https://", "mailto:")):
                md_targets.setdefault(target, None)
                if len(md_targets) >= _MAX_LINKS_PER_KIND:
                    break
    wiki_targets: dict[str, None] = {}
    if "[[" in text:
        for match in _WIKI_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if target:
                wiki_targets.setdefault(target, None)
                if len(wiki_targets) >= _MAX_LINKS_PER_KIND:
                    break
    return tuple(md_targets), tuple(wiki_targets)


def _file_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    # On Windows Python 3.12+, path stat reports creation time in st_ctime_ns
    # while fstat reports ChangeTime. Use st_birthtime_ns consistently on Windows
    # (falling back to 0 on older interpreters) and st_ctime_ns on POSIX.
    timestamp = getattr(info, "st_birthtime_ns", 0) if _WINDOWS else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_mtime_ns, timestamp, info.st_size


_PATH_DATE_RE = re.compile(r"(?:^|/)([0-9]{4}-[0-9]{2}-[0-9]{2})(?:[^0-9]|$)")
_DOC_FRONTMATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n([\s\S]*?)^---[ \t]*(?:\r?\n|\Z)", re.M)
_DOC_DATE_FIELD_RE = re.compile(
    r"^(date|received|received_at|created|updated):[ \t]*(.+?)[ \t]*$", re.M | re.I,
)
_DOC_MAIL_DATE_RE = re.compile(r"^(?:-\s+)?(?:\*\*)?date:(?:\*\*)?\s*(.+)$", re.M | re.I)


def _valid_iso_day(value: str) -> str:
    value = value.strip().strip("\"'")
    if len(value) >= 10 and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value[:10]):
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            return ""
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(value).date().isoformat()
        except (ValueError, TypeError, OverflowError):
            return ""


def _extract_path_date(rel: str) -> str:
    match = _PATH_DATE_RE.search(rel.replace("\\", "/"))
    if not match:
        return ""
    try:
        return date.fromisoformat(match.group(1)).isoformat()
    except ValueError:
        return ""


def _extract_document_date(rel: str, text: str) -> str:
    head = text[:8192]
    fm = _DOC_FRONTMATTER_RE.match(head)
    if fm:
        by_key: dict[str, str] = {}
        for match in _DOC_DATE_FIELD_RE.finditer(fm.group(1)):
            by_key.setdefault(match.group(1).lower(), match.group(2).strip())
        for key in ("date", "received", "received_at", "created", "updated"):
            if key in by_key:
                if day := _valid_iso_day(by_key[key]):
                    return day
        body_head = head[fm.end(): fm.end() + 4096]
    else:
        body_head = head[:4096]
    mail_match = _DOC_MAIL_DATE_RE.search(body_head)
    if mail_match:
        if day := _valid_iso_day(mail_match.group(1)):
            return day
    return _extract_path_date(rel)


def _in_date_window(day: str, after: str, before: str) -> bool:
    if after and (not day or day < after):
        return False
    if before and (not day or day > before):
        return False
    return True


def _order_paths_newest_first(
    inv: Mapping[str, Path], paths: Iterable[str], *, after: str = "", before: str = "",
) -> list[str]:
    in_window: list[tuple[str, str]] = []
    dated: list[tuple[str, str]] = []
    undated: list[str] = []
    has_window = bool(after or before)
    for rel in paths:
        day = _extract_path_date(rel)
        if day:
            if has_window and _in_date_window(day, after, before):
                in_window.append((day, rel))
            else:
                dated.append((day, rel))
        else:
            undated.append(rel)
    in_window.sort(key=lambda item: item[1])
    in_window.sort(key=lambda item: item[0], reverse=True)
    dated.sort(key=lambda item: item[1])
    dated.sort(key=lambda item: item[0], reverse=True)
    undated.sort()
    return [rel for _, rel in in_window] + [rel for _, rel in dated] + undated


def _read_regular_snapshot(candidate: Path, before: os.stat_result) -> bytes:
    def open_regular(path, flags):
        return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(candidate, "rb", opener=open_regular) as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > MAX_FILE_BYTES
                or _file_stamp(opened) != _file_stamp(before)):
            raise ValueError("Document changed before reading")
        # Use the observed size so file growth cannot consume the next file's budget.
        raw = stream.read(opened.st_size + 1)
        if len(raw) != opened.st_size or _file_stamp(os.fstat(stream.fileno())) != _file_stamp(opened):
            raise ValueError("Document changed while reading")
        if candidate.resolve(strict=True) != candidate or _file_stamp(candidate.lstat()) != _file_stamp(opened):
            raise ValueError("Document was replaced while reading")
        return raw


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _fts_query(conn: sqlite3.Connection, *, restrict_paths: bool = False) -> tuple[str, str] | None:
    """Resolve only supported FTS5 layouts. Raw paths live in the document table."""
    tables = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
    for table in ("document_fts", "chunk_fts", "raw_chunk_fts", "chunks_fts", "documents_fts"):
        if not re.search(r"\bUSING\s+fts5\s*\(", tables.get(table) or "", re.I):
            continue
        if table == "raw_chunk_fts":
            allowed = " AND studio_path_allowed(d.path)" if restrict_paths else ""
            sql = f"""
                SELECT DISTINCT d.path FROM raw_chunk_fts
                JOIN raw_chunks c ON c.rowid = raw_chunk_fts.rowid
                JOIN raw_documents d ON d.id = c.document_id
                WHERE raw_chunk_fts MATCH ?{allowed} ORDER BY raw_chunk_fts.rank LIMIT ?
            """
        else:
            allowed = " AND studio_path_allowed(path)" if restrict_paths else ""
            sql = f"SELECT DISTINCT path FROM {table} WHERE {table} MATCH ?{allowed} ORDER BY rank LIMIT ?"
        # Compile the actual lookup even for health probes to reject malformed schemas.
        conn.execute(sql, ("probe", 0))
        return table, sql
    return None


@dataclass(frozen=True, slots=True)
class SearchCandidate:
    path: str
    title: str
    score: float
    source: str
    snippet: str = ""
    origin: str = "primary"
    passage: PassageRef | None = None
    lexical_focus: tuple[str, ...] = ()
    semantic_score: float | None = None
    date: str = ""

    @property
    def read_hint(self) -> ReadHint:
        return self.lexical_focus or self.passage or self.snippet


@dataclass(frozen=True, slots=True)
class SearchResult:
    candidates: list[SearchCandidate]
    limited: bool = False
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    channel_timings: dict[str, dict[str, Any]] = field(default_factory=dict, compare=False)


@dataclass(frozen=True, slots=True)
class ReadReceipt:
    path: str
    title: str
    sha256: str
    offset: int
    length: int
    total_chars: int
    excerpt: str
    excerpt_sha256: str
    links: list[str] = field(default_factory=list)
    truncated: bool = False
    date: str = ""

    def to_pointer_dict(self) -> dict:
        data = {
            "path": self.path,
            "title": self.title,
            "sha256": self.sha256,
            "offset": self.offset,
            "length": self.length,
            "totalChars": self.total_chars,
            "excerptSha256": self.excerpt_sha256,
            "truncated": self.truncated,
        }
        if self.date:
            data["date"] = self.date
        return data


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _extract_terms(query: str) -> list[str]:
    norm = _normalize(query)
    raw_terms = [part.strip() for part in re.split(r"[\s,.;:!?/()\[\]{}\"'`]+", norm) if part.strip()]
    seen: set[str] = set()
    terms: list[str] = []
    for term in raw_terms:
        if term not in seen:
            seen.add(term)
            terms.append(term)
    return terms[:12]


def _extract_title(text: str, fallback: str) -> str:
    match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    return match.group(1).strip() if match else fallback


def _extract_headings(text: str) -> list[str]:
    return [m.group(1).strip() for m in re.finditer(r"^#{1,6}\s+(.+)$", text, re.MULTILINE)]


def _snippet(text: str, terms: list[str], limit: int = 280) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return ""
    norm = _normalize(clean)
    pos = -1
    for term in terms:
        idx = norm.find(term)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1 or len(clean) <= limit:
        return clean[:limit]
    start = max(0, pos - limit // 3)
    end = min(len(clean), start + limit)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _focused_offset(text: str, limit: int, query: str, hint: str, *, korean: bool = False,
                    technical: bool = False, precision: bool = False, lexical_focus: tuple[str, ...] = ()) -> int:
    """Choose a character window in the current text, never in a normalized copy."""
    if len(text) <= limit:
        return 0
    terms = _extract_terms(query)
    if not korean:
        terms = list(dict.fromkeys(particle_base(term) for term in terms))
    # A clipped window can turn DOC-123 into a spurious DOC-12 at its edge.
    # Match codes against the complete original text to retain character offsets.
    if korean:
        for term in terms:
            span = identifier_span(term, text)
            if span:
                return max(0, min(span[0] - limit // 3, len(text) - limit))
    if precision and not lexical_focus:
        center = passage_offset(text, limit, query)
        if center is not None:
            return center
    # Semantic candidates can carry a heading path instead of a literal query hit.
    anchor = _normalize(hint.rsplit(" > ", 1)[-1].strip()[:240])
    aliases = concepts(query) if technical else ()
    best_offset, best_score = 0, (0, 0, False, 0, 0)
    for start in range(0, len(text), max(1, limit // 2)):
        window = _normalize(text[start : start + limit])
        matched = [t for t in terms if (term_hits(t, window) if korean else t in window)]
        has_anchor = bool(anchor and anchor in window)
        # Prefer a window that also shows the lines following the hit.
        last_hit = max((window.find(term) for term in matched), default=0)
        trailing = min(1000, limit - last_hit) if matched else 0
        translations = sum(any(w in window for w in group.split()) for group in aliases)
        focused_matches = sum(term_hits(term, window) for term in lexical_focus)
        score = (focused_matches, len(matched) + translations, has_anchor, sum(map(len, matched)), trailing)
        if score > best_score:
            best_offset, best_score = start, score
        if start + limit >= len(text):
            break
    return best_offset


class WikiBootstrapBinding:
    """Adapter to the repository's bundled retrieval scripts."""

    @staticmethod
    def _resolve_script(workspace_root: Path) -> Path | None:
        # A workspace supplies data and configuration, never the Python code
        # loaded into the server or evaluator.
        if _REPO_SKILL_RETRIEVAL.is_file() and not _REPO_SKILL_RETRIEVAL.is_symlink():
            return _REPO_SKILL_RETRIEVAL.resolve()
        return None

    @classmethod
    def _load_module(cls, workspace_root: Path) -> Any | None:
        return cls._load_bundled_script(cls._resolve_script(workspace_root))

    @classmethod
    def _load_raw_module(cls, workspace_root: Path) -> Any | None:
        script = cls._resolve_script(workspace_root)
        return cls._load_bundled_script(script.with_name("raw_retrieval.py") if script else None)

    @staticmethod
    def _load_bundled_script(script: Path | None) -> Any | None:
        if script is None or _linked(script) or not script.is_file():
            return None
        with _BOOTSTRAP_LOAD_LOCK:
            return WikiBootstrapBinding._import_bundled_script(script)

    @staticmethod
    def _import_bundled_script(script: Path) -> Any | None:
        key = str(script)
        cached = _LOADED_BOOTSTRAP_MODULES.get(key)
        if cached is not None:
            return cached
        scripts_dir = str(script.parent)
        added_path = False
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
            added_path = True
        try:
            spec = importlib.util.spec_from_file_location(f"_doctology_{script.stem}", script)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _LOADED_BOOTSTRAP_MODULES[key] = mod
            return mod
        except Exception:
            return None
        finally:
            if added_path and scripts_dir in sys.path:
                sys.path.remove(scripts_dir)

    @classmethod
    def refresh_raw_fts_index(cls, workspace_root: Path) -> dict[str, Any]:
        """Refresh the existing raw FTS layout from workspace Markdown."""
        try:
            root = Path(workspace_root).resolve()
            raw = root / "raw"
            database = root / "state" / "raw_index.sqlite"
            mod = cls._load_raw_module(root)
            if mod is None:
                return {"status": "error", "error": "raw_retrieval_binding_unavailable"}
            with _RAW_FTS_REFRESH_LOCK:
                if _linked(raw) or (raw.exists() and raw.resolve() != raw):
                    raise ValueError("Unsafe raw directory")
                paths = mod.raw_markdown_paths(root)
                if not paths and not database.exists() and not _linked(database):
                    return {"status": "skipped", "reason": "no_raw_documents"}
                engine = UnifiedRetrieval(root)
                if any(not engine._is_safe_regular_file(path, max_bytes=None) for path in paths):
                    raise ValueError("Unsafe raw Markdown path")
                state = database.parent
                if _linked(state) or (state.exists() and (not state.is_dir() or state.resolve() != state)):
                    raise ValueError("Unsafe retrieval state directory")
                for path in (state / "retrieval.lock", database, *(database.with_name(database.name + suffix)
                                         for suffix in ("-wal", "-shm", "-journal"))):
                    if _linked(path) or (path.exists() and
                                         (not path.is_file() or path.stat().st_nlink != 1)):
                        raise ValueError("Unsafe raw FTS index")
                # The bundled builder takes the shared retrieval lock in SQLite
                # vaults. Standalone raw indexing also needs serial first creation.
                lock = nullcontext()
                if not mod.chunker.schema_path_for(root).is_file():
                    lock = WriterLock(root)
                    if _linked(lock.lock_dir) or _linked(lock.lock_path):
                        raise ValueError("Unsafe Studio writer lock")
                with lock:
                    result = mod.rebuild(root, database, mod.DEFAULT_CHUNK_BYTES)
                return {"status": "refreshed", **result}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    @staticmethod
    def _probe_packages() -> dict[str, bool]:
        has_onnx = importlib.util.find_spec("onnx") is not None
        has_ort = importlib.util.find_spec("onnxruntime") is not None
        has_tok = importlib.util.find_spec("tokenizers") is not None
        has_np = importlib.util.find_spec("numpy") is not None
        return {
            "onnx": has_onnx,
            "onnxruntime": has_ort,
            "tokenizers": has_tok,
            "numpy": has_np,
            "allReady": has_onnx and has_ort and has_tok and has_np,
        }

    @classmethod
    def probe_onnx_status(
        cls,
        workspace_root: Path,
        *,
        mode: str = "wiki",
        wiki_health: dict[str, Any] | None = None,
        engine: Any = None,
        inventory: DocumentInventory | None = None,
        extra_current_cache: dict[tuple[str, tuple[str, str]], bool] | None = None,
    ) -> dict[str, Any]:
        """Non-throwing read-only probe of ONNX packages, model config, files, and vector cohort."""
        packages = cls._probe_packages()
        status = {
            "available": False, "state": "unconfigured", "packages": packages,
            "modelConfigured": False, "modelPresent": False,
            "vectorsRows": 0, "vectors": 0, "model": None,
            "modelPath": "", "tokenizerPath": "", "reason": "onnx_not_configured",
        }
        try:
            saved = preferences(workspace_root)
        except ValueError as exc:
            return {**status, "state": "disabled", "reason": str(exc)}
        status.update(disabled=saved["disabled"], activeProfile=None)
        extension = workspace_root / "state" / PASSAGE_INDEX
        status["passages"] = {"state": "stale" if extension.exists() or extension.is_symlink() else "off"}
        mod = cls._load_module(workspace_root)
        if mod is None:
            return {**status, "state": "unavailable", "reason": "skill_binding_missing"}
        try:
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
        except Exception as exc:
            return {**status, "reason": str(exc)}
        model_path = getattr(config, "model_path", None) or getattr(config, "onnx_model", None)
        tokenizer_path = getattr(config, "tokenizer_path", None) or getattr(config, "onnx_tokenizer", None)
        status.update(model=Path(model_path).name if model_path else None,
                      modelPath=str(model_path) if model_path else "",
                      tokenizerPath=str(tokenizer_path) if tokenizer_path else "")
        selected = saved["profiles"].get(saved["active"])
        effective = {k: str(v) if isinstance(v, Path) else v for k, v in vars(config).items()}
        if selected and selected == effective:
            status["activeProfile"] = saved["active"]
        if saved["disabled"]:
            return {**status, "modelConfigured": bool(model_path and tokenizer_path),
                    "state": "disabled", "reason": "embeddings_disabled",
                    "passages": {"state": "off"}}
        if not (model_path and tokenizer_path):
            return status
        status["modelConfigured"] = True
        try:
            model_present = Path(model_path).is_file() and Path(tokenizer_path).is_file()
            status["modelPresent"] = model_present
            with closing(mod.open_index(workspace_root)) as conn:
                info = wiki_health if wiki_health is not None else mod.lightweight_health(workspace_root, conn)
                only_extra = not info.get("semantic_vectors") and not mod.count_semantic_chunks(conn)
                cohorts = {tuple(row) for row in conn.execute(
                    "SELECT DISTINCT model_identity, tokenizer_identity, preprocessing_identity "
                    "FROM chunk_embeddings"
                )}
        except Exception as exc:
            return {**status, "state": "missing", "reason": str(exc)}
        index_state = str(info.get("state") or "stale")
        semantic_lane = str(info.get("semantic_lane") or "unavailable")
        vectors = int(info.get("semantic_vectors") or 0)
        ready = (
            packages["allReady"]
            and model_present
            and index_state == "ready"
            and ((semantic_lane == "ready" and vectors > 0) or only_extra)
        )
        status.update(vectorsRows=vectors, vectors=vectors)
        if not ready:
            return {**status, "state": "stale" if index_state != "ready" else "unavailable",
                    "reason": f"packages={packages['allReady']},modelPresent={model_present},index={index_state},semantic={semantic_lane}"}
        # A coherent stored cohort may belong to an older model or preprocessing config.
        # The canonical provider identifies artifacts without creating an inference session.
        try:
            with closing(mod.provider_from_config(config)) as provider:
                if status["passages"]["state"] != "off":
                    with closing(mod.open_index(workspace_root)) as conn:
                        status["passages"] = passage_status(conn, provider)
                expected = (provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity)
                extra = extra_status(
                    workspace_root,
                    provider,
                    only_extra=only_extra,
                    mode=mode,
                    engine=engine,
                    inventory=inventory,
                    current_cache=extra_current_cache,
                )
                status["extra"] = extra
                if extra.get("overflow"):
                    main = status["passages"]
                    status["passages"] = {
                        "state": "stale" if "stale" in (main["state"], extra["state"]) else "indexed",
                        "windows": main.get("windows", 0) + extra.get("windows", 0),
                        "extendedChunks": main.get("extendedChunks", 0) + extra.get("extendedChunks", 0),
                    }
            if only_extra and extra.get("documents"):
                return {**status, "available": True, "state": "ready", "reason": None}
            if only_extra and extra.get("state") in {"off", "indexed"}:
                return {**status, "state": "empty", "reason": "no_indexable_documents"}
            if expected not in cohorts:
                return {**status, "state": "stale", "reason": "onnx_vector_identity_mismatch"}
        except Exception as exc:
            return {**status, "state": "unavailable", "reason": str(exc)}
        return {**status, "available": True, "state": "ready", "reason": None}

    @classmethod
    def is_semantic_configured(cls, workspace_root: Path) -> bool:
        if disabled(workspace_root):
            return False
        mod = cls._load_module(workspace_root)
        if mod is None:
            return False
        try:
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
            model_path = getattr(config, "model_path", None) or getattr(config, "onnx_model", None)
            tokenizer_path = getattr(config, "tokenizer_path", None) or getattr(config, "onnx_tokenizer", None)
            return bool(model_path and tokenizer_path)
        except Exception:
            return False

    @classmethod
    def query_semantic(
        cls,
        workspace_root: Path,
        query: str,
        limit: int,
        scope: str = "all",
        *,
        allowed_paths: Collection[str] | None = None,
        covered_raw_paths: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Run read-only ONNX semantic candidate retrieval when configured and current."""
        if disabled(workspace_root):
            return [], None
        mod = cls._load_module(workspace_root)
        if mod is None:
            return [], None
        try:
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
            model_path = getattr(config, "model_path", None) or getattr(config, "onnx_model", None)
            tokenizer_path = getattr(config, "tokenizer_path", None) or getattr(config, "onnx_tokenizer", None)
            if not (model_path and tokenizer_path):
                return [], None
            with closing(mod.open_current_index(workspace_root)) as conn:
                args = argparse.Namespace(query=query, limit=max(limit * 2, 12), scope=scope)
                rows = semantic_candidates(conn, args, config, mod, allowed_paths=allowed_paths,
                                           covered_raw_paths=covered_raw_paths)
                return list(rows or []), None
        except Exception as exc:
            if covered_raw_paths is not None:
                covered_raw_paths.clear()
            return [], f"ONNX 의미 검색 폴백: {exc}"


_GRAPH_FILE_CACHE_MAX = 4096
_SOURCE_SCOPE_KEYS = ("general", "email", "wiki", "raw")


def normalize_source_scope(raw: Any) -> dict[str, bool]:
    """Validate and normalize the 2x2 chat source scope ({general, email} x {wiki, raw})."""
    if raw is None:
        return {"general": True, "email": True, "wiki": True, "raw": True}
    if not isinstance(raw, dict):
        raise ValueError("sourceScope must be an object")
    unknown = set(raw) - set(_SOURCE_SCOPE_KEYS)
    if unknown:
        raise ValueError(f"Unknown sourceScope keys: {', '.join(sorted(unknown))}")
    scope: dict[str, bool] = {}
    for key in _SOURCE_SCOPE_KEYS:
        val = raw.get(key, True)
        if type(val) is not bool:
            raise ValueError(f"sourceScope.{key} must be a boolean")
        scope[key] = val
    if not (scope["general"] or scope["email"]):
        raise ValueError("sourceScope must enable at least one domain (general or email)")
    if not (scope["wiki"] or scope["raw"]):
        raise ValueError("sourceScope must enable at least one layer (wiki or raw)")
    return scope


def is_full_source_scope(scope: dict[str, bool]) -> bool:
    return all(scope.get(key, True) for key in _SOURCE_SCOPE_KEYS)


def is_outlook_path(relative: str) -> bool:
    """Case-insensitive check for Outlook email raw or wiki paths (Windows-safe)."""
    norm = str(relative).replace("\\", "/").lstrip("/").casefold()
    return norm.startswith("raw/outlook/") or norm.startswith("wiki/outlook/")


def path_matches_source_scope(relative: str, scope: dict[str, bool]) -> bool:
    """Classify a workspace path into {general, email} x {wiki, raw}."""
    norm = str(relative).replace("\\", "/").lstrip("/")
    norm_cf = norm.casefold()
    # Shared wiki/_meta/ mixes general and email titles; exclude it when a domain is turned off.
    if norm_cf.startswith("wiki/_meta/") and not (scope.get("general", True) and scope.get("email", True)):
        return False
    is_email = is_outlook_path(norm)
    if is_email and not scope.get("email", True):
        return False
    if not is_email and not scope.get("general", True):
        return False
    is_raw = norm_cf.startswith("raw/")
    if is_raw and not scope.get("raw", True):
        return False
    if not is_raw and not scope.get("wiki", True):
        return False
    return True


def _trust_stat_only_cache() -> bool:
    """Python 3.12+ Windows st_ctime_ns is creation time, so stat tuples alone cannot detect restored-mtime edits."""
    return os.name != "nt"


class DocumentInventory(Mapping[str, Path]):
    """One request's discovery hints. Never cache file contents or read permissions."""

    def __init__(self, owner: UnifiedRetrieval, paths: dict[str, Path], *, full_workspace: bool = False) -> None:
        self.owner = owner
        self._paths = paths
        self._full_workspace = full_workspace

    def __getitem__(self, key: str) -> Path:
        return self._paths[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._paths)

    def __len__(self) -> int:
        return len(self._paths)

    @cached_property
    def by_stem(self) -> dict[str, str | None]:
        # A bare wikilink must never choose among duplicate names.
        lookup: dict[str, str | None] = {}
        for relative, path in self._paths.items():
            stem = path.stem
            lookup[stem] = None if stem in lookup else relative
        return lookup


class UnifiedRetrieval:
    """Strictly read-only retrieval across vault SQLite indexes, ONNX vectors, and Markdown surfaces."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        mode: str = "wiki",
        semantic_search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        rerank: bool = False,
        profile: str | None = None,
        candidate_observer: Callable[..., None] | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported workspace mode: {mode!r}")
        self.workspace_root = Path(workspace_root).resolve()
        self.mode = mode
        self._semantic_search_fn = semantic_search_fn
        self._candidate_observer = candidate_observer
        self.rerank = rerank
        if profile is not None and profile not in PROFILES:
            raise ValueError("Unknown local search profile")
        self.profile = profile
        self._graph_cache_lock = threading.Lock()
        self._graph_file_cache: dict[
            str, tuple[tuple[int, int, int, int, int], bytes, str, tuple[str, ...], tuple[str, ...]]
        ] = {}

    def search_profile(self) -> dict:
        if self.profile or self.mode == "project":
            config = {"id": self.profile or "baseline", "source": "session" if self.profile else "default"}
        else:
            config = load_profile(self.workspace_root)
        return {**config, "label": PROFILES[config["id"]].label, "rerank": self.rerank}

    def _safe_location(self, path: Path) -> bool:
        root = self.workspace_root
        wiki = root / "wiki"
        if not path.is_relative_to(root) or ".." in path.parts:
            return False
        current = path
        while True:
            if _linked(current):
                return False
            if current == root:
                break
            current = current.parent
        resolved = path.resolve(strict=True)
        if path.is_relative_to(wiki):
            # The workspace root is already resolved. Reject a redirected wiki
            # itself, including on Python versions without Path.is_junction().
            if path == wiki:
                return resolved == wiki
            return wiki.resolve(strict=True) == wiki and wiki in resolved.parents
        return resolved.is_relative_to(root)

    def _is_safe_regular_file(self, path: Path, *, max_bytes: int | None = MAX_FILE_BYTES) -> bool:
        try:
            if not self._safe_location(path):
                return False
            info = path.stat(follow_symlinks=False)
            return stat.S_ISREG(info.st_mode) and (max_bytes is None or info.st_size <= max_bytes)
        except (OSError, RuntimeError):
            return False

    def _admitted_relatives_for_path(self, relative: str) -> bool:
        norm = relative.replace("\\", "/").lstrip("/")
        if not norm or ".." in PurePosixPath(norm).parts:
            return False
        if self.mode == "wiki":
            return norm == "AGENTS.md" or (
                (norm.startswith("wiki/") or norm.startswith("raw/")) and norm.endswith(".md")
            )
        # project mode
        if norm in {"AGENTS.md", "README.md", "README.ko.md"}:
            return True
        if (norm.startswith("wiki/") or norm.startswith("docs/")) and norm.endswith(".md"):
            return True
        if norm.startswith(".agents/skills/") and norm.endswith("/SKILL.md"):
            return True
        return False

    def inventory(self, *, scope: str = "all") -> DocumentInventory:
        found: dict[str, Path] = {}
        if self.mode == "wiki":
            if scope == "wiki":
                roots = [self.workspace_root / "wiki"]
                singles = [self.workspace_root / "AGENTS.md"]
            elif scope == "raw":
                roots = [self.workspace_root / "raw"]
                singles = []
            else:
                roots = [self.workspace_root / "wiki", self.workspace_root / "raw"]
                singles = [self.workspace_root / "AGENTS.md"]
        else:
            if scope == "raw":
                roots = []
                singles = []
            else:
                roots = [
                    self.workspace_root / "wiki",
                    self.workspace_root / "docs",
                    self.workspace_root / ".agents" / "skills",
                ]
                singles = [
                    self.workspace_root / "AGENTS.md",
                    self.workspace_root / "README.md",
                    self.workspace_root / "README.ko.md",
                ]
        for single in singles:
            if self._is_safe_regular_file(single):
                rel = single.relative_to(self.workspace_root).as_posix()
                if self._admitted_relatives_for_path(rel):
                    found[rel] = single
        # Admission is a discovery hint. Check each directory once and only stat
        # Markdown entries. Every subsequent open still revalidates the live path.
        pending = list(roots)
        while pending:
            base = pending.pop()
            try:
                if not self._safe_location(base):
                    continue
                with os.scandir(base) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                pending.append(Path(entry.path))
                                continue
                            if not entry.name.endswith(".md"):
                                continue
                            info = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                                continue
                            path = Path(entry.path)
                            rel = path.relative_to(self.workspace_root).as_posix()
                            if rel.startswith("wiki/") and path.resolve(strict=True).parent != base:
                                continue
                            if self._admitted_relatives_for_path(rel):
                                found[rel] = path
                        except (OSError, RuntimeError):
                            continue
            except (OSError, RuntimeError):
                continue
        return DocumentInventory(self, dict(sorted(found.items())), full_workspace=(scope == "all"))

    def _request_inventory(self, inventory: DocumentInventory | None) -> DocumentInventory:
        if inventory is None:
            return self.inventory()
        if inventory.owner is not self:
            raise ValueError("Document inventory belongs to another retrieval instance")
        return inventory

    def _safe_sqlite_ro(self, db_path: Path) -> sqlite3.Connection | None:
        # SQLite reads pages on demand. The Markdown byte budget does not apply.
        if not self._is_safe_regular_file(db_path, max_bytes=None):
            return None
        for suffix in ("-wal", "-shm", "-journal"):
            if Path(str(db_path) + suffix).is_symlink():
                return None
        try:
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            return conn
        except sqlite3.Error:
            return None

    def _probe_sqlite_candidates(
        self,
        terms: list[str],
        inv: Mapping[str, Path],
        scope: str,
        limit: int,
        *,
        allowed_paths: Collection[str] | None = None,
    ) -> tuple[dict[str, str], list[str]]:
        """Probe existing read-only SQLite indexes without creating or mutating any DB."""
        hits: dict[str, str] = {}
        warnings: list[str] = []
        if not terms:
            return hits, warnings
        terms = list(dict.fromkeys([*terms, *(particle_base(term) for term in terms)]))

        for name, source_label in _INDEX_SPECS:
            db_path = self.workspace_root / "state" / f"{name}.sqlite"
            if scope == "raw" and source_label == "vault_wiki_fts":
                continue
            if scope == "wiki" and source_label == "vault_raw_fts":
                continue
            if not db_path.exists():
                continue
            conn = self._safe_sqlite_ro(db_path)
            if conn is None:
                warnings.append(f"Skipped unreadable or unsafe index: {db_path.name}")
                continue
            try:
                allowed = ""
                if allowed_paths is not None:
                    # A scalar predicate avoids SQLite's bound-parameter limit
                    # and keeps the existing global FTS rank among admitted paths.
                    conn.create_function("studio_path_allowed", 1, allowed_paths.__contains__)
                    allowed = " AND studio_path_allowed(path)"
                lookup = _fts_query(conn, restrict_paths=allowed_paths is not None)
                if lookup:
                    table, sql = lookup
                    prefix = table in {"raw_chunk_fts", "chunk_fts"}
                    match_expr = " OR ".join(
                        '"' + term.replace('"', '""') + '"' + (
                            "*" if prefix and len(term) >= 2 and identifier_matches(term, "") is None else ""
                        )
                        for term in terms
                    )
                    direct = dict.fromkeys(rel for (rel,) in conn.execute(sql, (match_expr, limit * 3)) if rel in inv)
                    # Preserve FTS rank when putting candidates ahead of the scan cap.
                    for rel in direct:
                        hits.setdefault(rel, source_label)
                    if table == "raw_chunk_fts":
                        self._probe_raw_compounds(conn, terms, hits, direct, inv, allowed_paths, source_label, limit)
                    # Studio's trigram index cannot MATCH one- or two-character queries.
                    short = [term for term in terms if len(term) < 3]
                    if table == "document_fts" and short:
                        where = " OR ".join("instr(content, ?) > 0" for _ in short)
                        for (rel,) in conn.execute(
                            f"SELECT path FROM document_fts WHERE ({where}){allowed} LIMIT ?", (*short, limit * 3)
                        ):
                            if rel in inv:
                                hits.setdefault(rel, "sqlite_literal")
                elif {"title", "path"} <= {r[1] for r in conn.execute("PRAGMA table_info(documents)")}:
                    where = " OR ".join("instr(lower(title), ?) > 0 OR instr(lower(path), ?) > 0" for _ in terms)
                    params = [val for t in terms for val in (t, t)]
                    rows = conn.execute(
                        f"SELECT path FROM documents WHERE ({where}){allowed} LIMIT ?",
                        (*params, limit * 3),
                    ).fetchall()
                    for row in rows:
                        rel = str(row[0])
                        if rel in inv and rel not in hits:
                            hits[rel] = "sqlite_metadata"
            except sqlite3.Error:
                warnings.append(f"SQLite probe fallback on {db_path.name}")
            finally:
                conn.close()
        return hits, warnings

    @staticmethod
    def _probe_raw_compounds(conn, terms, hits, direct, inv, allowed_paths, source_label, limit):
        """Try substrings for Korean and attached alphanumeric terms lacking token matches."""
        bases = list(dict.fromkeys(particle_base(term).casefold() for term in terms))
        compounds = [term for term in bases if re.fullmatch(r"[가-힣0-9a-z]{2,}", term)][:12]
        if not compounds:
            return
        allowed = " AND studio_path_allowed(d.path)" if allowed_paths is not None else ""
        conn.create_function("studio_raw_unmatched", 1, lambda path: path in inv and path not in direct)
        # LIMIT bounds the returned paths. A VM budget also bounds work when
        # a large index contains few or no matching compounds in the scope.
        budget = iter(range(512))
        conn.set_progress_handler(lambda: int(next(budget, None) is None), 1000)
        try:
            if len(direct) >= limit:
                # A common word can fill the pool while a different word has no token match.
                present = f"""SELECT 1 FROM raw_chunk_fts
                              JOIN raw_chunks c ON c.rowid = raw_chunk_fts.rowid
                              JOIN raw_documents d ON d.id = c.document_id
                              WHERE raw_chunk_fts MATCH ?{allowed} LIMIT 1"""
                compounds = [term for term in compounds if conn.execute(present, (f'"{term}"*',)).fetchone() is None]
                if not compounds:
                    return
            where = " OR ".join("instr(lower(f.content), ?) > 0" for _ in compounds)
            for (rel,) in conn.execute(
                f"""SELECT DISTINCT d.path FROM raw_chunk_fts f
                    JOIN raw_chunks c ON c.rowid = f.rowid
                    JOIN raw_documents d ON d.id = c.document_id
                    WHERE studio_raw_unmatched(d.path){allowed} AND ({where}) LIMIT ?""",
                (*compounds, max(1, limit - len(direct))),
            ):
                hits.setdefault(rel, source_label)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                raise
        finally:
            conn.set_progress_handler(None, 0)

    def _probe_semantic_candidates(
        self,
        query: str,
        inv: Mapping[str, Path],
        limit: int,
        passages: dict[str, PassageRef] | None = None,
        scope: str = "all",
        extra_hits: set[str] | None = None,
        *,
        allowed_paths: Collection[str] | None = None,
        covered_raw_paths: set[str] | None = None,
    ) -> tuple[dict[str, RankedCandidate], list[str]]:
        if not query.strip() or disabled(self.workspace_root):
            return {}, []
        warnings: list[str] = []
        raw_rows: list[dict[str, Any]] = []
        probe_limit = max(limit * 2, 12)
        if self._semantic_search_fn is not None:
            try:
                # Legacy scorer callbacks accept a count and return ranked documents.
                fetch_limit = max(probe_limit, len(self.inventory())) if allowed_paths is not None else probe_limit
                raw_rows = list(self._semantic_search_fn(query, fetch_limit) or [])
            except Exception as exc:
                warnings.append(f"ONNX 의미 검색 폴백: {exc}")
                return {}, warnings
        else:
            raw_rows, warn = WikiBootstrapBinding.query_semantic(
                self.workspace_root, query, limit, scope, allowed_paths=allowed_paths,
                covered_raw_paths=covered_raw_paths,
            )
            if warn:
                warnings.append(warn)

        hits: dict[str, RankedCandidate] = {}
        if raw_rows and raw_rows[0].get("passage_unavailable"):
            warnings.append("긴 문서 구간 색인을 확인할 수 없어 기본 벡터만 사용했습니다.")
        if raw_rows and raw_rows[0].get("extra_unavailable"):
            warnings.append("원문·추가 위키 벡터 색인을 확인할 수 없습니다. 재임베딩이 필요합니다.")
        rows = ((str(row.get("path") or "").replace("\\", "/").lstrip("/"), row) for row in raw_rows)
        admitted = ((rel, row) for rel, row in rows if rel in inv and (allowed_paths is None or rel in allowed_paths))
        if self._semantic_search_fn is not None and covered_raw_paths is not None:
            # A callback does not expose the cohort, only the rows it returned.
            admitted = list(admitted)
            covered_raw_paths.update(rel for rel, _ in admitted if rel.startswith("raw/"))
        if self._semantic_search_fn is not None and allowed_paths is not None:
            admitted = islice(admitted, probe_limit)
        for rel, row in admitted:
            score = float(row.get("semantic_score", row.get("score", 0.0)) or 0.0)
            if score <= 0.0:
                continue
            title = str(row.get("title") or inv[rel].stem)
            snippet = str(row.get("snippet") or row.get("heading_path") or "")
            existing = hits.get(rel)
            if existing is None or score > existing.score:
                if extra_hits is not None and row.get("extra_source"):
                    extra_hits.add(rel)
                if passages is not None:
                    passages.pop(rel, None)
                    if (row.get("passage_hash") and type(row.get("byte_start")) is int
                            and type(row.get("byte_end")) is int):
                        passages[rel] = PassageRef(row["byte_start"], row["byte_end"], row["passage_hash"])
                hits[rel] = RankedCandidate(
                    path=rel,
                    title=title,
                    score=score,
                    source="onnx_semantic",
                    snippet=snippet,
                    origin="primary",
                    semantic_score=score,
                )
        return hits, warnings

    def _in_scope(self, relative: str, scope: str) -> bool:
        if scope == "raw":
            return relative.startswith("raw/")
        if scope == "wiki":
            return not relative.startswith("raw/")
        return True

    def search(
        self,
        query: str,
        *,
        lexical_only: bool = False,
        limit: int = 12,
        scope: str = "all",
        max_scan_files: int = 400,
        inventory: DocumentInventory | None = None,
        prefer_recent: bool = False,
        after: str = "",
        before: str = "",
        today: date | None = None,
    ) -> SearchResult:
        terms = _extract_terms(query)
        profile = self.search_profile()
        policy = PROFILES[profile["id"]]
        trace = {"searchProfile": profile["id"], "searchProfileLabel": profile["label"]}
        if inventory is None:
            inv = self.inventory(scope=scope)
        else:
            inv = self._request_inventory(inventory)
            if scope != "all" and any(not self._in_scope(rel, scope) for rel in inv):
                inv = DocumentInventory(self, {rel: path for rel, path in inv.items() if self._in_scope(rel, scope)})
        if not inv:
            return SearchResult(candidates=[], limited=False, warnings=[],
                                metadata={**trace, "onnxUsed": False, "semanticCoverageIncomplete": False})
        filtered_subset = inventory is not None and not getattr(inventory, "_full_workspace", False)
        allowed_paths = frozenset(inv.keys()) if filtered_subset else None
        # Precision uses field scoring when the whole inventory cannot be scanned.
        technical_profile = profile["id"] in ("ko_technical", "ko_precision")
        full_technical_scan = technical_profile and len(inv) <= max_scan_files
        use_fields = profile["id"] == "ko_precision" and len(inv) > max_scan_files
        mixed = profile["id"] == "ko_mixed"
        extra_hits: set[str] = set()
        raw_paths = {rel for rel in inv if rel.startswith("raw/")}
        covered_raw_paths: set[str] = set()
        passages: dict[str, PassageRef] = {}
        t_onnx = time.perf_counter()
        if lexical_only:
            semantic_hits, sem_warnings = {}, []
            onnx_active = False
        else:
            semantic_hits, sem_warnings = self._probe_semantic_candidates(
                query, inv, max(limit, 20) if use_fields or mixed else limit, passages,
                "wiki" if self.mode == "project" else scope, extra_hits, allowed_paths=allowed_paths,
                covered_raw_paths=covered_raw_paths if raw_paths else None,
            )
            onnx_active = bool(query.strip()) and not disabled(self.workspace_root) and (
                bool(semantic_hits)
                or bool(sem_warnings)
                or self._semantic_search_fn is not None
                or WikiBootstrapBinding.is_semantic_configured(self.workspace_root)
            )
        onnx_ms = max(0, int(round((time.perf_counter() - t_onnx) * 1000)))
        if mixed:
            # Choose the lexical policy from the leading source types. Both
            # source types remain eligible throughout the single ranking pass.
            leaders = list(islice(semantic_hits, 3))
            # A single off-topic raw note must not change the policy. A
            # secondary wiki match should also lead, not just fill the tail.
            extra_led = (sum(p.startswith("raw/") for p in leaders) > len(leaders) / 2 or
                         bool(leaders and leaders[0] in extra_hits and
                              sum(p in extra_hits for p in leaders) > len(leaders) / 2))
            trace["extraLed"] = extra_led
            use_fields = extra_led or scope == "raw" or len(inv) > max_scan_files
            if not use_fields:
                semantic_hits = dict(islice(semantic_hits.items(), max(2 * limit, 12)))
            elif not extra_led and scope != "raw":
                policy = PROFILES["ko_precision"]
        if (mixed or profile["id"] == "ko_precision") and not use_fields:
            policy = PROFILES["ko_technical"]
        groups = concepts(query) if profile["id"] in ("ko_technical", "ko_precision", "ko_mixed") else ()
        precise = FieldScores(_normalize(query)) if terms and use_fields else None
        if precise and not precise.groups:
            precise = None
            policy = PROFILES["ko_technical"]
        context = SourceContext(query) if precise else None
        trace["fieldScoring"] = precise is not None
        if groups:
            # Preserve explicit Latin flags/codes, including Korean postpositions.
            terms = list(dict.fromkeys([*re.findall(r"[a-z][a-z0-9_+-]+", _normalize(query)),
                                        *(term for term in terms if len(term) > 1)]))[:16] or terms
        local = LocalScores(terms) if terms and profile["id"] != "baseline" else None
        baseline_terms = {term: particle_base(term) for term in terms} if not local else {}
        lookup = expanded_terms(terms) if local else list(dict.fromkeys([*terms, *baseline_terms.values()]))
        if groups:
            lookup = list(dict.fromkeys([*lookup, *(word for group in groups for word in group.split())]))
        if precise:
            lookup = list(dict.fromkeys(w for g in precise.groups for w in g.variants))[:70]
        probe_limit = max(limit, 55) if precise else max(limit, 24) if groups else limit
        t_fts = time.perf_counter()
        sqlite_paths = frozenset(inv) if scope != "all" and allowed_paths is None else allowed_paths
        sqlite_hits, warnings = self._probe_sqlite_candidates(lookup, inv, scope, probe_limit,
                                                             allowed_paths=sqlite_paths)
        fts_ms = max(0, int(round((time.perf_counter() - t_fts) * 1000)))
        warnings.extend(sem_warnings)

        # File names are already in the inventory. An explicitly named file
        # must still be discoverable when no index exists and the scan is capped.
        named = []
        if len(inv) > max_scan_files and ".md" in query.casefold():
            mentions = {m.casefold() for m in re.findall(r"[\w.-]+\.md\b", query, re.I)}
            named = [rel for rel, path in inv.items() if path.name.casefold() in mentions]
        if precise:
            # Bound metadata-only discovery to a fraction of the body budget.
            anchors = precise.filename_candidates(inv, max_scan_files // 5)
        elif len(inv) > max_scan_files and terms:
            # Even in index-less baseline mode, filename/stem matches must enter
            # the capped scan window ahead of unrelated alphabetical prefixes.
            norm_terms = set(particle_base(term) for term in terms if len(term) >= 2)
            scored_anchors: list[tuple[int, int, str]] = []
            for rel, path in inv.items():
                stem_cf = path.stem.casefold()
                rel_cf = rel.casefold()
                stem_tokens = {tok for tok in re.split(r"[^0-9a-zA-Z가-힣]+", stem_cf) if tok}
                exact = sum(1 for t in norm_terms if t == stem_cf or t in stem_tokens)
                partial = sum(1 for t in norm_terms if t in rel_cf)
                if exact or partial:
                    scored_anchors.append((exact, partial, rel))
            scored_anchors.sort(key=lambda item: (-item[0], -item[1], item[2]))
            anchors = [rel for _, _, rel in scored_anchors[: max(8, max_scan_files // 3)]]
        else:
            anchors = []
        after_day = _valid_iso_day(after) if after else ""
        before_day = _valid_iso_day(before) if before else ""
        has_date_window = bool(after_day or before_day)
        priority = list(dict.fromkeys([*named, *semantic_hits, *sqlite_hits, *anchors]))
        priority_set = set(priority)
        remaining_paths = [rel for rel in inv if rel not in priority_set]
        temporal_query = bool(prefer_recent or has_date_window)
        if temporal_query:
            remaining_paths = _order_paths_newest_first(inv, remaining_paths, after=after_day, before=before_day)
        if has_date_window:
            # Ensure in-window dated paths are not crowded out of the 400-file scan cap by out-of-window priority hits.
            in_win_priority = [p for p in priority if _in_date_window(_extract_path_date(p), after_day, before_day)]
            out_win_priority = [p for p in priority if p not in set(in_win_priority)]
            in_win_remaining = [p for p in remaining_paths if _in_date_window(_extract_path_date(p), after_day, before_day)]
            out_win_remaining = [p for p in remaining_paths if p not in set(in_win_remaining)]
            ordered_paths = in_win_priority + in_win_remaining + out_win_priority + out_win_remaining
        else:
            ordered_paths = priority + remaining_paths
        scan_limited = limited = len(ordered_paths) > max_scan_files
        scan_paths = ordered_paths[:max_scan_files]
        missing_raw_vectors = raw_paths - covered_raw_paths
        unscanned_raw = missing_raw_vectors.difference(scan_paths) if scan_limited else set()
        coverage_incomplete = bool(unscanned_raw) and not self._index_status(
            "raw_index", inv, required_raw_paths=unscanned_raw,
        )["fts"]

        lexical_candidates: dict[str, RankedCandidate] = {}
        lexical_term_matches: dict[str, set[str]] = {}
        doc_freq: dict[str, int] = {t: 0 for t in terms}
        doc_titles: dict[str, str] = {}
        doc_snippets: dict[str, str] = {}
        doc_dates: dict[str, str] = {}
        doc_chars: dict[str, int] = {}
        adjacency: dict[str, set[str]] = {}
        live_sqlite_hits: set[str] = set()
        scanned_count = 0
        t_scan = time.perf_counter()

        for rel in scan_paths:
            path = inv[rel]
            if not self._is_safe_regular_file(path):
                continue
            try:
                raw = path.read_bytes()
                if len(raw) > MAX_FILE_BYTES:
                    continue
                text = raw.decode("utf-8")
            except (OSError, UnicodeError):
                continue

            scanned_count += 1
            title = _extract_title(text, path.stem)
            headings = _extract_headings(text)
            norm_path = _normalize(rel)
            norm_title = _normalize(title)
            norm_headings = _normalize("\n".join(headings))
            norm_body = _normalize(text)

            doc_titles[rel] = title
            doc_dates[rel] = _extract_document_date(rel, text)
            if not precise:
                doc_snippets[rel] = _snippet(text, lookup)
            doc_chars[rel] = len(text)

            outbound = self._resolve_outbound_links(rel, text, inv)
            if outbound:
                adj_u = adjacency.setdefault(rel, set())
                for target in outbound:
                    adj_u.add(target)
                    adjacency.setdefault(target, set()).add(rel)

            if not terms:
                score = 1.0 if rel in {"wiki/_meta/index.md", "README.md", "AGENTS.md"} else 0.5
            elif local:
                score = local.observe(rel, norm_title, norm_path, norm_headings, norm_body)
                if precise:
                    precise.observe(rel, norm_title, norm_headings, norm_body, groups)
                    context.observe(rel, norm_title, norm_headings, norm_body)
                    doc_snippets[rel] = precise.preview(rel, text)
                elif groups:
                    translation = concept_score(groups, norm_title, norm_headings, norm_body)
                    if full_technical_scan:
                        translation /= 1.0 + len(norm_body) / 14000.0
                    score += translation
                if rel in sqlite_hits and score > 0:
                    live_sqlite_hits.add(rel)
                    score += 5.0
                for term in sorted(local.codes):
                    if span := identifier_span(term, text):
                        if precise:
                            precise.code_paths.add(rel)
                        doc_snippets[rel] = text[max(0, span[0] - 80):span[1] + 120]
                        break
            else:
                score = 0.0
                for term, base in baseline_terms.items():
                    matched_score = 0.0
                    for field_text, weight in ((norm_title, 60.0), (norm_path, 40.0), (norm_headings, 25.0)):
                        if term in field_text:
                            matched_score += weight
                        elif base in field_text:
                            # A stripped particle can expose a generic noun in a title.
                            matched_score += weight * .1
                    count = min(norm_body.count(term), 5)
                    matched_score += count * 5.0
                    if base != term:
                        matched_score += (min(norm_body.count(base), 5) - count) * 2.5
                    if matched_score:
                        score += matched_score
                        doc_freq[term] = doc_freq.get(term, 0) + 1
                        lexical_term_matches.setdefault(rel, set()).add(term)
                if rel in sqlite_hits and score > 0:
                    live_sqlite_hits.add(rel)
                    score += 5.0

            if precise and rel not in named and rel not in precise.code_paths:
                # Do not mix unnormalized scan counts with field scores.
                continue
            if score > 0:
                lexical_candidates[rel] = RankedCandidate(
                    path=rel,
                    title=title,
                    score=score,
                    source=sqlite_hits.get(rel, "lexical_scan"),
                    snippet=doc_snippets[rel],
                    origin="primary",
                    lexical_score=score,
                )

        scan_ms = max(0, int(round((time.perf_counter() - t_scan) * 1000)))
        channel_timings: dict[str, dict[str, Any]] = {
            "onnx": {"durationMs": onnx_ms, "hits": len(semantic_hits), "active": onnx_active},
            "fts": {"durationMs": fts_ms, "hits": len(sqlite_hits)},
            "scan": {
                "durationMs": scan_ms,
                "hits": len(lexical_candidates),
                "scanned": scanned_count,
                "total": len(ordered_paths),
                "limited": scan_limited,
            },
        }
        # Local full-text scanning is separate from SQL/vector candidate discovery
        # and from the much smaller LLM excerpt budget.
        trace.update(scanCount=scanned_count, scanTotal=len(ordered_paths), scanLimit=max_scan_files,
                     semanticCoverageIncomplete=coverage_incomplete)
        if not terms:
            t_rank = time.perf_counter()
            ranked_list = sorted(lexical_candidates.values(), key=lambda item: (-item.score, item.path))
            rank_ms = max(0, int(round((time.perf_counter() - t_rank) * 1000)))
            channel_timings["fusion"] = {"durationMs": rank_ms, "hits": min(len(ranked_list), limit), "pprBridge": False}
            if len(ranked_list) > limit:
                limited = True
            return SearchResult(
                candidates=[
                    SearchCandidate(
                        path=c.path,
                        title=c.title,
                        score=c.score,
                        source=c.source,
                        snippet=c.snippet,
                        origin=c.origin,
                    )
                    for c in ranked_list[:limit]
                ],
                limited=limited,
                warnings=warnings,
                metadata={**trace, "fusionMode": "lexical_only", "onnxUsed": False, "scanLimited": scan_limited,
                          "candidateChars": {c.path: doc_chars[c.path] for c in ranked_list[:limit]}},
                channel_timings=channel_timings,
            )

        t_rank = time.perf_counter()
        if local and policy.bm25 and not precise:
            for path, relevance in local.bm25().items():
                candidate = lexical_candidates[path]
                score = candidate.score + 20 * relevance
                lexical_candidates[path] = replace(candidate, score=score, lexical_score=score)
        if precise:
            context.finalize(adjacency)
            for path, relevance in precise.scores():
                # Keep exact product/document numbers above coincidental topical hits.
                score = relevance * context.factor(path) + (400 if path in precise.code_paths or path in named else 0)
                lexical_candidates[path] = RankedCandidate(
                    path=path, title=doc_titles[path], score=score, lexical_score=score,
                    source=sqlite_hits.get(path, "lexical_scan"), snippet=doc_snippets[path],
                )
            for path, source_label in sqlite_hits.items():
                if path in live_sqlite_hits and path not in lexical_candidates and path in doc_titles:
                    lexical_candidates[path] = RankedCandidate(
                        path=path, title=doc_titles[path], score=5.0, lexical_score=5.0,
                        source=source_label, snippet=doc_snippets.get(path, ""),
                    )
        exact_code = bool(local and local.code_hits)
        term_matches = local.tf if local else lexical_term_matches
        rank_lexical = lexical_candidates
        rank_semantic = semantic_hits
        date_filter_fallback = False
        if has_date_window:
            for path in semantic_hits:
                if path not in doc_dates:
                    doc_dates[path] = _extract_path_date(path)
            in_win_lex = {
                path: cand for path, cand in lexical_candidates.items()
                if _in_date_window(doc_dates.get(path, ""), after_day, before_day)
            }
            in_win_sem = {
                path: cand for path, cand in semantic_hits.items()
                if _in_date_window(doc_dates.get(path, ""), after_day, before_day)
            }
            if in_win_lex or in_win_sem:
                rank_lexical, rank_semantic = in_win_lex, in_win_sem
            else:
                scanned_in_win = [
                    path for path in doc_titles
                    if _in_date_window(doc_dates.get(path, ""), after_day, before_day)
                ]
                if scanned_in_win:
                    scanned_in_win.sort(key=lambda p: p)
                    scanned_in_win.sort(key=lambda p: doc_dates.get(p, ""), reverse=True)
                    rank_lexical = {
                        path: RankedCandidate(
                            path=path, title=doc_titles[path], score=1.0, lexical_score=1.0,
                            source="date_window", snippet=doc_snippets.get(path, ""),
                            date=doc_dates.get(path, ""),
                        )
                        for path in scanned_in_win[: max(limit * 2, 16)]
                    }
                    rank_semantic = {}
                else:
                    date_filter_fallback = True
        outcome = rank_sleek_v3(
            query=query,
            terms=terms,
            lexical_candidates=rank_lexical,
            semantic_candidates=rank_semantic,
            doc_freq=local.df if local else doc_freq,
            corpus_size=max(1, scanned_count),
            adjacency=adjacency,
            doc_titles=doc_titles,
            doc_snippets=doc_snippets,
            limit=limit,
            rerank=self.rerank,
            mean_idf_threshold=0 if exact_code or groups or precise else policy.idf_threshold,
            calibrate_semantic=technical_profile or (bool(precise) and policy != PROFILES["ko_mixed"]),
            lexical_weight=.75 if exact_code else policy.lexical_weight,
            ppr_min_confidence=policy.bridge_ratio,
            scr_floor_ratio=policy.anchor_floor,
            raw_vector_coverage_incomplete=bool(missing_raw_vectors),
            lexical_term_matches=term_matches,
            doc_dates=doc_dates,
            today=today,
            recency_weight=0.20 if temporal_query else 0.0,
        )
        rank_ms = max(0, int(round((time.perf_counter() - t_rank) * 1000)))
        channel_timings["fusion"] = {
            "durationMs": rank_ms,
            "hits": len(outcome.candidates),
            "pprBridge": bool(outcome.ppr_bridge_path),
        }

        # Offline diagnostics see only paths, after ranking. Never expose
        # the full candidate pool to the UI or persist it in chat records.
        if self._candidate_observer is not None:
            self._candidate_observer(query, scanned=tuple(doc_titles),
                                     lexical=tuple(lexical_candidates), semantic=tuple(semantic_hits))
        total_pool_size = len(set(lexical_candidates.keys()) | set(semantic_hits.keys()))
        if total_pool_size > limit:
            limited = True

        candidates = [
            SearchCandidate(
                path=c.path,
                title=c.title,
                score=c.score,
                source=c.source,
                snippet=c.snippet,
                origin=c.origin,
                passage=passages.get(c.path),
                lexical_focus=tuple(t for t in outcome.rare_terms if t in term_matches.get(c.path, ()))
                if c.path.startswith("raw/") else (),
                semantic_score=semantic_hits[c.path].score if c.path in semantic_hits else None,
                date=c.date or doc_dates.get(c.path, ""),
            )
            for c in outcome.candidates
        ]
        meta = {
            "scanLimited": scan_limited,
            "passageHits": sum(c.passage is not None for c in candidates),
            **({"dateFilterFallback": True} if date_filter_fallback else {}),
            **trace,
            # Keep all contributing paths through retrieval, even when fusion
            # assigns one winning lane to a document. No document body is retained.
            "candidateChars": {c.path: doc_chars[c.path] for c in candidates if c.path in doc_chars},
            "candidateSources": {
                c.path: list(dict.fromkeys(
                    [c.source] + [lane[c.path].source for lane in (lexical_candidates, semantic_hits) if c.path in lane]
                )) for c in candidates
            },
            "fusionMode": outcome.fusion_mode,
            "rerank": self.rerank,
            "meanNormIdf": round(outcome.mean_norm_idf, 4),
            "maxNormIdf": round(outcome.max_norm_idf, 4),
            "onnxUsed": bool(semantic_hits),
            "pprQualified": outcome.ppr_qualified,
            "pprConfidenceRatio": round(outcome.ppr_confidence_ratio, 4),
            "pprBridgePath": outcome.ppr_bridge_path,
            "matchedAnchors": outcome.matched_anchors,
            "missingEntities": outcome.missing_matched_entities,
            "scrSwaps": outcome.scr_swaps,
        }
        return SearchResult(
            candidates=candidates,
            limited=limited,
            warnings=warnings,
            metadata=meta,
            channel_timings=channel_timings,
        )

    def _resolve_raw_link_targets(
        self,
        relative: str,
        md_targets: tuple[str, ...],
        wiki_targets: tuple[str, ...],
        inv: DocumentInventory,
    ) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        current_dir = PurePosixPath(relative).parent

        for target in md_targets:
            joined = PurePosixPath(current_dir, target)
            parts: list[str] = []
            for part in joined.parts:
                if part in ("", "."):
                    continue
                if part == "..":
                    if parts:
                        parts.pop()
                else:
                    parts.append(part)
            candidate = "/".join(parts)
            if candidate in inv and candidate != relative and candidate not in seen:
                seen.add(candidate)
                found.append(candidate)

        for target in wiki_targets:
            if target in inv:
                candidate = target
            elif f"{target}.md" in inv:
                candidate = f"{target}.md"
            else:
                candidate = inv.by_stem.get(target)
            if candidate and candidate != relative and candidate not in seen:
                seen.add(candidate)
                found.append(candidate)

        return found

    def _resolve_outbound_links(self, relative: str, text: str, inv: DocumentInventory) -> list[str]:
        md_targets, wiki_targets = _extract_raw_link_targets(text)
        return self._resolve_raw_link_targets(relative, md_targets, wiki_targets, inv)

    def excerpt_wikilinks(self, receipt: ReadReceipt, inventory: DocumentInventory) -> list[str]:
        _, targets = _extract_raw_link_targets(receipt.excerpt)
        return self._resolve_raw_link_targets(receipt.path, (), targets, inventory)

    def read_document(
        self, relative_path: str, *, offset: int = 0, limit: int = 10000,
        focus_query: str = "", focus_hint: ReadHint = "",
        inventory: DocumentInventory | None = None,
        resolve_links: bool = True, verify_extracted: bool = False,
    ) -> ReadReceipt:
        norm = str(relative_path).replace("\\", "/").lstrip("/")
        if not self._admitted_relatives_for_path(norm):
            raise ValueError(f"Document is outside allowed {self.mode} surface: {relative_path}")
        candidate = self.workspace_root / norm
        if not self._is_safe_regular_file(candidate):
            raise FileNotFoundError(f"Document not found or unsafe: {relative_path}")
        if verify_extracted:
            raw = _read_regular_snapshot(candidate, candidate.lstat())
        else:
            raw = candidate.resolve(strict=True).read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"Document exceeds 2MB limit: {relative_path}")
        digest = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        if verify_extracted and extraction_issues(self.workspace_root, norm, companion_text=text):
            raise ValueError(f"Document extraction cannot be verified: {relative_path}")
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(int(limit), 50000))
        if not safe_offset and (focus_query or focus_hint):
            profile = self.search_profile()["id"]
            passage = focus_hint if isinstance(focus_hint, PassageRef) else None
            safe_offset = _focused_offset(text, safe_limit, focus_query, focus_hint if isinstance(focus_hint, str) else "",
                                          korean=profile != "baseline", technical=profile in ("ko_technical", "ko_precision", "ko_mixed"),
                                          precision=profile in ("ko_precision", "ko_mixed"),
                                          lexical_focus=focus_hint if isinstance(focus_hint, tuple) else ())
            if passage and len(text) > safe_limit:
                center = passage.center(raw)
                if center is not None:
                    # Never test ID boundaries on a clipped excerpt. Keep
                    # a lexical window when it already covers the central hit.
                    exact = any(identifier_span(t, text) for t in _extract_terms(focus_query))
                    near = safe_offset + safe_limit // 4 <= center < safe_offset + 3 * safe_limit // 4
                    if not exact and not near:
                        safe_offset = min(len(text) - safe_limit, max(0, center - safe_limit // 2))
        excerpt = text[safe_offset : safe_offset + safe_limit]
        excerpt_sha256 = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        links = []
        if resolve_links and ("[[" in text or "](" in text):
            inv = self._request_inventory(inventory)
            links = [
                target for target in self._resolve_outbound_links(norm, text, inv)
                if self._is_safe_regular_file(inv[target])
            ]
        return ReadReceipt(
            path=norm,
            title=_extract_title(text, candidate.stem),
            sha256=digest,
            offset=safe_offset,
            length=len(excerpt),
            total_chars=len(text),
            excerpt=excerpt,
            excerpt_sha256=excerpt_sha256,
            links=links,
            truncated=len(excerpt) < len(text),
            date=_extract_document_date(norm, text),
        )

    def verified_receipt_text(self, receipt: ReadReceipt | dict) -> tuple[str | None, str]:
        """Return the checked snapshot, so citation anchors cannot race a second read."""
        data = receipt.to_pointer_dict() if isinstance(receipt, ReadReceipt) else receipt
        path_str = str(data.get("path") or "")
        if not path_str or not self._admitted_relatives_for_path(path_str):
            return None, "outside_surface"
        target = self.workspace_root / path_str
        if not self._is_safe_regular_file(target):
            return None, "missing"
        try:
            raw = target.resolve(strict=True).read_bytes()
            if hashlib.sha256(raw).hexdigest() != data.get("sha256"):
                return None, "content_changed"
            text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            return None, "unreadable"
        offset, length = data.get("offset"), data.get("length")
        if (type(offset) is not int or type(length) is not int or offset < 0 or length <= 0
                or offset + length > len(text) or data.get("totalChars", len(text)) != len(text)):
            return None, "invalid_read_range"
        selected = text[offset:offset + length]
        claimed = receipt.excerpt if isinstance(receipt, ReadReceipt) else data.get("excerpt", selected)
        if claimed != selected or hashlib.sha256(selected.encode()).hexdigest() != data.get("excerptSha256"):
            return None, "excerpt_mismatch"
        return text, "verified"

    def verify_receipt(self, receipt: ReadReceipt | dict) -> tuple[bool, str]:
        text, status = self.verified_receipt_text(receipt)
        return text is not None, status

    def _document_digest(self, path: Path, cache: dict[Path, str] | None = None) -> str:
        if cache is not None and path in cache:
            return cache[path]
        if not self._is_safe_regular_file(path):
            raise ValueError("Document is no longer safe to fingerprint")
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("Document grew during fingerprinting")
        digest = hashlib.sha256(data).hexdigest()
        if cache is not None:
            cache[path] = digest
        return digest

    def _index_status(
        self,
        name: str,
        inv: Mapping[str, Path],
        *,
        digest_cache: dict[Path, str] | None = None,
        health_out: dict[str, Any] | None = None,
        required_raw_paths: Collection[str] | None = None,
    ) -> dict[str, Any]:
        db_path = self.workspace_root / "state" / f"{name}.sqlite"
        record = {"name": name, "state": "missing", "fts": False, "rows": 0}
        if not db_path.exists():
            return record
        conn = self._safe_sqlite_ro(db_path)
        if conn is None:
            return {**record, "state": "error"}
        try:
            with closing(conn):
                lookup = _fts_query(conn)
                if not lookup:
                    return {**record, "state": "unsupported"}
                table, _ = lookup
                fts_rows = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                if table == "chunk_fts":
                    mod = WikiBootstrapBinding._load_module(self.workspace_root)
                    if mod is None:
                        return {**record, "state": "unchecked"}
                    conn.row_factory = sqlite3.Row
                    info = mod.lightweight_health(self.workspace_root, conn)
                    if health_out is not None and name == "wiki_index":
                        health_out["wiki_index"] = info
                    record["rows"] = info["pages"]
                    current = info["state"] == "ready" and fts_rows == info["chunks"]
                elif table == "raw_chunk_fts":
                    sql = ("SELECT path, byte_size, mtime_ns, checksum FROM raw_documents" if _WINDOWS else
                           "SELECT path, byte_size, mtime_ns FROM raw_documents")
                    indexed = {row[0]: row[1:] for row in conn.execute(sql)}
                    record["rows"] = len(indexed)
                    live = {}
                    paths = required_raw_paths if required_raw_paths is not None else (
                        path for path in inv if path.startswith("raw/")
                    )
                    for path in paths:
                        file = inv[path]
                        stat_info = file.stat()
                        live[path] = (stat_info.st_size, stat_info.st_mtime_ns)
                        if _WINDOWS:
                            live[path] += (self._document_digest(file, digest_cache),)
                    chunks = conn.execute("SELECT count(*) FROM raw_chunks").fetchone()[0]
                    if required_raw_paths is not None:
                        indexed = {path: indexed.get(path) for path in live}
                    current = live == indexed and fts_rows == chunks
                elif table == "document_fts" and "stamp" in {
                    row[1] for row in conn.execute("PRAGMA table_info(documents)")
                }:
                    indexed = dict(conn.execute("SELECT path, stamp FROM documents"))
                    record["rows"] = len(indexed)
                    current = indexed.keys() == inv.keys() and fts_rows == len(indexed)
                    if current:
                        for path, file in inv.items():
                            stat_info = file.stat()
                            # Mirror StudioIndex._stamp without importing the standalone dashboard.
                            stamp = [
                                stat_info.st_dev,
                                stat_info.st_ino,
                                stat_info.st_size,
                                stat_info.st_mtime_ns,
                                stat_info.st_ctime_ns,
                            ]
                            if _WINDOWS:
                                stamp.append(self._document_digest(file, digest_cache))
                            if json.loads(indexed[path]) != stamp:
                                current = False
                                break
                else:
                    # Legacy FTS layouts remain candidate sources without a freshness claim.
                    return {**record, "state": "unchecked"}
                return {**record, "state": "current" if current else "stale",
                        "fts": current and fts_rows > 0}
        except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
            return {**record, "state": "error"}

    def get_retrieval_status(self) -> dict:
        """Read-only probe of local SQLite retrieval indexes, ONNX vectors, and document inventory."""
        inv = self.inventory()
        digest_cache: dict[Path, str] = {}
        health_out: dict[str, Any] = {}
        extra_current_cache: dict[tuple[str, tuple[str, str]], bool] = {}
        indexes = [
            self._index_status(name, inv, digest_cache=digest_cache, health_out=health_out)
            for name, _ in _INDEX_SPECS
        ]
        states = {entry["state"] for entry in indexes}
        overall = next(state for state in ("current", "stale", "error", "unchecked", "unsupported", "missing")
                       if state in states)
        any_fts = any(entry["fts"] for entry in indexes)

        if self._semantic_search_fn is not None:
            onnx_status = {
                "available": True,
                "state": "ready",
                "packages": WikiBootstrapBinding._probe_packages(),
                "modelConfigured": True,
                "modelPresent": True,
                "vectorsRows": len(inv),
                "vectors": len(inv),
                "model": "injected",
                "reason": None,
            }
        else:
            onnx_status = WikiBootstrapBinding.probe_onnx_status(
                self.workspace_root,
                mode=self.mode,
                wiki_health=health_out.get("wiki_index"),
                engine=self,
                inventory=inv,
                extra_current_cache=extra_current_cache,
            )

        return {
            "mode": self.mode,
            "root": str(self.workspace_root),
            "inventoryDocs": len(inv),
            "vectorCoverage": vector_coverage(self, inv, onnx_status, current_cache=extra_current_cache),
            "searchProfile": self.search_profile(),
            "sqlite": {
                "state": overall,
                "fts": any_fts,
                "indexes": indexes,
            },
            "onnx": onnx_status,
            "lanes": {
                "onnx": bool(onnx_status.get("available")),
                "fts": any_fts,
                "scan": True,
                "ppr_bridge": True,
                "wikilink": True,
            },
        }

    def build_knowledge_graph(self, *, max_nodes: int = 200, inventory: DocumentInventory | None = None) -> dict:
        """Build a read-only document link graph across admitted workspace documents."""
        inv = self._request_inventory(inventory)
        rel_paths = list(islice(inv, max(1, int(max_nodes))))
        selected = set(rel_paths)
        nodes_map: dict[str, dict] = {}
        edges: list[dict] = []
        seen_edges: dict[tuple[str, str], dict] = {}
        new_cache_entries: dict[
            str, tuple[tuple[int, int, int, int, int], bytes, str, tuple[str, ...], tuple[str, ...]]
        ] = {}
        with self._graph_cache_lock:
            cache_snapshot = dict(self._graph_file_cache)
        custom_link_resolver = "_resolve_outbound_links" in self.__dict__
        trust_stat_only = _trust_stat_only_cache()

        for rel in rel_paths:
            fpath = inv[rel]
            if not self._is_safe_regular_file(fpath):
                continue
            try:
                info = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            stat_key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            cached = cache_snapshot.get(rel)
            if trust_stat_only and cached is not None and cached[0] == stat_key:
                _, _, title, md_targets, wiki_targets = cached
                outbound = self._resolve_raw_link_targets(rel, md_targets, wiki_targets, inv)
            else:
                try:
                    with fpath.open("rb") as stream:
                        fd_info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(fd_info.st_mode) or fd_info.st_size > MAX_FILE_BYTES:
                            continue
                        raw = stream.read(MAX_FILE_BYTES + 1)
                    if len(raw) > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                stat_key = (
                    fd_info.st_dev,
                    fd_info.st_ino,
                    fd_info.st_size,
                    fd_info.st_mtime_ns,
                    fd_info.st_ctime_ns,
                )
                content_digest = hashlib.blake2b(raw, digest_size=16).digest()
                if cached is not None and cached[1] == content_digest and not custom_link_resolver:
                    _, _, title, md_targets, wiki_targets = cached
                    outbound = self._resolve_raw_link_targets(rel, md_targets, wiki_targets, inv)
                    if cached[0] != stat_key:
                        new_cache_entries[rel] = (stat_key, content_digest, title, md_targets, wiki_targets)
                else:
                    text = raw.decode("utf-8", errors="replace")
                    title = _extract_title(text, fpath.stem)
                    md_targets, wiki_targets = _extract_raw_link_targets(text)
                    if custom_link_resolver:
                        outbound = self._resolve_outbound_links(rel, text, inv)
                    else:
                        outbound = self._resolve_raw_link_targets(rel, md_targets, wiki_targets, inv)
                    new_cache_entries[rel] = (stat_key, content_digest, title, md_targets, wiki_targets)

            group = rel.split("/", 1)[0] if "/" in rel else "root"
            nodes_map[rel] = {"id": rel, "title": title, "group": group, "degree": 0}

            for target in outbound:
                if target not in selected or target == rel:
                    continue
                pair = (rel, target) if rel < target else (target, rel)
                existing = seen_edges.get(pair)
                if existing is not None:
                    if existing["source"] == target and existing["target"] == rel:
                        existing["bidirectional"] = True
                    continue
                edge = {"source": rel, "target": target}
                seen_edges[pair] = edge
                edges.append(edge)

        prune_cache = inventory is None or getattr(inventory, "_full_workspace", False)
        with self._graph_cache_lock:
            if new_cache_entries:
                for key, entry in new_cache_entries.items():
                    self._graph_file_cache.pop(key, None)
                    self._graph_file_cache[key] = entry
            if prune_cache:
                stale_keys = [key for key in self._graph_file_cache if key not in inv]
                for key in stale_keys:
                    self._graph_file_cache.pop(key, None)
            while len(self._graph_file_cache) > _GRAPH_FILE_CACHE_MAX:
                self._graph_file_cache.pop(next(iter(self._graph_file_cache)))

        # A discovered target may have disappeared or become unsafe before its read.
        edges = [edge for edge in edges if edge["target"] in nodes_map]
        for edge in edges:
            nodes_map[edge["source"]]["degree"] += 1
            nodes_map[edge["target"]]["degree"] += 1
        nodes = list(nodes_map.values())

        return {
            "mode": self.mode,
            "nodeCount": len(nodes),
            "edgeCount": len(edges),
            "nodes": nodes,
            "edges": edges,
        }
