"""WikiIngestGraph: native LangGraph StateGraph with Send parallel fan-out, interrupt/Command review, and pure-Python gates."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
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
import uuid
import weakref

from langgraph._internal._constants import CONFIG_KEY_RUNNER_SUBMIT
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.pregel._executor import BackgroundExecutor
from langgraph.types import Command, Overwrite, Send, interrupt

from studio.core import extra_index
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
from studio.core.llm import LLMClient, LLMMessage, LLMRequest
from studio.core.meta_sync import sync_wiki_meta
from studio.core.model_preferences import disabled
from studio.core.passage_index import passage_status
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index
from studio.core.skills import SkillLoader
from studio.core.source_status import source_outcomes
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, read_unit_with_context, split_source_units
from studio.core.vector_search import prepare_ingest_semantic_candidates
from studio.graphs.state import GraphEvent, IngestState, InterruptRequest, UnitMapping

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9가-힣_-]+")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_PART = re.compile(r"\s*\(part (\d+)/(\d+)\)$")
_SEMANTIC_WARNING = "ONNX 의미 검색 폴백: 위키 검색 결과가 제한될 수 있습니다. 모델 설정과 위키 재임베딩을 확인하세요."


def _semantic_prose(text: str, continuation: bool) -> str:
    """Drop fenced examples, including a leading fragment ending in a bare fence."""
    lines = text.splitlines()
    prose = []
    fence = ""
    for i, line in enumerate(lines):
        marker = _FENCE.match(line)
        if marker:
            token, info = marker.groups()
            if fence:
                if token.startswith(fence) and not info.strip():
                    fence = ""
            elif continuation and not info.strip() and not any(
                tail.strip().startswith(token) for tail in lines[i + 1:]
            ):
                # A split unit can start inside a fence. Keep prose after its close.
                prose.clear()
            else:
                fence = token
            continuation = False
        elif not fence:
            prose.append(line)
    return "\n".join(prose)


def _clean_semantic_text(text: str) -> str:
    text = re.sub(r"(?i)<?(?:https?://|www\.)[^\s)<>]+>?", " ", text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}|>+|[-+*])[ \t]+", "", text)
    text = re.sub(r"[`*|]+|~{2,}|-{3,}|={3,}|(?<!\w)_{2,}(?!\w)", " ", text)
    return " ".join(text.split())


def _build_candidate_semantic_query(
    unit: SourceUnit, unit_text: str, context: str = "", *, max_chars: int = 420,
) -> str:
    """Build a bounded ONNX hint without changing the lexical or source identity."""
    if max_chars <= 0:
        return ""
    stem = Path(unit.source_path).stem
    part = _PART.search(unit.heading_path)
    heading = _PART.sub("", unit.heading_path).strip()
    if heading in {"(root)", "(empty)"}:
        heading = ""
    # Context ranges arrive outermost first, ending with the nearest parent
    # and, for table continuations, the caption and column names.
    refs = [_clean_semantic_text(line) for line in context.strip().splitlines()[-3:]]
    title = _clean_semantic_text(heading.replace(" > ", " "))
    body = _clean_semantic_text(_semantic_prose(unit_text, bool(part and part[1] != "1")))
    fields = [title[:max_chars // 4], _clean_semantic_text(stem)[:max_chars // 6],
              *(line[:max_chars // 6] for line in refs), body]
    hint = " ".join(filter(None, fields)) or f"{unit.heading_path} {stem}".strip()
    return hint[:max_chars].rstrip()


class _IngestResources(ExitStack):
    """Share a checked provider only through inspection and batch inference."""
    prepared: tuple[Any, Any, Any] | None = None


def _ingest_extra_wiki(engine, inventory, provider):
    """Check the secondary manifest and window counts without reading any vectors."""
    path = engine.workspace_root / "state" / extra_index.INDEX
    if not path.exists() and not path.is_symlink():
        return set(), False
    try:
        with extra_index._reader(path) as db:
            digest, docs = extra_index._manifest(db)
            wiki = {p for p in docs if p.startswith("wiki/")}
            if not wiki:
                return set(), False
            meta = extra_index._open_meta(db, provider)
            counts = dict(db.execute("SELECT chunk_id,count(*) FROM passages GROUP BY chunk_id"))
            if digest != meta["manifest"] or set(counts) != set(docs) or sum(counts.values()) != int(meta["windows"]):
                return set(), True
        current = {p for p in wiki if extra_index._current(engine, inventory, p, docs[p])}
        return current, current != wiki
    except extra_index._ERRORS:
        return set(), True


def inspect_ingest_wiki_retrieval(
    workspace_root: Path, *, resources: _IngestResources | None = None,
) -> dict[str, Any]:
    """Check wiki coverage only. A caller may reuse the lazy provider for its batch."""
    if resources is None:
        with _IngestResources() as owned:
            return inspect_ingest_wiki_retrieval(workspace_root, resources=owned)

    inventory = {}
    indexed = set()

    def summary(status, reason):
        eligible = len(indexed)
        for rel in inventory.keys() - indexed:
            try:
                eligible += extra_index._read(engine, rel, inventory[rel]) is not None
            except (ValueError, OSError):
                continue
        if status == "ready" and eligible > len(indexed):
            status, reason = ("partial" if indexed else "missing"), "wiki_vectors_missing"
        if inventory and not eligible:
            status, reason = "empty", "no_eligible_wiki"
        return dict(status=status, reason=reason, onnxReady=bool(indexed),
                    wikiEligible=eligible, wikiIndexed=len(indexed))

    try:
        root = Path(workspace_root).resolve()
        if disabled(root):
            return summary("disabled", "embeddings_disabled")
        mod = WikiBootstrapBinding._load_module(root)
        if not mod:
            return summary("unavailable", "skill_binding_missing")
        config = mod.resolve_onnx_config(root, argparse.Namespace())
        if not (config.model_path and config.tokenizer_path):
            return summary("unconfigured", "onnx_not_configured")
        engine = UnifiedRetrieval(root)
        inventory = {p: f for p, f in engine.inventory().items()
                     if p.startswith("wiki/") and extra_index._eligible(p)}
        if not inventory:
            return summary("empty", "no_eligible_wiki")
        path = root / "state" / "wiki_index.sqlite"
        if not engine._is_safe_regular_file(path, max_bytes=None):
            return summary("missing", "wiki_index_missing")
        with closing(mod.open_index(root)) as conn:
            health = mod.lightweight_health(root, conn)
            if health["state"] != "ready":
                return summary("stale", "wiki_index_stale")
            if health["semantic_lane"] != "ready" and mod.count_semantic_chunks(conn):
                return summary("unavailable", "wiki_vectors_unavailable")
            if not (Path(config.model_path).is_file() and Path(config.tokenizer_path).is_file()
                    and WikiBootstrapBinding._probe_packages()["allReady"]):
                return summary("unavailable", "onnx_runtime_or_model_missing")
            provider = resources.enter_context(closing(mod.provider_from_config(config)))
            identity = provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity
            primary = {row[0] for row in conn.execute("""
                SELECT DISTINCT p.path FROM pages p JOIN documents d ON p.id=d.page_id
                JOIN chunks c ON c.document_id=d.id JOIN chunk_embeddings e ON e.chunk_id=c.id
                WHERE e.model_identity=? AND e.tokenizer_identity=? AND e.preprocessing_identity=?
                AND e.chunk_hash=c.content_hash""", identity)}
            if health["semantic_vectors"] and not primary:
                return summary("stale", "onnx_vector_identity_mismatch")
            stale = passage_status(conn, provider)["state"] == "stale"
        extra, extra_stale = _ingest_extra_wiki(engine, inventory, provider)
        indexed = (primary | extra) & inventory.keys()
        resources.prepared = mod, config, provider
        if stale or extra_stale:
            return summary("partial" if indexed else "stale", "wiki_extension_stale")
        return summary("ready", "index_current")
    except Exception:
        return summary("unavailable", "wiki_inspection_failed")


def _slugify(text: str) -> str:
    cleaned = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    return cleaned[:64] or "untitled"


def _unit_title(path: str, heading: str) -> str:
    return heading if heading and heading != "(root)" else Path(path).stem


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


def _pending_draft_units(lg: _IngestLGState) -> list[dict[str, Any]]:
    completed = set(lg.get("completed_unit_ids") or [])
    return [u for u in (lg.get("planned_units") or []) if str(u["unitId"]) not in completed]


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
        max_unit_bytes: int = 16384,
        parallelism: int = 4,
        max_retries: int = 2,
        autonomous: bool = False,
        incremental: bool = False,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.llm = llm
        self.store = store
        self.mode = mode
        self.skills = skills
        self.max_unit_bytes = max(64, int(max_unit_bytes))
        self.parallelism = max(1, min(8, int(parallelism)))
        self._slot_pools: dict[str, queue.Queue[int]] = {}
        self._slot_lock = threading.Lock()
        self._run_semantic_cache: dict[str, dict[str, list[dict]]] = {}
        self._semantic_fallbacks: set[str] = set()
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

    def _draft_single_unit(
        self, run_id: str, model: str, unit: SourceUnit, reasoning_effort: str | None = None,
    ) -> tuple[UnitMapping, str] | None:
        """Read a verified byte range and its preceding structure for an isolated draft."""
        unit_text, context = read_unit_with_context(self.workspace_root, unit)
        structural_hint = (
            f"Parent list items and table headers (context only, do not duplicate as content):\n{context}\n"
            if context else ""
        )
        default_target = f"wiki/sources/{_slugify(Path(unit.source_path).stem)}.md"

        system_prompt = (
            self._skill_prompt_prefix()
            + "You are a DocTology wiki ingest worker. Transform the provided raw source unit into a clean "
            "Markdown wiki draft or explicitly omit it with a concrete reason.\n"
            "Respond with a JSON object:\n"
            '{"action": "project"|"omit", "target_path": "wiki/...", "reason": "...", "markdown": "# Title\\n..."}\n'
            "Rules:\n"
            "- If action is 'project', target_path MUST start with 'wiki/' and end with '.md', and markdown MUST start with an H1 heading (# ...).\n"
            "- If action is 'omit', reason MUST be non-empty.\n"
            "- Preserve factual fidelity to the source unit."
        )
        existing_candidates: list[str] = []
        try:
            lexical_query = f"{unit.heading_path} {Path(unit.source_path).stem}".strip()
            semantic_query = _build_candidate_semantic_query(unit, unit_text, context)
            cached = self._run_semantic_cache.get(run_id)
            if cached is not None and semantic_query in cached:
                def lookup(query: str, limit: int) -> list[dict]:
                    return cached[query][:limit]

                engine = UnifiedRetrieval(self.workspace_root, mode="wiki", semantic_search_fn=lookup)
            else:
                engine = UnifiedRetrieval(self.workspace_root, mode="wiki")
            search_res = engine.search(lexical_query, semantic_query=semantic_query, limit=5, scope="wiki")
            warnings = getattr(search_res, "warnings", None)
            if isinstance(warnings, (list, tuple)) and any(
                str(w).startswith("ONNX 의미 검색 폴백") for w in warnings
            ):
                # Never copy raw exception messages into checkpointed warnings.
                with self._slot_lock:
                    if run_id in self._slot_pools:
                        self._semantic_fallbacks.add(run_id)
            for cand in search_res.candidates:
                if cand.path.startswith("wiki/") and not cand.path.startswith("wiki/_meta/"):
                    existing_candidates.append(f"- {cand.path} ({cand.title})")
                    if len(existing_candidates) == 3:
                        break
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
            f"Source: {unit.source_path}\n"
            f"Unit ID: {unit.unit_id}\n"
            f"Heading Path: {unit.heading_path}\n"
            f"Default Target: {default_target}\n"
            f"{existing_block}\n{structural_hint}"
            f"--- UNIT CONTENT ---\n{unit_text}\n--- END UNIT ---"
        )
        if self.controls.requested(run_id):
            return None
        response = self.llm.complete(
            LLMRequest(
                messages=[
                    LLMMessage(role="system", content=system_prompt),
                    LLMMessage(role="user", content=user_prompt),
                ],
                model=model,
                reasoning_effort=reasoning_effort,
                temperature=0.0,
            )
        )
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
                    lines[0] = "#" + lines[0]
                merged_parts.append("\n".join(lines))

        fallback_text = "\n\n".join(merged_parts).strip() + "\n"
        merged_text = fallback_text

        # Semantic LLM merge when updating an existing wiki page or merging cross-source drafts
        distinct_sources = {str(m.get("sourcePath") or "") for m in mappings}
        needs_semantic_merge = bool(existing_text.strip()) or len(distinct_sources) > 1
        if needs_semantic_merge and draft_texts and not self.controls.requested(run_id):
            merge_system = (
                "You are a DocTology wiki semantic merge worker. Merge the existing wiki page (if provided) "
                "and the new draft sections into a single coherent Markdown page.\n"
                'Respond with a JSON object: {"merged_markdown": "# Title\\n..."}\n'
                "Rules:\n"
                "- Preserve ALL existing verified facts, numbers, and links from the existing page.\n"
                "- Integrate new facts from the drafts without duplicating identical paragraphs.\n"
                "- If claims contradict each other, keep both with their source context under '## Open Questions'.\n"
                "- Output MUST start with an H1 heading (# ...)."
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
                    )
                )
                parsed = _parse_json_object(resp.content)
                if isinstance(parsed, dict):
                    candidate = str(parsed.get("merged_markdown") or "").strip()
                    if candidate.startswith("# "):
                        merged_text = candidate + "\n"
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
        return {path: result.sha256 for path, result in outcomes.items()
                if result.certified and "targetHashes" in result.receipt}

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
            )
        )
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

    def _draft_warnings(self, lg: _IngestLGState) -> list[str]:
        warnings = list(lg.get("warnings") or [])
        with self._slot_lock:
            if lg["run_id"] in self._semantic_fallbacks and _SEMANTIC_WARNING not in warnings:
                warnings.append(_SEMANTIC_WARNING)
        return warnings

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
            "warnings": self._draft_warnings(lg),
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
        return update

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
            }))
        return update

    @staticmethod
    def _route_after_preflight(lg: _IngestLGState) -> str:
        return END if lg.get("status") in {"failed", "certified", "cancelled"} else "plan_units"

    def _prepare_draft_search(self, run_id: str, pending: list[dict]) -> dict:
        def cancelled() -> bool:
            return self.controls.requested(run_id)

        summary = dict(status="skipped", reason="no_pending_units", onnxReady=False,
                       wikiEligible=0, wikiIndexed=0, pendingUnits=len(pending), prefetchedQueries=0)
        if not pending:
            return summary
        if cancelled():
            return {**summary, "reason": "cancelled"}
        with _IngestResources() as resources:
            summary.update(inspect_ingest_wiki_retrieval(self.workspace_root, resources=resources))
            if not summary["onnxReady"]:
                return summary
            queries = []
            for item in pending:
                if cancelled():
                    return {**summary, "status": "skipped", "reason": "cancelled"}
                unit = SourceUnit.from_dict(item)
                text, context = read_unit_with_context(self.workspace_root, unit)
                queries.append(_build_candidate_semantic_query(unit, text, context))
            if cancelled():
                return {**summary, "status": "skipped", "reason": "cancelled"}
            # Mixed and large precision searches request 40 rows. Drafts slice
            # these results to the active policy's actual callback budget.
            results, warning = prepare_ingest_semantic_candidates(
                self.workspace_root, queries, scope="wiki", limit=40,
                cancelled=cancelled, prepared=resources.prepared,
            )
        if cancelled():
            return {**summary, "status": "skipped", "reason": "cancelled"}
        if warning:
            summary.update(status="unavailable", reason="prefetch_failed", onnxReady=False)
        if results:
            self._run_semantic_cache[run_id] = results
            summary["prefetchedQueries"] = len(results)
            if any(rows and (rows[0].get("passage_unavailable") or rows[0].get("extra_unavailable"))
                   for rows in results.values()):
                summary.update(status="partial", reason="wiki_extension_unavailable")
        return summary

    def _plan_failed(self, lg: _IngestLGState, start: float) -> dict:
        run_id = lg["run_id"]
        if not self.controls.seal(run_id):
            return self._cancelled(lg)
        errors = ["stale_source: source changed or became unavailable during unit planning"]
        update = {"status": "failed", "gate_errors": errors}
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(GraphEvent("node_end", {
            "node": "plan_units", "runId": run_id, "status": "failed", "durationMs": _elapsed_ms(start),
            "retrievalPreflight": {"status": "skipped", "reason": "stale_source", "pendingUnits": 0,
                                   "onnxReady": False, "wikiEligible": 0, "wikiIndexed": 0,
                                   "prefetchedQueries": 0, "durationMs": 0},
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
        pending = _pending_draft_units({**lg, **update})
        started = time.monotonic()
        try:
            preflight = self._prepare_draft_search(run_id, pending)
        except (OSError, ValueError):
            return self._plan_failed(lg, t0)
        preflight["durationMs"] = _elapsed_ms(started)
        if preflight["status"] in {"stale", "missing", "unavailable", "partial"}:
            warnings = list(update.get("warnings", lg.get("warnings")) or [])
            if _SEMANTIC_WARNING not in warnings:
                warnings.append(_SEMANTIC_WARNING)
            update["warnings"] = warnings
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        counts = dict.fromkeys(lg.get("source_paths") or [], 0)
        for unit in planned:
            source = unit["sourcePath"]
            counts[source] = counts.get(source, 0) + 1
        self._emit(
            GraphEvent("node_end", {
                "node": "plan_units", "runId": run_id,
                "retrievalPreflight": preflight,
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
        pending = _pending_draft_units(lg)
        if not pending or self.controls.requested(lg["run_id"]):
            return "reconcile_conflicts"
        return [
            Send(
                "draft_unit",
                {
                    "run_id": lg["run_id"],
                    "parallelism": lg.get("parallelism", self.parallelism),
                    "model": lg.get("model", ""),
                    "reasoning_effort": lg.get("reasoning_effort"),
                    "unit": u,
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
        try:
            self._emit(GraphEvent("unit_started", started))
            draft = self._draft_single_unit(run_id, model, unit, payload.get("reasoning_effort"))
            if draft is None:
                return {"draft_results": [], "draft_errors": []}
            mapping, _ = draft
            result = mapping.to_dict()
            event = unit_drafted_event(run_id, result, unit.heading_path)
            event.data.update(lane, durationMs=_elapsed_ms(t0))
            self._emit(event)
            return {"draft_results": [result], "draft_errors": []}
        except Exception as exc:
            self._emit(GraphEvent("unit_failed", {**started, "durationMs": _elapsed_ms(t0), "error": str(exc)}))
            return {"draft_results": [], "draft_errors": [f"draft_worker_failed: {exc}"]}
        finally:
            if pool is not None:
                pool.put_nowait(slot)

    def _node_reconcile_conflicts(self, lg: _IngestLGState) -> dict[str, Any]:
        t0 = time.monotonic()
        run_id = lg["run_id"]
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
            while not draft_errors:
                fresh = {m.get("targetPath") for m in by_uid.values() if not m.get("reusedFromRunId")}
                collisions = [m["unitId"] for m in by_uid.values()
                              if m.get("reusedFromRunId") and m["targetPath"] in fresh]
                if not collisions:
                    break
                for uid in collisions:
                    result = self._node_draft_unit({**lg, "unit": plans[uid]})
                    if not result["draft_results"] and self.controls.requested(run_id):
                        return self._cancelled(lg, by_uid)
                    if result["draft_errors"]:
                        draft_errors.extend(result["draft_errors"])
                        break
                    by_uid[uid] = result["draft_results"][0]
        if draft_errors:
            if not self.controls.seal(run_id):
                return self._cancelled(lg, by_uid)
            failure = {"status": "failed", "gate_errors": draft_errors, "warnings": self._draft_warnings(lg)}
            st = self._to_ingest_state({**lg, **failure})
            self._checkpoint_store(st)
            self._emit(GraphEvent("node_end", {"node": "reconcile_conflicts", "runId": run_id,
                                               "status": "failed", "durationMs": _elapsed_ms(t0)}))
            self._emit(GraphEvent("error", {"runId": run_id, "errors": draft_errors}))
            return failure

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

            merged_rel = self._merge_drafts(
                run_id,
                target_path,
                group,
                existing_text=existing_text,
                model=model,
                reasoning_effort=reasoning_effort,
            )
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
            "warnings": self._draft_warnings(lg),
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
        return update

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
        return update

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
                self._run_semantic_cache.pop(rid, None)
                self._semantic_fallbacks.discard(rid)
                self._slot_pools.pop(rid)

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
            yield from self._stream_run(initial, self._to_ingest_state(initial), effective_parallelism)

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
