"""WikiIngestGraph: native LangGraph StateGraph with Send parallel fan-out, interrupt/Command review, and pure-Python gates."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import difflib
import hashlib
import json
import operator
import os
from pathlib import Path
import queue
import re
import threading
import time
from typing import Annotated, Any, Iterator, TypedDict
import unicodedata
import uuid
import weakref

from langgraph._internal._constants import CONFIG_KEY_RUNNER_SUBMIT
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.pregel._executor import BackgroundExecutor
from langgraph.types import Command, Overwrite, Send, interrupt

from studio.core.checkpoint import StudioSqliteSaver, create_checkpointer
from studio.core.gates import (
    WriterLock,
    check_extraction,
    check_source_freshness,
    check_target_freshness,
    diagnose_gate_errors,
    extract_failing_targets,
    file_digest,
    validate_source_path,
    validate_wiki_target_path,
    verify_ingest_gates,
)
from studio.core.incremental import manifest_units, reusable_units
from studio.core.llm import LLMCancelledError, LLMClient, LLMMessage, LLMRequest, merge_usage_summary
from studio.core.meta_sync import sync_wiki_meta
from studio.core.retrieval import DocumentInventory, UnifiedRetrieval, is_outlook_path
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index
from studio.core.skills import SkillLoader
from studio.core.source_status import source_outcomes
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, extract_document_outline, read_unit_with_context, split_source_units
from studio.graphs.state import GraphEvent, IngestState, InterruptRequest, UnitMapping

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9가-힣_-]+")
_DRAFT_SYSTEM_PROMPT = (
    "You are a DocTology wiki ingest worker. Transform the provided raw source unit into a clean "
    "Markdown wiki draft or explicitly omit it with a concrete reason.\n"
    "Respond with a JSON object:\n"
    '{"action": "project"|"omit", "target_path": "wiki/...", "reason": "...", "markdown": "# Title\\n..."}\n'
    "Rules:\n"
    "- If action is 'project', target_path MUST start with 'wiki/' and end with '.md', "
    "and markdown MUST start with an H1 heading (# ...).\n"
    "- If action is 'omit', reason MUST be non-empty.\n"
    "- Preserve factual fidelity to the source unit.\n"
    "- If Source Kind is outlook_email, target_path MUST start with 'wiki/outlook/'. "
    "Otherwise, keep target_path outside 'wiki/outlook/'.\n"
    "- For Document Mode: single, synthesize the complete source document into a coherent wiki page.\n"
    "- For Document Mode: chunk, preceding and following chunks are drafted separately and merged later. "
    "Never treat missing earlier or later context as truncation or incompleteness. "
    "Never omit substantive content for that reason. Use the outline only for orientation.\n"
    "- For Document Mode: chunk, do not invent per-part filenames like *-part1.md or *-part2.md. "
    "Keep target_path aligned with Default Target or an existing topic page unless a clearly distinct "
    "standalone concept page is warranted. Do not put mechanical (part k/n) or (section k/n) "
    "labels in Markdown headings."
)


def _slugify(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text.strip()).lower()
    cleaned = _SLUG_RE.sub("-", normalized).strip("-")
    return cleaned[:64] or "untitled"


def _outlook_folder_segment(part: str) -> str:
    nfc = unicodedata.normalize("NFC", part.strip())
    slug = _slugify(nfc)
    if slug != nfc.lower():
        suffix = hashlib.sha256(nfc.encode("utf-8")).hexdigest()[:6]
        return f"{slug[:57]}-{suffix}"
    return slug


def _unit_title(path: str, heading: str) -> str:
    return heading if heading and heading != "(root)" else Path(path).stem


def _unit_positions(planned: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Count the complete plan, including reused and already finished units on resume."""
    totals = Counter(u["sourcePath"] for u in planned)
    seen = Counter()
    positions = {}
    for unit in planned:
        source = unit["sourcePath"]
        seen[source] += 1
        positions[unit["unitId"]] = {"unit_index": seen[source], "total_source_units": totals[source]}
    return positions


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def unit_drafted_event(run_id: str, mapping: dict[str, Any], heading: str) -> GraphEvent:
    raw_path = mapping["sourcePath"]
    return GraphEvent("unit_drafted", {
        **mapping,
        "runId": run_id,
        "rawPath": raw_path,
        "title": _unit_title(raw_path, heading),
        "action": "omit" if mapping["status"] == "omitted" else "project",
        "status": "drafted",
    })


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class _ApplyWrites:
    """In-memory undo records, scoped to one writer lease and never checkpointed."""

    def __init__(self, root: Path):
        self.root = root
        self.originals: dict[Path, tuple[bytes, int] | None] = {}
        self.expected: dict[Path, bytes] = {}

    def _check(self, path: Path) -> None:
        cur = self.root
        for part in path.relative_to(self.root).parts:
            cur /= part
            if part == ".." or cur.is_symlink():
                raise ValueError(f"Unsafe apply path: {path}")
        if path in self.expected and hashlib.sha256(path.read_bytes()).digest() != self.expected[path]:
            raise ValueError(f"Target changed outside this run: {path}")

    def check_current(self) -> None:
        for path in self.expected:
            self._check(path)

    def write(self, path: Path, text: str) -> None:
        self._check(path)
        if path not in self.originals:
            self.originals[path] = (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
        digest = hashlib.sha256(text.replace("\n", os.linesep).encode("utf-8")).digest()
        _atomic_write_text(path, text)
        self.expected[path] = digest

    def restore(self, path: Path) -> None:
        # Never remove an unrelated file or discard a concurrent external edit.
        if path not in self.expected:
            raise ValueError(f"Target was not written by this run: {path}")
        self._check(path)
        original = self.originals[path]
        if original is None:
            path.unlink()
        else:
            data, mode = original
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_bytes(data)
                tmp.chmod(mode)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        del self.expected[path]

    def rollback(self) -> list[str]:
        errors = []
        for path in reversed(tuple(self.expected)):
            try:
                self.restore(path)
            except (ValueError, OSError) as exc:
                errors.append(f"rollback_failed: {path.relative_to(self.root)} ({exc})")
        return errors


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    match = _JSON_BLOCK_RE.search(stripped)
    candidate = match.group(1) if match else stripped
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]
        else:
            return None
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _combine_llm_usage(acc: dict[str, Any], usage: dict[str, Any]) -> dict[str, Any]:
    """Sum already normalized responses returned by parallel draft workers."""
    if not usage:
        return acc
    totals = {
        key: acc.get(key, 0) + value
        for key, value in usage.items()
        if key != "cacheHitRate"
    }
    prompt_tokens = totals["promptTokens"]
    totals["cacheHitRate"] = round(totals["cachedTokens"] / prompt_tokens, 4) if prompt_tokens else 0.0
    return totals


class _IngestLGState(TypedDict, total=False):
    """Pointer-only LangGraph state for WikiIngestGraph (no raw document bodies)."""

    run_id: str
    workspace_root: str
    mode: str
    model: str
    reasoning_effort: str | None
    require_review: bool
    autonomous: bool
    incremental: bool
    max_retries: int
    parallelism: int
    source_paths: list[str]
    source_hashes: dict[str, str]
    skipped_sources: list[str]
    planned_units: list[dict[str, Any]]
    completed_unit_ids: list[str]
    unit_mappings: list[dict[str, Any]]
    draft_results: Annotated[list[dict[str, Any]], operator.add]
    draft_errors: Annotated[list[str], operator.add]
    llm_usage: Annotated[dict[str, Any], _combine_llm_usage]
    draft_manifest: dict[str, str]
    base_target_hashes: dict[str, str]
    conflicts: list[dict[str, Any]]
    review_decision: str | None
    review_feedback: str
    interrupt_payload: dict[str, Any] | None
    written_targets: list[str]
    quarantined_targets: list[dict[str, Any]]
    diff_summary: list[dict[str, Any]]
    meta_updates: list[str]
    retrieval_refresh: dict[str, Any]
    coverage_receipts: list[dict[str, Any]]
    corpus_fingerprint: str
    repair_attempts: int
    gate_errors: list[str]
    warnings: list[str]
    status: str
    current_node: str


class IngestControls:
    """Coordinate requests from different HTTP threads within one Studio workspace."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, str] = {}

    @contextmanager
    def claim(self, run_id: str, *, cancellable: bool = True) -> Iterator[None]:
        with self._lock:
            if run_id in self._active:
                raise ValueError(f"Ingest run {run_id} is already streaming")
            self._active[run_id] = "running" if cancellable else "sealed"
        try:
            yield
        finally:
            with self._lock:
                del self._active[run_id]

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            if self._active.get(run_id) not in {"running", "cancelling"}:
                return False
            self._active[run_id] = "cancelling"
            return True

    def requested(self, run_id: str) -> bool:
        with self._lock:
            return self._active.get(run_id) == "cancelling"

    def seal(self, run_id: str) -> bool:
        """Resolve a stop racing the handoff to review, publish, or a terminal result."""
        with self._lock:
            if self._active.get(run_id) == "cancelling":
                return False
            if run_id in self._active:
                self._active[run_id] = "sealed"
            return True


class WikiIngestGraph:
    """Native LangGraph deterministic pipeline for wiki ingestion with Send fan-out, interrupt/Command, and pure-Python gates."""

    def __init__(
        self,
        workspace_root: Path,
        llm: LLMClient,
        store: StudioStore,
        *,
        mode: str = "wiki",
        skills: SkillLoader | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        controls: IngestControls | None = None,
        max_unit_bytes: int = 65536,
        parallelism: int = 3,
        max_retries: int = 2,
        autonomous: bool = False,
        incremental: bool = False,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self._workspace_hash = hashlib.sha256(str(self.workspace_root).encode("utf-8")).hexdigest()[:12]
        self.llm = llm
        self.store = store
        self.mode = mode
        self.skills = skills
        self._draft_system_prompt: str | None = None
        self.max_unit_bytes = max(64, int(max_unit_bytes))
        self.parallelism = max(1, min(8, int(parallelism)))
        self._slot_pools: dict[str, queue.Queue[int]] = {}
        self._run_wiki_snapshots: dict[str, tuple[UnifiedRetrieval, DocumentInventory]] = {}
        self._run_outlines: dict[str, dict[str, list[str]]] = {}
        self._slot_lock = threading.Lock()
        self.max_retries = max(0, int(max_retries))
        self.autonomous = bool(autonomous)
        self.incremental = bool(incremental)
        self._owns_checkpointer = checkpointer is None
        self.checkpointer = checkpointer or create_checkpointer(self.workspace_root, mode=mode)
        self.controls = controls or IngestControls()
        self.compiled_graph = self._build_graph()

    def close(self) -> None:
        if self._owns_checkpointer and isinstance(self.checkpointer, StudioSqliteSaver):
            self.checkpointer.close()

    def _build_graph(self):
        builder = StateGraph(_IngestLGState)
        builder.add_node("preflight_and_plan", self._node_preflight_and_plan)
        builder.add_node("plan_units", self._node_plan_units)
        builder.add_node("draft_unit", self._node_draft_unit)
        builder.add_node("reconcile_conflicts", self._node_reconcile_conflicts)
        builder.add_node("review_gate", self._node_review_gate)
        builder.add_node("apply_and_gate", self._node_apply_and_gate)
        builder.add_node("refresh_retrieval", self._node_refresh_retrieval)

        builder.add_edge(START, "preflight_and_plan")
        builder.add_conditional_edges(
            "preflight_and_plan",
            self._route_after_preflight,
            {"plan_units": "plan_units", END: END},
        )
        builder.add_conditional_edges(
            "plan_units",
            self._route_fan_out_drafts,
            ["draft_unit", "reconcile_conflicts", END],
        )
        builder.add_edge("draft_unit", "reconcile_conflicts")
        builder.add_conditional_edges(
            "reconcile_conflicts",
            self._route_after_reconcile,
            {"review_gate": "review_gate", END: END},
        )
        builder.add_conditional_edges(
            "review_gate",
            self._route_after_review,
            {"apply_and_gate": "apply_and_gate", END: END},
        )
        builder.add_conditional_edges(
            "apply_and_gate",
            self._route_after_apply,
            {"refresh_retrieval": "refresh_retrieval", END: END},
        )
        builder.add_edge("refresh_retrieval", END)
        return builder.compile(checkpointer=self.checkpointer)

    def _emit(self, event: GraphEvent) -> None:
        try:
            writer = get_stream_writer()
            if writer is not None:
                writer(event)
        except Exception:
            pass

    def _run_dir(self, run_id: str) -> Path:
        return self.workspace_root / "state" / "studio_ingest" / run_id

    @staticmethod
    def _to_ingest_state(lg: _IngestLGState) -> IngestState:
        return IngestState(
            run_id=str(lg.get("run_id") or ""),
            workspace_root=str(lg.get("workspace_root") or ""),
            mode=str(lg.get("mode") or "wiki"),
            source_paths=list(lg.get("source_paths") or []),
            model=str(lg.get("model") or ""),
            reasoning_effort=lg.get("reasoning_effort"),
            require_review=bool(lg.get("require_review", False)),
            autonomous=bool(lg.get("autonomous", False)),
            incremental=bool(lg.get("incremental", False)),
            status=str(lg.get("status") or "pending"),
            current_node=str(lg.get("current_node") or "preflight_and_plan"),
            source_hashes=dict(lg.get("source_hashes") or {}),
            skipped_sources=list(lg.get("skipped_sources") or []),
            planned_units=list(lg.get("planned_units") or []),
            completed_unit_ids=list(lg.get("completed_unit_ids") or []),
            unit_mappings=list(lg.get("unit_mappings") or []),
            draft_manifest=dict(lg.get("draft_manifest") or {}),
            base_target_hashes=dict(lg.get("base_target_hashes") or {}),
            conflicts=list(lg.get("conflicts") or []),
            interrupt=lg.get("interrupt_payload"),
            review_decision=lg.get("review_decision"),
            review_feedback=str(lg.get("review_feedback") or ""),
            written_targets=list(lg.get("written_targets") or []),
            quarantined_targets=list(lg.get("quarantined_targets") or []),
            diff_summary=list(lg.get("diff_summary") or []),
            meta_updates=list(lg.get("meta_updates") or []),
            retrieval_refresh=dict(lg.get("retrieval_refresh") or {}),
            coverage_receipts=list(lg.get("coverage_receipts") or []),
            corpus_fingerprint=str(lg.get("corpus_fingerprint") or ""),
            repair_attempts=int(lg.get("repair_attempts") or 0),
            max_retries=int(lg.get("max_retries") or 2),
            gate_errors=list(lg.get("gate_errors") or []),
            warnings=list(lg.get("warnings") or []),
            llm_usage=dict(lg.get("llm_usage") or {}),
        )

    def _checkpoint_store(self, state: IngestState) -> None:
        self.store.save_graph_run(
            run_id=state.run_id,
            graph_id="wiki_ingest",
            status=state.status,
            state_record=state.to_record(),
        )

    def _skill_prompt_prefix(self) -> str:
        if self.skills is None:
            return ""
        try:
            doc = self.skills.load_skill("llm-wiki-loop", max_chars=1500)
            return f"Follow the llm-wiki-loop contract:\n{doc.content}\n\n"
        except (KeyError, ValueError, FileNotFoundError):
            return ""

    def _draft_prompt(self) -> str:
        with self._slot_lock:
            if self._draft_system_prompt is None:
                self._draft_system_prompt = self._skill_prompt_prefix() + _DRAFT_SYSTEM_PROMPT
            return self._draft_system_prompt

    def _draft_wiki_snapshot(self, run_id: str) -> tuple[UnifiedRetrieval, DocumentInventory]:
        """Share a single non-meta wiki inventory across parallel draft workers within a run."""
        with self._slot_lock:
            active_run = run_id in self._slot_pools
            cached = self._run_wiki_snapshots.get(run_id)
        if cached is not None:
            return cached
        retrieval = UnifiedRetrieval(self.workspace_root, mode="wiki")
        wiki_inv = retrieval.inventory(scope="wiki")
        topic_inv = DocumentInventory(
            retrieval,
            {rel: path for rel, path in wiki_inv.items() if rel.startswith("wiki/") and not rel.startswith("wiki/_meta/")},
        )
        snapshot = (retrieval, topic_inv)
        if active_run:
            with self._slot_lock:
                if run_id in self._slot_pools:
                    return self._run_wiki_snapshots.setdefault(run_id, snapshot)
        return snapshot

    def _document_outline(self, run_id: str, unit: SourceUnit) -> list[str]:
        # Keep titles out of LangGraph Send checkpoints, including on collision redrafts.
        with self._slot_lock:
            outlines = self._run_outlines.get(run_id, {})
            if unit.source_path in outlines:
                return outlines[unit.source_path]
        titles = extract_document_outline(
            self.workspace_root, unit.source_path, expected_sha256=unit.source_sha256,
        )
        with self._slot_lock:
            return outlines.setdefault(unit.source_path, titles)

    def _draft_single_unit(
        self, run_id: str, model: str, unit: SourceUnit, reasoning_effort: str | None = None,
        unit_index: int = 1, total_source_units: int = 1, document_outline: list[str] | None = None,
        *, llm_usage: dict[str, Any] | None = None,
    ) -> tuple[UnitMapping, str] | None:
        """Read a verified byte range and its preceding structure for an isolated draft."""
        unit_text, context = read_unit_with_context(self.workspace_root, unit)
        structural_hint = (
            f"Parent list items and table headers (context only, do not duplicate as content):\n{context}\n"
            if context else ""
        )
        norm_source = str(unit.source_path).replace("\\", "/").lstrip("/")
        is_outlook_source = is_outlook_path(norm_source)
        if is_outlook_source:
            rel_under = norm_source[len("raw/outlook/") :]
            parent_parts = [_outlook_folder_segment(p) for p in Path(rel_under).parent.parts if p not in {"", "."}]
            sub = "/".join(parent_parts)
            slug = _slugify(Path(norm_source).stem)
            default_target = f"wiki/outlook/{sub}/{slug}.md" if sub else f"wiki/outlook/{slug}.md"
        else:
            default_target = f"wiki/sources/{_slugify(Path(unit.source_path).stem)}.md"

        source_kind = "outlook_email" if is_outlook_source else "document"
        document_mode = "single"
        outline_block = ""
        cache_scope = f"{source_kind}:{Path(norm_source).parent.as_posix()}"
        if total_source_units > 1:
            document_mode = "chunk"
            cache_scope = unit.source_path
            if document_outline is None:
                document_outline = self._document_outline(run_id, unit)
            outline = "\n".join(document_outline[:30])[:1500] or "(no headings)"
            outline_block = f"Document Outline:\n{outline}\n"
        scope_hash = hashlib.sha256(cache_scope.encode("utf-8")).hexdigest()[:12]
        existing_candidates: list[str] = []
        try:
            retrieval, topic_inv = self._draft_wiki_snapshot(run_id)
            scoped_inv = DocumentInventory(
                retrieval,
                {
                    rel: path
                    for rel, path in topic_inv.items()
                    if is_outlook_path(rel) == is_outlook_source
                },
            )
            raw_stem = Path(unit.source_path).stem
            slug_stem = _slugify(raw_stem)
            stem_hint = raw_stem if slug_stem == raw_stem else f"{raw_stem} {slug_stem}"
            query_hint = f"{unit.heading_path} {stem_hint}".strip()
            search_res = retrieval.search(
                query_hint,
                limit=3,
                scope="wiki",
                lexical_only=True,
                max_scan_files=48,
                inventory=scoped_inv,
            )
            for cand in search_res.candidates:
                if cand.path.startswith("wiki/") and not cand.path.startswith("wiki/_meta/"):
                    existing_candidates.append(f"- {cand.path} ({cand.title})")
        except Exception:
            existing_candidates = []

        existing_block = (
            "\nExisting Wiki Candidates (reuse target_path if updating an existing topic):\n"
            + "\n".join(existing_candidates)
            + "\n"
            if existing_candidates
            else ""
        )

        user_prompt = (
            f"Source Kind: {source_kind}\n"
            f"Document Mode: {document_mode}\n"
            f"Source: {unit.source_path}\n"
            f"Default Target: {default_target}\n"
            f"{outline_block}{existing_block}"
            f"Unit Position: {unit_index}/{total_source_units}\n"
            f"Unit ID: {unit.unit_id}\n"
            f"Heading Path: {unit.heading_path}\n"
            f"{structural_hint}"
            f"--- UNIT CONTENT ---\n{unit_text}\n--- END UNIT ---"
        )
        if self.controls.requested(run_id):
            return None
        try:
            response = self.llm.complete(
                LLMRequest(
                    messages=[
                        LLMMessage(role="system", content=self._draft_prompt()),
                        LLMMessage(role="user", content=user_prompt),
                    ],
                    model=model,
                    reasoning_effort=reasoning_effort,
                    temperature=0.0,
                    cancel_check=lambda: self.controls.requested(run_id),
                    prompt_cache_key=f"doctology:ingest:draft:{self._workspace_hash}:{scope_hash}",
                )
            )
        except LLMCancelledError:
            return None
        if llm_usage is not None:
            llm_usage.update(merge_usage_summary(llm_usage, response.usage))
        parsed = _parse_json_object(response.content)
        action = "project"
        target_path = default_target
        reason = ""
        markdown = ""

        if parsed is not None:
            action = str(parsed.get("action") or "project").strip().lower()
            if action not in {"project", "omit"}:
                action = "project"
            raw_target = str(parsed.get("target_path") or parsed.get("targetPath") or default_target).strip()
            target_path = raw_target or default_target
            reason = str(parsed.get("reason") or "").strip()
            markdown = str(parsed.get("markdown") or "").strip()
        else:
            markdown = response.content.strip()

        if action == "omit":
            mapping = UnitMapping(
                unit_id=unit.unit_id,
                source_path=unit.source_path,
                status="omitted",
                reason=reason or "omitted_by_worker",
            )
            return mapping, ""

        try:
            _, norm_target = validate_wiki_target_path(self.workspace_root, target_path)
            if is_outlook_source and not is_outlook_path(norm_target):
                _, norm_target = validate_wiki_target_path(self.workspace_root, default_target)
            elif not is_outlook_source and is_outlook_path(norm_target):
                _, norm_target = validate_wiki_target_path(self.workspace_root, default_target)
        except ValueError:
            _, norm_target = validate_wiki_target_path(self.workspace_root, default_target)

        if not markdown:
            title = unit.heading_path if unit.heading_path != "(root)" else Path(unit.source_path).stem
            markdown = f"# {title}\n\n{unit_text.strip()}\n"

        drafts_dir = self._run_dir(run_id) / "drafts"
        draft_file = drafts_dir / f"{unit.unit_id}.md"
        _atomic_write_text(draft_file, markdown + ("\n" if not markdown.endswith("\n") else ""))
        draft_rel = draft_file.relative_to(self.workspace_root).as_posix()

        mapping = UnitMapping(
            unit_id=unit.unit_id,
            source_path=unit.source_path,
            status="projected",
            target_path=norm_target,
            draft_path=draft_rel,
        )
        return mapping, draft_rel

    def _merge_drafts(
        self,
        run_id: str,
        target_path: str,
        mappings: list[dict[str, Any]],
        *,
        existing_text: str = "",
        model: str = "",
        reasoning_effort: str | None = None,
        llm_usage: dict[str, Any] | None = None,
    ) -> str:
        draft_texts: list[str] = []
        for mapping in mappings:
            draft_rel = str(mapping.get("draftPath") or "")
            if not draft_rel:
                continue
            draft_abs = self.workspace_root / draft_rel
            if not draft_abs.is_file():
                continue
            text = draft_abs.read_text(encoding="utf-8").strip()
            if text:
                draft_texts.append(text)

        # Deterministic lossless fallback merge (preserves existing_text + all new draft sections)
        merged_parts: list[str] = []
        seen_h1 = False
        if existing_text.strip():
            clean_existing = existing_text.strip()
            existing_lines = clean_existing.splitlines()
            if existing_lines and existing_lines[0].startswith("# "):
                seen_h1 = True
            merged_parts.append(clean_existing)

        for text in draft_texts:
            lines = text.splitlines()
            if not seen_h1:
                if lines and lines[0].startswith("# "):
                    seen_h1 = True
                merged_parts.append(text)
            else:
                if lines and lines[0].startswith("# "):
                    title = re.sub(r"\s+\((?:part|section) \d+/\d+\)\s*$", "", lines[0], flags=re.I)
                    lines[0] = "#" + title
                merged_parts.append("\n".join(lines))

        fallback_text = "\n\n".join(merged_parts).strip() + "\n"
        merged_text = fallback_text

        distinct_sources = {str(m.get("sourcePath") or "") for m in mappings}
        needs_semantic_merge = bool(existing_text.strip()) or len(distinct_sources) > 1 or len(draft_texts) > 1
        if needs_semantic_merge and draft_texts and not self.controls.requested(run_id):
            merge_system = (
                "You are a DocTology wiki semantic merge worker. Merge the existing wiki page (if provided) "
                "and the new draft sections into a single coherent Markdown page.\n"
                'Respond with a JSON object: {"merged_markdown": "# Title\\n..."}\n'
                "Rules:\n"
                "- Preserve ALL existing verified facts, numbers, and links from the existing page.\n"
                "- Integrate new facts from the drafts without duplicating identical paragraphs.\n"
                "- If claims contradict each other, keep both with their source context under '## Open Questions'.\n"
                "- Combine chunks of the same source in document order into a unified page. Remove duplicate "
                "introductions, chunk-boundary artifacts, mechanical part labels and truncation disclaimers.\n"
                "- Output MUST start with a single H1 heading (# ...). Use lower levels for all sections."
            )
            draft_blocks = "\n\n".join(
                f"--- NEW DRAFT {i + 1} ---\n{txt}" for i, txt in enumerate(draft_texts)
            )
            merge_user = (
                f"Target Path: {target_path}\n\n"
                + (f"--- EXISTING WIKI PAGE ---\n{existing_text.strip()}\n\n" if existing_text.strip() else "")
                + draft_blocks
            )
            try:
                resp = self.llm.complete(
                    LLMRequest(
                        messages=[
                            LLMMessage(role="system", content=merge_system),
                            LLMMessage(role="user", content=merge_user),
                        ],
                        model=model,
                        reasoning_effort=reasoning_effort,
                        temperature=0.0,
                        cancel_check=lambda: self.controls.requested(run_id),
                        prompt_cache_key=f"doctology:ingest:merge:{self._workspace_hash}",
                    )
                )
                if llm_usage is not None:
                    llm_usage.update(merge_usage_summary(llm_usage, resp.usage))
                parsed = _parse_json_object(resp.content)
                if isinstance(parsed, dict):
                    candidate = str(parsed.get("merged_markdown") or "").strip()
                    if candidate.startswith("# "):
                        merged_text = candidate + "\n"
            except LLMCancelledError:
                raise
            except Exception:
                merged_text = fallback_text

        target_hash = hashlib.sha256(target_path.encode("utf-8")).hexdigest()[:12]
        merged_file = self._run_dir(run_id) / "merged" / f"{target_hash}.md"
        _atomic_write_text(merged_file, merged_text)
        return merged_file.relative_to(self.workspace_root).as_posix()

    def _list_valid_wiki_paths(self, limit: int = 50) -> list[str]:
        wiki_dir = self.workspace_root / "wiki"
        if not wiki_dir.is_dir():
            return []
        paths: list[str] = []
        for path in sorted(wiki_dir.rglob("*.md")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(self.workspace_root).as_posix()
            if rel.startswith("wiki/_meta/"):
                continue
            paths.append(rel)
            if len(paths) >= limit:
                break
        return paths

    def _previously_certified_source_hashes(self, paths: list[str]) -> dict[str, str]:
        outcomes = source_outcomes(self.workspace_root, self.store, paths)
        return {
            path: result.sha256
            for path, result in outcomes.items()
            if result.certified
            and isinstance(result.receipt.get("targetHashes"), dict)
            and all(is_outlook_path(path) == is_outlook_path(t) for t in result.receipt["targetHashes"])
        }

    @staticmethod
    def _compute_diff_summary(
        workspace_root: Path,
        written_targets: list[str],
        pre_write_snapshots: dict[str, str | None],
    ) -> list[dict[str, Any]]:
        summary: list[dict[str, Any]] = []
        for target_rel in sorted(set(written_targets)):
            target_abs = workspace_root / target_rel
            if not target_abs.is_file():
                continue
            new_text = target_abs.read_text(encoding="utf-8")
            old_text = pre_write_snapshots.get(target_rel)
            if old_text is None:
                added = len(new_text.splitlines())
                removed = 0
                action = "created"
            else:
                added = 0
                removed = 0
                for line in difflib.unified_diff(
                    old_text.splitlines(), new_text.splitlines(), lineterm="", n=0
                ):
                    if line.startswith(("+++", "---", "@@")):
                        continue
                    if line.startswith("+"):
                        added += 1
                    elif line.startswith("-"):
                        removed += 1
                action = "updated"
            summary.append(
                {
                    "targetPath": target_rel,
                    "action": action,
                    "addedLines": added,
                    "removedLines": removed,
                }
            )
        return summary

    def _repair_targets(self, state: IngestState, gate_errors: list[str], writes: _ApplyWrites) -> list[str]:
        repaired_targets: list[str] = []
        target_snippets: dict[str, str] = {}
        for target_rel in state.written_targets:
            target_abs = self.workspace_root / target_rel
            if target_abs.is_file():
                target_snippets[target_rel] = target_abs.read_text(encoding="utf-8")

        diagnostics = diagnose_gate_errors(gate_errors)
        has_link_error = any(d["code"] == "broken_markdown_link" for d in diagnostics)
        valid_paths_block = ""
        if has_link_error:
            valid_paths = self._list_valid_wiki_paths(limit=50)
            valid_paths_block = (
                "\n\nValid existing wiki paths (use only these for relative .md links):\n"
                + json.dumps(valid_paths, ensure_ascii=False, indent=2)
            )

        system_prompt = (
            "You are a DocTology autonomous wiki repair worker. Fix EVERY pure-Python gate violation below.\n"
            "Respond with a JSON object:\n"
            '{"files": {"wiki/...md": "# Fixed Title\\n..."}, "omitted_units": {"unit_id": "reason"}}\n'
            "Rules:\n"
            "- Every wiki page MUST start with an H1 heading (# ...) (after closed YAML frontmatter if present).\n"
            "- If YAML frontmatter starts with '---', it MUST be closed with a matching '---' line.\n"
            "- Every relative .md link MUST point to an existing file under wiki/.\n"
            "- Preserve all verified factual content while fixing the violations."
        )
        user_prompt = (
            f"Repair Attempt: {state.repair_attempts}/{state.max_retries}\n\n"
            f"Structured Gate Diagnostics:\n{json.dumps(diagnostics, ensure_ascii=False, indent=2)}\n\n"
            f"Raw Gate Errors:\n{json.dumps(gate_errors, ensure_ascii=False, indent=2)}"
            f"{valid_paths_block}\n\n"
            f"Current written targets:\n{json.dumps(target_snippets, ensure_ascii=False, indent=2)}"
        )
        response = self.llm.complete(
            LLMRequest(
                messages=[
                    LLMMessage(role="system", content=system_prompt),
                    LLMMessage(role="user", content=user_prompt),
                ],
                model=state.model,
                reasoning_effort=state.reasoning_effort,
                temperature=0.0,
                prompt_cache_key=f"doctology:ingest:repair:{self._workspace_hash}",
            )
        )
        state.llm_usage = merge_usage_summary(state.llm_usage, response.usage)
        parsed = _parse_json_object(response.content)
        if not parsed:
            return repaired_targets

        files_patch = parsed.get("files")
        if isinstance(files_patch, dict):
            for rel_path, new_text in files_patch.items():
                if not isinstance(new_text, str):
                    continue
                try:
                    target_abs, norm_target = validate_wiki_target_path(self.workspace_root, str(rel_path))
                except ValueError:
                    continue
                if norm_target not in state.written_targets:
                    continue
                writes.write(target_abs, new_text + ("\n" if not new_text.endswith("\n") else ""))
                repaired_targets.append(norm_target)

        omitted_patch = parsed.get("omitted_units")
        if isinstance(omitted_patch, dict):
            existing_ids = {m["unitId"] for m in state.unit_mappings}
            planned_by_id = {u["unitId"]: u for u in state.planned_units}
            for uid, reason in omitted_patch.items():
                uid_str = str(uid)
                if uid_str in planned_by_id and uid_str not in existing_ids and str(reason).strip():
                    state.unit_mappings.append(
                        UnitMapping(
                            unit_id=uid_str,
                            source_path=str(planned_by_id[uid_str]["sourcePath"]),
                            status="omitted",
                            reason=str(reason).strip(),
                        ).to_dict()
                    )
                    if uid_str not in state.completed_unit_ids:
                        state.completed_unit_ids.append(uid_str)

        return repaired_targets

    # ---------- LangGraph Nodes & Routing ----------

    def _cancelled(
        self, lg: _IngestLGState, by_uid: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Preserve completed unit drafts only. Always revalidate sources and
        # rebuild merges against live targets before offering a fresh review.
        if by_uid is None:
            by_uid = {m["unitId"]: m for m in lg.get("unit_mappings") or []}
        completed = []
        for unit in lg.get("planned_units") or []:
            mapping = by_uid.get(unit["unitId"])
            if mapping is None:
                continue
            if mapping.get("draftPath") and not mapping.get("draftSha256"):
                path = self.workspace_root / mapping["draftPath"]
                if path.is_symlink() or not path.is_file():
                    continue
                mapping = {**mapping, "draftSha256": file_digest(path)}
            completed.append(mapping)
        update = {
            "status": "cancelled", "current_node": "preflight_and_plan",
            "unit_mappings": completed, "completed_unit_ids": [m["unitId"] for m in completed],
            "draft_manifest": {}, "base_target_hashes": {}, "conflicts": [],
            "review_decision": None, "interrupt_payload": None,
            # Clear LangGraph's additive channels before this thread is resumed.
            "draft_results": Overwrite([]), "draft_errors": Overwrite([]),
        }
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(GraphEvent("cancelled", {
            "runId": lg["run_id"], "completedUnits": len(completed),
            "totalUnits": len(lg.get("planned_units") or []),
        }))
        return {**update, "llm_usage": Overwrite(lg.get("llm_usage") or {})}

    def _node_preflight_and_plan(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
        source_paths = list(lg.get("source_paths") or [])
        node = {"node": "preflight_and_plan", "runId": run_id,
                "parallelism": lg.get("parallelism", self.parallelism)}
        self._emit(GraphEvent("node_start", {**node, "activeSourceCount": len(source_paths)}))
        normalized_sources: list[str] = []
        source_hashes: dict[str, str] = {}
        skipped_sources: list[str] = []
        errors = []
        if lg.get("mode") != "wiki":
            errors = ["ingest_forbidden_in_mode: wiki mode is required"]
        elif not source_paths:
            errors = ["no_sources: at least one source path is required"]
        elif lg.get("source_hashes"):
            # Unit-boundary resumes must not draft from a now-stale extraction.
            errors = check_source_freshness(self.workspace_root, lg["source_hashes"])
            normalized_sources = source_paths
            source_hashes = dict(lg["source_hashes"])
            skipped_sources = list(lg.get("skipped_sources") or [])
        else:
            try:
                for raw_src in source_paths:
                    if self.controls.requested(run_id):
                        return self._cancelled(lg)
                    abs_path, rel_posix = validate_source_path(self.workspace_root, raw_src)
                    if rel_posix not in source_hashes:
                        source_hashes[rel_posix] = file_digest(abs_path)
                        if error := check_extraction(self.workspace_root, rel_posix):
                            errors.append(error)
                if self.controls.requested(run_id):
                    return self._cancelled(lg)
                if not errors and lg.get("incremental"):
                    certified = self._previously_certified_source_hashes(list(source_hashes))
                    skipped_sources = [p for p, digest in source_hashes.items() if certified.get(p) == digest]
                    # Even a no-op run must validate the originals before reporting completion.
                    errors.extend(check_source_freshness(
                        self.workspace_root, {p: source_hashes[p] for p in skipped_sources}
                    ))
                    for path in skipped_sources:
                        del source_hashes[path]
                normalized_sources = list(source_hashes)
            except (OSError, ValueError) as exc:
                errors = [f"preflight_failed: {exc}"]

        node["activeSourceCount"] = len(normalized_sources)
        terminal = bool(errors or (not normalized_sources and skipped_sources))
        if self.controls.requested(run_id) or (terminal and not self.controls.seal(run_id)):
            return self._cancelled(lg)
        if errors:
            self._checkpoint_store(self._to_ingest_state({**lg, "status": "failed", "gate_errors": errors}))
            self._emit(GraphEvent("node_end", {**node, "status": "failed", "durationMs": _elapsed_ms(t0)}))
            self._emit(GraphEvent("error", {"runId": run_id, "errors": errors}))
            return {"status": "failed", "gate_errors": errors}

        update = {
            "source_paths": normalized_sources,
            "source_hashes": source_hashes,
            "skipped_sources": skipped_sources,
            "status": "running",
            "current_node": "plan_units",
        }
        if not normalized_sources and skipped_sources:
            warnings = list(lg.get("warnings") or [])
            warnings.append(f"incremental_noop: skipped {len(skipped_sources)} unchanged certified source(s)")
            update.update(warnings=warnings, status="certified", current_node="preflight_and_plan")
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(
            GraphEvent(
                "node_end",
                {
                    **node,
                    "durationMs": _elapsed_ms(t0),
                    "sourceCount": len(normalized_sources),
                    "skippedCount": len(skipped_sources),
                    "sourcePaths": list(normalized_sources),
                    "skippedSources": list(skipped_sources),
                },
            )
        )
        if update["status"] == "certified":
            self._emit(GraphEvent("certified", {
                "runId": run_id,
                "corpusFingerprint": "",
                "writtenTargets": [],
                "metaUpdates": [],
                "skippedSources": skipped_sources,
                "receipts": [],
                "llmUsage": lg.get("llm_usage") or {},
            }))
        return update

    @staticmethod
    def _route_after_preflight(lg: _IngestLGState) -> str:
        return END if lg.get("status") in {"failed", "certified", "cancelled"} else "plan_units"

    def _plan_failed(self, lg: _IngestLGState, start: float) -> dict:
        run_id = lg["run_id"]
        if not self.controls.seal(run_id):
            return self._cancelled(lg)
        errors = ["stale_source: source changed or became unavailable during unit planning"]
        update = {"status": "failed", "gate_errors": errors}
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(GraphEvent("node_end", {
            "node": "plan_units", "runId": run_id, "status": "failed", "durationMs": _elapsed_ms(start),
        }))
        self._emit(GraphEvent("error", {"runId": run_id, "errors": errors}))
        return update

    def _node_plan_units(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
        self._emit(GraphEvent("node_start", {"node": "plan_units", "runId": run_id}))
        planned = list(lg.get("planned_units") or [])
        update: dict[str, Any] = {"current_node": "fan_out_drafts"}
        if planned:
            if any(u["sourceSha256"] != lg["source_hashes"].get(u["sourcePath"]) for u in planned):
                return self._plan_failed(lg, t0)
            # Redraft staging files removed or changed while the run was stopped.
            valid = []
            for mapping in lg.get("unit_mappings") or []:
                if digest := mapping.get("draftSha256"):
                    path = self.workspace_root / mapping["draftPath"]
                    if path.is_symlink() or not path.is_file() or file_digest(path) != digest:
                        continue
                valid.append(mapping)
            update.update(unit_mappings=valid, completed_unit_ids=[m["unitId"] for m in valid])
        else:
            for src_rel in lg.get("source_paths") or []:
                if self.controls.requested(run_id):
                    return self._cancelled(lg)
                try:
                    units = split_source_units(self.workspace_root, src_rel, max_unit_bytes=self.max_unit_bytes)
                    if any(u.source_sha256 != lg["source_hashes"].get(u.source_path) for u in units):
                        return self._plan_failed(lg, t0)
                    planned.extend(manifest_units(self.workspace_root, units))
                except (OSError, ValueError):
                    return self._plan_failed(lg, t0)
            if lg.get("incremental"):
                mappings, warnings = reusable_units(self.workspace_root, self.store, planned)
                update.update(unit_mappings=mappings, completed_unit_ids=[m["unitId"] for m in mappings],
                              warnings=[*(lg.get("warnings") or []), *warnings])
        update["planned_units"] = planned
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        counts = dict.fromkeys(lg.get("source_paths") or [], 0)
        for unit in planned:
            source = unit["sourcePath"]
            counts[source] = counts.get(source, 0) + 1
        self._emit(
            GraphEvent("node_end", {
                "node": "plan_units", "runId": run_id,
                "unitCount": len(planned), "unitCountsBySource": counts,
                "parallelism": lg.get("parallelism", self.parallelism),
                "units": [
                    {"unitId": u["unitId"], "sourcePath": u["sourcePath"],
                     "headingPath": u.get("headingPath", ""),
                     "title": _unit_title(u["sourcePath"], u.get("headingPath", ""))}
                    for u in planned[:200]
                ],
                "durationMs": _elapsed_ms(t0),
            })
        )
        return update

    def _route_fan_out_drafts(self, lg: _IngestLGState) -> list[Send] | str:
        if lg.get("status") in {"cancelled", "failed"}:
            return END
        completed = set(lg.get("completed_unit_ids") or [])
        planned = lg.get("planned_units") or []
        pending = [u for u in planned if str(u["unitId"]) not in completed]
        if not pending or self.controls.requested(lg["run_id"]):
            return "reconcile_conflicts"
        # Prime the shared wiki-only snapshot once on the coordinator thread before worker fan-out.
        try:
            self._draft_wiki_snapshot(lg["run_id"])
        except Exception:
            pass
        positions = _unit_positions(planned)
        pending.sort(key=lambda unit: (
            Path(unit["sourcePath"]).parent.as_posix(),
            unit["sourcePath"],
            positions[unit["unitId"]]["unit_index"],
        ))
        return [
            Send(
                "draft_unit",
                {
                    "run_id": lg["run_id"],
                    "parallelism": lg.get("parallelism", self.parallelism),
                    "model": lg.get("model", ""),
                    "reasoning_effort": lg.get("reasoning_effort"),
                    "unit": u,
                    **positions[u["unitId"]],
                },
            )
            for u in pending
        ]

    def _node_draft_unit(self, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = str(payload["run_id"])
        if self.controls.requested(run_id):
            return {"draft_results": [], "draft_errors": []}
        model = str(payload.get("model") or "")
        unit = SourceUnit.from_dict(payload["unit"])
        with self._slot_lock:
            pool = self._slot_pools.get(run_id)
        try:
            slot = pool.get_nowait() if pool is not None else 1
        except queue.Empty:
            pool = None
            slot = 1

        t0 = time.monotonic()
        lane = {"workerSlot": slot, "parallelism": payload.get("parallelism", self.parallelism),
                "headingPath": unit.heading_path}
        started = {"runId": run_id, "unitId": unit.unit_id, "sourcePath": unit.source_path,
                   "rawPath": unit.source_path, "title": _unit_title(unit.source_path, unit.heading_path),
                   **lane}
        llm_usage: dict[str, Any] = {}
        try:
            self._emit(GraphEvent("unit_started", started))
            draft = self._draft_single_unit(
                run_id, model, unit, payload.get("reasoning_effort"),
                unit_index=payload.get("unit_index", 1),
                total_source_units=payload.get("total_source_units", 1),
                document_outline=payload.get("document_outline"),
                llm_usage=llm_usage,
            )
            if draft is None:
                return {"draft_results": [], "draft_errors": []}
            mapping, _ = draft
            result = mapping.to_dict()
            event = unit_drafted_event(run_id, result, unit.heading_path)
            event.data.update(lane, durationMs=_elapsed_ms(t0))
            self._emit(event)
            return {"draft_results": [result], "draft_errors": [], "llm_usage": llm_usage}
        except Exception as exc:
            self._emit(GraphEvent("unit_failed", {**started, "durationMs": _elapsed_ms(t0), "error": str(exc)}))
            return {"draft_results": [], "draft_errors": [f"draft_worker_failed: {exc}"], "llm_usage": llm_usage}
        finally:
            if pool is not None:
                pool.put_nowait(slot)

    def _node_reconcile_conflicts(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
        # Fold any collision redrafts and merges into a local copy for this serial node.
        lg = {**lg, "llm_usage": dict(lg.get("llm_usage") or {})}
        self._emit(GraphEvent("node_start", {"node": "reconcile_conflicts", "runId": run_id}))
        draft_errors = list(lg.get("draft_errors") or [])
        by_uid = {m["unitId"]: m for m in lg.get("unit_mappings") or []}
        by_uid.update((m["unitId"], m) for m in lg.get("draft_results") or [])
        if self.controls.requested(run_id):
            return self._cancelled(lg, by_uid)
        reused_hashes = {m["targetPath"]: m["reusedTargetSha256"] for m in by_uid.values()
                         if m.get("reusedFromRunId")}
        # A newly generated draft can select a previously untouched page. Fall
        # back to normal drafting for all colliding projections on that page.
        if reused_hashes and not draft_errors:
            draft_errors.extend(check_target_freshness(self.workspace_root, reused_hashes))
            plans = {u["unitId"]: u for u in lg["planned_units"]}
            positions = _unit_positions(lg["planned_units"])
            while not draft_errors:
                fresh = {m.get("targetPath") for m in by_uid.values() if not m.get("reusedFromRunId")}
                collisions = [m["unitId"] for m in by_uid.values()
                              if m.get("reusedFromRunId") and m["targetPath"] in fresh]
                if not collisions:
                    break
                for uid in collisions:
                    result = self._node_draft_unit({**lg, "unit": plans[uid], **positions[uid]})
                    lg["llm_usage"] = _combine_llm_usage(lg["llm_usage"], result.get("llm_usage") or {})
                    if not result["draft_results"] and self.controls.requested(run_id):
                        return self._cancelled(lg, by_uid)
                    if result["draft_errors"]:
                        draft_errors.extend(result["draft_errors"])
                        break
                    by_uid[uid] = result["draft_results"][0]
        if draft_errors:
            if not self.controls.seal(run_id):
                return self._cancelled(lg, by_uid)
            st = self._to_ingest_state({**lg, "status": "failed", "gate_errors": draft_errors})
            self._checkpoint_store(st)
            self._emit(GraphEvent("node_end", {"node": "reconcile_conflicts", "runId": run_id,
                                               "status": "failed", "durationMs": _elapsed_ms(t0)}))
            self._emit(GraphEvent("error", {"runId": run_id, "errors": draft_errors}))
            return {"status": "failed", "gate_errors": draft_errors, "llm_usage": Overwrite(lg["llm_usage"])}

        ordered_mappings: list[dict[str, Any]] = []
        completed_ids: list[str] = []
        for u in lg.get("planned_units") or []:
            uid = str(u["unitId"])
            if uid in by_uid:
                ordered_mappings.append(by_uid[uid])
                completed_ids.append(uid)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for mapping in ordered_mappings:
            if mapping.get("reusedFromRunId"):
                continue
            if mapping.get("status") == "projected" and mapping.get("targetPath"):
                grouped.setdefault(str(mapping["targetPath"]), []).append(mapping)

        draft_manifest: dict[str, str] = {}
        base_target_hashes = dict(reused_hashes)
        conflicts: list[dict[str, Any]] = []
        model = str(lg.get("model") or "")
        reasoning_effort = lg.get("reasoning_effort")
        for target_path, group in sorted(grouped.items()):
            if self.controls.requested(run_id):
                return self._cancelled(lg, by_uid)
            existing_text = ""
            try:
                target_abs, _ = validate_wiki_target_path(self.workspace_root, target_path)
                if target_abs.is_file():
                    base_target_hashes.setdefault(target_path, file_digest(target_abs))
                    existing_text = target_abs.read_text(encoding="utf-8")
                else:
                    base_target_hashes.setdefault(target_path, "__absent__")
            except (OSError, ValueError):
                base_target_hashes.setdefault(target_path, "__absent__")

            try:
                merged_rel = self._merge_drafts(
                    run_id,
                    target_path,
                    group,
                    existing_text=existing_text,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    llm_usage=lg["llm_usage"],
                )
            except LLMCancelledError:
                return self._cancelled(lg, by_uid)
            draft_manifest[target_path] = merged_rel
            distinct_sources = sorted({str(m["sourcePath"]) for m in group})
            if len(distinct_sources) > 1:
                conflicts.append(
                    {
                        "targetPath": target_path,
                        "sources": distinct_sources,
                        "unitIds": [str(m["unitId"]) for m in group],
                        "mergedDraftPath": merged_rel,
                        "existingTarget": bool(existing_text.strip()),
                    }
                )

        if self.controls.requested(run_id):
            return self._cancelled(lg, by_uid)
        update = {
            "unit_mappings": ordered_mappings,
            "completed_unit_ids": completed_ids,
            "draft_manifest": draft_manifest,
            "base_target_hashes": base_target_hashes,
            "conflicts": conflicts,
            "current_node": "review_gate",
        }
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(
            GraphEvent(
                "node_end",
                {
                    "node": "reconcile_conflicts",
                    "runId": run_id,
                    "targetCount": len(draft_manifest),
                    "conflictCount": len(conflicts),
                    "conflicts": list(conflicts),
                    "mergedTargets": list(draft_manifest),
                    "durationMs": _elapsed_ms(t0),
                },
            )
        )
        return {**update, "llm_usage": Overwrite(lg["llm_usage"])}

    @staticmethod
    def _route_after_reconcile(lg: _IngestLGState) -> str:
        return END if lg.get("status") in {"failed", "cancelled"} else "review_gate"

    def _node_review_gate(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
        if not self.controls.seal(run_id):
            return self._cancelled(lg)
        self._emit(GraphEvent("node_start", {"node": "review_gate", "runId": run_id}))
        conflicts = list(lg.get("conflicts") or [])
        decision = lg.get("review_decision")
        feedback = str(lg.get("review_feedback") or "")
        model = str(lg.get("model") or "")
        reasoning_effort = lg.get("reasoning_effort")

        autonomous = bool(lg.get("autonomous", False))
        needs_interrupt = (
            bool(lg.get("require_review")) or (len(conflicts) > 0 and not autonomous)
        ) and decision is None
        if needs_interrupt:
            reason = "cross_source_conflict" if conflicts else "review_required"
            req = InterruptRequest(
                interrupt_id=f"int_{uuid.uuid4().hex[:12]}",
                node="review_gate",
                reason=reason,
                conflicts=conflicts,
                summary={
                    "sourceCount": len(lg.get("source_paths") or []),
                    "unitCount": len(lg.get("planned_units") or []),
                    "targetPaths": sorted((lg.get("draft_manifest") or {}).keys()),
                    "conflictCount": len(conflicts),
                },
            )
            req_dict = req.to_dict()
            try:
                resumed = interrupt(req_dict)
            except GraphInterrupt:
                # LangGraph re-enters this node on approval. Publish only an actual pause.
                paused_st = self._to_ingest_state(
                    {**lg, "status": "interrupted", "interrupt_payload": req_dict, "current_node": "review_gate"}
                )
                self._checkpoint_store(paused_st)
                self._emit(GraphEvent("interrupt", {"runId": run_id, "interrupt": req_dict}))
                raise
            if isinstance(resumed, dict):
                decision = resumed.get("decision")
                feedback = str(resumed.get("feedback") or feedback)
                if resumed.get("model"):
                    model = str(resumed["model"])
                if resumed.get("reasoning_effort") is not None:
                    reasoning_effort = str(resumed["reasoning_effort"])
            elif isinstance(resumed, str):
                decision = resumed

        if decision == "reject":
            update = {
                "status": "rejected",
                "review_decision": "reject",
                "review_feedback": feedback,
                "interrupt_payload": None,
                "model": model,
                "reasoning_effort": reasoning_effort,
            }
            self._checkpoint_store(self._to_ingest_state({**lg, **update}))
            self._emit(GraphEvent("node_end", {"node": "review_gate", "runId": run_id,
                                               "decision": decision, "durationMs": _elapsed_ms(t0)}))
            self._emit(GraphEvent("rejected", {"runId": run_id, "feedback": feedback}))
            return update

        update = {
            "status": "running",
            "review_decision": decision,
            "review_feedback": feedback,
            "interrupt_payload": None,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "current_node": "single_writer_apply",
        }
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(GraphEvent("node_end", {"node": "review_gate", "runId": run_id,
                                           "decision": decision or "pass", "durationMs": _elapsed_ms(t0)}))
        return update

    @staticmethod
    def _route_after_review(lg: _IngestLGState) -> str:
        return END if lg.get("status") in {"rejected", "cancelled"} else "apply_and_gate"

    def _node_apply_and_gate(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        if not self.controls.seal(lg["run_id"]):
            return self._cancelled(lg)
        state = self._to_ingest_state(lg)
        node = {"node": "apply_and_gate", "runId": state.run_id}
        self._emit(GraphEvent("node_start", node))
        update = self._apply_and_gate(state)
        self._emit(GraphEvent("node_end", {
            **node, "writtenTargets": state.written_targets,
            "quarantinedTargets": state.quarantined_targets,
            "repairAttempts": state.repair_attempts, "gateErrors": state.gate_errors,
            "status": state.status, "durationMs": _elapsed_ms(t0),
        }))
        return {**update, "llm_usage": Overwrite(state.llm_usage)}

    @contextmanager
    def _writer_transaction(self, state: IngestState) -> Iterator[_ApplyWrites]:
        with WriterLock(self.workspace_root):
            writes = _ApplyWrites(self.workspace_root)
            committed = False
            try:
                yield writes
                committed = state.status == "certified"
            except Exception as exc:
                # Provider errors can contain credentials or request bodies.
                state.gate_errors.append(f"apply_failed: {state.current_node} ({type(exc).__name__})")
            finally:
                if not committed:
                    state.gate_errors.extend(writes.rollback())
                    state.status = "failed"
                    state.written_targets = [
                        target for target in state.draft_manifest if self.workspace_root / target in writes.expected
                    ]
                    state.meta_updates = []
                    state.coverage_receipts = []
                    state.corpus_fingerprint = ""
                    state.diff_summary = []
                    self._checkpoint_store(state)
                    self._emit(GraphEvent("error", {"runId": state.run_id, "errors": state.gate_errors}))

    def _check_run_sources(self, state: IngestState) -> list[str]:
        hashes = dict(state.source_hashes)
        if state.skipped_sources:
            # A mixed batch may have been paused for review after skipping a
            # source. Do not publish an obsolete skip alongside the new pages.
            previous = self._previously_certified_source_hashes(state.skipped_sources)
            for source in state.skipped_sources:
                if source not in previous:
                    return [f"stale_source: {source} no longer has a valid receipt"]
                hashes[source] = previous[source]
        return check_source_freshness(self.workspace_root, hashes)

    def _apply_and_gate(self, state: IngestState) -> dict[str, Any]:
        with self._writer_transaction(state) as writes:
            write_started = time.monotonic()
            self._emit(GraphEvent("node_start", {"node": "single_writer_apply", "runId": state.run_id}))
            stale_errors = self._check_run_sources(state)

            if state.base_target_hashes:
                stale_errors.extend(check_target_freshness(self.workspace_root, state.base_target_hashes))

            if stale_errors:
                state.gate_errors = stale_errors
                return {"status": "failed", "gate_errors": stale_errors}

            written: list[str] = []
            for target_rel, draft_rel in sorted(state.draft_manifest.items()):
                target_abs, norm_target = validate_wiki_target_path(self.workspace_root, target_rel)
                draft_abs = self.workspace_root / draft_rel
                content = draft_abs.read_text(encoding="utf-8")
                writes.write(target_abs, content)
                written.append(norm_target)

            state.written_targets = written
            state.current_node = "run_loop_gates"
            self._checkpoint_store(state)
            self._emit(
                GraphEvent("node_end", {"node": "single_writer_apply", "runId": state.run_id,
                                        "writtenTargets": written, "durationMs": _elapsed_ms(write_started)})
            )

            quarantine_applied = False
            while state.current_node == "run_loop_gates":
                self._emit(GraphEvent("node_start", {"node": "run_loop_gates", "runId": state.run_id}))
                gate_result, receipts, corpus_fp = verify_ingest_gates(
                    self.workspace_root,
                    source_hashes=state.source_hashes,
                    planned_units=state.planned_units,
                    unit_mappings=state.unit_mappings,
                    written_targets=state.written_targets,
                )
                state.gate_errors = list(gate_result.errors)
                state.warnings.extend(gate_result.warnings)
                self._emit(GraphEvent("gate_result", {"runId": state.run_id, "gate": gate_result.to_dict()}))

                if gate_result.passed:
                    state.coverage_receipts = receipts
                    state.corpus_fingerprint = corpus_fp
                    state.current_node = "seal_and_certify"
                    break

                # The repair worker can amend drafts, never raw inputs.
                has_stale = any(
                    err.startswith(("stale_source:", "source_unavailable:", "extraction_incomplete:", "stale_reused_target:"))
                    for err in gate_result.errors
                )
                if has_stale or state.repair_attempts >= state.max_retries:
                    if state.autonomous and not has_stale and not quarantine_applied:
                        failing = extract_failing_targets(gate_result.errors).intersection(state.written_targets)
                        healthy = [t for t in state.written_targets if t not in failing]
                        if failing and healthy:
                            quarantine_applied = True
                            for bad_target in sorted(failing):
                                writes.restore(self.workspace_root / bad_target)
                                bad_errors = [e for e in gate_result.errors if bad_target in e]
                                bad_unit_ids: list[str] = []
                                reason = f"quarantined: {'; '.join(bad_errors[:2]) or 'gate_failed'}"
                                for idx, mapping in enumerate(state.unit_mappings):
                                    if mapping.get("targetPath") == bad_target:
                                        bad_unit_ids.append(str(mapping.get("unitId") or ""))
                                        state.unit_mappings[idx] = {
                                            **mapping,
                                            "status": "omitted",
                                            "targetPath": "",
                                            "reason": reason,
                                        }
                                state.quarantined_targets.append(
                                    {
                                        "targetPath": bad_target,
                                        "unitIds": bad_unit_ids,
                                        "errors": bad_errors,
                                    }
                                )
                            state.written_targets = healthy
                            state.warnings.append(
                                f"quarantined_targets: {', '.join(sorted(failing))}"
                            )
                            self._checkpoint_store(state)
                            self._emit(
                                GraphEvent(
                                    "quarantined",
                                    {"runId": state.run_id, "targets": state.quarantined_targets,
                                     "quarantinedTargets": state.quarantined_targets},
                                )
                            )
                            continue

                    state.status = "failed"
                    break

                state.repair_attempts += 1
                repair_started = time.monotonic()
                self._emit(
                    GraphEvent("node_start", {"node": "repair_node", "runId": state.run_id, "attempt": state.repair_attempts})
                )
                repaired = self._repair_targets(state, gate_result.errors, writes)
                # Recheck even when the provider returned no changes. A user
                # may have edited one of the targets while the request ran.
                writes.check_current()
                self._checkpoint_store(state)
                self._emit(
                    GraphEvent(
                        "node_end",
                        {
                            "node": "repair_node",
                            "runId": state.run_id,
                            "attempt": state.repair_attempts,
                            "repairedTargets": repaired,
                            "durationMs": _elapsed_ms(repair_started),
                        },
                    )
                )

            if state.current_node == "seal_and_certify":
                self._emit(GraphEvent("node_start", {"node": "seal_and_certify", "runId": state.run_id}))
                state.diff_summary = self._compute_diff_summary(
                    self.workspace_root, state.written_targets,
                    {p.relative_to(self.workspace_root).as_posix(): old[0].decode("utf-8") if old else None
                     for p, old in writes.originals.items()},
                )
                state.meta_updates = sync_wiki_meta(
                    self.workspace_root,
                    run_id=state.run_id,
                    source_paths=state.source_paths,
                    written_targets=state.written_targets,
                    coverage_receipts=state.coverage_receipts,
                    corpus_fingerprint=state.corpus_fingerprint,
                    autonomous=state.autonomous,
                    repair_attempts=state.repair_attempts,
                    skipped_sources=state.skipped_sources,
                    quarantined_targets=state.quarantined_targets,
                    diff_summary=state.diff_summary,
                    conflicts=state.conflicts,
                    write_text=writes.write,
                )
                receipt_file = self._run_dir(state.run_id) / "receipt.json"
                writes.write(
                    receipt_file,
                    json.dumps(
                        {
                            "runId": state.run_id,
                            "autonomous": state.autonomous,
                            "corpusFingerprint": state.corpus_fingerprint,
                            "receipts": state.coverage_receipts,
                            "writtenTargets": state.written_targets,
                            "quarantinedTargets": state.quarantined_targets,
                            "skippedSources": state.skipped_sources,
                            "diffSummary": state.diff_summary,
                            "metaUpdates": state.meta_updates,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                )
                writes.check_current()
                stale_errors = self._check_run_sources(state)
                stale_errors.extend(check_target_freshness(self.workspace_root, {
                    path: digest for receipt in state.coverage_receipts
                    for path, digest in receipt["targetHashes"].items()
                }))
                if stale_errors:
                    state.gate_errors = stale_errors
                    return {"status": "failed", "gate_errors": stale_errors}
                state.status = "certified"
                self._checkpoint_store(state)
                self._emit(
                    GraphEvent(
                        "certified",
                        {
                            "runId": state.run_id,
                            "corpusFingerprint": state.corpus_fingerprint,
                            "writtenTargets": state.written_targets,
                            "quarantinedTargets": state.quarantined_targets,
                            "skippedSources": state.skipped_sources,
                            "diffSummary": state.diff_summary,
                            "metaUpdates": state.meta_updates,
                            "receipts": state.coverage_receipts,
                            "llmUsage": state.llm_usage,
                        },
                    )
                )

        return {
            "status": state.status,
            "current_node": state.current_node,
            "written_targets": state.written_targets,
            "quarantined_targets": state.quarantined_targets,
            "diff_summary": state.diff_summary,
            "meta_updates": state.meta_updates,
            "coverage_receipts": state.coverage_receipts,
            "corpus_fingerprint": state.corpus_fingerprint,
            "repair_attempts": state.repair_attempts,
            "gate_errors": state.gate_errors,
            "warnings": state.warnings,
            "unit_mappings": state.unit_mappings,
            "completed_unit_ids": state.completed_unit_ids,
        }

    @staticmethod
    def _route_after_apply(lg: _IngestLGState) -> str:
        if lg.get("status") == "certified" and bool(lg.get("written_targets")):
            return "refresh_retrieval"
        return END

    def _node_refresh_retrieval(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
        self._emit(GraphEvent("node_start", {"node": "refresh_retrieval", "runId": run_id}))
        refresh_info = refresh_wiki_retrieval_index(self.workspace_root)
        warnings = list(lg.get("warnings") or [])
        if refresh_info.get("status") == "error":
            warnings.append(f"retrieval_refresh_failed: {refresh_info.get('error', 'unknown')}")
        update = {
            "retrieval_refresh": refresh_info,
            "warnings": warnings,
            "current_node": "refresh_retrieval",
        }
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(
            GraphEvent(
                "node_end",
                {"node": "refresh_retrieval", "runId": run_id, "retrievalRefresh": refresh_info,
                 "durationMs": _elapsed_ms(t0)},
            )
        )
        return update

    # ---------- Public API ----------

    def _latest_store_state(self, run_id: str, fallback: IngestState) -> IngestState:
        saved = self.store.get_graph_run(run_id)
        if saved and isinstance(saved.get("state"), dict):
            return IngestState.from_record(saved["state"])
        return fallback

    def _effective_parallelism(self, parallelism: int | None) -> int:
        return max(1, min(8, self.parallelism if parallelism is None else parallelism))

    def _stream_run(
        self, graph_input: _IngestLGState | Command, fallback: IngestState, parallelism: int,
    ) -> Iterator[tuple[GraphEvent, IngestState]]:
        rid = fallback.run_id
        config = {"configurable": {"thread_id": rid}, "max_concurrency": parallelism}
        pool: queue.Queue[int] = queue.Queue()
        for slot in range(1, parallelism + 1):
            pool.put_nowait(slot)
        with self._slot_lock:
            if rid in self._slot_pools:
                raise ValueError(f"Ingest run {rid} is already streaming")
            self._slot_pools[rid] = pool
            self._run_outlines[rid] = {}
        try:
            # LangGraph's synchronous custom stream consumes an executor thread waiting
            # for events. Give the node runner its own bounded executor so a single
            # worker can make progress and all requested lanes are available.
            with BackgroundExecutor(config) as submit:
                config["configurable"][CONFIG_KEY_RUNNER_SUBMIT] = weakref.WeakMethod(submit)
                for event in self.compiled_graph.stream(graph_input, config=config, stream_mode="custom"):
                    if isinstance(event, GraphEvent):
                        yield event, self._latest_store_state(rid, fallback)
        finally:
            with self._slot_lock:
                self._slot_pools.pop(rid)
                self._run_wiki_snapshots.pop(rid, None)
                self._run_outlines.pop(rid, None)

    def start_stream(
        self,
        source_paths: list[str],
        *,
        require_review: bool = False,
        autonomous: bool | None = None,
        incremental: bool | None = None,
        model: str = "",
        reasoning_effort: str | None = None,
        run_id: str | None = None,
        parallelism: int | None = None,
    ) -> Iterator[tuple[GraphEvent, IngestState]]:
        rid = run_id or f"ing_{uuid.uuid4().hex[:12]}"
        effective_parallelism = self._effective_parallelism(parallelism)
        use_autonomous = self.autonomous if autonomous is None else bool(autonomous)
        use_incremental = self.incremental if incremental is None else bool(incremental)
        initial: _IngestLGState = {
            "run_id": rid,
            "parallelism": effective_parallelism,
            "workspace_root": str(self.workspace_root),
            "mode": self.mode,
            "source_paths": list(source_paths),
            "model": model,
            "reasoning_effort": reasoning_effort,
            "require_review": bool(require_review),
            "autonomous": use_autonomous,
            "incremental": use_incremental,
            "max_retries": self.max_retries,
            "source_hashes": {},
            "skipped_sources": [],
            "planned_units": [],
            "completed_unit_ids": [],
            "unit_mappings": [],
            "draft_results": [],
            "draft_errors": [],
            "draft_manifest": {},
            "base_target_hashes": {},
            "conflicts": [],
            "review_decision": None,
            "review_feedback": "",
            "interrupt_payload": None,
            "written_targets": [],
            "quarantined_targets": [],
            "diff_summary": [],
            "meta_updates": [],
            "retrieval_refresh": {},
            "coverage_receipts": [],
            "corpus_fingerprint": "",
            "repair_attempts": 0,
            "gate_errors": [],
            "warnings": [],
            "status": "pending",
            "current_node": "preflight_and_plan",
        }
        with self.controls.claim(rid):
            yield from self._stream_run(
                {**initial, "llm_usage": Overwrite({})}, self._to_ingest_state(initial), effective_parallelism,
            )

    def start(
        self,
        source_paths: list[str],
        *,
        require_review: bool = False,
        autonomous: bool | None = None,
        incremental: bool | None = None,
        model: str = "",
        reasoning_effort: str | None = None,
        run_id: str | None = None,
        parallelism: int | None = None,
    ) -> IngestState:
        rid = run_id or f"ing_{uuid.uuid4().hex[:12]}"
        final_state: IngestState | None = None
        for _, state in self.start_stream(
            source_paths,
            require_review=require_review,
            autonomous=autonomous,
            incremental=incremental,
            model=model,
            reasoning_effort=reasoning_effort,
            run_id=rid,
            parallelism=parallelism,
        ):
            final_state = state
        if final_state is None:
            saved = self.store.get_graph_run(rid)
            assert saved is not None
            return IngestState.from_record(saved["state"])
        return final_state

    def resume_stream(
        self,
        run_id: str,
        *,
        decision: str | None = None,
        feedback: str = "",
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> Iterator[tuple[GraphEvent, IngestState]]:
        # Claim before reading durable state so concurrent requests cannot
        # replay the same stopped run or consume the same approval twice.
        with self.controls.claim(run_id, cancellable=decision is None):
            yield from self._resume_claimed(run_id, decision, feedback, model, reasoning_effort)

    def _resume_claimed(
        self, run_id: str, decision: str | None, feedback: str, model: str | None, reasoning_effort: str | None,
    ) -> Iterator[tuple[GraphEvent, IngestState]]:
        saved = self.store.get_graph_run(run_id)
        if saved is None or saved.get("graphId") != "wiki_ingest":
            raise KeyError(f"Ingest run not found: {run_id}")
        state = IngestState.from_record(saved["state"])
        if state.status in {"certified", "rejected"}:
            raise ValueError(f"Ingest run {run_id} is already terminal ({state.status})")
        if decision is not None and decision not in {"approve", "reject"}:
            raise ValueError(f"Invalid review decision: {decision!r}")
        if state.status == "cancelled" and decision is not None:
            raise ValueError("Resume a cancelled run without a review decision")
        if state.status == "interrupted" and decision is None:
            raise ValueError("A review decision is required")

        config = {"configurable": {"thread_id": run_id}}
        snapshot = self.compiled_graph.get_state(config)
        parallelism = self._effective_parallelism(snapshot.values.get("parallelism") if snapshot else None)
        if state.status != "cancelled" and snapshot is not None and snapshot.next:
            # Native LangGraph Command(resume=...) from persistent StudioSqliteSaver checkpoint
            cmd = Command(
                resume={
                    "decision": decision,
                    "feedback": feedback,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                }
            )
            yield from self._stream_run(cmd, state, parallelism)
            return

        # Unit-boundary recovery for stopped runs and runs seeded directly in StudioStore.
        if model is not None:
            state.model = model
        if reasoning_effort is not None:
            state.reasoning_effort = reasoning_effort
        if decision is not None:
            state.review_decision = decision
        if feedback:
            state.review_feedback = feedback
        seeded: _IngestLGState = {
            "run_id": state.run_id,
            "parallelism": parallelism,
            "workspace_root": state.workspace_root,
            "mode": state.mode,
            "source_paths": list(state.source_paths),
            "model": state.model,
            "reasoning_effort": state.reasoning_effort,
            "require_review": state.require_review,
            "autonomous": state.autonomous,
            "incremental": state.incremental,
            "max_retries": state.max_retries,
            "source_hashes": dict(state.source_hashes),
            "skipped_sources": list(state.skipped_sources),
            "planned_units": list(state.planned_units),
            "completed_unit_ids": list(state.completed_unit_ids),
            "unit_mappings": list(state.unit_mappings),
            "draft_results": [],
            "draft_errors": [],
            "draft_manifest": dict(state.draft_manifest),
            "base_target_hashes": dict(state.base_target_hashes),
            "conflicts": list(state.conflicts),
            "review_decision": state.review_decision,
            "review_feedback": state.review_feedback,
            "interrupt_payload": state.interrupt,
            "written_targets": list(state.written_targets),
            "quarantined_targets": list(state.quarantined_targets),
            "diff_summary": list(state.diff_summary),
            "meta_updates": list(state.meta_updates),
            "retrieval_refresh": dict(state.retrieval_refresh),
            "coverage_receipts": list(state.coverage_receipts),
            "corpus_fingerprint": state.corpus_fingerprint,
            "repair_attempts": state.repair_attempts,
            "gate_errors": list(state.gate_errors),
            "warnings": list(state.warnings),
            # The prior LangGraph checkpoint may already hold these calls.
            "llm_usage": Overwrite(dict(state.llm_usage)),
            "status": "running",
            "current_node": state.current_node,
        }
        yield from self._stream_run(seeded, state, parallelism)

    def resume(
        self,
        run_id: str,
        *,
        decision: str | None = None,
        feedback: str = "",
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> IngestState:
        final_state: IngestState | None = None
        for _, state in self.resume_stream(
            run_id,
            decision=decision,
            feedback=feedback,
            model=model,
            reasoning_effort=reasoning_effort,
        ):
            final_state = state
        if final_state is None:
            saved = self.store.get_graph_run(run_id)
            assert saved is not None
            return IngestState.from_record(saved["state"])
        return final_state
