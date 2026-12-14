"""Read-only WikiLintGraph powered by native LangGraph StateGraph for deterministic wiki health auditing."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
import datetime as dt
import os
from pathlib import Path
import posixpath
import re
from time import perf_counter_ns
from typing import Any, TypedDict
from urllib.parse import unquote
import uuid

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from studio.core.extractors import ALL_INTAKE_EXTS, CONVERTIBLE_SOURCE_EXTS, companion_extracted_relpath
from studio.core.gates import check_extraction, file_digest, validate_source_path
from studio.core.retrieval import MAX_FILE_BYTES
from studio.core.source_status import source_outcomes
from studio.core.store import StudioStore
from studio.graphs.state import GraphEvent

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_ASSET_LINK_RE = re.compile(
    r'(?<!\\)!?\[[^\]\n]*\]\((?:<([^>\n]+)>|((?:[^()\s]|\([^()\n]*\))+))(?:\s+"[^"\n]*")?\)'
)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_FENCED_CODE_RE = re.compile(r"(```|~~~)[\s\S]*?\1")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_H1_RE = re.compile(r"^#\s+\S+", re.MULTILINE)
_INDEX_CANDIDATES = ("wiki/index.md", "wiki/_meta/index.md")
_META_FILES = frozenset({"wiki/index.md", "wiki/log.md", "wiki/_meta/index.md", "wiki/_meta/log.md"})


def _strip_code_spans(text: str) -> str:
    return _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))


def _referenced_assets(root: Path, directory: Path, filenames: list[str]) -> set[Path]:
    """Match links from sibling documents without opening any link destination."""
    referenced: set[Path] = set()
    base = directory.relative_to(root).as_posix()
    for name in filenames:
        if name.startswith(".") or not name.endswith(".md"):
            continue
        try:
            document, _ = validate_source_path(root, f"{base}/{name}")
            if document != directory / name:
                continue
            with document.open("rb") as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                continue
            text = data.decode("utf-8").replace("\r\n", "\n")
        except (OSError, ValueError):
            continue
        if text.startswith("---\n") and "\n---\n" in text:
            text = text.partition("\n---\n")[2]
        for match in _ASSET_LINK_RE.finditer(_strip_code_spans(text)):
            raw = (match[1] or match[2]).partition("#")[0]
            target = unquote(raw).replace("\\", "/")
            if target.startswith("//") or ":" in target:
                continue
            relative = posixpath.normpath(posixpath.join(base, target)).removeprefix("/")
            if relative.startswith(base + "/assets/"):
                referenced.add(root / relative)
    return referenced


@dataclass(frozen=True, slots=True)
class LintIssue:
    code: str
    severity: str  # "error" | "warning" | "info"
    path: str
    detail: str
    target: str = ""
    source_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "detail": self.detail,
        }
        if self.target:
            payload["target"] = self.target
        if self.source_sha256:
            payload["sourceSha256"] = self.source_sha256
        return payload


@dataclass
class LintReport:
    run_id: str
    workspace_root: str
    mode: str
    checked_pages: int = 0
    health_score: int = 100
    status: str = "completed"
    checked_at: str = field(default_factory=lambda: dt.datetime.now(dt.UTC).isoformat())
    issues: list[LintIssue] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def to_record(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "graph_id": "wiki_lint",
            "workspace_root": self.workspace_root,
            "mode": self.mode,
            "status": self.status,
            "checkedPages": self.checked_pages,
            "healthScore": self.health_score,
            "checkedAt": self.checked_at,
            "counts": dict(self.counts),
            "issues": [issue.to_dict() for issue in self.issues],
        }


class _LintLGState(TypedDict, total=False):
    run_id: str
    checked_pages: int
    issues: list[LintIssue]
    report: LintReport


def _emit(event: GraphEvent | LintReport) -> None:
    try:
        writer = get_stream_writer()
        if writer is not None:
            writer(event)
    except Exception:
        # Synchronous audits can run without a stream writer.
        pass


def _start_node(node: str, run_id: str, label: str) -> int:
    _emit(GraphEvent("node_start", {"node": node, "runId": run_id, "label": label}))
    return perf_counter_ns()


def _end_node(node: str, run_id: str, started: int, **details: Any) -> None:
    duration_ms = (perf_counter_ns() - started) // 1_000_000
    _emit(GraphEvent("node_end", {"node": node, "runId": run_id, **details, "durationMs": duration_ms}))


class WikiLintGraph:
    """Native LangGraph read-only health audit graph for wiki/ and raw/ coherence."""

    def __init__(
        self,
        workspace_root: Path,
        store: StudioStore | None = None,
        *,
        mode: str = "wiki",
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.store = store
        self.mode = mode
        self._run_pages: dict[str, dict[str, str]] = {}
        self.compiled_graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(_LintLGState)
        builder.add_node("scan_pages", self._node_scan_pages)
        builder.add_node("check_links_and_structure", self._node_check_links_and_structure)
        builder.add_node("check_raw_sources", self._node_check_raw_sources)
        builder.add_node("summarize_report", self._node_summarize_report)

        builder.add_edge(START, "scan_pages")
        builder.add_edge("scan_pages", "check_links_and_structure")
        builder.add_edge("check_links_and_structure", "check_raw_sources")
        builder.add_edge("check_raw_sources", "summarize_report")
        builder.add_edge("summarize_report", END)
        return builder.compile()

    def _scan_wiki_pages(self) -> dict[str, str]:
        wiki_dir = self.workspace_root / "wiki"
        pages: dict[str, str] = {}
        if not wiki_dir.is_dir() or wiki_dir.is_symlink():
            return pages
        for dirpath, dirnames, filenames in os.walk(wiki_dir, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink()
            )
            for fname in sorted(filenames):
                if fname.startswith(".") or not fname.endswith(".md"):
                    continue
                fpath = cur / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(self.workspace_root).as_posix()
                try:
                    pages[rel] = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
        return pages

    def _build_stem_index(self, pages: dict[str, str]) -> dict[str, str]:
        stems: dict[str, str] = {}
        for rel in sorted(pages):
            stem = Path(rel).stem.lower()
            stems.setdefault(stem, rel)
            no_ext = rel[:-3].lower() if rel.endswith(".md") else rel.lower()
            stems.setdefault(no_ext, rel)
        return stems

    def _resolve_md_target(self, src_rel: str, raw_target: str) -> str | None:
        target = raw_target.split("#", 1)[0].strip()
        if not target or target.startswith(("http://", "https://", "mailto:", "data:")):
            return None
        src_parent = (self.workspace_root / src_rel).parent
        candidate = (src_parent / target).resolve()
        if not candidate.is_relative_to(self.workspace_root):
            return f"__escape__:{target}"
        if candidate.is_symlink():
            return f"__symlink__:{target}"
        if candidate.exists():
            return candidate.relative_to(self.workspace_root).as_posix()
        return f"__missing__:{target}"

    def _node_scan_pages(self, state: _LintLGState) -> dict[str, Any]:
        run_id = state["run_id"]
        started = _start_node("scan_pages", run_id, "위키 페이지 스캔")
        pages = self._scan_wiki_pages()
        self._run_pages[run_id] = pages
        _end_node("scan_pages", run_id, started, pageCount=len(pages), samplePaths=sorted(pages)[:6])
        return {"checked_pages": len(pages), "issues": []}

    def _node_check_links_and_structure(self, state: _LintLGState) -> dict[str, Any]:
        run_id = state["run_id"]
        started = _start_node("check_links_and_structure", run_id, "링크 · 구조 검증")
        pages = self._run_pages.get(run_id, {})
        issues: list[LintIssue] = []
        stems = self._build_stem_index(pages)
        inbound: dict[str, set[str]] = {rel: set() for rel in pages}
        index_path = next((p for p in _INDEX_CANDIDATES if p in pages), None)
        index_targets: set[str] = set()

        for rel, content in pages.items():
            if not _H1_RE.search(content):
                issues.append(
                    LintIssue(
                        code="missing_h1",
                        severity="warning",
                        path=rel,
                        detail="문서 상단에 H1(# 제목) 헤더가 없습니다.",
                    )
                )

            scannable = _strip_code_spans(content)

            for match in _MD_LINK_RE.finditer(scannable):
                resolved = self._resolve_md_target(rel, match.group(1))
                if resolved is None:
                    continue
                if resolved.startswith("__missing__:"):
                    issues.append(
                        LintIssue(
                            code="broken_link",
                            severity="error",
                            path=rel,
                            target=resolved.split(":", 1)[1],
                            detail=f"깨진 상대 링크: {resolved.split(':', 1)[1]}",
                        )
                    )
                elif resolved.startswith("__escape__:"):
                    issues.append(
                        LintIssue(
                            code="broken_link",
                            severity="error",
                            path=rel,
                            target=resolved.split(":", 1)[1],
                            detail=f"워크스페이스 외부 경로 링크: {resolved.split(':', 1)[1]}",
                        )
                    )
                elif resolved in pages:
                    if rel == index_path:
                        index_targets.add(resolved)
                    elif rel not in _META_FILES and resolved != rel:
                        inbound[resolved].add(rel)

            for match in _WIKILINK_RE.finditer(scannable):
                raw_name = match.group(1).strip()
                key = raw_name.lower()
                target_rel = stems.get(key) or stems.get(key.removesuffix(".md"))
                if target_rel is None:
                    issues.append(
                        LintIssue(
                            code="broken_wikilink",
                            severity="error",
                            path=rel,
                            target=raw_name,
                            detail=f"대상 문서를 찾을 수 없는 위키링크: [[{raw_name}]]",
                        )
                    )
                else:
                    if rel == index_path:
                        index_targets.add(target_rel)
                    elif rel not in _META_FILES and target_rel != rel:
                        inbound[target_rel].add(rel)

        content_pages = [
            r
            for r in sorted(pages)
            if r not in _META_FILES
            and not r.startswith("wiki/_meta/")
            and Path(r).name.lower() != "readme.md"
        ]

        if pages and index_path is None:
            issues.append(
                LintIssue(
                    code="missing_index",
                    severity="error",
                    path="wiki/index.md",
                    detail="wiki/index.md (또는 wiki/_meta/index.md) 색인 문서가 존재하지 않습니다.",
                )
            )
        elif index_path is not None:
            for rel in content_pages:
                if rel not in index_targets:
                    issues.append(
                        LintIssue(
                            code="unindexed_page",
                            severity="warning",
                            path=rel,
                            target=index_path,
                            detail=f"{index_path} 색인에 등록되어 있지 않습니다.",
                        )
                    )

        if len(content_pages) > 1:
            for rel in content_pages:
                if not inbound[rel]:
                    issues.append(
                        LintIssue(
                            code="orphan_page",
                            severity="info",
                            path=rel,
                            detail="다른 위키 본문 페이지에서 참조되지 않는 고아 문서입니다.",
                        )
                    )
        counts = Counter(issue.code for issue in issues)
        _end_node(
            "check_links_and_structure", run_id, started, issueCount=len(issues),
            brokenLinks=counts["broken_link"] + counts["broken_wikilink"],
            orphans=counts["orphan_page"], missingHeadings=counts["missing_h1"],
        )
        return {"issues": [*state.get("issues", []), *issues]}

    def _node_check_raw_sources(self, state: _LintLGState) -> dict[str, Any]:
        run_id = state["run_id"]
        started = _start_node("check_raw_sources", run_id, "원문 · 해시 대조")
        raw_issues = self._raw_source_issues()
        _end_node("check_raw_sources", run_id, started, issueCount=len(raw_issues))
        return {"issues": [*state.get("issues", []), *raw_issues]}

    def _raw_source_issues(self) -> list[LintIssue]:
        if self.mode != "wiki":
            return []
        raw_dir = self.workspace_root / "raw"
        if not raw_dir.is_dir() or raw_dir.is_symlink():
            return []

        issues: list[LintIssue] = []
        outcomes = source_outcomes(self.workspace_root, self.store) if self.store is not None else {}
        referenced_assets: set[Path] = set()

        for dirpath, dirnames, filenames in os.walk(raw_dir, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink()
            )
            if "assets" in dirnames:
                referenced_assets.update(_referenced_assets(self.workspace_root, cur, filenames))
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fpath = cur / fname
                if fpath.suffix.lower() not in ALL_INTAKE_EXTS or fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(self.workspace_root).as_posix()
                if fpath.suffix.lower() in CONVERTIBLE_SOURCE_EXTS:
                    companion = self.workspace_root / companion_extracted_relpath(rel)
                    if not companion.is_symlink() and companion.is_file():
                        # An original and its extracted Markdown represent one source.
                        continue
                    if (
                        fpath.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                        and fpath in referenced_assets
                    ):
                        # Inline/embedded visual assets owned by sibling Markdown files (e.g. exported emails).
                        continue
                if error := check_extraction(self.workspace_root, rel):
                    issues.append(LintIssue(
                        code=error.partition(":")[0], severity="error", path=rel, detail=error,
                    ))
                    continue
                try:
                    live_sha = file_digest(fpath)
                except OSError as exc:
                    issues.append(LintIssue(
                        code="source_unavailable", severity="error", path=rel, detail=str(exc),
                    ))
                    continue
                outcome = outcomes.get(rel)
                if outcome and not outcome.certified:
                    issues.append(
                        LintIssue(
                            code="source_needs_review",
                            severity="warning",
                            path=rel,
                            detail="이전 작업에서 원문을 모두 반영하지 못했거나 반영된 문서가 바뀌었습니다.",
                            source_sha256=live_sha,
                        )
                    )
                elif outcome is None:
                    issues.append(
                        LintIssue(
                            code="unprocessed_source",
                            severity="info",
                            path=rel,
                            detail="위키에 아직 추가하지 않은 새 원문입니다.",
                            source_sha256=live_sha,
                        )
                    )
                elif outcome.sha256 != live_sha:
                    issues.append(
                        LintIssue(
                            code="stale_source",
                            severity="warning",
                            path=rel,
                            detail="위키에 마지막으로 반영한 뒤 원문 내용이 바뀌었습니다.",
                            source_sha256=live_sha,
                        )
                    )
        return issues

    def _node_summarize_report(self, state: _LintLGState) -> dict[str, Any]:
        run_id = state["run_id"]
        started = _start_node("summarize_report", run_id, "건강 점수 집계")
        issues = list(state.get("issues") or [])
        errors = sum(1 for i in issues if i.severity == "error")
        warnings = sum(1 for i in issues if i.severity == "warning")
        infos = sum(1 for i in issues if i.severity == "info")
        score = max(0, 100 - (errors * 15) - (warnings * 5) - (infos * 2))

        report = LintReport(
            run_id=run_id,
            workspace_root=str(self.workspace_root),
            mode=self.mode,
            checked_pages=int(state.get("checked_pages") or 0),
            health_score=score,
            issues=issues,
            counts={
                "total": len(issues),
                "error": errors,
                "warning": warnings,
                "info": infos,
            },
        )
        if self.store is not None:
            self.store.save_graph_run(
                run_id=run_id,
                graph_id="wiki_lint",
                status="completed",
                state_record=report.to_record(),
            )
        _end_node(
            "summarize_report", run_id, started, healthScore=report.health_score,
            checkedPages=report.checked_pages, counts=dict(report.counts),
        )
        _emit(report)
        return {"report": report}

    def run(self) -> LintReport:
        run_id = f"lint_{uuid.uuid4().hex[:12]}"
        try:
            final_state = self.compiled_graph.invoke({"run_id": run_id})
            return final_state["report"]
        finally:
            self._run_pages.pop(run_id, None)

    def run_stream(self) -> Iterator[tuple[GraphEvent, LintReport | None]]:
        run_id = f"lint_{uuid.uuid4().hex[:12]}"
        report = None
        try:
            for item in self.compiled_graph.stream({"run_id": run_id}, stream_mode="custom"):
                if isinstance(item, GraphEvent):
                    yield item, None
                elif isinstance(item, LintReport):
                    report = item
        finally:
            self._run_pages.pop(run_id, None)
        if report is None:
            raise RuntimeError("Lint graph completed without a report")
        yield GraphEvent("done", report.to_record()), report
