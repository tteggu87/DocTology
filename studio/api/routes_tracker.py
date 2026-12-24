"""Weekly Tracker HTTP and SSE routes for a connected wiki workspace."""
from __future__ import annotations

import json
import re
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote
import uuid

from studio.api.intake import _bool_option
from studio.api.routes_graphs import _DisconnectCancelEvent
from studio.core.tracker_projection import refresh_tracker_departments
from studio.core.tracker_risks import invalidate_tracker_alibis
from studio.core.weekly_tracker import (
    _CONFIG_KEYS,
    _date_bounds,
    build_followup_draft,
    discover_tracker_folders,
    get_tracker_alibis,
    get_tracker_state,
    invalidate_tracker_folder_cache,
    set_tracker_source_excluded,
    sync_tracker,
    validate_tracker_path,
)

if TYPE_CHECKING:
    from studio.api.server import StudioServerApp


_PREFIX = "/api/v2/tracker/"
_ITEM_ROUTE = re.compile(r"items/([^/]+)(/delete)?")
_POST_ROUTES = {
    "config", "sync/stream", "sync/cancel", "items/merge",
    "sources/exclude", "purge", "followup-draft", "departments/refresh",
}
_ITEM_FIELDS = {
    "title": "title",
    "department": "department",
    "owner": "owner",
    "dueDate": "due_date",
    "note": "note",
    "pinned": "pinned",
    "manualStatus": "manual_status",
}


class TrackerSyncControls:
    """Keep one active sync per server and bind a cancel request to its run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: tuple[str, threading.Event] | None = None

    def begin(self, event: threading.Event) -> str | None:
        with self._lock:
            if self._active is not None:
                return None
            run_id = f"tracker_{uuid.uuid4().hex}"
            self._active = (run_id, event)
            return run_id

    def finish(self, run_id: str) -> None:
        with self._lock:
            if self._active is not None and self._active[0] == run_id:
                self._active = None

    def cancel(self, run_id: str = "") -> str | None:
        with self._lock:
            if self._active is None:
                return None
            active_id, active_event = self._active
            if run_id and run_id != active_id:
                return None
            active_event.set()
            return active_id


def _wiki_access(handler: Any, app: StudioServerApp, *, post: bool = False) -> bool:
    if app.mode == "wiki" and not app.store.read_only_workspace:
        return True
    if post:
        handler.close_connection = True
    handler._send_json({"error": "Weekly Tracker is disabled in read-only/project mode"}, code=403)
    return False


def _strings(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(entry, str) or not entry.strip() for entry in value):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return value


def _string(body: dict[str, Any], key: str, *, optional: bool = False) -> str:
    value = body.get(key, "")
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ValueError(f"{key} must be {'a' if optional else 'a non-empty'} string")
    return value


def _query_departments(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    if len(values) > 1:
        return _strings(values, "depts")
    value = values[0]
    if value.startswith("["):
        return _strings(json.loads(value), "depts")
    return [part.strip() for part in value.split(",") if part.strip()]


def _query_bool(value: str, key: str) -> bool:
    if value in ("", "0", "false"):
        return False
    if value in ("1", "true"):
        return True
    raise ValueError(f"{key} must be a boolean")


def handle_tracker_get(handler: Any, app: StudioServerApp, route: str, query_string: str) -> bool:
    if route not in {_PREFIX + "folders", _PREFIX + "state", _PREFIX + "alibis"}:
        return False
    if not _wiki_access(handler, app):
        return True
    query = parse_qs(query_string, keep_blank_values=True)
    expected_roots = query.get("expectedRoot")
    if not expected_roots or expected_roots == [""]:
        handler._send_json({"error": "expectedRoot is required"}, code=400)
        return True
    if expected_roots != [str(app.workspace_root)]:
        handler._send_json({"error": "Workspace root mismatch"}, code=409)
        return True
    try:
        if route.endswith("/folders"):
            payload = {"folders": discover_tracker_folders(app.workspace_root)}
        elif route.endswith("/alibis"):
            raw_ids = query.get("ids")
            item_ids = _query_departments(raw_ids) if raw_ids is not None else None
            payload = get_tracker_alibis(
                app.workspace_root,
                app.tracker_store,
                item_ids=item_ids,
                retrieval=app.retrieval,
                source_inventory=app.tracker_source_inventory,
            )
        else:
            options = {key: values[0] for key, values in query.items()}
            include_alibi = _query_bool(options.get("includeAlibi", "true"), "includeAlibi")
            payload = get_tracker_state(
                app.workspace_root,
                app.tracker_store,
                date_from=options.get("from", ""),
                date_to=options.get("to", ""),
                preset=options.get("preset", "8w"),
                departments=_query_departments(query.get("depts")),
                status=options.get("status", ""),
                pinned_only=_query_bool(options.get("pinnedOnly", ""), "pinnedOnly"),
                include_deleted=_query_bool(options.get("includeDeleted", ""), "includeDeleted"),
                retrieval=app.retrieval,
                source_inventory=app.tracker_source_inventory,
                include_alibi=include_alibi,
            )
        handler._send_json(payload)
    except (OSError, ValueError) as exc:
        handler._send_json({"error": str(exc)}, code=400)
    return True


def _stream_sync(handler: Any, app: StudioServerApp, body: dict[str, Any]) -> None:
    date_from = _string(body, "dateFrom", optional=True)
    date_to = _string(body, "dateTo", optional=True)
    _date_bounds(date_from, date_to)
    source_path = _string(body, "sourcePath", optional=True)
    if source_path:
        validate_tracker_path(app.workspace_root, source_path)
    force = _bool_option(body, "forceReprocess", default=False)
    raw_parallelism = body.get("parallelism", 4)
    if isinstance(raw_parallelism, bool) or not isinstance(raw_parallelism, int) or not (1 <= raw_parallelism <= 8):
        raise ValueError("parallelism must be an integer between 1 and 8")
    store = app.tracker_store
    cancel_event = _DisconnectCancelEvent(handler)
    run_id = app.tracker_sync.begin(cancel_event)
    if run_id is None:
        handler._send_json({"error": "Weekly Tracker already has an active sync"}, code=409)
        return

    sse_lock = threading.Lock()

    def send_sse(event_type: str, payload: dict[str, Any]) -> bool:
        with sse_lock:
            ok = handler._send_sse_event(event_type, {**payload, "runId": run_id})
        if not ok:
            cancel_event.set()
        return ok

    def progress(data: dict[str, Any]) -> None:
        send_sse("progress", data)

    def on_event(event_type: str, data: dict[str, Any]) -> None:
        send_sse(event_type, data)

    try:
        try:
            handler._start_sse()
        except (ConnectionError, TimeoutError):
            return
        if not send_sse("start", {"parallelism": raw_parallelism}):
            return
        try:
            data = sync_tracker(
                app.workspace_root,
                store,
                app.llm,
                date_from=date_from,
                date_to=date_to,
                force_reprocess=force,
                source_path=source_path,
                parallelism=raw_parallelism,
                run_id=run_id,
                cancel_check=cancel_event.is_set,
                on_progress=progress,
                on_event=on_event,
            )
            if not data["cancelled"]:
                invalidate_tracker_alibis(store)
            event_type = "done"
        except Exception as exc:
            data = {"error": str(exc)}
            event_type = "error"
    finally:
        app.tracker_sync.finish(run_id)
        handler.close_connection = True
    send_sse(event_type, data)


def _write_tracker(
    app: StudioServerApp, action: str, item_route: re.Match[str] | None, body: dict[str, Any],
) -> dict[str, Any]:
    store = app.tracker_store
    root = str(app.workspace_root)
    if action == "config":
        patch = {column: body[field] for column, field in _CONFIG_KEYS.items() if field in body}
        if "source_folders" in patch:
            folders = _strings(patch["source_folders"], "sourceFolders")
            patch["source_folders"] = [
                validate_tracker_path(app.workspace_root, path, folder=True).relative_to(app.workspace_root).as_posix()
                for path in folders
            ]
        config = store.save_tracker_config(root, patch)
        app.tracker_source_inventory.invalidate()
        invalidate_tracker_folder_cache()
        return {"config": {field: config[column] for column, field in _CONFIG_KEYS.items()}}
    if action == "items/merge":
        target_id = _string(body, "targetId")
        return {"ok": True, "item": store.merge_tracker_items(root, target_id, _strings(body.get("sourceIds"), "sourceIds"))}
    if item_route is not None:
        item_id = unquote(item_route[1])
        if item_route[2]:
            restore = _bool_option(body, "restore", default=False)
            hard = _bool_option(body, "hard", default=False)
            store.delete_tracker_item(root, item_id, restore=restore, hard=hard)
            return {"ok": True, "id": item_id}
        patch = {column: body[field] for field, column in _ITEM_FIELDS.items() if field in body}
        return {"ok": True, "item": store.update_tracker_item(root, item_id, patch)}
    if action == "sources/exclude":
        source_path = _string(body, "sourcePath")
        excluded = body.get("excluded")
        if not isinstance(excluded, bool):
            raise ValueError("excluded must be a boolean")
        set_tracker_source_excluded(app.workspace_root, store, source_path, excluded)
        app.tracker_source_inventory.invalidate()
        return {"ok": True, "sourcePath": source_path, "excluded": excluded}
    if action == "purge":
        source_path = _string(body, "sourcePath", optional=True)
        if source_path:
            source_path = validate_tracker_path(
                app.workspace_root, source_path, allow_missing=True,
            ).relative_to(app.workspace_root).as_posix()
        result = store.purge_tracker(
            root,
            source_path=source_path,
            date_from=_string(body, "dateFrom", optional=True),
            date_to=_string(body, "dateTo", optional=True),
            reset_all=_bool_option(body, "resetAll", default=False),
        )
        app.tracker_source_inventory.invalidate()
        return {"ok": True, **result}
    if action == "departments/refresh":
        result = refresh_tracker_departments(
            app.workspace_root, store, source_inventory=app.tracker_source_inventory,
        )
        return {"ok": True, **result}
    item_ids = _strings(body["itemIds"], "itemIds") if "itemIds" in body else None
    departments = _strings(body["departments"], "departments") if "departments" in body else None
    markdown = build_followup_draft(
        app.workspace_root,
        store,
        item_ids=item_ids,
        date_from=_string(body, "from", optional=True),
        date_to=_string(body, "to", optional=True),
        preset=_string(body, "preset", optional=True) or "all",
        departments=departments,
        status=_string(body, "status", optional=True),
        pinned_only=_bool_option(body, "pinnedOnly", default=False),
        include_deleted=_bool_option(body, "includeDeleted", default=False),
    )
    return {"markdown": markdown}


def handle_tracker_post(handler: Any, app: StudioServerApp, route: str) -> bool:
    if not route.startswith(_PREFIX):
        return False
    action = route.removeprefix(_PREFIX)
    item_route = _ITEM_ROUTE.fullmatch(action)
    if action not in _POST_ROUTES and item_route is None:
        return False
    if not _wiki_access(handler, app, post=True):
        return True
    body = handler._read_json_body()
    if body is None:
        return True
    if body.get("expectedRoot") is None:
        handler._send_json({"error": "expectedRoot is required"}, code=400)
        return True
    try:
        if action == "sync/stream":
            _stream_sync(handler, app, body)
        elif action == "sync/cancel":
            run_id = app.tracker_sync.cancel(_string(body, "runId", optional=True))
            if run_id is None:
                handler._send_json({"error": "Weekly Tracker sync is inactive"}, code=409)
            else:
                handler._send_json({"runId": run_id, "status": "cancelling"}, code=202)
        else:
            handler._send_json(_write_tracker(app, action, item_route, body))
    except KeyError as exc:
        handler._send_json({"error": str(exc)}, code=404)
    except (OSError, ValueError) as exc:
        handler._send_json({"error": str(exc)}, code=400)
    return True
