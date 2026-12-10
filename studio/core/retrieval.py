"""Read-only unified retrieval across vault SQLite indexes, ONNX vectors, and canonical Markdown."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import importlib.util
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
from typing import Any, Callable
import unicodedata

from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3


MAX_FILE_BYTES = 2_000_000
VALID_MODES = {"wiki", "project"}
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_REPO_SKILL_RETRIEVAL = (
    Path(__file__).resolve().parent.parent.parent
    / ".agents"
    / "skills"
    / "llm-wiki-bootstrap"
    / "scripts"
    / "wiki_retrieval.py"
)
_LOADED_BOOTSTRAP_MODULES: dict[str, Any] = {}


@dataclass(frozen=True, slots=True)
class SearchCandidate:
    path: str
    title: str
    score: float
    source: str
    snippet: str = ""
    origin: str = "primary"


@dataclass(frozen=True, slots=True)
class SearchResult:
    candidates: list[SearchCandidate]
    limited: bool = False
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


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

    def to_pointer_dict(self) -> dict:
        return {
            "path": self.path,
            "title": self.title,
            "sha256": self.sha256,
            "offset": self.offset,
            "length": self.length,
            "totalChars": self.total_chars,
            "excerptSha256": self.excerpt_sha256,
            "truncated": self.truncated,
        }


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


class WikiBootstrapBinding:
    """One-way read-only adapter to llm-wiki-bootstrap's wiki_retrieval.py."""

    @staticmethod
    def _resolve_script(workspace_root: Path) -> Path | None:
        local = workspace_root / ".agents" / "skills" / "llm-wiki-bootstrap" / "scripts" / "wiki_retrieval.py"
        for candidate in (local, _REPO_SKILL_RETRIEVAL):
            try:
                if candidate.is_file() and not candidate.is_symlink():
                    return candidate.resolve()
            except OSError:
                continue
        return None

    @classmethod
    def _load_module(cls, workspace_root: Path) -> Any | None:
        script = cls._resolve_script(workspace_root)
        if script is None:
            return None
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
            spec = importlib.util.spec_from_file_location("_doctology_wiki_retrieval_ro", script)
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
                try:
                    sys.path.remove(scripts_dir)
                except ValueError:
                    pass

    @staticmethod
    def _probe_packages() -> dict[str, bool]:
        has_ort = importlib.util.find_spec("onnxruntime") is not None
        has_tok = importlib.util.find_spec("tokenizers") is not None
        has_np = importlib.util.find_spec("numpy") is not None
        return {
            "onnxruntime": has_ort,
            "tokenizers": has_tok,
            "numpy": has_np,
            "allReady": has_ort and has_tok and has_np,
        }

    @classmethod
    def probe_onnx_status(cls, workspace_root: Path) -> dict[str, Any]:
        """Non-throwing read-only probe of ONNX packages, model config, files, and vector cohort."""
        packages = cls._probe_packages()
        mod = cls._load_module(workspace_root)
        if mod is None:
            return {
                "available": False,
                "state": "unavailable",
                "packages": packages,
                "modelConfigured": False,
                "modelPresent": False,
                "vectorsRows": 0,
                "vectors": 0,
                "model": None,
                "reason": "skill_binding_missing",
            }
        try:
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
        except Exception as exc:
            return {
                "available": False,
                "state": "unconfigured",
                "packages": packages,
                "modelConfigured": False,
                "modelPresent": False,
                "vectorsRows": 0,
                "vectors": 0,
                "model": None,
                "reason": str(exc),
            }
        model_path = getattr(config, "onnx_model", None)
        tokenizer_path = getattr(config, "onnx_tokenizer", None)
        model_name = Path(str(model_path)).name if model_path else None
        model_configured = bool(model_path and tokenizer_path)
        model_present = False
        if model_configured:
            try:
                mp = Path(str(model_path))
                tp = Path(str(tokenizer_path))
                model_present = mp.is_file() and tp.is_file()
            except OSError:
                model_present = False
        if not model_configured:
            return {
                "available": False,
                "state": "unconfigured",
                "packages": packages,
                "modelConfigured": False,
                "modelPresent": False,
                "vectorsRows": 0,
                "vectors": 0,
                "model": model_name,
                "reason": "onnx_not_configured",
            }
        try:
            info = mod.lightweight_health(workspace_root)
        except Exception as exc:
            return {
                "available": False,
                "state": "missing",
                "packages": packages,
                "modelConfigured": True,
                "modelPresent": model_present,
                "vectorsRows": 0,
                "vectors": 0,
                "model": model_name,
                "reason": str(exc),
            }
        index_state = str(info.get("state") or "stale")
        semantic_lane = str(info.get("semantic_lane") or "unavailable")
        vectors = int(info.get("semantic_vectors") or 0)
        ready = (
            packages["allReady"]
            and model_present
            and index_state == "ready"
            and semantic_lane == "ready"
            and vectors > 0
        )
        return {
            "available": ready,
            "state": "ready" if ready else ("stale" if index_state != "ready" else semantic_lane),
            "packages": packages,
            "modelConfigured": True,
            "modelPresent": model_present,
            "vectorsRows": vectors,
            "vectors": vectors,
            "model": model_name,
            "reason": None if ready else f"packages={packages['allReady']},modelPresent={model_present},index={index_state},semantic={semantic_lane}",
        }

    @classmethod
    def query_semantic(
        cls,
        workspace_root: Path,
        query: str,
        limit: int,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Run read-only ONNX semantic candidate retrieval when configured and current."""
        mod = cls._load_module(workspace_root)
        if mod is None:
            return [], None
        try:
            config = mod.resolve_onnx_config(workspace_root, argparse.Namespace())
            if not getattr(config, "onnx_model", None) or not getattr(config, "onnx_tokenizer", None):
                return [], None
            with closing(mod.open_current_index(workspace_root)) as conn:
                args = argparse.Namespace(query=query, limit=max(limit * 2, 12))
                rows = mod.semantic_candidates(conn, args, config, frozenset())
                return list(rows or []), None
        except Exception as exc:
            return [], f"ONNX 의미 검색 폴백: {exc}"


class UnifiedRetrieval:
    """Strictly read-only retrieval across vault SQLite indexes, ONNX vectors, and Markdown surfaces."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        mode: str = "wiki",
        semantic_search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported workspace mode: {mode!r}")
        self.workspace_root = Path(workspace_root).resolve()
        self.mode = mode
        self._semantic_search_fn = semantic_search_fn

    def _is_safe_regular_file(self, path: Path) -> bool:
        try:
            if path.is_symlink():
                return False
            for parent in path.parents:
                if parent == self.workspace_root:
                    break
                if parent.is_symlink():
                    return False
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(self.workspace_root):
                return False
            if not resolved.is_file():
                return False
            if resolved.stat().st_size > MAX_FILE_BYTES:
                return False
            return True
        except OSError:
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

    def inventory(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        if self.mode == "wiki":
            roots = [self.workspace_root / "wiki", self.workspace_root / "raw"]
            singles = [self.workspace_root / "AGENTS.md"]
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
                rel = single.resolve().relative_to(self.workspace_root).as_posix()
                if self._admitted_relatives_for_path(rel):
                    found[rel] = single.resolve()
        for base in roots:
            if not base.exists() or base.is_symlink() or not base.is_dir():
                continue
            for path in sorted(base.rglob("*.md")):
                if not self._is_safe_regular_file(path):
                    continue
                rel = path.resolve().relative_to(self.workspace_root).as_posix()
                if self._admitted_relatives_for_path(rel):
                    found[rel] = path.resolve()
        return dict(sorted(found.items()))

    def _safe_sqlite_ro(self, db_path: Path) -> sqlite3.Connection | None:
        if not self._is_safe_regular_file(db_path):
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
        inv: dict[str, Path],
        scope: str,
        limit: int,
    ) -> tuple[dict[str, str], list[str]]:
        """Probe existing read-only SQLite indexes without creating or mutating any DB."""
        hits: dict[str, str] = {}
        warnings: list[str] = []
        if not terms:
            return hits, warnings

        specs = [
            (self.workspace_root / "state" / "studio_search.sqlite", "studio_fts"),
            (self.workspace_root / "state" / "wiki_index.sqlite", "vault_wiki_fts"),
            (self.workspace_root / "state" / "raw_index.sqlite", "vault_raw_fts"),
        ]
        for db_path, source_label in specs:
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
                tables = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
                }
                long_terms = [t for t in terms if len(t) >= 3]
                if "document_fts" in tables and long_terms:
                    match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
                    rows = conn.execute(
                        "SELECT path FROM document_fts WHERE document_fts MATCH ? LIMIT ?",
                        (match_expr, limit * 3),
                    ).fetchall()
                    for row in rows:
                        rel = str(row[0])
                        if rel in inv and rel not in hits:
                            hits[rel] = source_label
                elif "chunks_fts" in tables and long_terms:
                    match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
                    rows = conn.execute(
                        "SELECT DISTINCT path FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT ?",
                        (match_expr, limit * 3),
                    ).fetchall()
                    for row in rows:
                        rel = str(row[0])
                        if rel in inv and rel not in hits:
                            hits[rel] = source_label
                elif "documents" in tables:
                    where = " OR ".join("instr(lower(title), ?) > 0 OR instr(lower(path), ?) > 0" for _ in terms)
                    params = [val for t in terms for val in (t, t)]
                    rows = conn.execute(
                        f"SELECT path FROM documents WHERE ({where}) LIMIT ?",
                        (*params, limit * 3),
                    ).fetchall()
                    for row in rows:
                        rel = str(row[0])
                        if rel in inv and rel not in hits:
                            hits[rel] = source_label
            except sqlite3.Error:
                warnings.append(f"SQLite probe fallback on {db_path.name}")
            finally:
                conn.close()
        return hits, warnings

    def _probe_semantic_candidates(
        self,
        query: str,
        inv: dict[str, Path],
        limit: int,
    ) -> tuple[dict[str, RankedCandidate], list[str]]:
        if not query.strip():
            return {}, []
        warnings: list[str] = []
        raw_rows: list[dict[str, Any]] = []
        if self._semantic_search_fn is not None:
            try:
                raw_rows = list(self._semantic_search_fn(query, max(limit * 2, 12)) or [])
            except Exception as exc:
                warnings.append(f"ONNX 의미 검색 폴백: {exc}")
                return {}, warnings
        else:
            raw_rows, warn = WikiBootstrapBinding.query_semantic(self.workspace_root, query, limit)
            if warn:
                warnings.append(warn)

        hits: dict[str, RankedCandidate] = {}
        for row in raw_rows:
            rel = str(row.get("path") or "").replace("\\", "/").lstrip("/")
            if rel not in inv:
                continue
            score = float(row.get("semantic_score", row.get("score", 0.0)) or 0.0)
            if score <= 0.0:
                continue
            title = str(row.get("title") or inv[rel].stem)
            snippet = str(row.get("snippet") or row.get("heading_path") or "")
            existing = hits.get(rel)
            if existing is None or score > existing.score:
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
        limit: int = 12,
        scope: str = "all",
        max_scan_files: int = 400,
    ) -> SearchResult:
        terms = _extract_terms(query)
        inv = {rel: path for rel, path in self.inventory().items() if self._in_scope(rel, scope)}
        if not inv:
            return SearchResult(candidates=[], limited=False, warnings=[], metadata={})

        sqlite_hits, warnings = self._probe_sqlite_candidates(terms, inv, scope, limit)
        semantic_hits, sem_warnings = self._probe_semantic_candidates(query, inv, limit)
        warnings.extend(sem_warnings)

        # Deterministic scan order: semantic + SQLite hits first, then remaining inventory within budget.
        priority = list(semantic_hits.keys()) + [rel for rel in sqlite_hits if rel not in semantic_hits]
        priority_set = set(priority)
        ordered_paths = priority + [rel for rel in inv if rel not in priority_set]
        limited = len(ordered_paths) > max_scan_files
        scan_paths = ordered_paths[:max_scan_files]

        lexical_candidates: dict[str, RankedCandidate] = {}
        doc_freq: dict[str, int] = {t: 0 for t in terms}
        doc_titles: dict[str, str] = {}
        doc_snippets: dict[str, str] = {}
        adjacency: dict[str, set[str]] = {}
        scanned_count = 0

        for rel in scan_paths:
            path = inv[rel]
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
            doc_snippets[rel] = _snippet(text, terms)

            outbound = self._resolve_outbound_links(rel, text, inv)
            if outbound:
                adj_u = adjacency.setdefault(rel, set())
                for target in outbound:
                    adj_u.add(target)
                    adjacency.setdefault(target, set()).add(rel)

            if not terms:
                score = 1.0 if rel in {"wiki/_meta/index.md", "README.md", "AGENTS.md"} else 0.5
            else:
                score = 0.0
                for term in terms:
                    in_doc = False
                    if term in norm_title:
                        score += 60.0
                        in_doc = True
                    if term in norm_path:
                        score += 40.0
                        in_doc = True
                    if term in norm_headings:
                        score += 25.0
                        in_doc = True
                    count = norm_body.count(term)
                    if count > 0:
                        score += min(count, 5) * 5.0
                        in_doc = True
                    if in_doc:
                        doc_freq[term] = doc_freq.get(term, 0) + 1
                if rel in sqlite_hits and score > 0:
                    score += 5.0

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

        if not terms:
            ranked_list = sorted(lexical_candidates.values(), key=lambda item: (-item.score, item.path))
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
                metadata={"fusionMode": "lexical_only", "onnxUsed": False},
            )

        outcome = rank_sleek_v3(
            query=query,
            terms=terms,
            lexical_candidates=lexical_candidates,
            semantic_candidates=semantic_hits,
            doc_freq=doc_freq,
            corpus_size=max(1, scanned_count),
            adjacency=adjacency,
            doc_titles=doc_titles,
            doc_snippets=doc_snippets,
            limit=limit,
        )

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
            )
            for c in outcome.candidates
        ]
        meta = {
            "fusionMode": outcome.fusion_mode,
            "meanNormIdf": round(outcome.mean_norm_idf, 4),
            "onnxUsed": bool(semantic_hits),
            "pprQualified": outcome.ppr_qualified,
            "pprConfidenceRatio": round(outcome.ppr_confidence_ratio, 4),
            "pprBridgePath": outcome.ppr_bridge_path,
            "matchedAnchors": outcome.matched_anchors,
            "missingEntities": outcome.missing_matched_entities,
            "scrSwaps": outcome.scr_swaps,
        }
        return SearchResult(candidates=candidates, limited=limited, warnings=warnings, metadata=meta)

    def _resolve_outbound_links(self, relative: str, text: str, inv: dict[str, Path]) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        current_dir = PurePosixPath(relative).parent

        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:")):
                continue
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

        by_stem: dict[str, list[str]] = {}
        for rel in inv:
            stem = PurePosixPath(rel).stem
            by_stem.setdefault(stem, []).append(rel)

        for match in _WIKI_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target:
                continue
            candidates = []
            if target in inv:
                candidates = [target]
            elif f"{target}.md" in inv:
                candidates = [f"{target}.md"]
            elif target in by_stem and len(by_stem[target]) == 1:
                candidates = by_stem[target]
            for candidate in candidates:
                if candidate != relative and candidate not in seen:
                    seen.add(candidate)
                    found.append(candidate)

        return found

    def read_document(self, relative_path: str, *, offset: int = 0, limit: int = 10000) -> ReadReceipt:
        norm = str(relative_path).replace("\\", "/").lstrip("/")
        if not self._admitted_relatives_for_path(norm):
            raise ValueError(f"Document is outside allowed {self.mode} surface: {relative_path}")
        candidate = self.workspace_root / norm
        if not self._is_safe_regular_file(candidate):
            raise FileNotFoundError(f"Document not found or unsafe: {relative_path}")
        resolved = candidate.resolve(strict=True)
        raw = resolved.read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"Document exceeds 2MB limit: {relative_path}")
        digest = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(int(limit), 50000))
        excerpt = text[safe_offset : safe_offset + safe_limit]
        excerpt_sha256 = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        inv = self.inventory()
        links = self._resolve_outbound_links(norm, text, inv)
        return ReadReceipt(
            path=norm,
            title=_extract_title(text, resolved.stem),
            sha256=digest,
            offset=safe_offset,
            length=len(excerpt),
            total_chars=len(text),
            excerpt=excerpt,
            excerpt_sha256=excerpt_sha256,
            links=links,
            truncated=(safe_offset + len(excerpt)) < len(text),
        )

    def verify_receipt(self, receipt: ReadReceipt | dict) -> tuple[bool, str]:
        path_str = receipt.path if isinstance(receipt, ReadReceipt) else str(receipt.get("path") or "")
        expected_sha = receipt.sha256 if isinstance(receipt, ReadReceipt) else str(receipt.get("sha256") or "")
        if not path_str or not self._admitted_relatives_for_path(path_str):
            return False, "outside_surface"
        target = self.workspace_root / path_str
        if not self._is_safe_regular_file(target):
            return False, "missing"
        try:
            current_sha = hashlib.sha256(target.resolve(strict=True).read_bytes()).hexdigest()
        except OSError:
            return False, "unreadable"
        if current_sha != expected_sha:
            return False, "content_changed"
        return True, "verified"

    def get_retrieval_status(self) -> dict:
        """Read-only probe of local SQLite retrieval indexes, ONNX vectors, and document inventory."""
        inv = self.inventory()
        candidates = (
            ("studio_search", self.workspace_root / "state" / "studio_search.sqlite"),
            ("wiki_index", self.workspace_root / "state" / "wiki_index.sqlite"),
            ("raw_index", self.workspace_root / "state" / "raw_index.sqlite"),
        )
        indexes: list[dict] = []
        any_ready = False
        any_fts = False

        for name, db_path in candidates:
            if not db_path.is_file() or db_path.is_symlink():
                indexes.append({"name": name, "state": "missing", "fts": False, "rows": 0})
                continue
            try:
                uri = f"file:{db_path.resolve()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=1.0)
                try:
                    conn.execute("PRAGMA trusted_schema=OFF")
                    tables = {
                        row[0]
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                        ).fetchall()
                    }
                    has_fts = any("fts" in t.lower() for t in tables)
                    row_count = 0
                    for table in ("documents", "pages", "wiki_pages", "chunks"):
                        if table in tables:
                            row_count = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                            break
                    any_ready = True
                    any_fts = any_fts or has_fts
                    indexes.append({"name": name, "state": "current", "fts": has_fts, "rows": row_count})
                finally:
                    conn.close()
            except sqlite3.Error:
                indexes.append({"name": name, "state": "error", "fts": False, "rows": 0})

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
            onnx_status = WikiBootstrapBinding.probe_onnx_status(self.workspace_root)

        return {
            "mode": self.mode,
            "root": str(self.workspace_root),
            "inventoryDocs": len(inv),
            "sqlite": {
                "state": "current" if any_ready else "missing",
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

    def build_knowledge_graph(self, *, max_nodes: int = 200) -> dict:
        """Build a read-only document link graph across admitted workspace documents."""
        inv = self.inventory()
        rel_paths = sorted(inv.keys())[: max(1, int(max_nodes))]
        selected = set(rel_paths)
        nodes_map: dict[str, dict] = {}
        edges: list[dict] = []
        seen_edges: set[tuple[str, str]] = set()
        degrees: dict[str, int] = {p: 0 for p in rel_paths}

        for rel in rel_paths:
            fpath = inv[rel]
            if not self._is_safe_regular_file(fpath):
                continue
            try:
                raw = fpath.read_bytes()
                if len(raw) > MAX_FILE_BYTES:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            title = _extract_title(text, fpath.stem)
            group = rel.split("/", 1)[0] if "/" in rel else "root"
            nodes_map[rel] = {"id": rel, "title": title, "group": group, "degree": 0}

            outbound = self._resolve_outbound_links(rel, text, inv)
            for target in outbound:
                if target not in selected or target == rel:
                    continue
                pair = (rel, target) if rel < target else (target, rel)
                if pair in seen_edges:
                    continue
                seen_edges.add(pair)
                edges.append({"source": rel, "target": target})
                degrees[rel] = degrees.get(rel, 0) + 1
                degrees[target] = degrees.get(target, 0) + 1

        nodes = []
        for rel, node in nodes_map.items():
            node["degree"] = degrees.get(rel, 0)
            nodes.append(node)

        return {
            "mode": self.mode,
            "nodeCount": len(nodes),
            "edgeCount": len(edges),
            "nodes": nodes,
            "edges": edges,
        }
