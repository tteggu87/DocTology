"""Localhost HTTP + SSE transport for DocTology Studio v2."""
from __future__ import annotations

from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

from studio.api.documents import (
    _RAW_MIME,
    _build_raw_source_board,
    _document_relations,
    _draft_previews,
    _list_workspace_files,
    _open_native_file,
    _original_file,
    _promote_conversation_to_raw,
    _read_document,
    _read_document_relations,
    _read_raw_meta_and_digest,
    _resolve_document_target,
    _workspace_document,
)
from studio.api.intake import (
    _ALLOWED_EXTS,
    _IGNORED_DIRS,
    _MAX_FILE_BYTES,
    _MAX_RAW_BYTES,
    _PICKER_UNAVAILABLE,
    _bool_option,
    _extraction_details,
    _import_folder,
    _open_directory,
    _pick_native_folder,
    _read_intake_file,
    _refresh_after_intake,
    _store_intake_file,
    _upload_batch,
    _upload_file,
)
from studio.api.routes_graphs import handle_graphs_get, handle_graphs_post
from studio.api.routes_outlook import _outlook_destination, handle_outlook_get, handle_outlook_post
from studio.api.routes_settings import (
    _llm_health,
    _requested_reasoning_effort,
    handle_settings_get,
    handle_settings_post,
)
from studio.api.routes_tracker import TrackerSyncControls, handle_tracker_get, handle_tracker_post
from studio.core import kordoc, local_ocr, vision_ocr
from studio.core.checkpoint import create_checkpointer
from studio.core.extra_index import refresh_extra
from studio.core.extractors import ALL_INTAKE_EXTS, OCRProvider, extract_to_markdown, use_ocr_identity
from studio.core.llm import LLMClient, OpenAICompatibleClient, discover_models, save_llm_config
from studio.core.onnx_config import rebuild_onnx_vectors
from studio.core.outlook_mail import OutlookMailService, outlook_availability
from studio.core.retrieval import UnifiedRetrieval
from studio.core.skills import SkillLoader
from studio.core.source_status import source_outcomes
from studio.core.store import StudioStore
from studio.core.tracker_risks import invalidate_tracker_alibis
from studio.core.weekly_tracker import TrackerSourceInventory, invalidate_tracker_folder_cache
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import IngestControls, WikiIngestGraph
from studio.graphs.lint_graph import WikiLintGraph
from studio.graphs.registry import GraphRegistry

_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/intro.css": ("intro.css", "text/css; charset=utf-8"),
    "/intro.js": ("intro.js", "application/javascript; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/chat.js": ("chat.js", "application/javascript; charset=utf-8"),
    "/ingest.js": ("ingest.js", "application/javascript; charset=utf-8"),
    "/outlook.js": ("outlook.js", "application/javascript; charset=utf-8"),
    "/tracker.js": ("tracker.js", "application/javascript; charset=utf-8"),
    "/intake.js": ("intake.js", "application/javascript; charset=utf-8"),
    "/reader.js": ("reader.js", "application/javascript; charset=utf-8"),
    "/layout_resize.js": ("layout_resize.js", "application/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "application/javascript; charset=utf-8"),
    "/graph.js": ("graph.js", "application/javascript; charset=utf-8"),
    "/loom.js": ("loom.js", "application/javascript; charset=utf-8"),
    "/lint_actions.js": ("lint_actions.js", "application/javascript; charset=utf-8"),
    "/pipeline_deck.js": ("pipeline_deck.js", "application/javascript; charset=utf-8"),
}
_DEFAULT_JSON_BODY_LIMIT = 5 * 1024 * 1024
_STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; frame-src 'self'; object-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)


class StudioServerApp:
    """In-process application container for Studio v2 HTTP/SSE endpoints."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        mode: str = "wiki",
        llm: LLMClient,
        llm_source: str = "runtime",
        search_profile: str | None = None,
        store: StudioStore | None = None,
        skills: SkillLoader | None = None,
        token: str | None = None,
        outlook_factory: Callable[[], OutlookMailService] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.mode = mode
        self.retrieval = UnifiedRetrieval(
            self.workspace_root,
            mode=mode,
            profile=search_profile,
            rerank=search_profile is None and os.getenv("STUDIO_RERANK") == "1",
        )
        self.llm = llm
        self._llm_lock = threading.Lock()
        self._llm_source = llm_source
        self.skills = skills or SkillLoader(self.workspace_root)
        self.store = store or StudioStore(
            None if mode == "project" else self.workspace_root / "state" / "studio.db",
            workspace_root=self.workspace_root,
            read_only_workspace=(mode == "project"),
        )
        self.store.recover_orphaned_resuming_chat_runs(workspace_root=str(self.workspace_root))
        self._tracker_store: StudioStore | None = None
        self._tracker_store_lock = threading.Lock()
        self.tracker_sync = TrackerSyncControls()
        self.tracker_source_inventory = TrackerSourceInventory()
        self.checkpointer = create_checkpointer(self.workspace_root, mode=self.mode)
        self.ingest_controls = IngestControls()
        self.token = token or secrets.token_urlsafe(24)
        self.registry = GraphRegistry.default(
            lambda: WikiChatGraph(
                self.retrieval, self.llm, skills=self.skills, store=self.store, checkpointer=self.checkpointer,
            ),
            ingest_factory=self.create_ingest_graph,
            lint_factory=lambda: WikiLintGraph(
                self.workspace_root,
                self.store,
                mode=self.mode,
            ),
        )
        self._conv_locks: dict[str, threading.Lock] = {}
        self._conv_locks_guard = threading.Lock()
        self._outlook_factory = outlook_factory
        self._outlook_lock = threading.Lock()
        self._outlook_cancel_lock = threading.Lock()
        self._outlook_export_cancel: threading.Event | None = None
        self._outlook_export_batch: str | None = None
        self._outlook_cancelled_batches: dict[str, None] = {}
        self._outlook_deferred_exports: dict[str | None, int] = {}
        self._outlook_ex_smtp_cache: dict[str, str] = {}
        self._outlook_ex_dept_cache: dict[str, str] = {}
        self._outlook_batch_indexes: dict[str, tuple[dict[Path, tuple[dict[str, str], dict[str, list[int]]]], set[str]]] = {}
        self._raw_board_cache_lock = threading.Lock()
        self._raw_board_cache: dict[str, tuple[Any, ...]] = {}

    def begin_outlook_export(self, batch_id: str | None = None) -> threading.Event:
        event = threading.Event()
        with self._outlook_cancel_lock:
            if batch_id in self._outlook_cancelled_batches:
                event.set()
            self._outlook_export_cancel = event
            self._outlook_export_batch = batch_id
        return event

    def _remember_outlook_cancellation(self, batch_id: str) -> None:
        self._outlook_cancelled_batches.pop(batch_id, None)
        self._outlook_cancelled_batches[batch_id] = None
        if len(self._outlook_cancelled_batches) > 1024:
            del self._outlook_cancelled_batches[next(iter(self._outlook_cancelled_batches))]

    def end_outlook_export(
        self,
        event: threading.Event,
        *,
        batch_id: str | None = None,
        exported: int = 0,
        skip_refresh: bool = False,
        failed: bool = False,
    ) -> tuple[bool, int]:
        with self._outlook_cancel_lock:
            cancelled = event.is_set()
            if cancelled and batch_id is not None:
                self._remember_outlook_cancellation(batch_id)
            if self._outlook_export_cancel is event:
                self._outlook_export_cancel = None
                self._outlook_export_batch = None
            if failed and batch_id is not None:
                self._outlook_batch_indexes.pop(batch_id, None)
            if skip_refresh and not cancelled:
                if exported:
                    self._outlook_deferred_exports[batch_id] = self._outlook_deferred_exports.get(batch_id, 0) + exported
                return cancelled, 0
            if batch_id is not None:
                self._outlook_batch_indexes.pop(batch_id, None)
            return cancelled, exported + self._outlook_deferred_exports.pop(batch_id, 0)

    def get_outlook_batch_indexes(
        self,
        batch_id: str | None,
        loader: Callable[[], tuple[dict[Path, tuple[dict[str, str], dict[str, list[int]]]], set[str]]],
    ) -> tuple[dict[Path, tuple[dict[str, str], dict[str, list[int]]]], set[str]]:
        if batch_id is None:
            return loader()
        with self._outlook_cancel_lock:
            cached = self._outlook_batch_indexes.get(batch_id)
        if cached is not None:
            return cached
        loaded = loader()
        with self._outlook_cancel_lock:
            existing = self._outlook_batch_indexes.get(batch_id)
            if existing is not None:
                return existing
            if len(self._outlook_batch_indexes) >= 32:
                del self._outlook_batch_indexes[next(iter(self._outlook_batch_indexes))]
            self._outlook_batch_indexes[batch_id] = loaded
        return loaded

    def cancel_outlook_export(self, batch_id: str | None = None) -> bool:
        with self._outlook_cancel_lock:
            if batch_id is not None:
                # A later chunk can already be queued for the Outlook lock.
                self._remember_outlook_cancellation(batch_id)
                self._outlook_batch_indexes.pop(batch_id, None)
            event = self._outlook_export_cancel
            if event is None or self._outlook_export_batch != batch_id:
                return False
            event.set()
            return True

    def has_deferred_outlook_refresh(self, batch_id: str | None = None) -> bool:
        with self._outlook_cancel_lock:
            return batch_id in self._outlook_deferred_exports

    def take_idle_outlook_refresh(self, batch_id: str | None = None) -> int:
        with self._outlook_cancel_lock:
            if self._outlook_export_cancel is not None and self._outlook_export_batch == batch_id:
                return 0
            if batch_id is not None:
                self._outlook_batch_indexes.pop(batch_id, None)
            return self._outlook_deferred_exports.pop(batch_id, 0)

    def invalidate_raw_board_cache(self) -> None:
        with self._raw_board_cache_lock:
            self._raw_board_cache.clear()
        self.tracker_source_inventory.invalidate()
        invalidate_tracker_folder_cache()
        if self._tracker_store is not None:
            invalidate_tracker_alibis(self._tracker_store)

    def create_outlook_service(self) -> OutlookMailService:
        if self._outlook_factory is not None:
            svc = self._outlook_factory()
            if isinstance(svc, OutlookMailService):
                if not svc._ex_smtp_cache:
                    svc._ex_smtp_cache = self._outlook_ex_smtp_cache
                if not svc._ex_dept_cache:
                    svc._ex_dept_cache = self._outlook_ex_dept_cache
            return svc
        return OutlookMailService(
            coinitialize=True,
            ex_smtp_cache=self._outlook_ex_smtp_cache,
            ex_dept_cache=self._outlook_ex_dept_cache,
        )

    def outlook_status(self) -> dict[str, Any]:
        info = outlook_availability()
        has_custom = self._outlook_factory is not None
        available = True if has_custom else bool(info["available"])
        reason = "Outlook 연동 준비됨" if has_custom else info["reason"]
        if self.mode != "wiki":
            reason = "읽기 전용(project) 모드에서는 이메일을 raw/에 저장할 수 없습니다."
        return {
            **info,
            "available": available,
            "reason": reason,
            "mode": self.mode,
            "canExport": self.mode == "wiki" and available,
        }

    def active_ocr_provider(self) -> OCRProvider:
        with self._llm_lock:
            mode = self.llm.ocr_mode if isinstance(self.llm, OpenAICompatibleClient) else "off"
            if mode == "llm":
                client = self.llm.resolve_ocr_client()
                model = self.llm.ocr_model or self.llm.default_model
                if not model:
                    return OCRProvider(
                        "unconfigured",
                        lambda _path: ("", ["NEEDS_OCR"]),
                        lambda _path, pages: (list(pages), ["NEEDS_OCR"]),
                    )
                root = self.workspace_root if self.mode == "wiki" else None
                return OCRProvider(
                    vision_ocr.vision_ocr_identity(client.base_url, model),
                    partial(vision_ocr.vision_ocr_image, client=client, model=model, workspace_root=root),
                    partial(vision_ocr.vision_ocr_pdf_pages, client=client, model=model, workspace_root=root),
                )
        if mode == "tesseract":
            return OCRProvider(local_ocr.ocr_identity(enabled=True), partial(local_ocr.ocr_image, enabled=True),
                               partial(local_ocr.ocr_pdf_pages, enabled=True))
        return OCRProvider(local_ocr.ocr_identity(), local_ocr.ocr_image, local_ocr.ocr_pdf_pages)

    def llm_config(self) -> dict[str, Any]:
        with self._llm_lock:
            if isinstance(self.llm, OpenAICompatibleClient):
                return {**self.llm.public_config(), "source": self._llm_source}
            return {**_llm_health(self.llm), "apiKeyPreview": "", "source": "stub"}

    def _resolve_llm_settings(self, body: dict[str, Any]) -> OpenAICompatibleClient:
        """Build a validated candidate under _llm_lock, without mutating the live client."""
        config = self.llm.private_config() if isinstance(self.llm, OpenAICompatibleClient) else {}
        previous_endpoint = config.get("ocrBaseUrl") or config.get("baseUrl")
        if any(field in body and body[field] != config.get(field) for field in ("baseUrl", "defaultModel")):
            if config.pop("reasoningFormat", None) or ":" in config.get("defaultReasoningEffort", ""):
                config.pop("defaultReasoningEffort", None)
        for field in ("baseUrl", "apiKey", "defaultModel", "defaultReasoningEffort", "reasoningFormat",
                      "ocrBaseUrl", "ocrApiKey", "ocrModel", "ocrMode"):
            if field in body:
                if not isinstance(body[field], str):
                    raise ValueError(f"{field} must be a string")
                if field not in ("apiKey", "ocrApiKey") or body[field]:
                    config[field] = body[field]
        for field in ("clearApiKey", "clearOcrApiKey", "ocrReuseMainKey", "persist"):
            if field in body and not isinstance(body[field], bool):
                raise ValueError(f"{field} must be a boolean")
        endpoint = config.get("ocrBaseUrl", "").strip() or config.get("baseUrl", "").strip()
        if endpoint.rstrip("/") != previous_endpoint:
            # A saved OCR key or reuse consent only applies to that destination.
            config.pop("ocrReuseMainKey", None)
            if not body.get("ocrApiKey"):
                config.pop("ocrApiKey", None)
        return OpenAICompatibleClient(
            config.get("baseUrl", ""),
            ocr_mode=config.get("ocrMode", "off"),
            ocr_base_url=config.get("ocrBaseUrl", ""),
            ocr_api_key="" if body.get("clearOcrApiKey") else config.get("ocrApiKey", ""),
            ocr_model=config.get("ocrModel", ""),
            ocr_reuse_main_key=body.get("ocrReuseMainKey", config.get("ocrReuseMainKey") == "1"),
            default_model=config.get("defaultModel", ""),
            api_key="" if body.get("clearApiKey") else config.get("apiKey", ""),
            reasoning_format=config.get("reasoningFormat", "auto"),
            default_reasoning_effort=config.get("defaultReasoningEffort", ""),
        )

    def configure_llm(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._llm_lock:
            candidate = self._resolve_llm_settings(body)
            config = candidate.private_config()
            persist = body.get("persist", self.mode == "wiki")
            if persist and self.mode != "wiki":
                raise PermissionError("Project mode only supports session-only LLM settings")
            if persist:
                save_llm_config(self.workspace_root, config)
            if isinstance(self.llm, OpenAICompatibleClient):
                self.llm.configure(
                    base_url=config["baseUrl"],
                    api_key=config["apiKey"],
                    clear_api_key=not config["apiKey"],
                    ocr_mode=candidate.ocr_mode,
                    ocr_base_url=candidate.ocr_base_url,
                    ocr_api_key=config.get("ocrApiKey", ""),
                    ocr_model=candidate.ocr_model,
                    ocr_reuse_main_key=candidate.ocr_reuse_main_key,
                    default_model=config["defaultModel"],
                    reasoning_format=config.get("reasoningFormat", "auto"),
                    default_reasoning_effort=config["defaultReasoningEffort"],
                )
            else:
                self.llm = candidate
            self._llm_source = "saved" if persist else "runtime"
            return {**candidate.public_config(), "source": self._llm_source}

    def model_catalog(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._llm_lock:
            candidate = self._resolve_llm_settings(body)
            main_url = getattr(self.llm, "base_url", "")
        target = body.get("target", "main")
        if target not in ("main", "ocr"):
            raise ValueError("Invalid model catalog target")
        client = candidate.resolve_ocr_client() if target == "ocr" else candidate
        config = client.private_config()
        # A discovery-only draft can change both URLs together. Do not send the
        # saved main key to that new address without explicit consent.
        if (target == "ocr" and client.base_url != main_url and not candidate.ocr_reuse_main_key
                and not body.get("apiKey") and not candidate.private_config().get("ocrApiKey")):
            config["apiKey"] = ""
        models = discover_models(config["baseUrl"], api_key=config["apiKey"])
        public = candidate.public_config()
        return {"ok": True, "baseUrl": public["ocrEffectiveBaseUrl" if target == "ocr" else "baseUrl"],
                "models": candidate.redact_catalog(models)}

    def create_ingest_graph(self, *, stream_units: bool = False) -> WikiIngestGraph:
        # stream_units is retained for callers of the earlier HTTP-specific graph factory.
        return WikiIngestGraph(
            self.workspace_root,
            self.llm,
            self.store,
            mode=self.mode,
            skills=self.skills,
            checkpointer=self.checkpointer,
            controls=self.ingest_controls,
        )

    def conversation_lock(self, conversation_id: str) -> threading.Lock:
        with self._conv_locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[conversation_id] = lock
            return lock

    @property
    def tracker_store(self) -> StudioStore:
        if self.mode != "wiki" or self.store.read_only_workspace:
            raise PermissionError("Weekly Tracker requires wiki mode")
        with self._tracker_store_lock:
            if self._tracker_store is None:
                state_dir = self.workspace_root / "state"
                database = state_dir / "studio_v2.sqlite"
                if (
                    state_dir.is_symlink()
                    or getattr(state_dir, "is_junction", lambda: False)()
                    or (os.name == "nt" and state_dir.exists() and state_dir.resolve() != state_dir.absolute())
                ):
                    raise PermissionError("Linked tracker state directories are forbidden")
                for suffix in ("", "-journal", "-wal", "-shm"):
                    path = database.with_name(database.name + suffix)
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise PermissionError("Tracker ledger must use regular, unlinked state files")
                self._tracker_store = StudioStore(
                    database,
                    workspace_root=self.workspace_root,
                )
            return self._tracker_store

    def close(self) -> None:
        self.tracker_sync.cancel()
        with self._tracker_store_lock:
            if self._tracker_store is not None:
                self._tracker_store.close()
        if hasattr(self.checkpointer, "close"):
            try:
                self.checkpointer.close()
            except Exception:
                pass
        self.store.close()


def _make_handler(app: StudioServerApp):
    # The route table belongs to this process. Keep its small, allowlisted
    # browser assets from the same launch even if a checkout is updated in place.
    # Workspace documents and settings are always read separately.
    web_root = _WEB_DIR.resolve()
    assets = {}
    for filename, _ in set(_STATIC_ASSETS.values()):
        try:
            asset = (web_root / filename).resolve()
            if asset.is_relative_to(web_root) and asset.is_file():
                assets[filename] = asset.read_bytes()
        except (OSError, RuntimeError):
            # A missing optional module must not prevent the server from starting.
            continue

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_one_request(self) -> None:
            with use_ocr_identity(lambda: app.active_ocr_provider().identity):
                super().handle_one_request()

        def log_message(self, *_args: Any) -> None:
            pass

        def _trusted_host(self) -> bool:
            port = self.server.server_port
            return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _trusted_token_request(self) -> bool:
            if not self._trusted_host():
                return False
            origin = self.headers.get("Origin")
            if origin is not None:
                port = self.server.server_port
                if origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
                    return False
            supplied = self.headers.get("X-Studio-Token", "")
            return bool(supplied) and secrets.compare_digest(supplied.encode(), app.token.encode())

        def _send_json(self, payload: Any, *, code: int = 200) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="backslashreplace")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", _STRICT_CSP)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True

        def _send_static(self, filename: str, content_type: str) -> None:
            data = assets.get(filename)
            if data is None:
                return self._send_json({"error": "Static asset not found"}, code=404)
            try:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", _STRICT_CSP)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True

        def _send_raw(self, path: str, download: bool) -> None:
            try:
                absolute = _workspace_document(app.workspace_root, path)
                with _open_directory(app.workspace_root, Path(path).parent) as parent:
                    data = _read_intake_file(absolute if parent is None else Path(absolute.name), parent, _MAX_RAW_BYTES)
            except FileNotFoundError as exc:
                return self._send_json({"error": str(exc)}, code=404)
            except (OSError, ValueError) as exc:
                return self._send_json({"error": str(exc)}, code=400)
            kind = "attachment" if download else "inline"
            name = absolute.name
            fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
            self.send_response(200)
            self.send_header("Content-Type", _RAW_MIME.get(absolute.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Disposition", f"""{kind}; filename="{fallback}"; filename*=UTF-8''{quote(name)}""")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # Uploaded HTML must never run scripts or access the localhost Studio session.
            csp = "default-src 'none'; base-uri 'none'; frame-ancestors 'self'"
            if absolute.suffix.lower() != ".pdf":
                csp += "; sandbox"
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True

        def _start_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.close_connection = True

        def _send_sse_event(self, event_type: str, data: dict[str, Any]) -> bool:
            frame = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
            try:
                self.wfile.write(frame)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                self.close_connection = True
                return False

        def _read_json_body(
            self, *, limit: int = _DEFAULT_JSON_BODY_LIMIT, allow_empty: bool = False,
        ) -> dict[str, Any] | None:
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json({"error": "Invalid Content-Length"}, code=400)
                return None
            if size == 0 and allow_empty:
                return {}
            if not 0 < size <= limit:
                self.close_connection = True
                self._send_json({"error": "Request body size out of range"}, code=400)
                return None
            try:
                body = json.loads(self.rfile.read(size).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "Invalid JSON body"}, code=400)
                return None
            if not isinstance(body, dict):
                self._send_json({"error": "JSON object required"}, code=400)
                return None
            expected_root = body.get("expectedRoot")
            if expected_root is not None and str(expected_root) != str(app.workspace_root):
                self._send_json({"error": "Workspace root mismatch"}, code=409)
                return None
            return body

        def do_GET(self) -> None:
            if not self._trusted_host():
                return self._send_json({"error": "Untrusted Host header"}, code=403)
            parsed_url = urlparse(self.path)
            route = parsed_url.path
            if route.startswith("/api/v2/tracker/") and not self._trusted_token_request():
                return self._send_json({"error": "Forbidden"}, code=403)
            if route in _STATIC_ASSETS:
                fname, ctype = _STATIC_ASSETS[route]
                return self._send_static(fname, ctype)
            if route == "/api/v2/health":
                return self._send_json(
                    {
                        "status": "ok",
                        "mode": app.mode,
                        "workspaceRoot": str(app.workspace_root),
                        "tokenRequired": True,
                        "llm": _llm_health(app.llm),
                        "extraction": {"kordoc": kordoc.engine_identity(), "ocr": app.active_ocr_provider().identity},
                        "rerank": app.retrieval.rerank,
                    }
                )
            if route == "/api/v2/session":
                # Only in-memory data here. Optional OCR, PATH and model probes
                # must not delay the first interactive controls in the browser.
                return self._send_json(
                    {
                        "token": app.token,
                        "startup": {
                            "workspaceRoot": str(app.workspace_root),
                            "mode": app.mode,
                            "graphs": app.registry.list_specs(mode=app.mode),
                        },
                    }
                )
            if route == "/api/v2/graphs":
                return self._send_json({"graphs": app.registry.list_specs(mode=app.mode)})
            if route == "/api/v2/retrieval/status":
                return self._send_json(app.retrieval.get_retrieval_status())
            if route == "/api/v2/graph":
                return self._send_json(app.retrieval.build_knowledge_graph())
            if handle_settings_get(self, app, route):
                return
            if handle_outlook_get(self, app, route):
                return
            if handle_tracker_get(self, app, route, parsed_url.query):
                return
            if route == "/api/v2/files":
                qs = parse_qs(parsed_url.query, keep_blank_values=True)
                try:
                    page = _list_workspace_files(
                        app.workspace_root,
                        mode=app.mode,
                        offset=int(qs.get("offset", ["0"])[0]),
                        limit=int(qs.get("limit", ["500"])[0]),
                        query=qs.get("q", [""])[0],
                    )
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(page)
            if route in {"/api/v2/files/read", "/api/v2/files/raw", "/api/v2/files/relations"}:
                qs = parse_qs(parsed_url.query)
                rel_path = (qs.get("path") or [""])[0].strip()
                if not rel_path:
                    return self._send_json({"error": "path query parameter is required"}, code=400)
                if route.endswith("/raw"):
                    return self._send_raw(rel_path, qs.get("download") == ["1"])
                if route.endswith("/relations"):
                    try:
                        return self._send_json(_read_document_relations(app, rel_path))
                    except FileNotFoundError as exc:
                        return self._send_json({"error": str(exc)}, code=404)
                    except (ValueError, OSError) as exc:
                        return self._send_json({"error": str(exc)}, code=400)
                try:
                    value = qs.get("focusOffset", ["0"])[0]
                    if not re.fullmatch(r"[0-9]{1,7}", value) or int(value) > _MAX_FILE_BYTES:
                        raise ValueError("Invalid focusOffset")
                    include_relations = qs.get("relations", ["1"])[0] != "0"
                    document = _read_document(
                        app,
                        rel_path,
                        focus_offset=int(value),
                        include_relations=include_relations,
                    )
                except FileNotFoundError as exc:
                    return self._send_json({"error": str(exc)}, code=404)
                except (ValueError, OSError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(document)
            if handle_graphs_get(self, app, route, parsed_url.query):
                return
            return self._send_json({"error": "Not found"}, code=404)

        def do_POST(self) -> None:
            if not self._trusted_token_request():
                return self._send_json({"error": "Forbidden"}, code=403)
            route = urlparse(self.path).path
            if handle_settings_post(self, app, route):
                return
            if route == "/api/v2/files/open-native":
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    path = body.get("path")
                    absolute = _workspace_document(app.workspace_root, path)
                    if absolute.suffix.lower() not in ALL_INTAKE_EXTS:
                        raise ValueError("Native open requires a supported document")
                    _open_native_file(absolute)
                except FileNotFoundError as exc:
                    return self._send_json({"error": str(exc)}, code=404)
                except (ValueError, OSError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json({"opened": True, "path": path})
            if route == "/api/v2/folders/pick":
                if self._read_json_body(allow_empty=True) is None:
                    return
                try:
                    selected = _pick_native_folder()
                except NotImplementedError:
                    return self._send_json({"error": _PICKER_UNAVAILABLE}, code=501)
                return self._send_json({"cancelled": not selected, "path": selected})
            if route in {"/api/v2/files/upload", "/api/v2/files/upload-batch", "/api/v2/files/import-folder"}:
                if app.mode != "wiki":
                    self.close_connection = True
                    return self._send_json({"error": "Upload is disabled in read-only/project mode"}, code=403)
                limit = {"/api/v2/files/upload": 2_100_000, "/api/v2/files/upload-batch": 40_000_000}.get(
                    route, _DEFAULT_JSON_BODY_LIMIT
                )
                body = self._read_json_body(limit=limit)
                if body is None:
                    return
                try:
                    if route.endswith(("/upload-batch", "/import-folder")):
                        batch = route.endswith("/upload-batch")
                        result = (_upload_batch if batch else _import_folder)(
                            app.workspace_root, body, ocr_provider=app.active_ocr_provider(),
                        )
                        if result["uploaded" if batch else "imported"]:
                            app.invalidate_raw_board_cache()
                            _refresh_after_intake(app.workspace_root, result)
                        return self._send_json(result)
                    dedupe = _bool_option(body, "dedupeByHash", default=False)
                    result = _upload_file(app.workspace_root, body, dedupe, ocr_provider=app.active_ocr_provider())
                    if not result.get("skipped"):
                        app.invalidate_raw_board_cache()
                        _refresh_after_intake(app.workspace_root, result)
                except (OSError, ValueError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(result, code=200 if result.get("skipped") else 201)
            if handle_outlook_post(self, app, route):
                return
            if handle_tracker_post(self, app, route):
                return
            if handle_graphs_post(self, app, route):
                return
            return self._send_json({"error": "Not found"}, code=404)

    return Handler


def create_server(app: StudioServerApp, *, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(app))
    server.daemon_threads = True
    return server


__all__ = [
    "StudioServerApp",
    "create_server",
    "_ALLOWED_EXTS",
    "_DEFAULT_JSON_BODY_LIMIT",
    "_IGNORED_DIRS",
    "_MAX_FILE_BYTES",
    "_MAX_RAW_BYTES",
    "_PICKER_UNAVAILABLE",
    "_RAW_MIME",
    "_STATIC_ASSETS",
    "_WEB_DIR",
    "_build_raw_source_board",
    "_document_relations",
    "_draft_previews",
    "_extraction_details",
    "_import_folder",
    "_list_workspace_files",
    "_llm_health",
    "_open_native_file",
    "_original_file",
    "_outlook_destination",
    "_pick_native_folder",
    "_promote_conversation_to_raw",
    "_read_document",
    "_read_document_relations",
    "_read_raw_meta_and_digest",
    "_refresh_after_intake",
    "_requested_reasoning_effort",
    "_resolve_document_target",
    "_store_intake_file",
    "_upload_batch",
    "_upload_file",
    "_workspace_document",
    "extract_to_markdown",
    "rebuild_onnx_vectors",
    "refresh_extra",
    "source_outcomes",
]
