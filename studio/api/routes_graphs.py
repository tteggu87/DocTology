"""HTTP/SSE route handlers for Chat, Ingest, Lint, and Conversation lifecycle."""
from __future__ import annotations

from contextlib import closing
from itertools import chain
import re
import select
import socket
import threading
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import parse_qs, unquote
import uuid

from studio.api.documents import _build_raw_source_board, _draft_previews, _promote_conversation_to_raw
from studio.api.intake import _refresh_after_intake
from studio.api.routes_settings import _requested_reasoning_effort
from studio.core.gates import validate_source_path
from studio.core.impact import source_impact
from studio.core.retrieval import normalize_source_scope
from studio.graphs.chat_graph import DrillDownConflict, WikiChatGraph
from studio.graphs.ingest_graph import WikiIngestGraph, unit_drafted_event
from studio.graphs.lint_graph import WikiLintGraph
from studio.graphs.state import CHAT_SEARCH_MODES, ChatState, GraphEvent, IngestState

if TYPE_CHECKING:
    from studio.api.server import StudioServerApp


def stream_lint(handler: Any, app: "StudioServerApp") -> None:
    handler._start_sse()
    try:
        graph: WikiLintGraph = app.registry.get("wiki_lint").runner_factory()
        for event, _ in graph.run_stream():
            if not handler._send_sse_event(event.event_type, event.data):
                return
    except Exception as exc:
        handler._send_sse_event("error", {"error": str(exc)})


def stream_ingest(
    handler: Any,
    app: "StudioServerApp",
    events: Iterable[tuple[GraphEvent, IngestState]],
    state: IngestState,
    *,
    fill_missing_drafts: bool = False,
) -> None:
    handler._start_sse()
    rid = state.run_id
    emitted_unit_ids: set[str] = set()
    connected = True
    try:
        for event, state in events:
            if connected:
                if event.event_type == "unit_drafted":
                    emitted_unit_ids.add(event.data["unitId"])
                name = "interrupted" if event.event_type == "interrupt" else event.event_type
                connected = handler._send_sse_event(name, event.data)
        saved = app.store.get_graph_run(rid)
        if saved:
            state = IngestState.from_record(saved["state"])
        if fill_missing_drafts and connected and state.status != "cancelled":
            headings = {unit["unitId"]: unit.get("headingPath", "") for unit in state.planned_units}
            for mapping in state.unit_mappings:
                uid = mapping["unitId"]
                if uid in emitted_unit_ids:
                    continue
                draft = unit_drafted_event(rid, mapping, headings.get(uid, ""))
                connected = handler._send_sse_event(draft.event_type, draft.data)
                if not connected:
                    break
                emitted_unit_ids.add(uid)
    except Exception:
        state.status = "failed"
        state.gate_errors = ["Ingest execution failed"]
        app.store.save_graph_run(
            run_id=rid,
            graph_id="wiki_ingest",
            status=state.status,
            state_record=state.to_record(),
        )
        if connected:
            connected = handler._send_sse_event("error", {"runId": rid, "errors": state.gate_errors})
    if connected:
        handler._send_sse_event("done", state.to_record())


def handle_ingest_start(handler: Any, app: "StudioServerApp", body: dict[str, Any], *, stream: bool = False) -> None:
    if app.mode != "wiki":
        handler._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
        return
    raw_sources = body.get("sourcePaths")
    if not isinstance(raw_sources, list) or not raw_sources or not all(
        isinstance(item, str) and item.strip() for item in raw_sources
    ):
        handler._send_json({"error": "sourcePaths must be a non-empty list of strings"}, code=400)
        return
    parallelism = body.get("parallelism")
    if parallelism is not None and (type(parallelism) is not int or not 1 <= parallelism <= 8):
        handler._send_json({"error": "parallelism must be an integer from 1 to 8"}, code=400)
        return
    options = dict(
        require_review=bool(body.get("requireReview", False)),
        autonomous=bool(body.get("autonomous", False)),
        incremental=bool(body.get("incremental", False)),
        model=str(body.get("model") or ""),
        reasoning_effort=_requested_reasoning_effort(body),
    )
    if stream:
        try:
            for path in raw_sources:
                validate_source_path(app.workspace_root, path)
        except (OSError, ValueError) as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return
        rid = f"ing_{uuid.uuid4().hex[:12]}"
        state = IngestState(
            run_id=rid,
            workspace_root=str(app.workspace_root),
            mode=app.mode,
            source_paths=raw_sources,
            **options,
        )
        graph = app.create_ingest_graph()
        events = graph.start_stream(raw_sources, run_id=rid, parallelism=parallelism, **options)
        stream_ingest(handler, app, events, state, fill_missing_drafts=True)
        return
    graph: WikiIngestGraph = app.registry.get("wiki_ingest").runner_factory()
    state = graph.start(raw_sources, parallelism=parallelism, **options)
    code = 200 if state.status in {"certified", "cancelled"} else (202 if state.status == "interrupted" else 422)
    handler._send_json(state.to_record(), code=code)


def handle_ingest_resume(handler: Any, app: "StudioServerApp", body: dict[str, Any], *, stream: bool = False) -> None:
    if app.mode != "wiki":
        handler._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
        return
    run_id = str(body.get("runId") or "").strip()
    if not run_id:
        handler._send_json({"error": "runId is required"}, code=400)
        return
    decision = body.get("decision")
    feedback = str(body.get("feedback") or "")
    model = body.get("model")
    graph: WikiIngestGraph = app.registry.get("wiki_ingest").runner_factory()
    options = dict(
        decision=str(decision) if decision is not None else None,
        feedback=feedback,
        model=str(model) if model is not None else None,
        reasoning_effort=_requested_reasoning_effort(body),
    )
    try:
        if stream:
            events = graph.resume_stream(run_id, **options)
            # Run generator validation before committing the SSE response headers.
            first = next(events, None)
            if first is not None:
                stream_ingest(handler, app, chain((first,), events), first[1])
                return
            state = IngestState.from_record(app.store.get_graph_run(run_id)["state"])
            stream_ingest(handler, app, (), state)
            return
        state = graph.resume(run_id, **options)
    except KeyError as exc:
        handler._send_json({"error": str(exc)}, code=404)
        return
    except ValueError as exc:
        handler._send_json({"error": str(exc)}, code=400)
        return
    code = (
        200
        if state.status in {"certified", "rejected", "cancelled"}
        else (202 if state.status == "interrupted" else 422)
    )
    handler._send_json(state.to_record(), code=code)


def handle_conversation_promote(handler: Any, app: "StudioServerApp", conv_id: str, body: dict[str, Any]) -> None:
    if app.mode != "wiki":
        handler._send_json(
            {"error": "Promoting conversations to raw/ is disabled in read-only/project mode"},
            code=403,
        )
        return
    conv = app.store.get_conversation(conv_id)
    if conv is None:
        handler._send_json({"error": "Conversation not found"}, code=404)
        return
    title_override = str(body.get("title") or "").strip()
    try:
        saved = _promote_conversation_to_raw(
            app, conv, title_override=title_override, message_ids=body.get("messageIds"),
        )
    except ValueError as exc:
        handler._send_json({"error": str(exc)}, code=400)
        return
    app.invalidate_raw_board_cache()
    handler._send_json(_refresh_after_intake(app.workspace_root, saved), code=201)


class _DisconnectCancelEvent(threading.Event):
    """Cancel event that also detects browser socket disconnect during silent waits (e.g. 429 backoff)."""

    def __init__(self, handler: Any) -> None:
        super().__init__()
        self._sock = getattr(handler, "connection", None)

    def is_set(self) -> bool:
        if super().is_set():
            return True
        sock = self._sock
        if sock is None or not hasattr(sock, "fileno"):
            return False
        try:
            fd = sock.fileno()
            if fd < 0:
                self.set()
                return True
            readable, _, _ = select.select([sock], [], [], 0.0)
            if readable:
                peek = sock.recv(1, socket.MSG_PEEK)
                if peek == b"":
                    self.set()
                    return True
        except (OSError, ValueError):
            self.set()
            return True
        return False


def _chat_id(body: dict[str, Any], key: str, max_length: int, *, optional: bool = False) -> str:
    if optional and key not in body:
        return ""
    value = body.get(key)
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= max_length:
        raise ValueError(f"{key} must be a non-empty string of at most {max_length} characters")
    return value.strip()


def _save_chat_status(app: "StudioServerApp", record: dict, status: str) -> None:
    app.store.save_graph_run(
        run_id=record["run_id"], graph_id="wiki_chat", conversation_id=record["conversation_id"],
        status=status, state_record={**record, "status": status},
    )


def _stream_chat(
    handler: Any, app: "StudioServerApp", events, cancel_event: _DisconnectCancelEvent,
    *, user_content: str = "", resumed_record: dict | None = None, conversation_has_turns: bool = False,
) -> None:
    final_state: ChatState | None = None
    failure_status = "failed"
    try:
        with closing(events):
            handler._start_sse()
            for event, state in events:
                final_state = state
                if event.event_type == "interrupted":
                    record = {**state.to_record(), "conversation_has_turns": conversation_has_turns}
                    if resumed_record is None:
                        _save_chat_status(app, record, "interrupted")
                    elif not app.store.finish_resuming_chat_run(record, "interrupted"):
                        raise ValueError("Chat resume is no longer active")
                    resumed_record = None
                    handler._send_sse_event("interrupted", event.data)
                    return
                if event.event_type == "error" and resumed_record is not None:
                    failure_status = "cancelled" if state.status == "cancelled" else "failed"
                    app.store.finish_resuming_chat_run(state.to_record(), failure_status)
                    resumed_record = None
                if not handler._send_sse_event(event.event_type, event.data):
                    cancel_event.set()
                    return
        if final_state is None or final_state.status != "completed" or cancel_event.is_set():
            return
        saved = app.store.append_turn_atomic(
            conversation_id=final_state.conversation_id, workspace_root=str(app.workspace_root),
            user_content=user_content or final_state.query, assistant_content=final_state.draft_answer,
            receipts=final_state.verified_citations, warnings=final_state.warnings, run_record=final_state.to_record(),
            require_resuming=resumed_record is not None,
        )
        resumed_record = None
        handler._send_sse_event("done", {
            "conversationId": saved["conversationId"], "runId": saved["runId"], "status": "completed",
            "userMessageId": saved["userMessageId"], "assistantMessageId": saved["assistantMessageId"],
            "verifiedCitations": final_state.verified_citations, "retrievalUsage": final_state.retrieval_usage,
            "warnings": final_state.warnings,
            "readPaths": list(dict.fromkeys(
                r["path"] for r in final_state.read_receipts if isinstance(r.get("path"), str)
            )),
        })
    except Exception as exc:
        if not cancel_event.is_set():
            if resumed_record is not None:
                app.store.finish_resuming_chat_run(final_state.to_record() if final_state else resumed_record, failure_status)
                resumed_record = None
            handler._send_sse_event("error", {"error": str(exc)})
    finally:
        if resumed_record is not None:
            if cancel_event.is_set():
                failure_status = "cancelled"
            app.store.finish_resuming_chat_run(final_state.to_record() if final_state else resumed_record, failure_status)


def handle_chat_stream(handler: Any, app: "StudioServerApp") -> None:
    body = handler._read_json_body()
    if body is None:
        return
    query = str(body.get("query") or "").strip()
    if not query:
        handler._send_json({"error": "query is required"}, code=400)
        return
    search_mode = body.get("searchMode", "auto")
    if not isinstance(search_mode, str) or search_mode not in CHAT_SEARCH_MODES:
        handler._send_json({"error": "searchMode must be auto, fast, or deep"}, code=400)
        return
    allow_interrupt = body.get("allowInterrupt", False)
    try:
        if type(allow_interrupt) is not bool:
            raise ValueError("allowInterrupt must be a boolean")
        continue_from_run_id = _chat_id(body, "continueFromRunId", 64, optional=True)
        drill_down_id = _chat_id(body, "drillDownId", 32, optional=True)
        if bool(continue_from_run_id) != bool(drill_down_id):
            raise ValueError("continueFromRunId and drillDownId must be provided together")
        source_scope = normalize_source_scope(body.get("sourceScope"))
    except ValueError as exc:
        handler._send_json({"error": str(exc)}, code=400)
        return
    conversation_id = str(body.get("conversationId") or f"conv_{uuid.uuid4().hex[:12]}")
    conv_lock = app.conversation_lock(conversation_id)
    if not conv_lock.acquire(blocking=False):
        handler._send_json({"error": "Conversation already has an active run"}, code=409)
        return

    try:
        workspace_root = str(app.workspace_root)
        try:
            history = app.store.chat_context(conversation_id, workspace_root, source_scope=source_scope)
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=409)
            return
        graph: WikiChatGraph = app.registry.get("wiki_chat").runner_factory()
        if continue_from_run_id:
            try:
                graph.validate_drill_down(continue_from_run_id, conversation_id, drill_down_id)
            except ValueError as exc:
                handler._send_json({"error": str(exc)}, code=409 if isinstance(exc, DrillDownConflict) else 400)
                return
        app.store.cancel_interrupted_chat_runs(workspace_root=workspace_root, conversation_id=conversation_id)
        cancel_event = _DisconnectCancelEvent(handler)
        had_turns = allow_interrupt and app.store.conversation_has_turns(conversation_id)
        _stream_chat(handler, app, graph.run_stream(
            query=query, conversation_id=conversation_id, history=history, model=str(body.get("model") or ""),
            reasoning_effort=_requested_reasoning_effort(body), cancel_event=cancel_event,
            source_scope=source_scope, search_mode=search_mode, allow_interrupt=allow_interrupt,
            continue_from_run_id=continue_from_run_id, drill_down_id=drill_down_id,
        ), cancel_event, user_content=query, conversation_has_turns=had_turns)
    finally:
        conv_lock.release()
        handler.close_connection = True


def handle_chat_resume(handler: Any, app: "StudioServerApp") -> None:
    body = handler._read_json_body()
    if body is None:
        return
    try:
        if body.keys() - {"runId", "conversationId", "optionId", "expectedRoot"}:
            raise ValueError("Resume accepts only runId, conversationId, optionId, and expectedRoot")
        run_id = _chat_id(body, "runId", 64)
        conversation_id = body.get("conversationId")
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("conversationId must be a non-empty string")
        option_id = _chat_id(body, "optionId", 32)
    except ValueError as exc:
        handler._send_json({"error": str(exc)}, code=400)
        return
    conv_lock = app.conversation_lock(conversation_id)
    if not conv_lock.acquire(blocking=False):
        handler._send_json({"error": "Conversation already has an active run"}, code=409)
        return
    try:
        try:
            run = app.store.claim_interrupted_chat_run(
                run_id, workspace_root=str(app.workspace_root), conversation_id=conversation_id, option_id=option_id,
            )
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return
        if run is None:
            exists = app.store.get_graph_run(run_id) is not None
            handler._send_json(
                {"error": "Run cannot be resumed in this conversation" if exists else "Run not found"},
                code=409 if exists else 404,
            )
            return
        record = run["state"]
        if option_id == "cancel":
            if not app.store.finish_resuming_chat_run(record, "cancelled"):
                handler._send_json({"error": "Chat resume is no longer active"}, code=409)
                return
            handler._send_json({"runId": run_id, "conversationId": conversation_id, "status": "cancelled"})
            return
        cancel_event = _DisconnectCancelEvent(handler)
        try:
            graph: WikiChatGraph = app.registry.get("wiki_chat").runner_factory()
        except Exception as exc:
            app.store.finish_resuming_chat_run(record, "interrupted")
            handler._send_json({"error": str(exc)}, code=500)
            return
        _stream_chat(
            handler, app, graph.resume_stream(run_id, option_id=option_id, cancel_event=cancel_event),
            cancel_event, resumed_record=record, conversation_has_turns=record.get("conversation_has_turns", False),
        )
    finally:
        conv_lock.release()
        handler.close_connection = True


def handle_graphs_get(handler: Any, app: "StudioServerApp", route: str, query_string: str) -> bool:
    if route == "/api/v2/conversations":
        items = app.store.list_conversations(str(app.workspace_root))
        handler._send_json({"conversations": items})
        return True
    if route.startswith("/api/v2/conversations/"):
        conv_id = route.removeprefix("/api/v2/conversations/").strip("/")
        if not conv_id:
            handler._send_json({"error": "Conversation id required"}, code=400)
            return True
        conv = app.store.get_conversation(conv_id)
        if conv is None:
            handler._send_json({"error": "Conversation not found"}, code=404)
            return True
        handler._send_json(conv)
        return True
    if route == "/api/v2/lint/latest":
        runs = app.store.list_graph_runs(graph_id="wiki_lint", limit=1)
        latest = runs[0]["state"] if runs else None
        handler._send_json({"report": latest})
        return True
    if route == "/api/v2/ingest/sources":
        handler._send_json(_build_raw_source_board(app))
        return True
    if route == "/api/v2/ingest/impact":
        if app.mode != "wiki":
            handler._send_json({"error": "Source comparison requires wiki mode"}, code=403)
            return True
        path = parse_qs(query_string).get("path", [""])[0]
        try:
            handler._send_json(source_impact(app.workspace_root, app.store, path))
        except (OSError, ValueError) as exc:
            handler._send_json({"error": str(exc)}, code=400)
        return True
    if route == "/api/v2/ingest/runs":
        runs = app.store.list_graph_runs(graph_id="wiki_ingest")
        handler._send_json({"runs": runs})
        return True
    draft_route = re.fullmatch(r"/api/v2/ingest/runs/([^/]+)/drafts", route)
    if draft_route:
        run = app.store.get_graph_run(unquote(draft_route[1]))
        if run is None or run.get("graphId") != "wiki_ingest":
            handler._send_json({"error": "Ingest run not found"}, code=404)
            return True
        try:
            drafts = _draft_previews(app.workspace_root, run)
        except (OSError, ValueError):
            handler._send_json({"error": "Invalid draft directory"}, code=400)
            return True
        handler._send_json({"runId": run["id"], "status": run.get("status", ""), "drafts": drafts})
        return True
    if route.startswith("/api/v2/ingest/runs/"):
        run_id = route.removeprefix("/api/v2/ingest/runs/").strip("/")
        if not run_id:
            handler._send_json({"error": "Run id required"}, code=400)
            return True
        run = app.store.get_graph_run(run_id)
        if run is None or run.get("graphId") != "wiki_ingest":
            handler._send_json({"error": "Ingest run not found"}, code=404)
            return True
        handler._send_json(run)
        return True
    return False


def handle_graphs_post(handler: Any, app: "StudioServerApp", route: str) -> bool:
    delete_route = re.fullmatch(r"/api/v2/conversations/([^/]+)/delete", route)
    if delete_route:
        if handler._read_json_body(allow_empty=True) is None:
            return True
        conv_id = unquote(delete_route[1])
        with app.conversation_lock(conv_id):
            run_ids: list[str] = []
            deleted = app.store.delete_conversation(conv_id, run_ids=run_ids)
            for run_id in run_ids:
                app.checkpointer.delete_thread(run_id)
        if not deleted:
            handler._send_json({"error": "Conversation not found"}, code=404)
            return True
        handler._send_json({"deleted": True, "id": conv_id})
        return True
    if route.startswith("/api/v2/conversations/") and route.endswith("/promote"):
        conv_id = route.removeprefix("/api/v2/conversations/").removesuffix("/promote").strip("/")
        if not conv_id:
            handler._send_json({"error": "Conversation id required"}, code=400)
            return True
        body = handler._read_json_body()
        if body is None:
            return True
        handle_conversation_promote(handler, app, conv_id, body)
        return True
    if route == "/api/v2/lint/run":
        body = handler._read_json_body()
        if body is None:
            return True
        graph: WikiLintGraph = app.registry.get("wiki_lint").runner_factory()
        report = graph.run()
        handler._send_json(report.to_record(), code=200)
        return True
    if route == "/api/v2/lint/run/stream":
        if handler._read_json_body() is None:
            return True
        stream_lint(handler, app)
        return True
    if route == "/api/v2/ingest/cancel":
        body = handler._read_json_body()
        if body is None:
            return True
        if app.mode != "wiki":
            handler._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
            return True
        if body.get("expectedRoot") is None:
            handler._send_json({"error": "expectedRoot is required"}, code=400)
            return True
        run_id = body.get("runId")
        if not isinstance(run_id, str) or not run_id.strip():
            handler._send_json({"error": "runId is required"}, code=400)
            return True
        if not app.ingest_controls.cancel(run_id):
            handler._send_json({"error": "Run is inactive or past the cancellation point"}, code=409)
            return True
        handler._send_json({"runId": run_id, "status": "cancelling"}, code=202)
        return True
    if route in {"/api/v2/ingest/start", "/api/v2/ingest/start/stream"}:
        body = handler._read_json_body()
        if body is None:
            return True
        handle_ingest_start(handler, app, body, stream=route.endswith("/stream"))
        return True
    if route in {"/api/v2/ingest/resume", "/api/v2/ingest/resume/stream"}:
        body = handler._read_json_body()
        if body is None:
            return True
        handle_ingest_resume(handler, app, body, stream=route.endswith("/stream"))
        return True
    if route == "/api/v2/chat/stream":
        handle_chat_stream(handler, app)
        return True
    if route == "/api/v2/chat/resume":
        handle_chat_resume(handler, app)
        return True
    return False
