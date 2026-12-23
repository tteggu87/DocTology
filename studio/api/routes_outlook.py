"""HTTP/SSE route handlers for Classic Outlook email browsing and export."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime, time as dt_time, timezone
from itertools import chain
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Iterable, Iterator

from studio.api.intake import _bool_option, _intake_segment, _refresh_after_intake
from studio.core.extractors import CONVERTIBLE_SOURCE_EXTS, extract_to_markdown
from studio.core.outlook_mail import (
    EmailMessage,
    ExportResult,
    OutlookMailService,
    _check_output_dir,
    _check_output_path,
    _dedup_key_for,
    dedupe_folder_paths,
    export_messages_to_raw,
    load_destination_index,
    load_destination_index_with_stamps,
    load_workspace_outlook_index,
    load_workspace_outlook_indexes,
    target_subdir_for_folder,
)
from studio.core.retrieval import WikiBootstrapBinding

if TYPE_CHECKING:
    from studio.api.server import StudioServerApp


def _outlook_destination(root: Path, folder_path: str, subdir_override: str = "") -> tuple[Path, str]:
    """Resolve and validate raw/outlook/<subdir> inside workspace_root without symlinks."""
    resolved_root = root.resolve()
    raw_dir = resolved_root / "raw"
    outlook_dir = raw_dir / "outlook"
    if subdir_override.strip():
        subdir = _intake_segment(subdir_override.strip())
    else:
        subdir = target_subdir_for_folder(folder_path)
    target_dir = outlook_dir / subdir
    for candidate in (raw_dir, outlook_dir, target_dir):
        if candidate.is_symlink():
            raise ValueError(f"Symlinked destination path is forbidden: {candidate.name}")
    resolved_target = target_dir.resolve()
    resolved_raw = raw_dir.resolve()
    if resolved_target != resolved_raw and not resolved_target.is_relative_to(resolved_raw):
        raise ValueError("Destination escapes raw/ directory")
    return target_dir, f"raw/outlook/{subdir}"


def handle_outlook_get(handler: Any, app: "StudioServerApp", route: str) -> bool:
    if route == "/api/v2/outlook/status":
        handler._send_json(app.outlook_status())
        return True
    if route == "/api/v2/outlook/folders":
        try:
            with app._outlook_lock, app.create_outlook_service() as svc:
                folders = [f.to_dict() for f in svc.list_folders()]
        except RuntimeError as exc:
            handler._send_json({"error": str(exc)}, code=503)
        except Exception as exc:
            handler._send_json({"error": f"Outlook 폴더 조회 실패: {exc}"}, code=500)
        else:
            handler._send_json({"folders": folders})
        return True
    return False


def _folder_paths(body: dict, *, required: bool = True) -> list[str]:
    if "folders" in body:
        folders = body["folders"]
        if not isinstance(folders, list) or not folders or not all(
            isinstance(folder, str) and folder.strip() for folder in folders
        ):
            raise ValueError("folders must be a non-empty list of strings")
        return dedupe_folder_paths(folders)
    folder = body.get("folder")
    if folder is None and not required:
        return []
    if not isinstance(folder, str) or not folder.strip():
        raise ValueError("folder is required")
    return dedupe_folder_paths([folder])


def _item_refs(body: dict) -> list[dict[str, str]] | None:
    if "items" not in body:
        return None
    items = body["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 2000:
        raise ValueError("items must be a list of 1 to 2000 Outlook item references")
    refs = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each Outlook item must be an object")
        entry_id, store_id, path = (item.get(key) for key in ("entryId", "storeId", "folderPath"))
        if not isinstance(store_id, str) or not all(
            isinstance(value, str) and value.strip() for value in (entry_id, path)
        ):
            raise ValueError("items require non-empty entryId and folderPath, and a string storeId")
        if "dedupKey" in item and (not isinstance(item["dedupKey"], str) or not item["dedupKey"].strip()):
            raise ValueError("dedupKey must be a non-empty string")
        refs.append({"entryId": entry_id.strip(), "storeId": store_id.strip(),
                     "folderPath": dedupe_folder_paths([path])[0]})
    return refs


def _target_override(body: dict, folders: list[str]) -> str:
    override = body.get("targetSubdir", "")
    if not isinstance(override, str):
        raise ValueError("targetSubdir must be a string")
    if override.strip() and (len(folders) > 1 or isinstance(body.get("folders"), list) and len(body["folders"]) > 1):
        raise ValueError("targetSubdir is only supported for a single folder")
    return override.strip()


def _parse_iso_day(value: Any, field: str) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a YYYY-MM-DD string or null")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must use YYYY-MM-DD format") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _query_options(body: dict, *, export: bool = False) -> dict[str, Any]:
    days = body.get("days")
    if days is not None and (type(days) is not int or not 0 <= days <= 36500):
        raise ValueError("days must be a non-negative integer or null")
    since_day = _parse_iso_day(body.get("since"), "since")
    until_day = _parse_iso_day(body.get("until"), "until")
    if days is not None and (since_day is not None or until_day is not None):
        raise ValueError("Specify either days or since/until, not both")
    if since_day is not None and until_day is not None and since_day > until_day:
        raise ValueError("since must be on or before until")
    limit = body.get("limit", None if export else 100)
    if limit is not None:
        if export and (type(limit) is not int or not 1 <= limit <= 2000):
            raise ValueError("limit must be between 1 and 2000")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer or null")
    since_dt = datetime.combine(since_day, dt_time.min, tzinfo=timezone.utc) if since_day else None
    until_dt = datetime.combine(until_day, dt_time.max, tzinfo=timezone.utc) if until_day else None
    return {
        "since_days": days,
        "since": since_dt,
        "until": until_dt,
        "limit": limit,
        "include_subfolders": _bool_option(body, "subfolders", default=False),
    }


def _preview_messages(body: dict, app: "StudioServerApp") -> dict[str, Any]:
    folders = _folder_paths(body)
    query = _query_options(body)
    override = _target_override(body, folders)
    folders = dedupe_folder_paths(folders, include_subfolders=query["include_subfolders"])
    per_folder = "folders" in body and not override
    destinations = {path: _outlook_destination(app.workspace_root, path, override) for path in folders}

    def resolve(path: str) -> tuple[Path, str]:
        if path not in destinations:
            destinations[path] = _outlook_destination(app.workspace_root, path)
        return destinations[path]

    workspace_index = load_workspace_outlook_index(app.workspace_root / "raw" / "outlook")
    ws_kwargs = {"workspace_existing": workspace_index} if workspace_index else {}

    with app._outlook_lock, app.create_outlook_service() as svc:
        first_dir, first_rel = destinations[folders[0]]
        multi_preview = getattr(svc, "list_multi_folder_previews", None)
        if len(folders) > 1 and not callable(multi_preview):
            raise RuntimeError("Outlook service does not support multi-folder previews")
        if callable(multi_preview) and (len(folders) > 1 or per_folder and query["include_subfolders"]):
            previews = multi_preview(folders, **query, existing_dir_resolver=resolve, **ws_kwargs)
        else:
            previews = svc.list_message_previews(folders[0], **query, existing_dir=first_dir, **ws_kwargs)
            for preview in previews:
                if not preview.get("outputRelDir"):
                    preview["outputRelDir"] = first_rel
        return {
            "folder": folders[0],
            "folders": folders,
            "outputRelDir": first_rel if len(folders) == 1 else "raw/outlook",
            "outputRelDirs": {path: rel for path, (_, rel) in destinations.items()},
            "messages": previews,
            "errors": list(svc.fetch_errors),
            "timings": getattr(svc, "last_preview_meta", {}),
        }


def _ref_keys(ref: dict[str, str]) -> tuple[str, str]:
    return _dedup_key_for(ref["storeId"], ref["entryId"]), f'legacy:{ref["entryId"]}'


def _outlook_batch_id(body: dict) -> str | None:
    if "batchId" not in body:
        return None
    batch_id = body["batchId"]
    if not isinstance(batch_id, str) or not 1 <= len(batch_id) <= 128 or not batch_id.isprintable() or not batch_id.strip():
        raise ValueError("batchId must be a non-empty string of up to 128 characters")
    return batch_id


def _refresh_outlook_index(root: Path, result: dict, refresh_count: int) -> None:
    if refresh_count > 50:
        _refresh_after_intake(root, result, async_vector=True)
    elif refresh_count:
        _refresh_after_intake(root, result)
    else:
        # A retry can skip every file committed before an interrupted batch.
        raw_refresh = WikiBootstrapBinding.refresh_raw_fts_index(root)
        if raw_refresh["status"] != "skipped":
            result["rawIndexRefresh"] = raw_refresh


def _export_batches(
    handler: Any, app: "StudioServerApp", body: dict, *, stream_mode: bool,
) -> None:
    refs = _item_refs(body)
    folders = _folder_paths(body, required=refs is None)
    query = _query_options(body, export=True)
    override = _target_override(body, folders or dedupe_folder_paths(ref["folderPath"] for ref in refs or ()))
    if override and refs and len({ref["folderPath"].casefold() for ref in refs}) > 1:
        raise ValueError("targetSubdir is only supported for a single folder")

    dedup_keys = body.get("dedupKeys")
    if dedup_keys is not None:
        if not isinstance(dedup_keys, list) or not all(isinstance(k, str) and k.strip() for k in dedup_keys):
            raise ValueError("dedupKeys must be a list of strings")
        dedup_keys = {key.strip() for key in dedup_keys}
    min_img = body.get("minImageBytes", 1024)
    if type(min_img) is not int or not 0 <= min_img <= 5_000_000:
        raise ValueError("minImageBytes must be between 0 and 5000000")
    save_images = _bool_option(body, "saveImages", default=True)
    save_attachments = _bool_option(body, "saveAttachments", default=False)
    extract_attachments = _bool_option(body, "extractAttachments", default=save_attachments)
    enable_ocr = _bool_option(body, "enableOcr", default=False)
    skip_refresh = _bool_option(body, "skipRefresh", default=False)
    batch_id = _outlook_batch_id(body)
    per_folder = "folders" in body and not override
    folders = dedupe_folder_paths(folders, include_subfolders=query["include_subfolders"])
    root = app.workspace_root
    requested_paths = dedupe_folder_paths(ref["folderPath"] for ref in refs) if refs else folders
    destinations = {path: _outlook_destination(root, path, override) for path in requested_paths}
    rel_dir = next(iter(destinations.values()))[1] if len(destinations) == 1 else "raw/outlook"

    # A selected reference is authoritative. Date and limit control folder scans.
    expected_total = len(refs) if refs is not None else len(dedup_keys) if dedup_keys is not None else query["limit"]
    if not refs and dedup_keys is None and (per_folder and query["include_subfolders"] or len(folders) > 1):
        expected_total = None

    provider = app.active_ocr_provider() if (enable_ocr or (save_attachments and extract_attachments)) else None
    active_ocr_provider = provider if (provider and provider.identity != "off" and enable_ocr) else None
    ocr_fn = (lambda path: active_ocr_provider.ocr_image(path)[0]) if active_ocr_provider else None

    def _extract_attachment(file_path: Path, original_rel_path: str) -> str:
        ext = Path(original_rel_path).suffix.lower()
        if ext not in CONVERTIBLE_SOURCE_EXTS:
            return ""
        return extract_to_markdown(file_path, original_rel_path, ocr_provider=active_ocr_provider)["markdown"]

    totals = ExportResult(output_dir=(root / rel_dir).resolve().as_posix()).to_dict()
    count_fields = ("exported", "skipped", "failed", "imagesSaved", "attachmentsSaved")
    index_errors = []
    cancel_event = app.begin_outlook_export(batch_id)

    def emit_progress(info: dict) -> None:
        if stream_mode and not handler._send_sse_event("progress", {**info, "total": expected_total}):
            cancel_event.set()

    def fail(error: dict) -> None:
        totals["failed"] += 1
        totals["scanned"] += 1
        totals["errors"].append(error)
        emit_progress({
            **{field: totals[field] for field in count_fields},
            "processed": totals["scanned"], "status": "failed", "subject": error.get("subject", ""),
        })

    error = None
    try:
        if stream_mode:
            handler._start_sse()
            if not handler._send_sse_event("start", {"total": expected_total, "outputRelDir": rel_dir}):
                cancel_event.set()
        with (nullcontext() if cancel_event.is_set() else app.create_outlook_service()) as svc:
            grouped: dict[Path, list[tuple[str, dict | None]]] = {}
            if svc is not None and refs is not None:
                canonical_paths = {path.casefold(): path for path in destinations}
                for ref in refs:
                    path = canonical_paths[ref["folderPath"].casefold()]
                    grouped.setdefault(destinations[path][0], []).append((path, ref))
            elif svc is not None:
                for path in folders:
                    paths = [path]
                    if per_folder and query["include_subfolders"] and callable(getattr(svc, "iter_folder_paths", None)):
                        paths = list(svc.iter_folder_paths(path))
                    for actual in paths:
                        if actual not in destinations:
                            destinations[actual] = _outlook_destination(root, actual)
                        grouped.setdefault(destinations[actual][0], []).append((actual, None))

            parent_index_cache: dict[Path, set[str]] = {}
            by_dir_indexes: dict[Path, tuple[dict[str, str], dict[str, list[int]]]] = {}
            workspace_skip_keys: set[str] = set()
            if grouped:
                def _load_batch_indexes() -> tuple[dict[Path, tuple[dict[str, str], dict[str, list[int]]]], set[str]]:
                    loaded_by_dir, merged = load_workspace_outlook_indexes(root / "raw" / "outlook")
                    return loaded_by_dir, set(merged)

                by_dir_indexes, workspace_skip_keys = app.get_outlook_batch_indexes(batch_id, _load_batch_indexes)

            def legacy_parent_keys(paths_in_group: Iterable[str], dest_dir: Path) -> set[str]:
                if override:
                    return set()
                keys: set[str] = set()
                seen_dirs: set[Path] = {dest_dir.resolve()}
                for folder_path in paths_in_group:
                    parts = folder_path.split("/")
                    # Check ancestor folders within the same store (skip bare store root).
                    for depth in range(2, len(parts)):
                        ancestor = "/".join(parts[:depth])
                        try:
                            anc_dir, _ = _outlook_destination(root, ancestor)
                        except ValueError:
                            continue
                        resolved_anc = anc_dir.resolve()
                        if resolved_anc in seen_dirs:
                            continue
                        seen_dirs.add(resolved_anc)
                        if resolved_anc in by_dir_indexes:
                            keys.update(by_dir_indexes[resolved_anc][0])
                            continue
                        if not anc_dir.exists():
                            continue
                        if resolved_anc not in parent_index_cache:
                            try:
                                parent_index_cache[resolved_anc] = set(load_destination_index(anc_dir))
                            except (OSError, ValueError):
                                parent_index_cache[resolved_anc] = set()
                        keys.update(parent_index_cache[resolved_anc])
                return keys

            def export_group(dest_dir: Path, selections: list[tuple[str, dict | None]]) -> None:
                resolved_dest = dest_dir.resolve()
                cached_dest = by_dir_indexes.get(resolved_dest)
                if cached_dest is not None:
                    index, dest_stamps = cached_dest
                else:
                    index, dest_stamps = load_destination_index_with_stamps(dest_dir)
                    by_dir_indexes[resolved_dest] = (index, dest_stamps)
                skip_keys = (
                    set(index)
                    | workspace_skip_keys
                    | legacy_parent_keys((path for path, _ in selections), dest_dir)
                )
                options: dict[str, Any] = {
                    "save_images": save_images,
                    "min_image_bytes": min_img,
                    "save_attachments": save_attachments,
                    "skip_dedup_keys": skip_keys,
                    "cancel_check": cancel_event.is_set,
                }
                if save_images and isinstance(svc, OutlookMailService):
                    _check_output_dir(dest_dir)
                    assets_dir = dest_dir / "assets"
                    _check_output_path(assets_dir, directory=True)
                    options["asset_staging_dir"] = assets_dir
                if save_attachments and isinstance(svc, OutlookMailService):
                    _check_output_dir(dest_dir)
                    attachments_dir = dest_dir / "attachments"
                    _check_output_path(attachments_dir, directory=True)
                    options["attachment_staging_dir"] = attachments_dir
                pre_skipped = 0
                current = dict.fromkeys((*count_fields, "processed"), 0)
                fetch_errors: list[dict] = []
                progress_lock = threading.Lock()

                def progress(info: dict) -> None:
                    with progress_lock:
                        current.update(info)
                        emit_progress({
                            **info, **{field: totals[field] + info[field] for field in count_fields},
                            "processed": totals["scanned"] + info["processed"] + pre_skipped,
                            "skipped": totals["skipped"] + info["skipped"] + pre_skipped,
                        })

                def skip(_entry_id: str, _store_id: str) -> None:
                    nonlocal pre_skipped
                    with progress_lock:
                        pre_skipped += 1
                        snapshot = {**current, "status": "skipped", "subject": ""}
                        emit_progress({
                            **snapshot, **{field: totals[field] + snapshot[field] for field in count_fields},
                            "processed": totals["scanned"] + snapshot["processed"] + pre_skipped,
                            "skipped": totals["skipped"] + snapshot["skipped"] + pre_skipped,
                        })

                def messages() -> Iterator[EmailMessage]:
                    pending: dict[str, list[dict]] = {}
                    direct = getattr(svc, "iter_messages_by_refs", None)
                    if refs is not None:
                        for path, ref in selections:
                            if cancel_event.is_set():
                                return
                            if any(key in skip_keys for key in _ref_keys(ref)):
                                skip(ref["entryId"], ref["storeId"])
                            else:
                                pending.setdefault(path, []).append(ref)
                        if not pending:
                            return
                        if callable(direct):
                            handled: set[str] = set()

                            def direct_skip(entry_id: str, store_id: str) -> None:
                                handled.update((entry_id, _dedup_key_for(store_id, entry_id)))
                                skip(entry_id, store_id)

                            try:
                                for msg in direct(chain.from_iterable(pending.values()), **options, on_skip=direct_skip):
                                    handled.update((msg.entry_id, msg.dedup_key))
                                    yield msg
                            except NotImplementedError:
                                fetch_errors.extend(svc.fetch_errors)
                                remaining: dict[str, list[dict]] = {}
                                for path, group_refs in pending.items():
                                    unhandled = [
                                        ref for ref in group_refs
                                        if not ({ref["entryId"], _ref_keys(ref)[0]} & handled)
                                    ]
                                    if unhandled:
                                        remaining[path] = unhandled
                                pending = remaining
                                if not pending:
                                    return
                            else:
                                fetch_errors.extend(svc.fetch_errors)
                                return
                    for path in pending if refs is not None else (path for path, _ in selections):
                        if cancel_event.is_set():
                            return
                        scan_query = dict(query)
                        keys = dedup_keys
                        if refs is not None:
                            scan_query = {"include_subfolders": False}
                            keys = {_ref_keys(ref)[0] if ref["storeId"] else ref["entryId"] for ref in pending[path]}
                        elif per_folder and callable(getattr(svc, "iter_folder_paths", None)):
                            scan_query["include_subfolders"] = False
                        found: set[str] = set()

                        def scan_skip(entry_id: str, store_id: str) -> None:
                            found.update((entry_id, _dedup_key_for(store_id, entry_id)))
                            skip(entry_id, store_id)

                        try:
                            for msg in svc.iter_messages(path, **scan_query, **options, dedup_keys=keys, on_skip=scan_skip):
                                found.update((msg.entry_id, msg.dedup_key))
                                yield msg
                        except (OSError, RuntimeError, ValueError) as exc:
                            with progress_lock:
                                processed_so_far = current["processed"] + pre_skipped
                            if len(requested_paths) == 1 and not processed_so_far:
                                raise
                            fetch_errors.append({"folder": path, "error": str(exc)})
                            continue
                        fetch_errors.extend(svc.fetch_errors)
                        if refs is not None and not cancel_event.is_set():
                            errored = {err.get("entryId") for err in svc.fetch_errors}
                            for ref in pending[path]:
                                key = _ref_keys(ref)[0] if ref["storeId"] else ref["entryId"]
                                if key not in found and ref["entryId"] not in errored:
                                    fetch_errors.append({
                                        "entryId": ref["entryId"], "folder": path, "error": "Outlook item not found",
                                    })

                resolved_root = root.resolve()
                dest_rel = resolved_dest.relative_to(resolved_root).as_posix() if resolved_dest.is_relative_to(resolved_root) else ""
                result = export_messages_to_raw(
                    messages(), dest_dir, save_images=save_images, min_image_bytes=min_img,
                    save_attachments=save_attachments,
                    extract_attachments=extract_attachments,
                    attachment_extractor=_extract_attachment if (save_attachments and extract_attachments) else None,
                    dest_rel_dir=dest_rel,
                    enable_ocr=enable_ocr, ocr_fn=ocr_fn,
                    on_progress=progress, existing_index=index, existing_stamps=dest_stamps,
                    extra_skip_keys=workspace_skip_keys,
                    cancel_check=cancel_event.is_set,
                    workers=4,
                ).to_dict()
                for field in count_fields:
                    totals[field] += result[field]
                totals["scanned"] += result["scanned"] + pre_skipped
                totals["skipped"] += pre_skipped
                totals["errors"].extend(result["errors"])
                totals["exportedFiles"].extend(result["exportedFiles"])
                totals["exportedByKey"].update(result["exportedByKey"])
                if result["indexError"]:
                    index_errors.append(result["indexError"])
                for error in fetch_errors:
                    fail(error)

            for dest, selections in grouped.items():
                if cancel_event.is_set():
                    break
                try:
                    export_group(dest, selections)
                except (OSError, RuntimeError, ValueError) as exc:
                    if len(grouped) == 1:
                        raise
                    fail({"folder": selections[0][0], "error": str(exc)})
    except (OSError, RuntimeError, ValueError) as exc:
        error = str(exc)
        if not stream_mode:
            raise
    finally:
        totals["cancelled"], refresh_count = app.end_outlook_export(
            cancel_event, batch_id=batch_id, exported=totals["exported"],
            skip_refresh=skip_refresh, failed=error is not None,
        )
        if totals["exported"]:
            app.invalidate_raw_board_cache()
        if refresh_count or (batch_id is not None and not skip_refresh and not totals["cancelled"] and error is None):
            if stream_mode and error is None:
                handler._send_sse_event("phase", {"phase": "indexing", "message": "검색 색인 갱신 중…"})
            _refresh_outlook_index(root, totals, refresh_count)

    if error is not None:
        handler._send_sse_event("error", {"error": error})
        return

    resolved_root = root.resolve()
    def relative(path: str) -> str:
        resolved = Path(path).resolve()
        return resolved.relative_to(resolved_root).as_posix() if resolved.is_relative_to(resolved_root) else ""

    totals["outputRelDir"] = rel_dir
    totals["outputRelDirs"] = {path: rel for path, (_, rel) in destinations.items()}
    totals["exportedPaths"] = [rel for path in totals["exportedFiles"] if (rel := relative(path))]
    totals["exportedByKey"] = {
        key: rel for key, path in totals["exportedByKey"].items() if (rel := relative(path))
    }
    totals["indexError"] = "\n".join(index_errors)
    if stream_mode:
        delivered = handler._send_sse_event("done", totals)
        if not delivered and skip_refresh:
            # A disconnected client cannot send the final chunk.
            if batch_id is not None:
                app.cancel_outlook_export(batch_id)
            if deferred := app.take_idle_outlook_refresh(batch_id):
                _refresh_outlook_index(root, totals, deferred)
    else:
        handler._send_json(totals, code=200)


def handle_outlook_post(handler: Any, app: "StudioServerApp", route: str) -> bool:
    if route == "/api/v2/outlook/export/cancel":
        body = handler._read_json_body(allow_empty=True)
        if body is None:
            return True
        try:
            finalize_only = _bool_option(body, "finalizeOnly", default=False)
            batch_id = _outlook_batch_id(body)
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True
        cancelling = (not finalize_only or batch_id is not None) and app.cancel_outlook_export(batch_id)
        result = {"ok": True, "cancelling": cancelling}
        if not cancelling and app.has_deferred_outlook_refresh(batch_id):
            with app._outlook_lock:
                if refresh_count := app.take_idle_outlook_refresh(batch_id):
                    _refresh_outlook_index(app.workspace_root, result, refresh_count)
        handler._send_json(result, code=200)
        return True
    preview = route == "/api/v2/outlook/messages"
    if not preview and route not in {"/api/v2/outlook/export", "/api/v2/outlook/export/stream"}:
        return False
    body = handler._read_json_body()
    if body is None:
        return True
    if not preview and app.mode != "wiki":
        handler._send_json({"error": "Outlook export is disabled in read-only/project mode"}, code=403)
        return True
    try:
        if preview:
            handler._send_json(_preview_messages(body, app))
        else:
            with app._outlook_lock:
                _export_batches(handler, app, body, stream_mode=route.endswith("/stream"))
    except FileNotFoundError as exc:
        handler._send_json({"error": str(exc)}, code=404)
    except RuntimeError as exc:
        handler._send_json({"error": str(exc)}, code=503)
    except (OSError, ValueError) as exc:
        handler._send_json({"error": str(exc)}, code=400)
    return True
