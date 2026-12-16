"""HTTP/SSE route handlers for Classic Outlook email browsing and export."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from studio.api.intake import _bool_option, _intake_segment, _refresh_after_intake
from studio.core.outlook_mail import export_messages_to_raw, target_subdir_for_folder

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


def handle_outlook_post(handler: Any, app: "StudioServerApp", route: str) -> bool:
    if route == "/api/v2/outlook/messages":
        body = handler._read_json_body()
        if body is None:
            return True
        folder = body.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            handler._send_json({"error": "folder is required"}, code=400)
            return True
        days = body.get("days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0 or days > 36500):
            handler._send_json({"error": "days must be a non-negative integer or null"}, code=400)
            return True
        limit = body.get("limit", 100)
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            handler._send_json({"error": "limit must be a positive integer or null"}, code=400)
            return True
        try:
            subfolders = _bool_option(body, "subfolders", default=False)
            subdir_override = body.get("targetSubdir", "")
            if not isinstance(subdir_override, str):
                raise ValueError("targetSubdir must be a string")
            dest_dir, rel_dir = _outlook_destination(app.workspace_root, folder, subdir_override)
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True
        try:
            with app._outlook_lock, app.create_outlook_service() as svc:
                previews = svc.list_message_previews(
                    folder,
                    since_days=days,
                    limit=limit,
                    include_subfolders=subfolders,
                    existing_dir=dest_dir,
                )
                fetch_errors = list(svc.fetch_errors)
        except FileNotFoundError as exc:
            handler._send_json({"error": str(exc)}, code=404)
            return True
        except RuntimeError as exc:
            handler._send_json({"error": str(exc)}, code=503)
            return True
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True
        handler._send_json(
            {
                "folder": folder,
                "outputRelDir": rel_dir,
                "messages": previews,
                "errors": fetch_errors,
            }
        )
        return True

    if route in {"/api/v2/outlook/export", "/api/v2/outlook/export/stream"}:
        stream_mode = route.endswith("/stream")
        body = handler._read_json_body()
        if body is None:
            return True
        if app.mode != "wiki":
            handler._send_json({"error": "Outlook export is disabled in read-only/project mode"}, code=403)
            return True
        folder = body.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            handler._send_json({"error": "folder is required"}, code=400)
            return True
        days = body.get("days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0 or days > 36500):
            handler._send_json({"error": "days must be a non-negative integer or null"}, code=400)
            return True
        limit = body.get("limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000):
            handler._send_json({"error": "limit must be between 1 and 2000"}, code=400)
            return True
        dedup_keys_raw = body.get("dedupKeys")
        dedup_keys: set[str] | None = None
        if dedup_keys_raw is not None:
            if not isinstance(dedup_keys_raw, list) or not all(isinstance(k, str) and k.strip() for k in dedup_keys_raw):
                handler._send_json({"error": "dedupKeys must be a list of strings"}, code=400)
                return True
            dedup_keys = {k.strip() for k in dedup_keys_raw}
        min_img = body.get("minImageBytes", 1024)
        if isinstance(min_img, bool) or not isinstance(min_img, int) or not 0 <= min_img <= 5_000_000:
            handler._send_json({"error": "minImageBytes must be between 0 and 5000000"}, code=400)
            return True
        try:
            subfolders = _bool_option(body, "subfolders", default=False)
            save_images = _bool_option(body, "saveImages", default=True)
            enable_ocr = _bool_option(body, "enableOcr", default=False)
            subdir_override = body.get("targetSubdir", "")
            if not isinstance(subdir_override, str):
                raise ValueError("targetSubdir must be a string")
            dest_dir, rel_dir = _outlook_destination(app.workspace_root, folder, subdir_override)
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True

        expected_total = len(dedup_keys) if dedup_keys is not None else limit
        if stream_mode:
            handler._start_sse()
            handler._send_sse_event("start", {"total": expected_total, "outputRelDir": rel_dir})

        def _emit_progress(info: dict[str, Any]) -> None:
            if stream_mode:
                handler._send_sse_event("progress", {**info, "total": expected_total})

        try:
            with app._outlook_lock, app.create_outlook_service() as svc:
                stream = svc.iter_messages(
                    folder,
                    since_days=days,
                    limit=limit,
                    include_subfolders=subfolders,
                    save_images=save_images,
                    dedup_keys=dedup_keys,
                )
                provider = app.active_ocr_provider() if enable_ocr else None
                # None preserves the standalone exporter's local OCR fallback.
                result = export_messages_to_raw(
                    stream,
                    dest_dir,
                    save_images=save_images,
                    min_image_bytes=min_img,
                    enable_ocr=enable_ocr,
                    ocr_fn=(lambda path: provider.ocr_image(path)[0]) if provider and provider.identity != "off" else None,
                    on_progress=_emit_progress if stream_mode else None,
                )
                fetch_errors = list(svc.fetch_errors)
        except FileNotFoundError as exc:
            if stream_mode:
                handler._send_sse_event("error", {"error": str(exc)})
            else:
                handler._send_json({"error": str(exc)}, code=404)
            return True
        except RuntimeError as exc:
            if stream_mode:
                handler._send_sse_event("error", {"error": str(exc)})
            else:
                handler._send_json({"error": str(exc)}, code=503)
            return True
        except (OSError, ValueError) as exc:
            if stream_mode:
                handler._send_sse_event("error", {"error": str(exc)})
            else:
                handler._send_json({"error": str(exc)}, code=400)
            return True

        payload = result.to_dict()
        if fetch_errors:
            payload["scanned"] += len(fetch_errors)
            payload["failed"] += len(fetch_errors)
            payload["errors"] = [*payload["errors"], *fetch_errors]
        resolved_root = app.workspace_root.resolve()
        exported_rel: list[str] = []
        for abs_file in payload.get("exportedFiles", []):
            try:
                exported_rel.append(Path(abs_file).resolve().relative_to(resolved_root).as_posix())
            except ValueError:
                pass
        exported_rel_by_key: dict[str, str] = {}
        for dkey, abs_file in (payload.get("exportedByKey") or {}).items():
            try:
                exported_rel_by_key[dkey] = Path(abs_file).resolve().relative_to(resolved_root).as_posix()
            except ValueError:
                pass
        payload["outputRelDir"] = rel_dir
        payload["exportedPaths"] = exported_rel
        payload["exportedByKey"] = exported_rel_by_key
        if payload["exported"] > 0:
            app.invalidate_raw_board_cache()
            if stream_mode:
                handler._send_sse_event("phase", {"phase": "indexing", "message": "검색 색인 갱신 중…"})
            _refresh_after_intake(app.workspace_root, payload)
        if stream_mode:
            handler._send_sse_event("done", payload)
            return True
        handler._send_json(payload, code=200)
        return True

    return False
