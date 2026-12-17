"""Pointer-only state and event definitions for Studio v2 graphs."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CHAT_SEARCH_MODES = {
    "fast": (1, 16, 8, 48_000),
    "auto": (2, 20, 10, 56_000),
    "deep": (3, 26, 12, 64_000),
}
BULK_MAX_DOCS = 40
BULK_BATCH_SIZE = 4
BULK_MAX_WORKERS = 10
BULK_WORKER_CONCURRENCY = 3
BULK_DOC_CHAR_LIMIT = 3000
BULK_MAP_NOTE_CHARS = 600
BULK_REDUCE_MAX_CHARS = 36_000


@dataclass(frozen=True, slots=True)
class GraphEvent:
    event_type: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatBudget:
    max_calls: int = 16
    max_docs: int = 8
    max_chars: int = 48000
    used_calls: int = 0
    used_docs: int = 0
    used_chars: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "maxCalls": self.max_calls,
            "maxDocs": self.max_docs,
            "maxChars": self.max_chars,
            "usedCalls": self.used_calls,
            "usedDocs": self.used_docs,
            "usedChars": self.used_chars,
        }


@dataclass
class ChatState:
    """Pointer-only state: stores metadata/hashes/paths, never full Markdown bodies."""

    run_id: str
    workspace_root: str
    mode: str
    conversation_id: str
    query: str
    model: str = ""
    intent: str = "lookup"
    candidate_paths: list[str] = field(default_factory=list)
    read_receipts: list[dict[str, Any]] = field(default_factory=list)
    budget: ChatBudget = field(default_factory=ChatBudget)
    draft_answer: str = ""
    verified_citations: list[dict[str, Any]] = field(default_factory=list)
    invalidated_citations: list[dict[str, Any]] = field(default_factory=list)
    retrieval_usage: dict[str, Any] = field(
        default_factory=lambda: {
            "lanes": {"fts": 0, "scan": 0, "wikilink": 0},
            "readCalls": 0,
            "candidateCount": 0,
        }
    )
    warnings: list[str] = field(default_factory=list)
    status: str = "pending"
    search_mode: str = "fast"
    lane: str = "fast"
    interrupt: dict[str, Any] | None = None
    drill_down_options: list[dict[str, str]] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "graph_id": "wiki_chat",
            "workspace_root": self.workspace_root,
            "mode": self.mode,
            "conversation_id": self.conversation_id,
            "query": self.query,
            "model": self.model,
            "search_mode": self.search_mode,
            "lane": self.lane,
            "interrupt": self.interrupt,
            "drillDownOptions": list(self.drill_down_options),
            "intent": self.intent,
            "candidate_paths": list(self.candidate_paths),
            "read_receipts": list(self.read_receipts),
            "budget": self.budget.to_dict(),
            "verified_citations": list(self.verified_citations),
            "invalidated_citations": list(self.invalidated_citations),
            "retrieval_usage": dict(self.retrieval_usage),
            "warnings": list(self.warnings),
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class UnitMapping:
    """Pointer-only mapping of a planned SourceUnit to a wiki target or omission reason."""

    unit_id: str
    source_path: str
    status: str  # "projected" | "omitted"
    target_path: str = ""
    reason: str = ""
    draft_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "unitId": self.unit_id,
            "sourcePath": self.source_path,
            "status": self.status,
            "targetPath": self.target_path,
            "reason": self.reason,
            "draftPath": self.draft_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UnitMapping":
        return cls(
            unit_id=str(data["unitId"]),
            source_path=str(data["sourcePath"]),
            status=str(data["status"]),
            target_path=str(data.get("targetPath") or ""),
            reason=str(data.get("reason") or ""),
            draft_path=str(data.get("draftPath") or ""),
        )


@dataclass(frozen=True, slots=True)
class InterruptRequest:
    """Human-in-the-loop review payload emitted when WikiIngestGraph pauses."""

    interrupt_id: str
    node: str
    reason: str
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    options: tuple[str, ...] = ("approve", "reject")

    def to_dict(self) -> dict[str, Any]:
        return {
            "interruptId": self.interrupt_id,
            "node": self.node,
            "reason": self.reason,
            "conflicts": list(self.conflicts),
            "summary": dict(self.summary),
            "options": list(self.options),
        }


@dataclass
class IngestState:
    """Pointer-only state for WikiIngestGraph; never stores full raw or wiki bodies."""

    run_id: str
    workspace_root: str
    mode: str
    source_paths: list[str]
    model: str = ""
    require_review: bool = False
    autonomous: bool = False
    incremental: bool = False
    source_hashes: dict[str, str] = field(default_factory=dict)
    skipped_sources: list[str] = field(default_factory=list)
    planned_units: list[dict[str, Any]] = field(default_factory=list)
    completed_unit_ids: list[str] = field(default_factory=list)
    unit_mappings: list[dict[str, Any]] = field(default_factory=list)
    draft_manifest: dict[str, str] = field(default_factory=dict)
    base_target_hashes: dict[str, str] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    interrupt: dict[str, Any] | None = None
    review_decision: str | None = None
    review_feedback: str = ""
    written_targets: list[str] = field(default_factory=list)
    quarantined_targets: list[dict[str, Any]] = field(default_factory=list)
    diff_summary: list[dict[str, Any]] = field(default_factory=list)
    meta_updates: list[str] = field(default_factory=list)
    retrieval_refresh: dict[str, Any] = field(default_factory=dict)
    gate_errors: list[str] = field(default_factory=list)
    repair_attempts: int = 0
    max_retries: int = 2
    coverage_receipts: list[dict[str, Any]] = field(default_factory=list)
    corpus_fingerprint: str = ""
    current_node: str = "preflight_and_plan"
    status: str = "pending"
    warnings: list[str] = field(default_factory=list)
    reasoning_effort: str | None = None
    llm_usage: dict[str, Any] = field(default_factory=dict)

    def to_record(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "graph_id": "wiki_ingest",
            "workspace_root": self.workspace_root,
            "mode": self.mode,
            "source_paths": list(self.source_paths),
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "require_review": self.require_review,
            "autonomous": self.autonomous,
            "incremental": self.incremental,
            "source_hashes": dict(self.source_hashes),
            "skipped_sources": list(self.skipped_sources),
            "planned_units": list(self.planned_units),
            "completed_unit_ids": list(self.completed_unit_ids),
            "unit_mappings": list(self.unit_mappings),
            "draft_manifest": dict(self.draft_manifest),
            "base_target_hashes": dict(self.base_target_hashes),
            "conflicts": list(self.conflicts),
            "interrupt": dict(self.interrupt) if self.interrupt is not None else None,
            "review_decision": self.review_decision,
            "review_feedback": self.review_feedback,
            "written_targets": list(self.written_targets),
            "quarantined_targets": list(self.quarantined_targets),
            "diff_summary": list(self.diff_summary),
            "meta_updates": list(self.meta_updates),
            "retrieval_refresh": dict(self.retrieval_refresh),
            "gate_errors": list(self.gate_errors),
            "repair_attempts": self.repair_attempts,
            "max_retries": self.max_retries,
            "coverage_receipts": list(self.coverage_receipts),
            "corpus_fingerprint": self.corpus_fingerprint,
            "current_node": self.current_node,
            "status": self.status,
            "warnings": list(self.warnings),
            "llm_usage": dict(self.llm_usage),
        }

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> "IngestState":
        return cls(
            run_id=str(data["run_id"]),
            workspace_root=str(data["workspace_root"]),
            mode=str(data.get("mode") or "wiki"),
            source_paths=list(data.get("source_paths") or []),
            model=str(data.get("model") or ""),
            reasoning_effort=data.get("reasoning_effort"),
            require_review=bool(data.get("require_review", False)),
            autonomous=bool(data.get("autonomous", False)),
            incremental=bool(data.get("incremental", False)),
            source_hashes=dict(data.get("source_hashes") or {}),
            skipped_sources=list(data.get("skipped_sources") or []),
            planned_units=list(data.get("planned_units") or []),
            completed_unit_ids=list(data.get("completed_unit_ids") or []),
            unit_mappings=list(data.get("unit_mappings") or []),
            draft_manifest=dict(data.get("draft_manifest") or {}),
            base_target_hashes=dict(data.get("base_target_hashes") or {}),
            conflicts=list(data.get("conflicts") or []),
            interrupt=dict(data["interrupt"]) if data.get("interrupt") is not None else None,
            review_decision=data.get("review_decision"),
            review_feedback=str(data.get("review_feedback") or ""),
            written_targets=list(data.get("written_targets") or []),
            quarantined_targets=list(data.get("quarantined_targets") or []),
            diff_summary=list(data.get("diff_summary") or []),
            meta_updates=list(data.get("meta_updates") or []),
            retrieval_refresh=dict(data.get("retrieval_refresh") or {}),
            gate_errors=list(data.get("gate_errors") or []),
            repair_attempts=int(data.get("repair_attempts", 0)),
            max_retries=int(data.get("max_retries", 2)),
            coverage_receipts=list(data.get("coverage_receipts") or []),
            corpus_fingerprint=str(data.get("corpus_fingerprint") or ""),
            current_node=str(data.get("current_node") or "preflight_and_plan"),
            status=str(data.get("status") or "pending"),
            warnings=list(data.get("warnings") or []),
            llm_usage=dict(data.get("llm_usage") or {}),
        )

