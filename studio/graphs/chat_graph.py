"""WikiChatGraph: native LangGraph StateGraph Q&A pipeline with actual-read citation verification."""
from __future__ import annotations

import re
import threading
from typing import Any, Iterator, TypedDict
import uuid

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from studio.core.citations import CitationIndex, answer_links, normalize_citations, source_ids
from studio.core.evidence_check import assess_evidence
from studio.core.extractors import extraction_issues
from studio.core.llm import LLMCancelledError, LLMClient, LLMMessage, LLMRequest
from studio.core.retrieval import (
    DocumentInventory,
    ReadReceipt,
    UnifiedRetrieval,
    is_full_source_scope,
    normalize_source_scope,
    path_matches_source_scope,
)
from studio.core.passage_windows import PassageRef
from studio.core.skills import SkillLoader
from studio.graphs.state import ChatState, GraphEvent

_OVERVIEW_RE = re.compile(r"(전체|요약|개요|구조|목록|무슨\s*내용|overview|summary|structure)", re.IGNORECASE)
_SOURCE_RE = re.compile(r"(원문|출처|근거|raw|source)", re.IGNORECASE)


class CancelledError(RuntimeError):
    """Raised when a graph execution is cooperatively cancelled."""


def _filter_history_for_scope(history: list[dict] | None, scope: dict[str, bool]) -> list[dict]:
    """Drop prior turns whose read/cited paths conflict with (or lack provenance for) a restricted sourceScope."""
    if not history or is_full_source_scope(scope):
        return list(history or ())
    filtered: list[dict] = []
    idx = 0
    while idx < len(history):
        msg = history[idx]
        if msg.get("role") == "user" and idx + 1 < len(history) and history[idx + 1].get("role") == "assistant":
            assistant = history[idx + 1]
            paths: list[str] = []
            if isinstance(assistant.get("readPaths"), list):
                paths.extend(p for p in assistant["readPaths"] if isinstance(p, str) and p)
            if isinstance(assistant.get("receipts"), list):
                paths.extend(
                    r["path"] for r in assistant["receipts"]
                    if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"]
                )
            if paths and all(path_matches_source_scope(p, scope) for p in paths):
                filtered.extend((msg, assistant))
            idx += 2
        else:
            idx += 1
    return filtered


class _ChatLGState(TypedDict, total=False):
    run_id: str
    intent: str
    candidate_paths: list[str]
    read_docs: int
    draft_answer: str
    status: str


_COMPARE_QUERY = re.compile(
    r"비교|대조|차이|공통점|각각|장단점|대비|어떻게\s*다르|\b(?:compar\w*|versus|vs|differences?|contrast)\b",
    re.IGNORECASE,
)
_PER_DOCUMENT_CHARS = 10_000


def _read_allowance(remaining: int, other_sizes: list[int], *, focused: bool) -> int:
    """Reserve shares for other candidates, redistributing short documents' surplus.

    A focused lookup gives its first result two shares. Recalculate after every
    read, so unreadable files and short or changed excerpts release their space.
    """
    weight = 2 if focused else 1
    shares = weight + len(other_sizes)
    for size in sorted(other_sizes):
        if size * shares > remaining:
            break
        remaining -= size
        shares -= 1
    return min(_PER_DOCUMENT_CHARS, (remaining * weight + shares - 1) // shares)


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
        full_inv = self.retrieval.inventory()
        source_scope = normalize_source_scope(ctx.get("source_scope"))
        ctx["history"] = _filter_history_for_scope(ctx.get("history"), source_scope)
        if is_full_source_scope(source_scope):
            ctx["inventory"] = full_inv
            ctx["full_inventory"] = full_inv
        else:
            ctx["inventory"] = DocumentInventory(
                self.retrieval,
                {rel: path for rel, path in full_inv.items() if path_matches_source_scope(rel, source_scope)},
            )
            ctx["full_inventory"] = full_inv
            state.retrieval_usage["sourceScope"] = dict(source_scope)
        ctx["scoped_empty"] = not is_full_source_scope(source_scope) and len(ctx["inventory"]) == 0
        state, retrieve_events = self.hybrid_retrieve(
            state,
            history=ctx["history"],
            hints=ctx["hints"],
            inventory=ctx["inventory"],
            source_scope=source_scope,
            full_inventory=ctx["full_inventory"],
        )
        for ev in retrieve_events:
            self._emit(ev)
        self._emit(GraphEvent("node_end", {"node": "hybrid_retrieve"}))
        return {"candidate_paths": list(state.candidate_paths)}

    def _lg_read_and_expand(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "read_and_expand"}))
        state, excerpts, read_events = self.read_and_expand(
            state, cancel_event=ctx["cancel_event"], hints=ctx["hints"], inventory=ctx.pop("inventory"),
        )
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
        for ev in self.synthesize_answer(
            state,
            ctx["excerpts"],
            history=ctx["history"],
            cancel_event=ctx["cancel_event"],
            reasoning_effort=ctx["reasoning_effort"],
            scoped_empty=bool(ctx.get("scoped_empty")),
        ):
            self._emit(ev)
        self._emit(GraphEvent("node_end", {"node": "synthesize_answer"}))
        return {"draft_answer": state.draft_answer}

    def _lg_verify_citations(self, lg_state: _ChatLGState) -> dict[str, Any]:
        ctx = self._active_runs[lg_state["run_id"]]
        state: ChatState = ctx["state"]
        self._check_cancel(ctx["cancel_event"])
        self._emit(GraphEvent("node_start", {"node": "verify_citations"}))
        provisional = state.draft_answer
        self.verify_citations(state, ctx["excerpts"])
        self._emit(
            GraphEvent(
                "citations",
                {
                    **({"answer": state.draft_answer} if state.draft_answer != provisional else {}),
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

    def hybrid_retrieve(
        self,
        state: ChatState,
        *,
        history: list[dict] | None = None,
        hints: dict[str, str | PassageRef] | None = None,
        inventory: DocumentInventory | None = None,
        source_scope: dict[str, bool] | None = None,
        full_inventory: DocumentInventory | None = None,
    ) -> tuple[ChatState, list[GraphEvent]]:
        events: list[GraphEvent] = []
        scope_cfg = normalize_source_scope(source_scope)
        if inventory is None:
            full_inv = self.retrieval.inventory() if full_inventory is None else full_inventory
            if is_full_source_scope(scope_cfg):
                inv = full_inv
            else:
                inv = DocumentInventory(
                    self.retrieval,
                    {rel: path for rel, path in full_inv.items() if path_matches_source_scope(rel, scope_cfg)},
                )
                state.retrieval_usage["sourceScope"] = dict(scope_cfg)
        else:
            inv = inventory
            full_inv = inv if full_inventory is None else full_inventory
        ret_scope = "wiki" if not scope_cfg["raw"] else ("raw" if not scope_cfg["wiki"] else "all")
        result = self.retrieval.search(state.query, limit=8, scope=ret_scope, inventory=inv)
        state.warnings.extend(result.warnings)
        if result.metadata.get("scanLimited") and (state.intent == "overview" or not result.metadata.get("onnxUsed")):
            count = result.metadata.get("scanCount")
            scope = f"{len(inv):,}개 중 {count:,}개 문서" if isinstance(count, int) else "일부 문서"
            state.warnings.append(f"본문 검색 범위 제한 · {scope}의 본문만 직접 검색했습니다.")
        sources: dict[str, list[str]] = {}
        for cand in result.candidates:
            labels = sources.setdefault(cand.path, [])
            for label in result.metadata.get("candidateSources", {}).get(cand.path, [cand.source]):
                if label not in labels:
                    labels.append(label)
            if hints is not None and (cand.passage or cand.snippet):
                hints.setdefault(cand.path, cand.passage or cand.snippet)
        if state.intent == "overview":
            seeds = [p for p in ("wiki/_meta/index.md", "README.md", "README.ko.md", "AGENTS.md") if p in inv]
            merged: list[str] = list(seeds)
            for cand in result.candidates:
                if cand.path not in merged:
                    merged.append(cand.path)
            if not merged:
                merged = list(inv.keys())[:8]
            state.candidate_paths = merged[:8]
        else:
            state.candidate_paths = list(sources)
            # Follow-ups may name no entity. Reopen prior citations within this turn's
            # ordinary read budget. A saved receipt is only a location hint.
            if history and history[-1]["role"] == "assistant":
                for previous in history[-1].get("receipts", [])[:3]:
                    path = previous.get("path")
                    if path and path not in inv:
                        if path not in full_inv:
                            state.warnings.append(f"이전 답변의 인용 문서를 다시 읽을 수 없습니다 ({path}).")
                        continue
                    if len(state.candidate_paths) >= state.budget.max_docs:
                        continue
                    if path not in state.candidate_paths:
                        state.candidate_paths.append(path)
                        if hints is not None:
                            hints[path] = previous.get("excerpt") or previous.get("heading") or ""

        state.retrieval_usage["candidateChars"] = result.metadata.get("candidateChars", {})
        state.retrieval_usage["candidateSources"] = {
            path: sources.get(path, ["overview" if state.intent == "overview" else "prior_citation"])
            for path in state.candidate_paths
        }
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
        for key in ("onnxUsed", "passageHits", "searchProfile", "searchProfileLabel",
                    "scanLimited", "scanCount", "scanTotal", "scanLimit"):
            if key in meta:
                state.retrieval_usage[key] = meta[key]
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
        hints: dict[str, str | PassageRef] | None = None,
        inventory: DocumentInventory | None = None,
    ) -> tuple[ChatState, dict[str, ReadReceipt], list[GraphEvent]]:
        events: list[GraphEvent] = []
        excerpts: dict[str, ReadReceipt] = {}
        queue = list(dict.fromkeys(state.candidate_paths))
        primary = set(queue)
        sizes = state.retrieval_usage.get("candidateChars", {})
        sources = state.retrieval_usage.setdefault("candidateSources", {})
        balanced = state.intent == "overview" or bool(_COMPARE_QUERY.search(state.query))
        state.retrieval_usage["readPolicy"] = "balanced" if balanced else "focused"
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
            slots = min(state.budget.max_docs - state.budget.used_docs,
                        state.budget.max_calls - state.budget.used_calls)
            # Wikilinks can spend leftover budget but may not dilute primary hits.
            peers = [path for path in queue if rel not in primary or path in primary][:slots - 1]
            per_doc_limit = _read_allowance(
                remaining_chars, [sizes.get(path, _PER_DOCUMENT_CHARS) for path in peers],
                focused=not balanced and not excerpts,
            )
            state.budget.used_calls += 1
            try:
                if rel.startswith("raw/") and rel.lower().endswith(".extracted.md"):
                    issues = extraction_issues(self.retrieval.workspace_root, rel, allow_legacy_preview=True)
                    if issues == ["LEGACY_PREVIEW"]:
                        state.warnings.append(f"원본 대조 없이 이전 Markdown 추출본만 읽었습니다 ({rel}).")
                    elif issues:
                        state.warnings.append(f"추출본을 답변 근거에서 제외했습니다 ({rel}) · {', '.join(issues)}")
                        continue
                if inventory is None:
                    inventory = self.retrieval.inventory()
                receipt = self.retrieval.read_document(
                    rel, limit=per_doc_limit, focus_query=state.query, focus_hint=(hints or {}).get(rel, ""),
                    inventory=inventory,
                )
            except (OSError, ValueError) as exc:
                state.warnings.append(f"문서 읽기 생략 ({rel}): {exc}")
                continue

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
                        "allowance": per_doc_limit,
                        "sources": sources.get(rel, []),
                    },
                )
            )
            lanes = state.retrieval_usage.setdefault(
                "lanes", {"onnx": 0, "fts": 0, "scan": 0, "ppr_bridge": 0, "wikilink": 0}
            )
            for linked in receipt.links[:3]:
                if linked in inventory and linked not in seen and linked not in queue and len(queue) < state.budget.max_docs:
                    queue.append(linked)
                    sources[linked] = ["wikilink"]
                    lanes["wikilink"] = int(lanes.get("wikilink", 0)) + 1

        state.retrieval_usage["readChars"] = {path: item.length for path, item in excerpts.items()}
        return state, excerpts, events

    def _build_messages(
        self, state: ChatState, excerpts: dict[str, ReadReceipt], history: list[dict] | None = None,
    ) -> list[LLMMessage]:
        skill_hint = ""
        if self.skills is not None and "llm-wiki-loop" in self.skills.list_skills():
            try:
                doc = self.skills.load_skill("llm-wiki-loop", max_chars=1500)
                skill_hint = f"\n[Skill guidance ({doc.name})]\n{doc.content}\n"
            except (OSError, ValueError):
                skill_hint = ""

        # Avoid sending identical text twice. Preserve the source list and
        # require each cited path to pass its own independent verification.
        grouped: dict[str, list[ReadReceipt]] = {}
        for receipt in excerpts.values():
            grouped.setdefault(receipt.excerpt_sha256, []).append(receipt)
        context_blocks = []
        labels_by_path = {path: label for label, path in source_ids(excerpts).items()}
        for group in grouped.values():
            labels = "\n".join(f"=== {r.path} (title: {r.title}) === [{labels_by_path[r.path]}]" for r in group)
            context_blocks.append(f"{labels}\n{group[0].excerpt}")
        context_text = "\n\n".join(context_blocks) if context_blocks else "(읽은 문서 없음)"

        system_prompt = (
            "You are DocTology Wiki Studio assistant. Answer strictly from the provided read documents. "
            "Earlier turns may be truncated. Use them only to interpret the current question. "
            "Only document excerpts in the final user message count as evidence. "
            "After each supported claim copy its source ID exactly, e.g. [S1]. "
            "Use only IDs in the current excerpt labels, never bare numbers or IDs from history. "
            "If a precise location is needed, use a Markdown link `[Title](<relative/path.md#heading>)` "
            "only for an exact visible heading. Never infer a page, line, chunk or section number. "
            "For a raw document without a matching heading use its source ID alone. "
            "Never invent paths or claims not supported by the read excerpts. "
            "Explicitly identify any part of the question the excerpts do not answer. "
            "If the evidence is insufficient, say so and ask for a relevant source. Do not guess."
            f"{skill_hint}"
        )
        if state.retrieval_usage.get("evidenceCheck", {}).get("status") == "uncertain":
            system_prompt += (
                "\nEvidence coverage is uncertain. Start with the limitations. Check each requested "
                "entity and attribute separately. Never transfer a fact from a similar entity."
            )
        user_prompt = f"질문: {state.query}\n\n[읽은 문서 발췌]\n{context_text}"
        prior = [LLMMessage(row["role"], row["content"]) for row in history or ()]
        return [LLMMessage("system", system_prompt), *prior, LLMMessage("user", user_prompt)]

    def synthesize_answer(
        self,
        state: ChatState,
        excerpts: dict[str, ReadReceipt],
        *,
        history: list[dict] | None = None,
        reasoning_effort: str | None = None,
        cancel_event: threading.Event | None = None,
        scoped_empty: bool = False,
    ) -> Iterator[GraphEvent]:
        self._check_cancel(cancel_event)
        check = assess_evidence(state.query, excerpts, history=history, intent=state.intent)
        state.retrieval_usage["evidenceCheck"] = check
        if check["status"] == "insufficient":
            missing = ", ".join(code if code.startswith("--") else code.upper()
                                for code in check["missingIdentifiers"][:5])
            if check["reason"] == "no_excerpts" and scoped_empty:
                reason = "현재 선택한 근거 범위에 해당하는 문서가 없습니다."
                state.warnings.append(f"근거 부족으로 답변을 보류했습니다. {reason}")
                state.draft_answer = (
                    f"{reason} 입력창 상단의 출처(일반 자료/이메일)·층위(위키/원문) 토글을 조정하거나 문서를 추가해 주세요."
                )
                yield GraphEvent("token", {"text": state.draft_answer, "provisional": True})
                return
            reason = {
                "no_excerpts": "이번 질문에 사용할 수 있는 문서 발췌문이 없습니다.",
                "missing_identifier": f"읽은 범위에서 요청한 식별자({missing})를 찾지 못했습니다.",
                "no_overlap": "읽은 범위에서 질문과 관련된 핵심 단어를 찾지 못했습니다.",
            }[check["reason"]]
            state.warnings.append(f"근거 부족으로 답변을 보류했습니다. {reason}")
            state.draft_answer = f"{reason} 답변할 근거가 부족합니다. 관련 문서명이나 검색어를 알려주세요."
            yield GraphEvent("token", {"text": state.draft_answer, "provisional": True})
            return
        if check["status"] == "uncertain":
            caution = {
                "missing_quantity": "읽은 발췌문에서 요청한 수치나 단위를 확인하기 어렵습니다.",
                "qualified_request": "발췌문이 질문의 세부 조건까지 뒷받침하는지 불확실합니다.",
            }.get(check["reason"], "읽은 발췌문과 질문의 일치 여부가 불확실합니다.")
            state.warnings.append(f"{caution} 인용된 원문을 확인해 주세요.")
        messages = self._build_messages(state, excerpts, history)
        cancel_fn = cancel_event.is_set if cancel_event is not None else None
        request = LLMRequest(
            messages=messages,
            model=state.model,
            reasoning_effort=reasoning_effort,
            cancel_check=cancel_fn,
        )
        chunks: list[str] = []
        for token in self.llm.stream(request):
            self._check_cancel(cancel_event)
            chunks.append(token)
            yield GraphEvent("token", {"text": token, "provisional": True})
        if not "".join(chunks).strip() and hasattr(self.llm, "last_stream_meta"):
            self._check_cancel(cancel_event)
            meta = self.llm.last_stream_meta()
            recovered = ""
            recovery_error = ""
            try:
                fallback_req = LLMRequest(
                    messages=messages,
                    model=state.model,
                    reasoning_effort="",
                    cancel_check=cancel_fn,
                )
                recovered = self.llm.complete(fallback_req).content.strip()
            except LLMCancelledError:
                raise
            except Exception as exc:
                recovery_error = str(exc)
            if recovered:
                chunks = [recovered]
                yield GraphEvent("token", {"text": recovered, "provisional": True})
            elif recovery_error:
                state.warnings.append(f"빈 스트림 복구 호출도 실패했습니다 · {recovery_error}")
            elif meta.get("sawReasoning") or meta.get("finishReason") == "length":
                state.warnings.append(
                    "모델이 추론 과정에 출력 토큰 한도를 소진해 본문을 생성하지 못했습니다. 추론 강도를 낮추거나 질문 범위를 좁혀 다시 시도해 주세요."
                )
            else:
                state.warnings.append(
                    "모델 서버가 빈 본문을 반환했습니다. API 설정의 모델·추론 형식을 확인해 주세요."
                )
        state.draft_answer = "".join(chunks)

    def verify_citations(self, state: ChatState, excerpts: dict[str, ReadReceipt]) -> ChatState:
        bridge_set = set(state.retrieval_usage.get("bridgePaths") or [])
        verified: list[dict] = []
        invalidated: list[dict] = []
        checked: dict[str, tuple[CitationIndex | None, str]] = {}
        state.draft_answer = normalize_citations(state.draft_answer, excerpts, self.retrieval.workspace_root)
        for (path, anchor), claims in answer_links(state.draft_answer).items():
            receipt = excerpts.get(path)
            entry = {"path": path, "anchor": anchor, "claim": claims[0] if claims else "", "claims": claims}
            if receipt is None or receipt.path != path:
                reason = "not_read"
            else:
                if path not in checked:
                    text, reason = self.retrieval.verified_receipt_text(receipt)
                    index = CitationIndex(text, receipt) if text is not None else None
                    if index and index.requires_original_check and extraction_issues(self.retrieval.workspace_root, path):
                        index, reason = None, "extraction_unverified"
                    checked[path] = index, reason
                index, reason = checked[path]
                if index is not None:
                    fields, reason = index.resolve(anchor, claims, state.query)
                    if reason == "verified":
                        if fields["quantitiesToCheck"]:
                            location = f"{path}#{anchor}" if anchor else path
                            values = ", ".join(fields["quantitiesToCheck"])
                            state.warnings.append(f"답변의 수치({values})가 선택한 발췌문의 표기와 다릅니다. 원문 확인 필요: {location}")
                        verified.append({
                            **entry, **fields, "title": receipt.title, "sha256": receipt.sha256,
                            "status": reason, "origin": "graph_bridge" if path in bridge_set else "retrieval",
                        })
                        continue
            invalidated.append({**entry, "status": reason, "reason": reason})
            location = f"{path}#{anchor}" if anchor else path
            warning = {
                "not_read": "읽지 않은 경로 인용 제외",
                "content_changed": "인용 문서가 읽기 이후 변경되어 무효화되었습니다",
                "anchor_unresolved": "문서는 읽었지만 답변이 지정한 제목·쪽·행을 확인할 수 없어 인용에서 제외했습니다",
                "anchor_ambiguous": "동일한 제목이 여러 곳에 있어 인용 위치가 모호합니다",
                "anchor_not_read": "읽은 범위 밖의 위치입니다",
                "extraction_unverified": "원본과 추출본의 일치 여부를 확인할 수 없습니다",
            }.get(reason, "발췌문을 확인할 수 없어 인용에서 제외했습니다")
            state.warnings.append(f"{warning}: {location}")

        state.verified_citations = verified
        state.invalidated_citations = invalidated
        check = state.retrieval_usage.get("evidenceCheck")
        if check is not None:
            if check["status"] == "insufficient":
                check["citationStatus"] = "abstained"
            elif not verified:
                check["citationStatus"] = "invalid" if invalidated else "uncited"
                if not invalidated:
                    state.warnings.append("답변에 확인 가능한 인용 표시가 없습니다. 읽은 문서 목록에서 원문을 확인하세요.")
            else:
                check["citationStatus"] = "partial" if invalidated else "verified"
        state.status = "completed"
        return state

    def run_stream(
        self,
        *,
        query: str,
        conversation_id: str,
        history: list[dict] | None = None,
        model: str = "",
        reasoning_effort: str | None = None,
        cancel_event: threading.Event | None = None,
        source_scope: dict[str, bool] | None = None,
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
        self._active_runs[run_id] = {"state": state, "excerpts": {}, "history": history, "hints": {},
                                     "cancel_event": cancel_event,
                                     "reasoning_effort": reasoning_effort,
                                     "source_scope": normalize_source_scope(source_scope)}
        try:
            for event in self.compiled_graph.stream({"run_id": run_id}, stream_mode="custom"):
                if isinstance(event, GraphEvent):
                    yield event, state
        except (CancelledError, LLMCancelledError) as exc:
            state.status = "cancelled"
            state.warnings.append(str(exc))
            yield GraphEvent("error", {"error": str(exc), "cancelled": True}), state
        except Exception as exc:
            state.status = "failed"
            yield GraphEvent("error", {"error": str(exc)}), state
        finally:
            self._active_runs.pop(run_id, None)
