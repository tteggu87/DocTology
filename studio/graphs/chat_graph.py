"""WikiChatGraph: native LangGraph StateGraph Q&A pipeline with actual-read citation verification."""
from __future__ import annotations

import re
import threading
from typing import Any, Iterator, TypedDict
import uuid

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from studio.core.llm import LLMClient, LLMMessage, LLMRequest
from studio.core.retrieval import ReadReceipt, UnifiedRetrieval
from studio.core.skills import SkillLoader
from studio.graphs.state import ChatState, GraphEvent

_OVERVIEW_RE = re.compile(r"(전체|요약|개요|구조|목록|무슨\s*내용|overview|summary|structure)", re.IGNORECASE)
_SOURCE_RE = re.compile(r"(원문|출처|근거|raw|source)", re.IGNORECASE)
_MD_CITE_RE = re.compile(r"\[([^\]]+)\]\(([^)#\s]+)(?:#([^)]*))?\)")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_HEADING_LINE_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*$")
_TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣_]{2,}")


def _normalize_heading_key(text: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "-", text.strip().lower()).strip("-")


def _select_citation_snippet(receipt_text: str, query: str, cited_heading: str = "") -> tuple[str, str]:
    """Return (heading, excerpt_snippet) from a read document for UI jump & highlight."""
    body = _FRONTMATTER_RE.sub("", receipt_text or "")
    sections: list[tuple[str, list[str]]] = [("", [])]
    current_heading = ""
    for raw_line in body.splitlines():
        m = _HEADING_LINE_RE.match(raw_line)
        if m:
            current_heading = m.group(2).strip()
            sections.append((current_heading, []))
            continue
        cleaned = raw_line.strip()
        if not cleaned or cleaned in ("---", "***") or re.fullmatch(r"[\|\-\s:]+", cleaned):
            continue
        sections[-1][1].append(cleaned)

    target_key = _normalize_heading_key(cited_heading) if cited_heading else ""
    if target_key:
        for heading, lines in sections:
            if heading and _normalize_heading_key(heading) == target_key:
                snippet = lines[0][:240] if lines else heading[:240]
                return heading, snippet

    query_tokens = {t.lower() for t in _TOKEN_RE.findall(query or "")}
    best_score = -1
    best_heading = cited_heading.strip()
    best_line = ""
    first_heading = ""
    first_line = ""

    for heading, lines in sections:
        heading_tokens = {t.lower() for t in _TOKEN_RE.findall(heading)} if heading else set()
        for line in lines:
            if not first_line:
                first_heading = heading
                first_line = line
            if query_tokens:
                line_tokens = {t.lower() for t in _TOKEN_RE.findall(line)}
                score = len(query_tokens & line_tokens) * 3 + len(query_tokens & heading_tokens)
                if score > best_score:
                    best_score = score
                    best_heading = cited_heading.strip() or heading
                    best_line = line

    if best_score > 0 and best_line:
        return best_heading, best_line[:240]
    return (cited_heading.strip() or first_heading), first_line[:240]


class CancelledError(RuntimeError):
    """Raised when a graph execution is cooperatively cancelled."""


class _ChatLGState(TypedDict, total=False):
    run_id: str
    intent: str
    candidate_paths: list[str]
    read_docs: int
    draft_answer: str
    status: str


class WikiChatGraph:
    """Native LangGraph 5-node read-only Q&A pipeline with Pointer-Only State."""

    def __init__(
        self,
        retrieval: UnifiedRetrieval,
        llm: LLMClient,
        *,
        skills: SkillLoader | None = None,
    ) -> None:
        self.retrieval = retrieval
        self.llm = llm
        self.skills = skills
        self._active_runs: dict[str, dict[str, Any]] = {}
        self.compiled_graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(_ChatLGState)
        builder.add_node("classify_query", self._lg_classify_query)
        builder.add_node("hybrid_retrieve", self._lg_hybrid_retrieve)
        builder.add_node("read_and_expand", self._lg_read_and_expand)
        builder.add_node("synthesize_answer", self._lg_synthesize_answer)
        builder.add_node("verify_citations", self._lg_verify_citations)

        builder.add_edge(START, "classify_query")
        builder.add_edge("classify_query", "hybrid_retrieve")
        builder.add_edge("hybrid_retrieve", "read_and_expand")
        builder.add_edge("read_and_expand", "synthesize_answer")
        builder.add_edge("synthesize_answer", "verify_citations")
        builder.add_edge("verify_citations", END)
        return builder.compile()

    def _emit(self, event: GraphEvent) -> None:
        try:
            writer = get_stream_writer()
            if writer is not None:
                writer(event)
        except Exception:
            pass

    @staticmethod
    def _check_cancel(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("Chat execution cancelled")

    def _lg_classify_query(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "classify_query"}))
        self.classify_query(state)
        self._emit(GraphEvent("node_end", {"node": "classify_query", "intent": state.intent}))
        return {"intent": state.intent}

    def _lg_hybrid_retrieve(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "hybrid_retrieve"}))
        state, retrieve_events = self.hybrid_retrieve(state)
        for ev in retrieve_events:
            self._emit(ev)
        self._emit(GraphEvent("node_end", {"node": "hybrid_retrieve"}))
        return {"candidate_paths": list(state.candidate_paths)}

    def _lg_read_and_expand(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "read_and_expand"}))
        state, excerpts, read_events = self.read_and_expand(state, cancel_event=ctx["cancel_event"])
        ctx["excerpts"] = excerpts
        for ev in read_events:
            self._emit(ev)
        self._emit(GraphEvent("node_end", {"node": "read_and_expand", "readDocs": state.budget.used_docs}))
        return {"read_docs": state.budget.used_docs}

    def _lg_synthesize_answer(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "synthesize_answer"}))
        for ev in self.synthesize_answer(state, ctx["excerpts"], cancel_event=ctx["cancel_event"],
                                         reasoning_effort=ctx["reasoning_effort"]):
            self._emit(ev)
        self._emit(GraphEvent("node_end", {"node": "synthesize_answer"}))
        return {"draft_answer": state.draft_answer}

    def _lg_verify_citations(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "verify_citations"}))
        self.verify_citations(state, ctx["excerpts"])
        self._emit(
            GraphEvent(
                "citations",
                {
                    "verified": state.verified_citations,
                    "invalidated": state.invalidated_citations,
                    "warnings": state.warnings,
                },
            )
        )
        self._emit(GraphEvent("node_end", {"node": "verify_citations"}))
        return {"status": state.status}

    def classify_query(self, state: ChatState) -> ChatState:
        query = state.query.strip()
        if _OVERVIEW_RE.search(query):
            state.intent = "overview"
        elif _SOURCE_RE.search(query):
            state.intent = "source_check"
        else:
            state.intent = "lookup"
        return state

    def hybrid_retrieve(self, state: ChatState) -> tuple[ChatState, list[GraphEvent]]:
        events: list[GraphEvent] = []
        inv = self.retrieval.inventory()
        if state.intent == "overview":
            seeds = [p for p in ("wiki/_meta/index.md", "README.md", "README.ko.md", "AGENTS.md") if p in inv]
            result = self.retrieval.search(state.query, limit=8, scope="all")
            merged: list[str] = list(seeds)
            for cand in result.candidates:
                if cand.path not in merged:
                    merged.append(cand.path)
            if not merged:
                merged = list(inv.keys())[:8]
            state.candidate_paths = merged[:8]
        else:
            result = self.retrieval.search(state.query, limit=8, scope="all")
            state.candidate_paths = [cand.path for cand in result.candidates]
            state.warnings.extend(result.warnings)

        lanes = state.retrieval_usage.setdefault(
            "lanes", {"onnx": 0, "fts": 0, "scan": 0, "ppr_bridge": 0, "wikilink": 0}
        )
        bridge_paths: list[str] = []
        for cand in result.candidates:
            src = str(cand.source or "").lower()
            if "graph_bridge" in src or "ppr" in src:
                lanes["ppr_bridge"] = int(lanes.get("ppr_bridge", 0)) + 1
                bridge_paths.append(cand.path)
            elif "onnx" in src or "semantic" in src or "vector" in src:
                lanes["onnx"] = int(lanes.get("onnx", 0)) + 1
            elif "fts" in src or "sqlite" in src:
                lanes["fts"] = int(lanes.get("fts", 0)) + 1
            else:
                lanes["scan"] = int(lanes.get("scan", 0)) + 1

        meta = getattr(result, "metadata", None) or {}
        if meta.get("fusionMode"):
            state.retrieval_usage["fusionMode"] = meta["fusionMode"]
        if meta.get("missingEntities"):
            state.retrieval_usage["missingEntities"] = list(meta["missingEntities"])
        if bridge_paths:
            state.retrieval_usage["bridgePaths"] = bridge_paths
        state.retrieval_usage["candidateCount"] = len(state.candidate_paths)
        state.budget.used_calls += 1
        events.append(
            GraphEvent(
                "tool_call",
                {
                    "tool": "hybrid_retrieve",
                    "intent": state.intent,
                    "candidateCount": len(state.candidate_paths),
                    "candidates": list(state.candidate_paths),
                },
            )
        )
        return state, events

    def read_and_expand(
        self,
        state: ChatState,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[ChatState, dict[str, ReadReceipt], list[GraphEvent]]:
        events: list[GraphEvent] = []
        excerpts: dict[str, ReadReceipt] = {}
        queue = list(state.candidate_paths)
        seen: set[str] = set()

        while queue:
            self._check_cancel(cancel_event)
            if state.budget.used_calls >= state.budget.max_calls:
                state.warnings.append("읽기 호출 예산 한도에 도달했습니다.")
                break
            if state.budget.used_docs >= state.budget.max_docs:
                break
            if state.budget.used_chars >= state.budget.max_chars:
                state.warnings.append("읽기 문자 예산 한도에 도달했습니다.")
                break

            rel = queue.pop(0)
            if rel in seen:
                continue
            seen.add(rel)

            remaining_chars = state.budget.max_chars - state.budget.used_chars
            per_doc_limit = min(10000, remaining_chars)
            try:
                receipt = self.retrieval.read_document(rel, offset=0, limit=per_doc_limit)
            except (OSError, ValueError) as exc:
                state.warnings.append(f"문서 읽기 생략 ({rel}): {exc}")
                continue

            state.budget.used_calls += 1
            state.budget.used_docs += 1
            state.budget.used_chars += receipt.length
            state.retrieval_usage["readCalls"] = int(state.retrieval_usage.get("readCalls", 0)) + 1
            excerpts[rel] = receipt
            state.read_receipts.append(receipt.to_pointer_dict())
            events.append(
                GraphEvent(
                    "tool_call",
                    {
                        "tool": "read_document",
                        "path": rel,
                        "sha256": receipt.sha256,
                        "chars": receipt.length,
                    },
                )
            )
            lanes = state.retrieval_usage.setdefault(
                "lanes", {"onnx": 0, "fts": 0, "scan": 0, "ppr_bridge": 0, "wikilink": 0}
            )
            for linked in receipt.links[:3]:
                if linked not in seen and linked not in queue and len(queue) < state.budget.max_docs:
                    queue.append(linked)
                    lanes["wikilink"] = int(lanes.get("wikilink", 0)) + 1

        return state, excerpts, events

    def _build_messages(self, state: ChatState, excerpts: dict[str, ReadReceipt]) -> list[LLMMessage]:
        skill_hint = ""
        if self.skills is not None and "llm-wiki-loop" in self.skills.list_skills():
            try:
                doc = self.skills.load_skill("llm-wiki-loop", max_chars=1500)
                skill_hint = f"\n[Skill guidance ({doc.name})]\n{doc.content}\n"
            except (OSError, ValueError):
                skill_hint = ""

        context_blocks = []
        for path, receipt in excerpts.items():
            context_blocks.append(f"=== {path} (title: {receipt.title}) ===\n{receipt.excerpt}")
        context_text = "\n\n".join(context_blocks) if context_blocks else "(읽은 문서 없음)"

        system_prompt = (
            "You are DocTology Wiki Studio assistant. Answer strictly from the provided read documents. "
            "Cite sources inline using Markdown links `[Title](relative/path.md)` (or `[Title](relative/path.md#page-2)` when citing a specific section, page, or slide) matching only the paths provided below. "
            "Never invent paths or claims not supported by the read excerpts."
            f"{skill_hint}"
        )
        user_prompt = f"질문: {state.query}\n\n[읽은 문서 발췌]\n{context_text}"
        return [LLMMessage("system", system_prompt), LLMMessage("user", user_prompt)]

    def synthesize_answer(
        self,
        state: ChatState,
        excerpts: dict[str, ReadReceipt],
        *,
        reasoning_effort: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[GraphEvent]:
        messages = self._build_messages(state, excerpts)
        request = LLMRequest(messages=messages, model=state.model, reasoning_effort=reasoning_effort)
        chunks: list[str] = []
        for token in self.llm.stream(request):
            self._check_cancel(cancel_event)
            chunks.append(token)
            yield GraphEvent("token", {"text": token, "provisional": True})
        state.draft_answer = "".join(chunks)

    def verify_citations(self, state: ChatState, excerpts: dict[str, ReadReceipt]) -> ChatState:
        cited_paths: list[str] = []
        cited_headings: dict[str, str] = {}
        seen: set[str] = set()
        for match in _MD_CITE_RE.finditer(state.draft_answer):
            raw_path = match.group(2).strip().replace("\\", "/").lstrip("/")
            raw_heading = (match.group(3) or "").strip()
            if raw_path not in seen:
                seen.add(raw_path)
                cited_paths.append(raw_path)
                if raw_heading:
                    cited_headings[raw_path] = raw_heading
            elif raw_heading and raw_path not in cited_headings:
                cited_headings[raw_path] = raw_heading

        bridge_set = set(state.retrieval_usage.get("bridgePaths") or [])
        verified: list[dict] = []
        invalidated: list[dict] = []
        unread_cited: list[str] = []

        for path in cited_paths:
            receipt = excerpts.get(path)
            if receipt is None:
                unread_cited.append(path)
                invalidated.append({"path": path, "reason": "not_read"})
                continue
            ok, reason = self.retrieval.verify_receipt(receipt)
            resolved_heading, resolved_excerpt = _select_citation_snippet(
                receipt.excerpt, state.query, cited_headings.get(path, "")
            )
            entry = {
                "path": receipt.path,
                "title": receipt.title,
                "sha256": receipt.sha256,
                "excerptSha256": receipt.excerpt_sha256,
                "status": reason,
                "origin": "graph_bridge" if receipt.path in bridge_set else "retrieval",
                "heading": resolved_heading,
                "excerpt": resolved_excerpt,
            }
            if ok:
                verified.append(entry)
            else:
                invalidated.append(entry)

        if unread_cited:
            state.warnings.append(f"읽지 않은 경로 인용 제외: {', '.join(unread_cited)}")
        if any(item.get("status") == "content_changed" for item in invalidated):
            state.warnings.append("인용 문서가 읽기 이후 변경되어 무효화되었습니다.")

        state.verified_citations = verified
        state.invalidated_citations = invalidated
        state.status = "completed"
        return state

    def run_stream(
        self,
        *,
        query: str,
        conversation_id: str,
        model: str = "",
        reasoning_effort: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[tuple[GraphEvent, ChatState]]:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        state = ChatState(
            run_id=run_id,
            workspace_root=str(self.retrieval.workspace_root),
            mode=self.retrieval.mode,
            conversation_id=conversation_id,
            query=query,
            model=model,
            status="running",
        )
        self._active_runs[run_id] = {"state": state, "excerpts": {}, "cancel_event": cancel_event,
                                     "reasoning_effort": reasoning_effort}
        try:
            for event in self.compiled_graph.stream({"run_id": run_id}, stream_mode="custom"):
                if isinstance(event, GraphEvent):
                    yield event, state
        except CancelledError as exc:
            state.status = "cancelled"
            state.warnings.append(str(exc))
            yield GraphEvent("error", {"error": str(exc), "cancelled": True}), state
        except Exception as exc:
            state.status = "failed"
            yield GraphEvent("error", {"error": str(exc)}), state
        finally:
            self._active_runs.pop(run_id, None)
