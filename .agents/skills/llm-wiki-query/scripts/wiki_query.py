#!/usr/bin/env python3
"""Read-only CLI query operator for DocTology wikis (Sleek v3 + SCR-Lite + Graph Traversal)."""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
from typing import Any
import unicodedata

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sleek_ranker import RankedCandidate, rank_sleek_v3


MAX_FILE_BYTES = 2_000_000
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_BOOTSTRAP_RETRIEVAL = (
    SCRIPT_DIR.parent.parent / "llm-wiki-bootstrap" / "scripts" / "wiki_retrieval.py"
)
_LOADED_BOOTSTRAP: Any | None = None


def _norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _model_paths(config: argparse.Namespace) -> tuple[Path | None, Path | None]:
    """Use the bootstrap's resolved paths and preserve older bindings."""
    return (
        getattr(config, "model_path", None) or getattr(config, "onnx_model", None),
        getattr(config, "tokenizer_path", None) or getattr(config, "onnx_tokenizer", None),
    )


def _extract_terms(query: str) -> list[str]:
    norm = _norm(query)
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
    norm = _norm(clean)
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


class ReadOnlyVault:
    """Strict read-only accessor over a DocTology wiki repository."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = Path(repo_root).resolve()

    def _is_safe_file(self, path: Path, *, max_bytes: int | None = MAX_FILE_BYTES) -> bool:
        try:
            if path.is_symlink():
                return False
            for parent in path.parents:
                if parent == self.repo_root:
                    break
                if parent.is_symlink():
                    return False
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(self.repo_root) or not resolved.is_file():
                return False
            return max_bytes is None or resolved.stat().st_size <= max_bytes
        except OSError:
            return False

    @staticmethod
    def _is_admitted(relative: str) -> bool:
        norm = relative.replace("\\", "/").lstrip("/")
        if not norm or ".." in PurePosixPath(norm).parts:
            return False
        return norm == "AGENTS.md" or (
            (norm.startswith("wiki/") or norm.startswith("raw/")) and norm.endswith(".md")
        )

    def inventory(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        agents = self.repo_root / "AGENTS.md"
        if self._is_safe_file(agents):
            found["AGENTS.md"] = agents.resolve()
        for base in (self.repo_root / "wiki", self.repo_root / "raw"):
            if not base.exists() or base.is_symlink() or not base.is_dir():
                continue
            for path in sorted(base.rglob("*.md")):
                if not self._is_safe_file(path):
                    continue
                rel = path.resolve().relative_to(self.repo_root).as_posix()
                if self._is_admitted(rel):
                    found[rel] = path.resolve()
        return dict(sorted(found.items()))

    def _safe_sqlite_ro(self, db_path: Path) -> sqlite3.Connection | None:
        # SQLite reads pages on demand. Keep the size cap for Markdown only.
        if not self._is_safe_file(db_path, max_bytes=None):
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

    def _load_bootstrap(self) -> Any | None:
        global _LOADED_BOOTSTRAP
        if _LOADED_BOOTSTRAP is not None:
            return _LOADED_BOOTSTRAP
        local = self.repo_root / ".agents" / "skills" / "llm-wiki-bootstrap" / "scripts" / "wiki_retrieval.py"
        for candidate in (local, _BOOTSTRAP_RETRIEVAL):
            if candidate.is_file() and not candidate.is_symlink():
                scripts_dir = str(candidate.parent)
                added = False
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                    added = True
                try:
                    spec = importlib.util.spec_from_file_location("_doctology_ro_bootstrap", candidate)
                    if spec and spec.loader:
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        _LOADED_BOOTSTRAP = mod
                        return mod
                except Exception:
                    return None
                finally:
                    if added and scripts_dir in sys.path:
                        try:
                            sys.path.remove(scripts_dir)
                        except ValueError:
                            pass
        return None

    def status(self) -> dict[str, Any]:
        inv = self.inventory()
        indexes: list[dict[str, Any]] = []
        any_ready = False
        any_fts = False
        for name in ("studio_search.sqlite", "wiki_index.sqlite", "raw_index.sqlite"):
            db_path = self.repo_root / "state" / name
            if not db_path.is_file() or db_path.is_symlink():
                indexes.append({"name": name, "state": "missing", "fts": False, "rows": 0})
                continue
            conn = self._safe_sqlite_ro(db_path)
            if conn is None:
                indexes.append({"name": name, "state": "error", "fts": False, "rows": 0})
                continue
            try:
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
                }
                has_fts = any("fts" in t.lower() for t in tables)
                rows = 0
                for tbl in ("documents", "pages", "wiki_pages", "chunks"):
                    if tbl in tables:
                        rows = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                        break
                any_ready = True
                any_fts = any_fts or has_fts
                indexes.append({"name": name, "state": "current", "fts": has_fts, "rows": rows})
            except sqlite3.Error:
                indexes.append({"name": name, "state": "error", "fts": False, "rows": 0})
            finally:
                conn.close()

        pkg_names = ("onnxruntime", "tokenizers", "numpy")
        packages = {pkg: (importlib.util.find_spec(pkg) is not None) for pkg in pkg_names}
        packages["allReady"] = all(packages.values())
        onnx = {
            "available": False,
            "state": "unconfigured",
            "packages": packages,
            "modelConfigured": False,
            "modelPresent": False,
            "vectorsRows": 0,
        }
        mod = self._load_bootstrap()
        if mod is not None:
            try:
                cfg = mod.resolve_onnx_config(self.repo_root, argparse.Namespace())
                mp, tp = _model_paths(cfg)
                if mp and tp:
                    onnx["modelConfigured"] = True
                    onnx["modelPresent"] = Path(str(mp)).is_file() and Path(str(tp)).is_file()
                    info = mod.lightweight_health(self.repo_root)
                    vectors = int(info.get("semantic_vectors") or 0)
                    onnx["vectorsRows"] = vectors
                    ready = (
                        packages["allReady"]
                        and onnx["modelPresent"]
                        and info.get("state") == "ready"
                        and info.get("semantic_lane") == "ready"
                        and vectors > 0
                    )
                    onnx["available"] = ready
                    onnx["state"] = "ready" if ready else str(info.get("semantic_lane") or "unavailable")
            except Exception:
                pass

        return {
            "repoRoot": str(self.repo_root),
            "inventoryDocs": len(inv),
            "sqlite": {"state": "current" if any_ready else "missing", "fts": any_fts, "indexes": indexes},
            "onnx": onnx,
        }

    @staticmethod
    def _stem_index(inv: dict[str, Path]) -> dict[str, list[str]]:
        """Keep ambiguous names and build only once per scoped request."""
        by_stem: dict[str, list[str]] = {}
        for rel in inv:
            by_stem.setdefault(PurePosixPath(rel).stem, []).append(rel)
        return by_stem

    def _resolve_outbound_links(
        self, relative: str, text: str, inv: dict[str, Path], by_stem: dict[str, list[str]],
    ) -> list[str]:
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
            cand = "/".join(parts)
            if cand in inv and cand != relative and cand not in seen:
                seen.add(cand)
                found.append(cand)

        for match in _WIKI_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target:
                continue
            cands = []
            if target in inv:
                cands = [target]
            elif f"{target}.md" in inv:
                cands = [f"{target}.md"]
            elif target in by_stem and len(by_stem[target]) == 1:
                cands = by_stem[target]
            for cand in cands:
                if cand != relative and cand not in seen:
                    seen.add(cand)
                    found.append(cand)
        return found

    def read_evidence(self, relative_path: str, *, offset: int = 0, limit: int = 8000, verify_sha: str = "") -> dict[str, Any]:
        norm = relative_path.replace("\\", "/").lstrip("/")
        if not self._is_admitted(norm):
            raise ValueError(f"Path outside wiki/raw surface: {relative_path}")
        target = self.repo_root / norm
        if not self._is_safe_file(target):
            raise FileNotFoundError(f"Document not found or unsafe: {relative_path}")
        raw = target.resolve(strict=True).read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        safe_off = max(0, int(offset))
        safe_lim = max(1, min(int(limit), 50000))
        excerpt = text[safe_off : safe_off + safe_lim]
        receipt: dict[str, Any] = {
            "path": norm,
            "title": _extract_title(text, Path(norm).stem),
            "sha256": sha,
            "offset": safe_off,
            "length": len(excerpt),
            "totalChars": len(text),
            "excerptSha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
            "truncated": (safe_off + len(excerpt)) < len(text),
            "excerpt": excerpt,
        }
        if verify_sha:
            receipt["shaMatch"] = sha == verify_sha
        return receipt

    def build_graph(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        inv = self.inventory()
        by_stem = self._stem_index(inv)
        outbound: dict[str, list[str]] = {rel: [] for rel in inv}
        inbound: dict[str, list[str]] = {rel: [] for rel in inv}
        for rel, path in inv.items():
            try:
                text = path.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                continue
            links = self._resolve_outbound_links(rel, text, inv, by_stem)
            outbound[rel] = links
            for dst in links:
                inbound.setdefault(dst, []).append(rel)
        return outbound, inbound

    def neighbors(self, relative_path: str, *, direction: str = "both", limit: int = 20) -> dict[str, Any]:
        norm = relative_path.replace("\\", "/").lstrip("/")
        outbound, inbound = self.build_graph()
        if norm not in outbound:
            raise FileNotFoundError(f"Document not in vault inventory: {relative_path}")
        out_list = outbound.get(norm, []) if direction in {"both", "out"} else []
        in_list = inbound.get(norm, []) if direction in {"both", "in"} else []
        return {
            "path": norm,
            "direction": direction,
            "outbound": out_list[:limit],
            "inbound": in_list[:limit],
        }

    def shortest_path(self, src_path: str, dst_path: str, *, max_hops: int = 3) -> dict[str, Any]:
        src = src_path.replace("\\", "/").lstrip("/")
        dst = dst_path.replace("\\", "/").lstrip("/")
        outbound, inbound = self.build_graph()
        if src not in outbound or dst not in outbound:
            raise FileNotFoundError("Source or destination path not found in vault inventory")
        if src == dst:
            return {"from": src, "to": dst, "found": True, "hops": 0, "path": [src]}

        adj: dict[str, list[str]] = {}
        for node in outbound:
            merged = sorted(set(outbound[node]) | set(inbound[node]))
            adj[node] = merged

        queue: deque[tuple[str, list[str]]] = deque([(src, [src])])
        visited = {src}
        while queue:
            cur, trail = queue.popleft()
            if len(trail) - 1 >= max_hops:
                continue
            for nxt in adj.get(cur, []):
                if nxt == dst:
                    full = trail + [dst]
                    return {"from": src, "to": dst, "found": True, "hops": len(full) - 1, "path": full}
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, trail + [nxt]))
        return {"from": src, "to": dst, "found": False, "hops": None, "path": []}

    def ask(self, query: str, *, scope: str = "all", limit: int = 8, read_top: int = 4) -> dict[str, Any]:
        terms = _extract_terms(query)
        inv = {
            rel: path
            for rel, path in self.inventory().items()
            if scope == "all"
            or (scope == "raw" and rel.startswith("raw/"))
            or (scope == "wiki" and not rel.startswith("raw/"))
        }
        if not inv:
            return {"query": query, "candidates": [], "receipts": [], "metadata": {}}

        by_stem = self._stem_index(inv)
        warnings: list[str] = []
        semantic_hits: dict[str, RankedCandidate] = {}
        mod = self._load_bootstrap()
        if mod is not None:
            try:
                cfg = mod.resolve_onnx_config(self.repo_root, argparse.Namespace())
                if all(_model_paths(cfg)):
                    with closing(mod.open_current_index(self.repo_root)) as conn:
                        rows = mod.semantic_candidates(
                            conn,
                            argparse.Namespace(query=query, limit=max(limit * 2, 12)),
                            cfg,
                            frozenset(),
                        )
                        for row in rows or []:
                            rel = str(row.get("path") or "").replace("\\", "/").lstrip("/")
                            sc = float(row.get("semantic_score", 0.0) or 0.0)
                            if rel in inv and sc > 0.0:
                                semantic_hits[rel] = RankedCandidate(
                                    path=rel,
                                    title=str(row.get("title") or inv[rel].stem),
                                    score=sc,
                                    source="onnx_semantic",
                                    snippet=str(row.get("heading_path") or ""),
                                    semantic_score=sc,
                                )
            except Exception as exc:
                warnings.append(f"ONNX 폴백: {exc}")

        lexical_candidates: dict[str, RankedCandidate] = {}
        doc_freq: dict[str, int] = {t: 0 for t in terms}
        doc_titles: dict[str, str] = {}
        doc_snippets: dict[str, str] = {}
        adjacency: dict[str, set[str]] = {}
        scanned = 0

        for rel, path in inv.items():
            try:
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeError):
                continue
            scanned += 1
            title = _extract_title(text, path.stem)
            headings = _extract_headings(text)
            doc_titles[rel] = title
            doc_snippets[rel] = _snippet(text, terms)
            for dst in self._resolve_outbound_links(rel, text, inv, by_stem):
                adjacency.setdefault(rel, set()).add(dst)
                adjacency.setdefault(dst, set()).add(rel)

            score = 0.0
            norm_title = _norm(title)
            norm_path = _norm(rel)
            norm_headings = _norm("\n".join(headings))
            norm_body = _norm(text)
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
                cnt = norm_body.count(term)
                if cnt > 0:
                    score += min(cnt, 5) * 5.0
                    in_doc = True
                if in_doc:
                    doc_freq[term] = doc_freq.get(term, 0) + 1
            if score > 0:
                lexical_candidates[rel] = RankedCandidate(
                    path=rel,
                    title=title,
                    score=score,
                    source="lexical_scan",
                    snippet=doc_snippets[rel],
                    lexical_score=score,
                )

        outcome = rank_sleek_v3(
            query=query,
            terms=terms,
            lexical_candidates=lexical_candidates,
            semantic_candidates=semantic_hits,
            doc_freq=doc_freq,
            corpus_size=max(1, scanned),
            adjacency=adjacency,
            doc_titles=doc_titles,
            doc_snippets=doc_snippets,
            limit=limit,
        )

        receipts: list[dict[str, Any]] = []
        for cand in outcome.candidates[: max(0, read_top)]:
            try:
                receipts.append(self.read_evidence(cand.path, limit=4000))
            except Exception:
                continue

        return {
            "query": query,
            "candidates": [
                {
                    "path": c.path,
                    "title": c.title,
                    "score": round(c.score, 4),
                    "source": c.source,
                    "origin": c.origin,
                    "snippet": c.snippet,
                }
                for c in outcome.candidates
            ],
            "receipts": receipts,
            "warnings": warnings,
            "metadata": {
                "fusionMode": outcome.fusion_mode,
                "meanNormIdf": round(outcome.mean_norm_idf, 4),
                "onnxUsed": bool(semantic_hits),
                "pprQualified": outcome.ppr_qualified,
                "pprBridgePath": outcome.ppr_bridge_path,
                "matchedAnchors": outcome.matched_anchors,
                "missingEntities": outcome.missing_matched_entities,
                "scrSwaps": outcome.scr_swaps,
            },
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect read-only SQLite and ONNX readiness")
    p_status.add_argument("--repo-root", type=Path, required=True)
    p_status.add_argument("--json", action="store_true")

    p_ask = sub.add_parser("ask", help="Run Sleek v3 + SCR-Lite hybrid wiki query")
    p_ask.add_argument("--repo-root", type=Path, required=True)
    p_ask.add_argument("--query", required=True)
    p_ask.add_argument("--scope", choices=("all", "wiki", "raw"), default="all")
    p_ask.add_argument("--limit", type=int, default=8)
    p_ask.add_argument("--read-top", type=int, default=4)
    p_ask.add_argument("--json", action="store_true")

    p_nbr = sub.add_parser("neighbors", help="List 1-hop inbound/outbound wiki links")
    p_nbr.add_argument("--repo-root", type=Path, required=True)
    p_nbr.add_argument("--path", required=True)
    p_nbr.add_argument("--direction", choices=("both", "in", "out"), default="both")
    p_nbr.add_argument("--limit", type=int, default=20)
    p_nbr.add_argument("--json", action="store_true")

    p_path = sub.add_parser("path", help="Find shortest link path between two wiki pages")
    p_path.add_argument("--repo-root", type=Path, required=True)
    p_path.add_argument("--from-path", required=True)
    p_path.add_argument("--to-path", required=True)
    p_path.add_argument("--max-hops", type=int, default=3)
    p_path.add_argument("--json", action="store_true")

    p_ev = sub.add_parser("evidence", help="Read and SHA-256 verify exact source excerpts")
    p_ev.add_argument("--repo-root", type=Path, required=True)
    p_ev.add_argument("--paths", nargs="+", required=True)
    p_ev.add_argument("--verify-sha", default="")
    p_ev.add_argument("--offset", type=int, default=0)
    p_ev.add_argument("--limit", type=int, default=8000)
    p_ev.add_argument("--json", action="store_true")

    args = parser.parse_args()
    vault = ReadOnlyVault(args.repo_root)

    if args.command == "status":
        payload = vault.status()
    elif args.command == "ask":
        payload = vault.ask(args.query, scope=args.scope, limit=args.limit, read_top=args.read_top)
    elif args.command == "neighbors":
        payload = vault.neighbors(args.path, direction=args.direction, limit=args.limit)
    elif args.command == "path":
        payload = vault.shortest_path(args.from_path, args.to_path, max_hops=args.max_hops)
    else:
        payload = {
            "receipts": [
                vault.read_evidence(p, offset=args.offset, limit=args.limit, verify_sha=args.verify_sha)
                for p in args.paths
            ]
        }

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
