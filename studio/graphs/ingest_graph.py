"""WikiIngestGraph: native LangGraph StateGraph with Send parallel fan-out, interrupt/Command review, and pure-Python gates."""
from __future__ import annotations

import hashlib
import json
import operator
import os
from pathlib import Path
import re
from typing import Annotated, Any, Iterator, TypedDict
import uuid

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from studio.core.checkpoint import StudioSqliteSaver, create_checkpointer
from studio.core.gates import (
    WriterLock,
    file_digest,
    validate_source_path,
    validate_wiki_target_path,
    verify_ingest_gates,
)
from studio.core.llm import LLMClient, LLMMessage, LLMRequest
from studio.core.skills import SkillLoader
from studio.core.store import StudioStore
from studio.core.units import SourceUnit, read_unit_text, split_source_units
from studio.graphs.state import GraphEvent, IngestState, InterruptRequest, UnitMapping

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9가-힣_-]+")


def _slugify(text: str) -> str:
    cleaned = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    return cleaned[:64] or "untitled"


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
    max_retries: int
    source_paths: list[str]
    source_hashes: dict[str, str]
    planned_units: list[dict[str, Any]]
    completed_unit_ids: list[str]
    unit_mappings: list[dict[str, Any]]
    draft_results: Annotated[list[dict[str, Any]], operator.add]
    draft_errors: Annotated[list[str], operator.add]
    draft_manifest: dict[str, str]
    conflicts: list[dict[str, Any]]
    review_decision: str | None
    review_feedback: str
    interrupt_payload: dict[str, Any] | None
    written_targets: list[str]
    coverage_receipts: list[dict[str, Any]]
    corpus_fingerprint: str
    repair_attempts: int
    gate_errors: list[str]
    warnings: list[str]
    status: str
    current_node: str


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
        max_unit_bytes: int = 16384,
        parallelism: int = 4,
        max_retries: int = 2,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.llm = llm
        self.store = store
        self.mode = mode
        self.skills = skills
        self.max_unit_bytes = max(64, int(max_unit_bytes))
        self.parallelism = max(1, int(parallelism))
        self.max_retries = max(0, int(max_retries))
        self._owns_checkpointer = checkpointer is None
        self.checkpointer = checkpointer or create_checkpointer(self.workspace_root, mode=mode)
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

        builder.add_edge(START, "preflight_and_plan")
        builder.add_conditional_edges(
            "preflight_and_plan",
            self._route_after_preflight,
            {"plan_units": "plan_units", END: END},
        )
        builder.add_conditional_edges(
            "plan_units",
            self._route_fan_out_drafts,
            ["draft_unit", "reconcile_conflicts"],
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
        builder.add_edge("apply_and_gate", END)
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
            status=str(lg.get("status") or "pending"),
            current_node=str(lg.get("current_node") or "preflight_and_plan"),
            source_hashes=dict(lg.get("source_hashes") or {}),
            planned_units=list(lg.get("planned_units") or []),
            completed_unit_ids=list(lg.get("completed_unit_ids") or []),
            unit_mappings=list(lg.get("unit_mappings") or []),
            draft_manifest=dict(lg.get("draft_manifest") or {}),
            conflicts=list(lg.get("conflicts") or []),
            interrupt=lg.get("interrupt_payload"),
            review_decision=lg.get("review_decision"),
            review_feedback=str(lg.get("review_feedback") or ""),
            written_targets=list(lg.get("written_targets") or []),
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
    ) -> tuple[UnitMapping, str]:
        """Worker function: reads only its own byte range and writes an isolated draft file."""
        unit_text = read_unit_text(self.workspace_root, unit)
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
        user_prompt = (
            f"Source: {unit.source_path}\n"
            f"Unit ID: {unit.unit_id}\n"
            f"Heading Path: {unit.heading_path}\n"
            f"Default Target: {default_target}\n\n"
            f"--- UNIT CONTENT ---\n{unit_text}\n--- END UNIT ---"
        )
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

    def _merge_drafts(self, run_id: str, target_path: str, mappings: list[dict[str, Any]]) -> str:
        merged_parts: list[str] = []
        seen_h1 = False
        for idx, mapping in enumerate(mappings):
            draft_rel = str(mapping.get("draftPath") or "")
            if not draft_rel:
                continue
            draft_abs = self.workspace_root / draft_rel
            if not draft_abs.is_file():
                continue
            text = draft_abs.read_text(encoding="utf-8").strip()
            if not text:
                continue
            lines = text.splitlines()
            if idx == 0:
                if lines and lines[0].startswith("# "):
                    seen_h1 = True
                merged_parts.append(text)
            else:
                if seen_h1 and lines and lines[0].startswith("# "):
                    lines[0] = "#" + lines[0]
                merged_parts.append("\n".join(lines))

        merged_text = "\n\n".join(merged_parts).strip() + "\n"
        target_hash = hashlib.sha256(target_path.encode("utf-8")).hexdigest()[:12]
        merged_file = self._run_dir(run_id) / "merged" / f"{target_hash}.md"
        _atomic_write_text(merged_file, merged_text)
        return merged_file.relative_to(self.workspace_root).as_posix()

    def _repair_targets(self, state: IngestState, gate_errors: list[str]) -> list[str]:
        repaired_targets: list[str] = []
        target_snippets: dict[str, str] = {}
        for target_rel in state.written_targets:
            target_abs = self.workspace_root / target_rel
            if target_abs.is_file():
                target_snippets[target_rel] = target_abs.read_text(encoding="utf-8")

        system_prompt = (
            "You are a DocTology wiki repair worker. Fix the exact pure-Python gate errors below.\n"
            "Respond with a JSON object:\n"
            '{"files": {"wiki/...md": "# Fixed Title\\n..."}, "omitted_units": {"unit_id": "reason"}}\n'
            "Every wiki page MUST start with an H1 heading (# ...) and have no broken relative .md links."
        )
        user_prompt = (
            f"Gate errors:\n{json.dumps(gate_errors, ensure_ascii=False, indent=2)}\n\n"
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
                _atomic_write_text(target_abs, new_text + ("\n" if not new_text.endswith("\n") else ""))
                if norm_target not in state.written_targets:
                    state.written_targets.append(norm_target)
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

    def _node_preflight_and_plan(self, lg: _IngestLGState) -> dict[str, Any]:
        run_id = lg["run_id"]
        # If resuming a partially-completed store state that already passed preflight, keep hashes
        if lg.get("source_hashes"):
            return {"status": "running", "current_node": "plan_units"}

        self._emit(GraphEvent("node_start", {"node": "preflight_and_plan", "runId": run_id}))
        if lg.get("mode") != "wiki":
            errors = ["ingest_forbidden_in_mode: wiki mode is required"]
            st = self._to_ingest_state({**lg, "status": "failed", "gate_errors": errors})
            self._checkpoint_store(st)
            self._emit(GraphEvent("error", {"runId": run_id, "errors": errors}))
            return {"status": "failed", "gate_errors": errors}

        source_paths = list(lg.get("source_paths") or [])
        if not source_paths:
            errors = ["no_sources: at least one source path is required"]
            st = self._to_ingest_state({**lg, "status": "failed", "gate_errors": errors})
            self._checkpoint_store(st)
            self._emit(GraphEvent("error", {"runId": run_id, "errors": errors}))
            return {"status": "failed", "gate_errors": errors}

        normalized_sources: list[str] = []
        source_hashes: dict[str, str] = {}
        try:
            for raw_src in source_paths:
                abs_path, rel_posix = validate_source_path(self.workspace_root, raw_src)
                if rel_posix not in source_hashes:
                    normalized_sources.append(rel_posix)
                    source_hashes[rel_posix] = file_digest(abs_path)
        except (OSError, ValueError) as exc:
            errors = [f"preflight_failed: {exc}"]
            st = self._to_ingest_state({**lg, "status": "failed", "gate_errors": errors})
            self._checkpoint_store(st)
            self._emit(GraphEvent("error", {"runId": run_id, "errors": errors}))
            return {"status": "failed", "gate_errors": errors}

        update = {
            "source_paths": normalized_sources,
            "source_hashes": source_hashes,
            "status": "running",
            "current_node": "plan_units",
        }
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(
            GraphEvent(
                "node_end",
                {"node": "preflight_and_plan", "runId": run_id, "sourceCount": len(normalized_sources)},
            )
        )
        return update

    @staticmethod
    def _route_after_preflight(lg: _IngestLGState) -> str:
        return END if lg.get("status") == "failed" else "plan_units"

    def _node_plan_units(self, lg: _IngestLGState) -> dict[str, Any]:
        run_id = lg["run_id"]
        self._emit(GraphEvent("node_start", {"node": "plan_units", "runId": run_id}))
        planned = list(lg.get("planned_units") or [])
        if not planned:
            for src_rel in lg.get("source_paths") or []:
                units = split_source_units(
                    self.workspace_root,
                    src_rel,
                    max_unit_bytes=self.max_unit_bytes,
                )
                planned.extend(u.to_dict() for u in units)
        update = {"planned_units": planned, "current_node": "fan_out_drafts"}
        self._checkpoint_store(self._to_ingest_state({**lg, **update}))
        self._emit(
            GraphEvent("node_end", {"node": "plan_units", "runId": run_id, "unitCount": len(planned)})
        )
        return update

    @staticmethod
    def _route_fan_out_drafts(lg: _IngestLGState) -> list[Send] | str:
        completed = set(lg.get("completed_unit_ids") or [])
        pending = [u for u in (lg.get("planned_units") or []) if str(u["unitId"]) not in completed]
        if not pending:
            return "reconcile_conflicts"
        return [
            Send(
                "draft_unit",
                {
                    "run_id": lg["run_id"],
                    "model": lg.get("model", ""),
                    "reasoning_effort": lg.get("reasoning_effort"),
                    "unit": u,
                },
            )
            for u in pending
        ]

    def _node_draft_unit(self, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = str(payload["run_id"])
        model = str(payload.get("model") or "")
        unit = SourceUnit.from_dict(payload["unit"])
        try:
            mapping, _ = self._draft_single_unit(run_id, model, unit, payload.get("reasoning_effort"))
            return {"draft_results": [mapping.to_dict()], "draft_errors": []}
        except Exception as exc:
            return {"draft_results": [], "draft_errors": [f"draft_worker_failed: {exc}"]}

    def _node_reconcile_conflicts(self, lg: _IngestLGState) -> dict[str, Any]:
        run_id = lg["run_id"]
        draft_errors = list(lg.get("draft_errors") or [])
        if draft_errors:
            st = self._to_ingest_state({**lg, "status": "failed", "gate_errors": draft_errors})
            self._checkpoint_store(st)
            self._emit(GraphEvent("error", {"runId": run_id, "errors": draft_errors}))
            return {"status": "failed", "gate_errors": draft_errors}

        self._emit(GraphEvent("node_start", {"node": "reconcile_conflicts", "runId": run_id}))
        by_uid: dict[str, dict[str, Any]] = {}
        for m in lg.get("unit_mappings") or []:
            by_uid[str(m["unitId"])] = m
        for m in lg.get("draft_results") or []:
            by_uid[str(m["unitId"])] = m

        ordered_mappings: list[dict[str, Any]] = []
        completed_ids: list[str] = []
        for u in lg.get("planned_units") or []:
            uid = str(u["unitId"])
            if uid in by_uid:
                ordered_mappings.append(by_uid[uid])
                completed_ids.append(uid)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for mapping in ordered_mappings:
            if mapping.get("status") == "projected" and mapping.get("targetPath"):
                grouped.setdefault(str(mapping["targetPath"]), []).append(mapping)

        draft_manifest: dict[str, str] = {}
        conflicts: list[dict[str, Any]] = []
        for target_path, group in sorted(grouped.items()):
            merged_rel = self._merge_drafts(run_id, target_path, group)
            draft_manifest[target_path] = merged_rel
            distinct_sources = sorted({str(m["sourcePath"]) for m in group})
            if len(distinct_sources) > 1:
                conflicts.append(
                    {
                        "targetPath": target_path,
                        "sources": distinct_sources,
                        "unitIds": [str(m["unitId"]) for m in group],
                        "mergedDraftPath": merged_rel,
                    }
                )

        update = {
            "unit_mappings": ordered_mappings,
            "completed_unit_ids": completed_ids,
            "draft_manifest": draft_manifest,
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
                },
            )
        )
        return update

    @staticmethod
    def _route_after_reconcile(lg: _IngestLGState) -> str:
        return END if lg.get("status") == "failed" else "review_gate"

    def _node_review_gate(self, lg: _IngestLGState) -> dict[str, Any]:
        run_id = lg["run_id"]
        self._emit(GraphEvent("node_start", {"node": "review_gate", "runId": run_id}))
        conflicts = list(lg.get("conflicts") or [])
        decision = lg.get("review_decision")
        feedback = str(lg.get("review_feedback") or "")
        model = str(lg.get("model") or "")
        reasoning_effort = lg.get("reasoning_effort")

        needs_interrupt = (bool(lg.get("require_review")) or len(conflicts) > 0) and decision is None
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
            paused_st = self._to_ingest_state(
                {**lg, "status": "interrupted", "interrupt_payload": req_dict, "current_node": "review_gate"}
            )
            self._checkpoint_store(paused_st)
            self._emit(GraphEvent("interrupt", {"runId": run_id, "interrupt": req_dict}))

            # Native LangGraph interrupt(): pauses execution & persists in StudioSqliteSaver
            resumed = interrupt(req_dict)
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
        self._emit(GraphEvent("node_end", {"node": "review_gate", "runId": run_id}))
        return update

    @staticmethod
    def _route_after_review(lg: _IngestLGState) -> str:
        return END if lg.get("status") == "rejected" else "apply_and_gate"

    def _node_apply_and_gate(self, lg: _IngestLGState) -> dict[str, Any]:
        state = self._to_ingest_state(lg)
        with WriterLock(self.workspace_root):
            self._emit(GraphEvent("node_start", {"node": "single_writer_apply", "runId": state.run_id}))
            stale_errors: list[str] = []
            for src_rel, expected_hash in sorted(state.source_hashes.items()):
                try:
                    src_abs, _ = validate_source_path(self.workspace_root, src_rel)
                    live_hash = file_digest(src_abs)
                    if live_hash != expected_hash:
                        stale_errors.append(
                            f"stale_source: {src_rel} changed before apply (expected {expected_hash}, got {live_hash})"
                        )
                except (OSError, ValueError) as exc:
                    stale_errors.append(f"source_unavailable: {src_rel} ({exc})")

            if stale_errors:
                state.status = "failed"
                state.gate_errors = stale_errors
                self._checkpoint_store(state)
                self._emit(GraphEvent("error", {"runId": state.run_id, "errors": stale_errors}))
                return {"status": "failed", "gate_errors": stale_errors}

            written: list[str] = []
            for target_rel, draft_rel in sorted(state.draft_manifest.items()):
                target_abs, norm_target = validate_wiki_target_path(self.workspace_root, target_rel)
                draft_abs = self.workspace_root / draft_rel
                content = draft_abs.read_text(encoding="utf-8")
                _atomic_write_text(target_abs, content)
                written.append(norm_target)

            state.written_targets = written
            state.current_node = "run_loop_gates"
            self._checkpoint_store(state)
            self._emit(
                GraphEvent("node_end", {"node": "single_writer_apply", "runId": state.run_id, "writtenTargets": written})
            )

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

                if any(err.startswith("stale_source:") for err in gate_result.errors) or (
                    state.repair_attempts >= state.max_retries
                ):
                    state.status = "failed"
                    self._checkpoint_store(state)
                    self._emit(GraphEvent("error", {"runId": state.run_id, "errors": state.gate_errors}))
                    return {
                        "status": "failed",
                        "gate_errors": state.gate_errors,
                        "warnings": state.warnings,
                        "written_targets": state.written_targets,
                        "repair_attempts": state.repair_attempts,
                    }

                state.repair_attempts += 1
                self._emit(
                    GraphEvent("node_start", {"node": "repair_node", "runId": state.run_id, "attempt": state.repair_attempts})
                )
                repaired = self._repair_targets(state, gate_result.errors)
                self._checkpoint_store(state)
                self._emit(
                    GraphEvent(
                        "node_end",
                        {
                            "node": "repair_node",
                            "runId": state.run_id,
                            "attempt": state.repair_attempts,
                            "repairedTargets": repaired,
                        },
                    )
                )

            if state.current_node == "seal_and_certify":
                self._emit(GraphEvent("node_start", {"node": "seal_and_certify", "runId": state.run_id}))
                receipt_file = self._run_dir(state.run_id) / "receipt.json"
                _atomic_write_text(
                    receipt_file,
                    json.dumps(
                        {
                            "runId": state.run_id,
                            "corpusFingerprint": state.corpus_fingerprint,
                            "receipts": state.coverage_receipts,
                            "writtenTargets": state.written_targets,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                )
                state.status = "certified"
                self._checkpoint_store(state)
                self._emit(
                    GraphEvent(
                        "certified",
                        {
                            "runId": state.run_id,
                            "corpusFingerprint": state.corpus_fingerprint,
                            "writtenTargets": state.written_targets,
                            "receipts": state.coverage_receipts,
                        },
                    )
                )

        return {
            "status": state.status,
            "current_node": state.current_node,
            "written_targets": state.written_targets,
            "coverage_receipts": state.coverage_receipts,
            "corpus_fingerprint": state.corpus_fingerprint,
            "repair_attempts": state.repair_attempts,
            "gate_errors": state.gate_errors,
            "warnings": state.warnings,
            "unit_mappings": state.unit_mappings,
            "completed_unit_ids": state.completed_unit_ids,
        }

    # ---------- Public API ----------

    def _latest_store_state(self, run_id: str, fallback: IngestState) -> IngestState:
        saved = self.store.get_graph_run(run_id)
        if saved and isinstance(saved.get("state"), dict):
            return IngestState.from_record(saved["state"])
        return fallback

    def start_stream(
        self,
        source_paths: list[str],
        *,
        require_review: bool = False,
        model: str = "",
        reasoning_effort: str | None = None,
        run_id: str | None = None,
    ) -> Iterator[tuple[GraphEvent, IngestState]]:
        rid = run_id or f"ing_{uuid.uuid4().hex[:12]}"
        initial: _IngestLGState = {
            "run_id": rid,
            "workspace_root": str(self.workspace_root),
            "mode": self.mode,
            "source_paths": list(source_paths),
            "model": model,
            "reasoning_effort": reasoning_effort,
            "require_review": bool(require_review),
            "max_retries": self.max_retries,
            "source_hashes": {},
            "planned_units": [],
            "completed_unit_ids": [],
            "unit_mappings": [],
            "draft_results": [],
            "draft_errors": [],
            "draft_manifest": {},
            "conflicts": [],
            "review_decision": None,
            "review_feedback": "",
            "interrupt_payload": None,
            "written_targets": [],
            "coverage_receipts": [],
            "corpus_fingerprint": "",
            "repair_attempts": 0,
            "gate_errors": [],
            "warnings": [],
            "status": "pending",
            "current_node": "preflight_and_plan",
        }
        fallback = self._to_ingest_state(initial)
        config = {"configurable": {"thread_id": rid}}
        for event in self.compiled_graph.stream(initial, config=config, stream_mode="custom"):
            if isinstance(event, GraphEvent):
                yield event, self._latest_store_state(rid, fallback)

    def start(
        self,
        source_paths: list[str],
        *,
        require_review: bool = False,
        model: str = "",
        reasoning_effort: str | None = None,
        run_id: str | None = None,
    ) -> IngestState:
        rid = run_id or f"ing_{uuid.uuid4().hex[:12]}"
        final_state: IngestState | None = None
        for _, state in self.start_stream(
            source_paths,
            require_review=require_review,
            model=model,
            reasoning_effort=reasoning_effort,
            run_id=rid,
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
        saved = self.store.get_graph_run(run_id)
        if saved is None or saved.get("graphId") != "wiki_ingest":
            raise KeyError(f"Ingest run not found: {run_id}")
        state = IngestState.from_record(saved["state"])
        if state.status in {"certified", "rejected"}:
            raise ValueError(f"Ingest run {run_id} is already terminal ({state.status})")
        if decision is not None and decision not in {"approve", "reject"}:
            raise ValueError(f"Invalid review decision: {decision!r}")

        config = {"configurable": {"thread_id": run_id}}
        snapshot = self.compiled_graph.get_state(config)
        if snapshot is not None and snapshot.next:
            # Native LangGraph Command(resume=...) from persistent StudioSqliteSaver checkpoint
            cmd = Command(
                resume={
                    "decision": decision,
                    "feedback": feedback,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                }
            )
            for event in self.compiled_graph.stream(cmd, config=config, stream_mode="custom"):
                if isinstance(event, GraphEvent):
                    yield event, self._latest_store_state(run_id, state)
            return

        # Unit-boundary recovery for runs seeded directly in StudioStore without a LangGraph thread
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
            "workspace_root": state.workspace_root,
            "mode": state.mode,
            "source_paths": list(state.source_paths),
            "model": state.model,
            "reasoning_effort": state.reasoning_effort,
            "require_review": state.require_review,
            "max_retries": state.max_retries,
            "source_hashes": dict(state.source_hashes),
            "planned_units": list(state.planned_units),
            "completed_unit_ids": list(state.completed_unit_ids),
            "unit_mappings": list(state.unit_mappings),
            "draft_results": [],
            "draft_errors": [],
            "draft_manifest": dict(state.draft_manifest),
            "conflicts": list(state.conflicts),
            "review_decision": state.review_decision,
            "review_feedback": state.review_feedback,
            "interrupt_payload": state.interrupt,
            "written_targets": list(state.written_targets),
            "coverage_receipts": list(state.coverage_receipts),
            "corpus_fingerprint": state.corpus_fingerprint,
            "repair_attempts": state.repair_attempts,
            "gate_errors": list(state.gate_errors),
            "warnings": list(state.warnings),
            "status": "running",
            "current_node": state.current_node,
        }
        for event in self.compiled_graph.stream(seeded, config=config, stream_mode="custom"):
            if isinstance(event, GraphEvent):
                yield event, self._latest_store_state(run_id, state)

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
