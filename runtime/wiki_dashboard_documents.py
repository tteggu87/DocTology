"""Document catalog helpers for the loop-owned Wiki Studio dashboard."""
from __future__ import annotations

import hashlib
import copy
from collections import OrderedDict
import os
import threading
import stat as stat_types
import json
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import unquote, urlparse


_WINDOWS = os.name == "nt"


def _content_stamp(root: Path, path: Path) -> tuple[str, ...]:
    """Windows creation time alone misses same-size edits with restored mtime."""
    if not _WINDOWS:
        return ()
    expected = path.stat()
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or not stat_types.S_ISREG(expected.st_mode):
        raise ValueError("작업 폴더 안의 일반 파일만 확인할 수 있습니다.")
    with resolved.open("rb") as handle:
        # Compare only file identity. Windows stat and fstat ctimes can differ.
        if not os.path.samestat(expected, os.fstat(handle.fileno())):
            raise ValueError("문서를 확인하는 동안 파일이 변경되었습니다.")
        # Stream potentially large reports instead of keeping their bytes in memory.
        return (hashlib.file_digest(handle, "sha256").hexdigest(),)


def inside(root: Path, relative: str, prefixes=("raw/", "wiki/", "state/")) -> Path:
    if not isinstance(relative, str) or not relative.startswith(prefixes):
        raise ValueError("허용된 위키 경로가 아닙니다.")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("위키 폴더 밖의 파일은 열 수 없습니다.")
    return path


def files(root: Path, pattern: str, progress=None):
    result = []
    if progress:
        progress("inventory", path=pattern)
    for path in root.glob(pattern):
        if progress:
            progress("inventory", path=path.relative_to(root).as_posix(), current=len(result))
        if path.is_file() and path.resolve().is_relative_to(root):
            result.append(path)
    return sorted(result)


def read_json(path: Path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("작업 기록 형식이 잘못되었습니다.")
    return value


def title(text: str, fallback: str) -> str:
    match = re.search(r"^#\s+(.+)$", text, re.M)
    return match.group(1).strip() if match else fallback


class DocumentCatalog:
    """Read-only dashboard document views using the caller's authoritative gates."""

    def __init__(self, workflow, batch):
        self.workflow = workflow
        self.batch = batch
        self._receipt_cache = {}
        self._snapshot_memo = OrderedDict()
        self._memo_lock = threading.RLock()
        self._graph_memo = None

    @staticmethod
    def _file_stamp(path):
        value, link = path.stat(), path.lstat()
        link_stamp = (link.st_dev, link.st_ino, link.st_size, link.st_mtime_ns, link.st_ctime_ns) if stat_types.S_ISLNK(link.st_mode) else None
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns, str(path.resolve()), link_stamp)

    def _view_stamp(self, root, path):
        return self._file_stamp(path) + _content_stamp(root, path)

    def _memo_get(self, key):
        with self._memo_lock:
            if key not in self._snapshot_memo:
                return None
            self._snapshot_memo.move_to_end(key)
            return copy.deepcopy(self._snapshot_memo[key])

    def _memo_put(self, key, value):
        with self._memo_lock:
            self._snapshot_memo[key] = copy.deepcopy(value)
            self._snapshot_memo.move_to_end(key)
            while len(self._snapshot_memo) > 2048:
                self._snapshot_memo.popitem(last=False)

    def _run_record(self, root, path):
        stamp = self._view_stamp(root, path)
        key = ("run_file", str(path), stamp)
        payload = self._memo_get(key)
        if payload is None:
            payload = read_json(path)
            if self._view_stamp(root, path) != stamp:
                raise ValueError("실행 기록을 읽는 동안 파일이 변경되었습니다.")
            self._memo_put(key, payload)
        return payload, stamp

    def _snapshot_graph(self, root, pages, mode, signature, progress):
        page_ids = {p.relative_to(root).as_posix() for p in pages}
        relevant = tuple(row for row in signature if row[0] in page_ids)
        key = (str(root), mode, relevant)
        with self._memo_lock:
            cached = self._graph_memo
            graph = copy.deepcopy(cached[1]) if cached and cached[0] == key else None
        if graph is not None:
            if progress:
                progress("graph_cache", current=len(pages), total=len(pages))
            return graph
        graph = self.graph(root, pages, include_meta=mode == "project", progress=progress)
        with self._memo_lock:
            self._graph_memo = (key, copy.deepcopy(graph))
        return graph

    def coverage(self, root: Path, source: str, reports: list[Path], prepared=None):
        matches = []
        for report in reports:
            try:
                values, text = prepared[report] if prepared is not None else (self.workflow.frontmatter_values(report), None)
                if values.get("raw_path") != source:
                    continue
                counts = {k: int(values[f"source_units_{k}"]) for k in ("total", "projected", "omitted", "deferred")}
                valid = (counts["total"] > 0 and min(counts.values()) >= 0
                         and counts["total"] == sum(counts[k] for k in ("projected", "omitted", "deferred"))
                         and values.get("status") == "applied" and values.get("coverage_mode") == "full"
                         and values.get("source_sha256") == self.workflow.file_digest(inside(root, source)))
                if text is None:
                    text = report.read_text(encoding="utf-8")
                matches.append({**counts, "valid": valid, "path": report.relative_to(root).as_posix(),
                                "targets": sorted(set(re.findall(r"wiki/[^\s`\]\)>#]+\.md", text)))})
            except (OSError, ValueError, KeyError, self.workflow.WorkflowError):
                continue
        if len(matches) != 1:
            return None  # Multiple receipts are ambiguous; never pick a convenient percentage.
        return matches[0]

    def graph(self, root: Path, pages: list[Path], include_meta=False, progress=None):
        nodes, contents, lookup = [], {}, {}
        for index, path in enumerate(pages):
            relative = path.relative_to(root).as_posix()
            if progress:
                progress("graph", path=relative, current=index, total=len(pages))
            if relative.startswith("wiki/_meta/") and not include_meta:
                continue
            body = path.read_text(encoding="utf-8")
            node = {"id": relative, "title": title(body, path.stem),
                    "kind": ("skill" if relative.startswith(".agents/") else "document" if relative.startswith("docs/")
                             else "source" if "/sources/" in relative else "concept"),
                    "modified": path.stat().st_mtime}
            nodes.append(node)
            body = re.sub(r"```.*?```", "", body, flags=re.S)
            contents[relative] = (re.findall(r"\[\[([^\]]+)\]\]", body), re.findall(r"\[[^\]]*\]\(([^)]+)\)", body))
            for alias in (path.stem, relative, relative.removesuffix(".md"), relative.removeprefix("wiki/").removesuffix(".md")):
                lookup.setdefault(alias, set()).add(relative)
        if progress:
            progress("graph", current=len(pages), total=len(pages))
        ids = {n["id"] for n in nodes}
        edges = set()
        for relative, (wikilinks, markdown_links) in contents.items():
            if progress:
                progress("links", path=relative)
            links = [m.split("|", 1)[0].split("#", 1)[0].strip() for m in wikilinks]
            for link in links:
                candidates = lookup.get(link, set())
                if len(candidates) == 1:
                    target = next(iter(candidates))
                    if target != relative:
                        edges.add((relative, target))
            for href in markdown_links:
                parsed = urlparse(href.strip("<>"))
                if parsed.scheme or not parsed.path:
                    continue
                target = (root / relative).parent / unquote(parsed.path)
                target = target.resolve()
                if target.is_relative_to(root):
                    key = target.relative_to(root).as_posix()
                    if key in ids and key != relative:
                        edges.add((relative, key))
        return {"nodes": nodes, "edges": [{"source": a, "target": b} for a, b in sorted(edges)]}

    def project_pages(self, root: Path, progress=None):
        """Explicit documentation surfaces, never arbitrary files or skill fixtures."""
        pages = set()
        for pattern in ("wiki/**/*.md", "docs/**/*.md", "README.md", "AGENTS.md",
                        ".agents/skills/*/SKILL.md", ".agents/skills/*/references/**/*.md",
                        "dashboard/README.md", "runtime/README.md"):
            pages.update(files(root, pattern, progress))
        return sorted(pages)

    def signature(self, root: Path, mode="wiki", progress=None):
        """Signal cached view freshness. Completion still requires the workflow gates."""
        root = root.resolve()
        pages = set(self.project_pages(root, progress)) if mode == "project" else set(
            files(root, "wiki/**/*.md", progress) + files(root, "raw/**/*.md", progress)
        )
        for pattern in ("AGENTS.md", "wiki/_meta/representative_questions.json",
                        "state/wiki_runs/*.json", "state/wiki_batches/*/*.json", "warehouse/jsonl/*.jsonl"):
            if pattern.startswith("warehouse/") and not (root / "warehouse/jsonl").is_dir():
                continue
            pages.update(files(root, pattern, progress))
        result = []
        for index, path in enumerate(sorted(pages)):
            if progress:
                progress("stat", path=path.relative_to(root).as_posix(), current=index, total=len(pages))
            result.append((path.relative_to(root).as_posix(), *self._view_stamp(root, path)))
        if progress:
            progress("stat", current=len(pages), total=len(pages))
        return tuple(result)

    def document_inventory(self, root: Path, mode: str) -> dict[str, Path]:
        """Return the only Markdown files the dashboard may read for this root."""
        root = root.resolve()
        pages = self.project_pages(root) if mode == "project" else files(root, "wiki/**/*.md") + files(root, "raw/**/*.md")
        inventory = {}
        for path in pages:
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if path.suffix.lower() == ".md" and resolved.is_file() and resolved.is_relative_to(root):
                inventory[path.relative_to(root).as_posix()] = path
        return dict(sorted(inventory.items()))

    def document_inventory_subset(self, root: Path, mode: str, relatives) -> dict[str, Path]:
        """Recheck named documents against the same static surfaces without a vault walk."""
        root = root.resolve()
        result = {}
        for relative in relatives:
            if not isinstance(relative, str) or "\\" in relative:
                continue
            parts = Path(relative).parts
            if not parts or Path(relative).is_absolute() or any(p in {".", ".."} for p in parts):
                continue
            allowed = relative.endswith(".md") and parts[0] in ({"wiki", "raw"} if mode == "wiki" else {"wiki", "docs"})
            if mode == "project":
                allowed = allowed or relative in {"README.md", "AGENTS.md", "dashboard/README.md", "runtime/README.md"}
                allowed = allowed or (len(parts) >= 4 and parts[:2] == (".agents", "skills") and
                                      (len(parts) == 4 and parts[3] == "SKILL.md" or len(parts) >= 5 and parts[3] == "references" and relative.endswith(".md")))
            path = root / relative
            try:
                # Recursive glob does not descend symlinked directories either.
                if not allowed or any(parent.is_symlink() for parent in path.parents if parent != root and parent.is_relative_to(root)):
                    continue
                resolved = path.resolve(strict=True)
                if resolved.is_relative_to(root) and resolved.is_file() and resolved.suffix.lower() == ".md":
                    result[relative] = path
            except (OSError, ValueError, RuntimeError):
                continue
        return result

    def preparation_document_inventory(self, root: Path, mode: str) -> dict[str, Path]:
        """The preparation role additionally reads the exact vault contract, not arbitrary root files."""
        inventory = self.document_inventory(root, mode)
        contract = root.resolve() / "AGENTS.md"
        if mode == "wiki" and contract.is_file() and not contract.is_symlink():
            inventory["AGENTS.md"] = contract
        return dict(sorted(inventory.items()))

    def preparation_document_payload(self, root: Path, mode: str, relative: str) -> dict:
        if relative != "AGENTS.md" or mode != "wiki":
            return self.document_payload(root, mode, relative)
        inventory = self.preparation_document_inventory(root, mode)
        if relative not in inventory:
            raise ValueError("위키 운영 규칙 파일을 안전하게 읽을 수 없습니다.")
        with inventory[relative].open("rb") as handle:
            data = handle.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("표시 가능한 Markdown 파일이 아닙니다.")
        text = data.decode("utf-8")
        return {"root": str(root.resolve()), "path": relative, "text": text, "content": text,
                "contentHash": hashlib.sha256(data).hexdigest(), "title": title(text, "AGENTS"),
                "rawSources": [], "links": []}

    def document_kind(self, relative: str) -> str:
        if relative.startswith("raw/"):
            return "source"
        if relative.startswith("wiki/"):
            return "wiki"
        if relative.startswith("docs/"):
            return "document"
        if relative.startswith(".agents/"):
            return "skill"
        return "project"

    def _without_fenced_code(self, text: str) -> str:
        return re.sub(r"^```.*?^```\s*$", "", text, flags=re.M | re.S)

    def _link_lookup(self, inventory: dict[str, Path]) -> dict[str, set[str]]:
        lookup: dict[str, set[str]] = {}
        for relative, path in inventory.items():
            aliases = {relative, relative.removesuffix(".md"), path.stem}
            if relative.startswith("wiki/"):
                aliases.add(relative.removeprefix("wiki/").removesuffix(".md"))
            if relative.startswith("raw/"):
                aliases.add(relative.removeprefix("raw/").removesuffix(".md"))
            for alias in aliases:
                lookup.setdefault(alias, set()).add(relative)
        return lookup

    def document_links(self, root: Path, relative: str, text: str, inventory: dict[str, Path]) -> list[dict]:
        """Resolve only real, in-inventory Markdown links; ambiguous wikilinks stay unresolved."""
        if relative not in inventory:
            raise ValueError("문서 목록에 없는 파일입니다.")
        root = root.resolve()
        body = self._without_fenced_code(text)
        lookup = self._link_lookup(inventory)
        resolved_by_path = {path.resolve(): key for key, path in inventory.items()}
        targets = set()
        for raw in re.findall(r"\[\[([^\]]+)\]\]", body):
            target = raw.split("|", 1)[0].split("#", 1)[0].strip()
            candidates = lookup.get(target, set())
            if len(candidates) == 1:
                targets.add(next(iter(candidates)))
        for raw in re.findall(r"(?<!!)\[[^\]]*\]\(([^)]+)\)", body):
            parsed = urlparse(raw.strip().strip("<>"))
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            decoded = unquote(parsed.path)
            paths = [inventory[relative].parent / decoded]
            if decoded.startswith(("wiki/", "raw/", "docs/", ".agents/")):
                paths.append(root / decoded)
            for unresolved in paths:
                try:
                    candidate = unresolved.resolve(strict=True)
                except (OSError, ValueError):
                    continue
                if not candidate.is_relative_to(root):
                    continue
                target = resolved_by_path.get(candidate)
                if target:
                    targets.add(target)
                    break
        targets.discard(relative)
        return [{"id": item, "title": title(inventory[item].read_text(encoding="utf-8"), inventory[item].stem),
                 "kind": self.document_kind(item)} for item in sorted(targets)]

    def receipt_source_map(self, root: Path, inventory: dict[str, Path], target=None) -> dict[str, set[str]]:
        """Cache receipt parsing, but hash only the raw sources relevant to this read."""
        mapping = {}
        live = set()
        for report in files(root, "wiki/_meta/ingest_reports/ingest-*.md"):
            try:
                stat = report.stat()
                key = (str(report), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino,
                       *_content_stamp(root, report))
                live.add(key)
                parsed = self._receipt_cache.get(key)
                if parsed is None:
                    body = report.read_text(encoding="utf-8")
                    parser = getattr(self.workflow, "frontmatter_from_text", None)
                    values = parser(body) if parser else self.workflow.frontmatter_values(report)
                    targets = set(re.findall(r"wiki/[^\s`\]\)>#]+\.md", self._without_fenced_code(body)))
                    parsed = (values, targets)
                    self._receipt_cache[key] = parsed
                values, targets = parsed
                if target is not None and target not in targets:
                    continue
                source = values.get("raw_path")
                if not isinstance(source, str) or not source.startswith("raw/") or source not in inventory or values.get("status") != "applied":
                    continue
                if values.get("source_sha256") and values["source_sha256"] != self.workflow.file_digest(inventory[source]):
                    continue
                for page in targets:
                    if page in inventory and page.startswith("wiki/"):
                        mapping.setdefault(page, set()).add(source)
            except (OSError, ValueError, KeyError, self.workflow.WorkflowError):
                continue
        self._receipt_cache = {key: value for key, value in self._receipt_cache.items() if key in live}
        return mapping

    def raw_sources_for(self, root: Path, relative: str, text: str, inventory: dict[str, Path],
                        source_map: dict[str, set[str]] | None = None, links=None) -> list[dict]:
        sources = {relative} if relative.startswith("raw/") else set()
        for link in (links if links is not None else self.document_links(root, relative, text, inventory)):
            if link["id"].startswith("raw/"):
                sources.add(link["id"])
        if source_map is None:
            source_map = self.receipt_source_map(root, inventory, target=relative)
        sources.update(source_map.get(relative, set()))
        return [{"id": item, "title": title(inventory[item].read_text(encoding="utf-8"), inventory[item].stem)}
                for item in sorted(sources) if item in inventory]

    def document_payload(self, root: Path, mode: str, relative: str) -> dict:
        inventory = self.document_inventory(root, mode)
        if relative not in inventory:
            raise ValueError("문서 목록에 없는 파일입니다.")
        path = inventory[relative]
        if path.stat().st_size > 2_000_000:
            raise ValueError("표시 가능한 Markdown 파일이 아닙니다.")
        document_bytes = path.read_bytes()
        if len(document_bytes) > 2_000_000:
            raise ValueError("표시 가능한 Markdown 파일이 아닙니다.")
        text = document_bytes.decode("utf-8")
        links = self.document_links(root, relative, text, inventory)
        return {"root": str(root.resolve()), "path": relative, "text": text, "content": text,
                "contentHash": hashlib.sha256(document_bytes).hexdigest(),
                "title": title(text, path.stem), "rawSources": self.raw_sources_for(root, relative, text, inventory, links=links),
                "links": links}

    def _search_terms(self, query: str) -> list[str]:
        normalized = unicodedata.normalize("NFKC", query).casefold()
        return list(dict.fromkeys(re.findall(r"[^\W_]+", normalized, flags=re.UNICODE)))[:24]

    def _excerpt(self, text: str, terms: list[str], limit=700) -> str:
        # Reference cards show source prose, not YAML administration fields.
        text = re.sub(r"\A---\r?\n[\s\S]*?\r?\n---\r?\n", "", text)
        normalized = unicodedata.normalize("NFKC", text).casefold()
        starts = [normalized.find(term) for term in terms if normalized.find(term) >= 0]
        center = min(starts) if starts else 0
        start = max(0, center - limit // 3)
        end = min(len(text), start + limit)
        if end - start < limit:
            start = max(0, end - limit)
        prefix = "…" if start else ""
        suffix = "…" if end < len(text) else ""
        return prefix + text[start:end].strip().replace("\x00", "") + suffix

    def lexical_candidates(self, root: Path, mode: str, query: str, limit=6) -> list[dict]:
        """Deterministic local candidate discovery. It does not validate answer citations."""
        terms = self._search_terms(query)
        if not terms:
            return []
        inventory = self.document_inventory(root, mode)
        source_map = self.receipt_source_map(root, inventory)
        ranked = []
        for relative, path in inventory.items():
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            heading = title(text, path.stem)
            normalized_text = unicodedata.normalize("NFKC", text).casefold()
            normalized_title = unicodedata.normalize("NFKC", heading).casefold()
            normalized_path = unicodedata.normalize("NFKC", relative).casefold()
            matched = [term for term in terms if term in normalized_text or term in normalized_path]
            if not matched:
                continue
            full = unicodedata.normalize("NFKC", query).casefold().strip()
            score = (len(matched) * 100 + (80 if full and full in normalized_text else 0)
                     + sum(25 for term in matched if term in normalized_title)
                     + min(40, sum(normalized_text.count(term) for term in matched)))
            lane = 0 if relative.startswith("wiki/") else 1 if relative.startswith("docs/") else 2 if not relative.startswith("raw/") else 3
            ranked.append((-score, lane, relative, text, heading))
        candidates = []
        for number, (_, _, relative, text, heading) in enumerate(sorted(ranked)[:max(0, min(limit, 6))], 1):
            candidates.append({"id": relative, "title": heading, "number": number,
                               "excerpt": self._excerpt(text, terms),
                               "rawSources": self.raw_sources_for(root, relative, text, inventory, source_map)})
        return candidates

    def snapshot(self, root: Path, mode="wiki", progress=None):
        root = root.resolve()
        signature = self.signature(root, mode, progress)
        if mode == "project":
            return {"demo": False, "mode": "project", "readOnly": True, "root": str(root), "name": root.name,
                    "sources": [], "graph": self._snapshot_graph(root, self.project_pages(root, progress), mode, signature, progress),
                    "batches": [], "warnings": [], "checkedAt": time.time()}
        warnings, runs, run_keys = [], {}, {}
        for path in files(root, "state/wiki_runs/*.json", progress):
            if progress:
                progress("records", path=path.relative_to(root).as_posix())
            try:
                run, stamp = self._run_record(root, path)
                source = run["source"]
                inside(root, source, ("raw/",))
                if source not in runs or str(run.get("updated_at", "")) > str(runs[source].get("updated_at", "")):
                    runs[source] = run
                    run_keys[source] = (str(path), stamp)
            except (OSError, ValueError, KeyError, TypeError):
                warnings.append(f"읽을 수 없는 작업 기록: {path.name}")
        batches = []
        batch_paths = files(root, "state/wiki_batches/*/manifest.json", progress)
        batch_many = getattr(self.batch, "batch_status_many", None)
        observed_batches = batch_many(root, [p.parent.name for p in batch_paths], progress) if batch_many else {}
        for path in batch_paths:
            try:
                observed = observed_batches[path.parent.name] if batch_many else self.batch.batch_status(root, path.parent.name)
                if "error" in observed:
                    raise ValueError(observed["error"])
                batches.append(observed)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, self.batch.BatchError, self.workflow.WorkflowError):
                warnings.append(f"확인할 수 없는 배치: {path.parent.name}")
        reports = files(root, "wiki/_meta/ingest_reports/ingest-*.md", progress)
        prepared, report_index = {}, {}
        for index, report in enumerate(reports):
            if progress:
                progress("reports", path=report.relative_to(root).as_posix(), current=index, total=len(reports))
            try:
                text = report.read_text(encoding="utf-8")
                parser = getattr(self.workflow, "frontmatter_from_text", None)
                values = parser(text) if parser else self.workflow.frontmatter_values(report)
                prepared[report] = (values, text)
                report_index.setdefault(values.get("raw_path"), []).append(report)
            except (OSError, ValueError, self.workflow.WorkflowError):
                warnings.append(f"읽을 수 없는 반영 리포트: {report.name}")
        if progress:
            progress("reports", current=len(reports), total=len(reports))
        status_many = getattr(self.workflow, "project_status_many", None)
        observed_runs, misses, memo_keys = {}, [], {}
        if status_many:
            # Project status depends on common corpus files and this run's source,
            # not just the run JSON. Never cache a gate result by run stat alone.
            common = [row for row in signature if row[0] == "AGENTS.md" or row[0].startswith(("wiki/", "warehouse/"))]
            dependency = hashlib.sha256(json.dumps(common, ensure_ascii=False).encode()).hexdigest()
            stamps = {row[0]: row[1:] for row in signature}
            contract = self.workflow.procedure_contract_digest()
            for source, run in runs.items():
                key = ("run_status", str(root), run_keys[source], stamps.get(source), dependency, contract)
                memo_keys[source] = key
                cached = self._memo_get(key)
                if cached is None:
                    misses.append(run)
                else:
                    observed_runs[source] = cached
            if misses:
                calculated = status_many(root, misses, progress)
                observed_runs.update(calculated)
                for source, result in calculated.items():
                    if "error" not in result:
                        self._memo_put(memo_keys[source], result)
        memberships_by_run = {}
        for item in batches:
            for row in item["sources"]:
                if isinstance(row, dict) and isinstance(row.get("path"), str) and isinstance(row.get("run_id"), str) and row.get("disposition") != "deferred_with_reason":
                    memberships_by_run.setdefault((row.get("path"), row.get("run_id")), []).append(item)
        sources = []
        raw_paths = files(root, "raw/**/*.md", progress)
        for index, path in enumerate(raw_paths):
            relative = path.relative_to(root).as_posix()
            if progress:
                progress("coverage", path=relative, current=index, total=len(raw_paths))
            run = runs.get(relative)
            status, stage, refs = None, "queued", set()
            cov = self.coverage(root, relative, report_index.get(relative, []), prepared)
            if run:
                try:
                    status = observed_runs[relative] if status_many else self.workflow.project_status(root, run)
                    if "error" in status:
                        raise ValueError(status["error"])
                    completed = status["completed_stages"]
                    final_refs = run.get("stages", {}).get("final_review_completed", {}).get("references", [])
                    if status["wiki_complete"]:
                        self.workflow.validate_full_coverage_receipt(root, run, [r["path"] for r in final_refs], "ready")
                    stage = "review" if len(completed) >= 7 else "writing" if len(completed) >= 3 else "reading"
                    if status["wiki_complete"] and status["run_status"] == "completed":
                        stage = "done"
                    if status["stale_stages"] or any(b != "PROCEDURE_STAGE_MISSING" for b in status["blockers"]):
                        stage = "blocked"
                    for entry in run.get("stages", {}).values():
                        refs.update(r["path"] for r in entry.get("references", []) if r.get("path", "").startswith("wiki/"))
                except (OSError, ValueError, KeyError, TypeError, self.workflow.WorkflowError) as exc:
                    stage = "blocked"
                    status = {"blockers": [str(exc)], "completed_stages": [], "missing_stages": list(self.workflow.PROCEDURE_ORDER)}
            memberships = memberships_by_run.get((relative, run["run_id"]), []) if run else []
            if stage == "done" and any(b["status"] != "certified" or (b.get("certification") or {}).get("status") != "pass" for b in memberships):
                stage = "review"
            if cov and cov["valid"]:
                refs.update(cov["targets"])
            with path.open(encoding="utf-8", errors="replace") as stream:
                heading = title(stream.read(65536), path.stem)
            sources.append({"id": relative, "title": heading,
                            "stage": stage, "coverage": cov, "run": status,
                            "references": sorted(refs), "modified": path.stat().st_mtime})
        if progress:
            progress("coverage", current=len(raw_paths), total=len(raw_paths))
        return {"demo": False, "mode": "wiki", "readOnly": False, "root": str(root), "name": root.name, "sources": sources,
                "graph": self._snapshot_graph(root, files(root, "wiki/**/*.md", progress), mode, signature, progress), "batches": batches,
                "warnings": warnings, "checkedAt": time.time()}
