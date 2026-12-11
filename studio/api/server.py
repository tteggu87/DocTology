"""Localhost HTTP + SSE transport for DocTology Studio v2."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import datetime as dt
import difflib
import hashlib
from itertools import chain, count, islice
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse
import uuid

from studio.core.checkpoint import create_checkpointer
from studio.core.gates import file_digest, validate_source_path
from studio.core.llm import CallableLLMClient, LLMClient, OpenAICompatibleClient, discover_models, save_llm_config
from studio.core.retrieval import UnifiedRetrieval
from studio.core.skills import SkillLoader
from studio.core.store import StudioStore
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import WikiIngestGraph, unit_drafted_event
from studio.graphs.lint_graph import WikiLintGraph
from studio.graphs.registry import GraphRegistry
from studio.graphs.state import GraphEvent, IngestState

_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/intro.css": ("intro.css", "text/css; charset=utf-8"),
    "/intro.js": ("intro.js", "application/javascript; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "application/javascript; charset=utf-8"),
    "/graph.js": ("graph.js", "application/javascript; charset=utf-8"),
    "/loom.js": ("loom.js", "application/javascript; charset=utf-8"),
}
_IGNORED_DIRS = frozenset({".git", "state", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"})
_ALLOWED_EXTS = frozenset({".md", ".markdown", ".txt", ".json", ".yaml", ".yml"})
_STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9가-힣_-]+")
_RESERVED_FILENAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                       *(f"LPT{i}" for i in range(1, 10))}


def _requested_reasoning_effort(body: dict[str, Any]) -> str | None:
    effort = body.get("reasoningEffort")
    return None if effort is None else str(effort)


def _llm_health(client: LLMClient) -> dict[str, Any]:
    provider, model, base_url, configured = "unconfigured", "", "", False
    effort, has_key = "", False
    if isinstance(client, OpenAICompatibleClient):
        config = client.public_config(health=True)
        provider, model = "openai-compatible", config["defaultModel"]
        base_url = config["baseUrl"]
        configured = config["configured"]
        effort, has_key = config["defaultReasoningEffort"], config["hasApiKey"]
    elif isinstance(client, CallableLLMClient):
        provider, model, configured = "callable", client._model, callable(client._handler)
    return {"provider": provider, "defaultModel": model, "baseUrl": base_url, "configured": configured,
            "defaultReasoningEffort": effort, "hasApiKey": has_key}


def _document_relations(app: "StudioServerApp", path: str) -> dict[str, list[dict[str, str]]]:
    graph = app.retrieval.build_knowledge_graph()
    titles = {node["id"]: node["title"] for node in graph["nodes"]}
    outgoing, incoming, raw = set(), set(), set()
    for edge in graph["edges"]:
        if edge["source"] == path:
            outgoing.add(edge["target"])
        if edge["target"] == path:
            incoming.add(edge["source"])
    raw.update(p for p in outgoing | incoming if p.startswith("raw/"))
    raw.update(app.store.ingest_sources_for_target(path))
    return {
        key: [{"path": p, "title": titles.get(p) or Path(p).stem} for p in sorted(paths)[:24]]
        for key, paths in (("outgoing", outgoing), ("incoming", incoming), ("rawSources", raw))
    }


def _relative_path(value: str) -> Path:
    if (
        not isinstance(value, str)
        or any(c in value for c in ("\\", ":", "\x00"))
        or any(p in {"", ".", ".."} for p in value.split("/"))
    ):
        raise ValueError("Unsafe relative path")
    return Path(value)


@contextmanager
def _open_directory(root: Path, relative: Path, *, create: bool = False):
    """Pin each directory component on systems with openat; reject linked directories."""
    with ExitStack() as stack:
        directory = root
        fd = None
        flags = 0
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            fd = os.open(directory, flags)
            stack.callback(os.close, fd)
        for part in relative.parts:
            directory = directory / part
            name = directory if fd is None else part
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            if fd is not None:
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            elif directory.is_symlink() or directory.resolve() != directory:
                raise ValueError("Symlinked directory is forbidden")
        yield fd


def _preview_content(root: Path, relative: Path) -> str:
    with _open_directory(root, relative.parent) as parent:
        path = root / relative
        if parent is None and (path.is_symlink() or path.resolve() != path):
            raise ValueError("Symlinked preview path")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path if parent is None else relative.name, flags, dir_fd=parent)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Preview requires a regular file")
            return handle.read(24_000)


def _draft_candidates(root: Path, run_dir: Path, state: dict[str, Any]):
    manifest = state.get("draft_manifest") or {}
    if isinstance(manifest, dict) and manifest:
        yield from manifest.items()
        return
    # Merged filenames are hashes. Recover their actual target from unit mappings.
    known = {}
    for mapping in state.get("unit_mappings", []):
        target = mapping.get("targetPath")
        if target:
            digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
            known[f"merged/{digest}.md"] = target
            known[str(mapping.get("draftPath", ""))] = target
    for directory, dirs, names in os.walk(run_dir):
        dirs.sort(key=lambda d: (d != "merged", d))
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() not in {".md", ".markdown"}:
                continue
            relative = path.relative_to(run_dir).as_posix()
            draft = path.relative_to(root).as_posix()
            target = known.get(relative) or known.get(draft)
            if not target:
                # Mirrored target layouts can also be previewed without a manifest.
                target = relative.removeprefix("drafts/").removeprefix("merged/")
                if re.fullmatch(r"(?:u\d+_[0-9a-f]+|[0-9a-f]{12})\.md", target):
                    continue
            yield target, draft


def _draft_previews(root: Path, run: dict[str, Any]) -> list[dict[str, Any]]:
    run_id = _relative_path(run["id"])
    if len(run_id.parts) != 1:
        raise ValueError("Invalid run id")
    run_dir = root / "state" / "studio_ingest" / run_id
    if run_dir.resolve() != run_dir:
        return []
    drafts = []
    seen = set()
    for target, draft in _draft_candidates(root, run_dir, run["state"]):
        try:
            live = _relative_path(target)
            if target in seen:
                continue
            staged = Path(draft)
            if staged.is_absolute() or staged.parts[:1] == ("state",):
                staged = (root / staged).relative_to(run_dir)
            staged = _relative_path(staged.as_posix())
            proposed = _preview_content(root, run_dir.relative_to(root) / staged)
            try:
                current = _preview_content(root, live)
                exists = True
            except FileNotFoundError:
                current, exists = "", False
        except (OSError, TypeError, ValueError):
            continue
        diff = difflib.unified_diff(
            current.splitlines(), proposed.splitlines(), fromfile=f"current/{target}",
            tofile=f"draft/{target}", lineterm="", n=3,
        )
        drafts.append({
            "targetPath": target,
            "exists": exists,
            "currentContent": current,
            "draftContent": proposed,
            "diffLines": list(islice(diff, 400)),
        })
        seen.add(target)
        if len(drafts) == 40:
            break
    return drafts


def _upload_markdown(root: Path, body: dict[str, Any]) -> dict[str, Any]:
    name = body.get("name")
    if not isinstance(name, str):
        raise ValueError("Markdown filename required")
    name = name.strip()
    filename = _relative_path(name)
    if (
        len(filename.parts) != 1
        or filename.suffix.lower() not in {".md", ".markdown"}
        or name.startswith(".")
        or re.search(r'[<>"|?*\x00-\x1f\x7f]', name)
        or name.split(".")[0].rstrip().upper() in _RESERVED_FILENAMES
    ):
        raise ValueError("Invalid Markdown filename")
    content = body.get("content")
    if not isinstance(content, str):
        raise ValueError("Markdown content must be a string")
    data = content.encode("utf-8")
    if len(data) > 2_000_000:
        raise ValueError("Markdown content exceeds 2,000,000 bytes")
    inbox = Path("raw/inbox")
    with _open_directory(root, inbox, create=True) as parent:
        base = root / inbox if parent is None else Path()
        temp = base / f".{uuid.uuid4().hex}.tmp"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            for number in count(1):
                candidate = name if number == 1 else f"{filename.stem}-{number}{filename.suffix}"
                try:
                    os.link(temp, base / candidate, src_dir_fd=parent, dst_dir_fd=parent)
                except FileExistsError:
                    continue
                break
        finally:
            os.unlink(temp, dir_fd=parent)
    return {
        "path": (inbox / candidate).as_posix(),
        "size": len(data),
        "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
    }


def _build_raw_source_board(app: "StudioServerApp") -> dict[str, Any]:
    """Scan raw/ sources and correlate live SHA-256 with stored wiki_ingest runs."""
    if app.mode != "wiki":
        return {
            "sources": [],
            "summary": {"total": 0, "certified": 0, "needsAttention": 0, "progressPct": 0},
        }
    raw_dir = app.workspace_root / "raw"
    if not raw_dir.is_dir() or raw_dir.is_symlink():
        return {
            "sources": [],
            "summary": {"total": 0, "certified": 0, "needsAttention": 0, "progressPct": 0},
        }

    runs = app.store.list_graph_runs(graph_id="wiki_ingest", limit=200)
    latest_by_source: dict[str, dict[str, Any]] = {}
    certified_by_source: dict[str, dict[str, Any]] = {}
    for run in runs:
        run_state = run.get("state") or {}
        run_status = str(run.get("status") or "")
        src_hashes = run_state.get("source_hashes") or {}
        receipts_by_path = {str(r.get("rawPath")): r for r in (run_state.get("coverage_receipts") or [])}
        for src_path, src_hash in src_hashes.items():
            entry = {
                "runId": run.get("id"),
                "status": run_status,
                "sha256": str(src_hash),
                "receipt": receipts_by_path.get(src_path),
            }
            if src_path not in latest_by_source:
                latest_by_source[src_path] = entry
            if run_status == "certified" and src_path not in certified_by_source:
                certified_by_source[src_path] = entry

    items: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(raw_dir, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink())
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = cur / fname
            if fpath.is_symlink() or fpath.suffix.lower() not in _ALLOWED_EXTS:
                continue
            rel = fpath.relative_to(app.workspace_root).as_posix()
            try:
                live_sha = file_digest(fpath)
                size = fpath.stat().st_size
            except OSError:
                continue

            latest = latest_by_source.get(rel)
            cert = certified_by_source.get(rel)
            if latest and latest["status"] in {"interrupted", "failed"}:
                board_status = "needs_review"
                ref = latest
            elif cert and cert["sha256"] == live_sha:
                board_status = "certified"
                ref = cert
            elif cert and cert["sha256"] != live_sha:
                board_status = "changed"
                ref = cert
            else:
                board_status = "new"
                ref = latest

            receipt = (ref or {}).get("receipt") or {}
            items.append(
                {
                    "path": rel,
                    "size": size,
                    "sha256": live_sha,
                    "status": board_status,
                    "lastRunId": (ref or {}).get("runId"),
                    "totalUnits": receipt.get("totalUnits", 0),
                    "projectedUnits": receipt.get("projectedUnits", 0),
                    "omittedUnits": receipt.get("omittedUnits", 0),
                }
            )

    total = len(items)
    certified_count = sum(1 for item in items if item["status"] == "certified")
    needs_attention = total - certified_count
    progress_pct = int(round((certified_count * 100) / total)) if total > 0 else 0
    return {
        "sources": items,
        "summary": {
            "total": total,
            "certified": certified_count,
            "needsAttention": needs_attention,
            "progressPct": progress_pct,
        },
    }


def _promote_conversation_to_raw(app: "StudioServerApp", conv: dict[str, Any], *, title_override: str = "") -> dict[str, Any]:
    """Export a saved conversation into raw/chat-notes/*.md atomically for later ingest."""
    messages = conv.get("messages") or []
    if not messages:
        raise ValueError("Conversation has no messages to promote")

    raw_dir = app.workspace_root / "raw"
    notes_dir = raw_dir / "chat-notes"
    for check in (raw_dir, notes_dir):
        if check.is_symlink():
            raise ValueError("Target raw/ directory must not be a symlink")
    notes_dir.mkdir(parents=True, exist_ok=True)

    title = (title_override or str(conv.get("title") or "대화 노트")).strip()[:120]
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:48] or "chat-note"
    short_id = str(conv.get("id") or uuid.uuid4().hex[:8]).replace("conv_", "")[:8]
    date_str = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")
    target = notes_dir / f"{date_str}-{slug}-{short_id}.md"
    if target.is_symlink():
        raise ValueError("Target raw file must not be a symlink")
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(raw_dir.resolve()):
        raise ValueError("Target path escapes raw/ directory")

    lines = [
        f"# {title}",
        "",
        f"- 출처 대화: `{conv.get('id')}`",
        f"- 저장 시각 (UTC): {dt.datetime.now(dt.UTC).isoformat()}",
        "",
    ]
    for msg in messages:
        role_label = "질문" if msg.get("role") == "user" else "답변"
        lines.append(f"## {role_label}")
        lines.append("")
        lines.append(str(msg.get("content") or "").strip())
        lines.append("")
        receipts = msg.get("receipts") or []
        if receipts:
            lines.append("### 검증된 인용")
            for r in receipts:
                lines.append(f"- `{r.get('path')}` (`{str(r.get('sha256') or '')[:12]}`)")
            lines.append("")

    content = "\n".join(lines).strip() + "\n"
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    rel = target.relative_to(app.workspace_root).as_posix()
    return {
        "path": rel,
        "sha256": file_digest(target),
        "bytes": len(content.encode("utf-8")),
        "conversationId": conv.get("id"),
    }


def _list_workspace_files(workspace_root: Path, *, mode: str, limit: int = 500) -> list[dict[str, Any]]:
    root = Path(workspace_root).resolve()
    files: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".") and not (cur_dir / d).is_symlink()
        )
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = cur_dir / fname
            if fpath.is_symlink() or fpath.suffix.lower() not in _ALLOWED_EXTS:
                continue
            rel = fpath.relative_to(root).as_posix()
            top = rel.split("/", 1)[0] if "/" in rel else "root"
            if mode == "wiki":
                group = top if top in {"wiki", "raw", "docs"} else "other"
            else:
                group = top if top in {"docs", "wiki"} else "project"
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            files.append({"path": rel, "group": group, "size": size})
            if len(files) >= limit:
                return files
    return files


class StudioServerApp:
    """In-process application container for Studio v2 HTTP/SSE endpoints."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        mode: str = "wiki",
        llm: LLMClient,
        llm_source: str = "runtime",
        store: StudioStore | None = None,
        skills: SkillLoader | None = None,
        token: str | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.mode = mode
        self.retrieval = UnifiedRetrieval(self.workspace_root, mode=mode)
        self.llm = llm
        self._llm_lock = threading.Lock()
        self._llm_source = llm_source
        self.skills = skills or SkillLoader(self.workspace_root)
        self.store = store or StudioStore(
            None if mode == "project" else self.workspace_root / "state" / "studio.db",
            workspace_root=self.workspace_root,
            read_only_workspace=(mode == "project"),
        )
        self.checkpointer = create_checkpointer(self.workspace_root, mode=self.mode)
        self.token = token or secrets.token_urlsafe(24)
        self.registry = GraphRegistry.default(
            lambda: WikiChatGraph(self.retrieval, self.llm, skills=self.skills),
            ingest_factory=self.create_ingest_graph,
            lint_factory=lambda: WikiLintGraph(
                self.workspace_root,
                self.store,
                mode=self.mode,
            ),
        )
        self._conv_locks: dict[str, threading.Lock] = {}
        self._conv_locks_guard = threading.Lock()

    def llm_config(self) -> dict[str, Any]:
        with self._llm_lock:
            if isinstance(self.llm, OpenAICompatibleClient):
                return {**self.llm.public_config(), "source": self._llm_source}
            return {**_llm_health(self.llm), "apiKeyPreview": "", "source": "stub"}

    def _resolve_llm_settings(self, body: dict[str, Any]) -> OpenAICompatibleClient:
        """Build a validated candidate under _llm_lock, without mutating the live client."""
        config = self.llm.private_config() if isinstance(self.llm, OpenAICompatibleClient) else {}
        for field in ("baseUrl", "apiKey", "defaultModel", "defaultReasoningEffort"):
            if field in body:
                if not isinstance(body[field], str):
                    raise ValueError(f"{field} must be a string")
                if field != "apiKey" or body[field]:
                    config[field] = body[field]
        for field in ("clearApiKey", "persist"):
            if field in body and not isinstance(body[field], bool):
                raise ValueError(f"{field} must be a boolean")
        return OpenAICompatibleClient(config.get("baseUrl", ""), default_model=config.get("defaultModel", ""),
                                      api_key="" if body.get("clearApiKey") else config.get("apiKey", ""),
                                      default_reasoning_effort=config.get("defaultReasoningEffort", ""))

    def configure_llm(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._llm_lock:
            candidate = self._resolve_llm_settings(body)
            config = candidate.private_config()
            persist = body.get("persist", True)
            if persist:
                save_llm_config(self.workspace_root, config)
            if isinstance(self.llm, OpenAICompatibleClient):
                self.llm.configure(base_url=config["baseUrl"], api_key=config["apiKey"],
                                   clear_api_key=not config["apiKey"], default_model=config["defaultModel"],
                                   default_reasoning_effort=config["defaultReasoningEffort"])
            else:
                self.llm = candidate
            self._llm_source = "saved" if persist else "runtime"
            return {**candidate.public_config(), "source": self._llm_source}

    def model_catalog(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._llm_lock:
            candidate = self._resolve_llm_settings(body)
        config = candidate.private_config()
        models = discover_models(config["baseUrl"], api_key=config["apiKey"])
        return {"ok": True, "baseUrl": candidate.public_config()["baseUrl"], "models": models}

    def create_ingest_graph(self, *, stream_units: bool = False) -> WikiIngestGraph:
        # stream_units is retained for callers of the earlier HTTP-specific graph factory.
        return WikiIngestGraph(self.workspace_root, self.llm, self.store, mode=self.mode,
                               skills=self.skills, checkpointer=self.checkpointer)

    def conversation_lock(self, conversation_id: str) -> threading.Lock:
        with self._conv_locks_guard:
            lock = self._conv_locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._conv_locks[conversation_id] = lock
            return lock

    def close(self) -> None:
        if hasattr(self.checkpointer, "close"):
            try:
                self.checkpointer.close()
            except Exception:
                pass
        self.store.close()


def _make_handler(app: StudioServerApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: Any) -> None:
            pass

        def _trusted_host(self) -> bool:
            port = self.server.server_port
            return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _trusted_post(self) -> bool:
            if not self._trusted_host():
                return False
            origin = self.headers.get("Origin")
            if origin is not None:
                port = self.server.server_port
                if origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
                    return False
            supplied = self.headers.get("X-Studio-Token", "")
            return bool(supplied) and secrets.compare_digest(supplied, app.token)

        def _send_json(self, payload: Any, *, code: int = 200) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
            asset = (_WEB_DIR / filename).resolve()
            if not asset.is_relative_to(_WEB_DIR.resolve()) or not asset.is_file():
                return self._send_json({"error": "Static asset not found"}, code=404)
            data = asset.read_bytes()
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

        def _send_sse_event(self, event_type: str, data: dict[str, Any]) -> bool:
            frame = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
            try:
                self.wfile.write(frame)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                self.close_connection = True
                return False

        def do_GET(self) -> None:
            if not self._trusted_host():
                return self._send_json({"error": "Untrusted Host header"}, code=403)
            parsed_url = urlparse(self.path)
            route = parsed_url.path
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
                    }
                )
            if route == "/api/v2/session":
                return self._send_json({"token": app.token})
            if route == "/api/v2/llm/config":
                return self._send_json(app.llm_config())
            if route == "/api/v2/llm/models":
                return self._handle_llm_models({})
            if route == "/api/v2/graphs":
                return self._send_json({"graphs": app.registry.list_specs(mode=app.mode)})
            if route == "/api/v2/retrieval/status":
                return self._send_json(app.retrieval.get_retrieval_status())
            if route == "/api/v2/graph":
                return self._send_json(app.retrieval.build_knowledge_graph())
            if route == "/api/v2/files":
                files = _list_workspace_files(app.workspace_root, mode=app.mode)
                return self._send_json({"files": files})
            if route == "/api/v2/files/read":
                qs = parse_qs(parsed_url.query)
                rel_path = (qs.get("path") or [""])[0].strip()
                if not rel_path:
                    return self._send_json({"error": "path query parameter is required"}, code=400)
                try:
                    receipt = app.retrieval.read_document(rel_path, limit=24000)
                except FileNotFoundError as exc:
                    return self._send_json({"error": str(exc)}, code=404)
                except (ValueError, PermissionError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(
                    {
                        "path": receipt.path,
                        "title": receipt.title,
                        "sha256": receipt.sha256,
                        "totalChars": receipt.total_chars,
                        "truncated": receipt.truncated,
                        "content": receipt.excerpt,
                        "relations": _document_relations(app, receipt.path),
                    }
                )
            if route == "/api/v2/conversations":
                items = app.store.list_conversations(str(app.workspace_root))
                return self._send_json({"conversations": items})
            if route.startswith("/api/v2/conversations/"):
                conv_id = route.removeprefix("/api/v2/conversations/").strip("/")
                if not conv_id:
                    return self._send_json({"error": "Conversation id required"}, code=400)
                conv = app.store.get_conversation(conv_id)
                if conv is None:
                    return self._send_json({"error": "Conversation not found"}, code=404)
                return self._send_json(conv)
            if route == "/api/v2/lint/latest":
                runs = app.store.list_graph_runs(graph_id="wiki_lint", limit=1)
                latest = runs[0]["state"] if runs else None
                return self._send_json({"report": latest})
            if route == "/api/v2/ingest/sources":
                return self._send_json(_build_raw_source_board(app))
            if route == "/api/v2/ingest/runs":
                runs = app.store.list_graph_runs(graph_id="wiki_ingest")
                return self._send_json({"runs": runs})
            draft_route = re.fullmatch(r"/api/v2/ingest/runs/([^/]+)/drafts", route)
            if draft_route:
                run = app.store.get_graph_run(unquote(draft_route[1]))
                if run is None or run.get("graphId") != "wiki_ingest":
                    return self._send_json({"error": "Ingest run not found"}, code=404)
                try:
                    drafts = _draft_previews(app.workspace_root, run)
                except (OSError, ValueError):
                    return self._send_json({"error": "Invalid draft directory"}, code=400)
                return self._send_json({"runId": run["id"], "status": run.get("status", ""), "drafts": drafts})
            if route.startswith("/api/v2/ingest/runs/"):
                run_id = route.removeprefix("/api/v2/ingest/runs/").strip("/")
                if not run_id:
                    return self._send_json({"error": "Run id required"}, code=400)
                run = app.store.get_graph_run(run_id)
                if run is None or run.get("graphId") != "wiki_ingest":
                    return self._send_json({"error": "Ingest run not found"}, code=404)
                return self._send_json(run)
            return self._send_json({"error": "Not found"}, code=404)

        def _read_json_body(self, *, limit: int = 200_000, allow_empty: bool = False) -> dict[str, Any] | None:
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

        def _handle_llm_models(self, body: dict[str, Any]) -> None:
            try:
                self._send_json(app.model_catalog(body))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, code=400)
            except RuntimeError as exc:
                self._send_json({"ok": False, "error": str(exc)}, code=502)

        def _handle_ingest_start(self, body: dict[str, Any], *, stream: bool = False) -> None:
            if app.mode != "wiki":
                return self._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
            raw_sources = body.get("sourcePaths")
            if not isinstance(raw_sources, list) or not raw_sources or not all(
                isinstance(item, str) and item.strip() for item in raw_sources
            ):
                return self._send_json({"error": "sourcePaths must be a non-empty list of strings"}, code=400)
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
                    return self._send_json({"error": str(exc)}, code=400)
                rid = f"ing_{uuid.uuid4().hex[:12]}"
                state = IngestState(run_id=rid, workspace_root=str(app.workspace_root), mode=app.mode,
                                    source_paths=raw_sources, **options)
                graph = app.create_ingest_graph()
                events = graph.start_stream(raw_sources, run_id=rid, **options)
                return self._stream_ingest(events, state, fill_missing_drafts=True)
            graph: WikiIngestGraph = app.registry.get("wiki_ingest").runner_factory()
            state = graph.start(raw_sources, **options)
            code = 200 if state.status == "certified" else (202 if state.status == "interrupted" else 422)
            return self._send_json(state.to_record(), code=code)

        def _stream_ingest(
            self,
            events: Iterable[tuple[GraphEvent, IngestState]],
            state: IngestState,
            *,
            fill_missing_drafts: bool = False,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.close_connection = True
            rid = state.run_id
            emitted_unit_ids: set[str] = set()
            connected = True
            try:
                for event, state in events:
                    if connected:
                        if event.event_type == "unit_drafted":
                            emitted_unit_ids.add(event.data["unitId"])
                        name = "interrupted" if event.event_type == "interrupt" else event.event_type
                        connected = self._send_sse_event(name, event.data)
                saved = app.store.get_graph_run(rid)
                if saved:
                    state = IngestState.from_record(saved["state"])
                if fill_missing_drafts and connected:
                    headings = {unit["unitId"]: unit.get("headingPath", "") for unit in state.planned_units}
                    for mapping in state.unit_mappings:
                        uid = mapping["unitId"]
                        if uid in emitted_unit_ids:
                            continue
                        draft = unit_drafted_event(rid, mapping, headings.get(uid, ""))
                        connected = self._send_sse_event(draft.event_type, draft.data)
                        if not connected:
                            break
                        emitted_unit_ids.add(uid)
            except Exception:
                state.status = "failed"
                state.gate_errors = ["Ingest execution failed"]
                app.store.save_graph_run(run_id=rid, graph_id="wiki_ingest", status=state.status,
                                         state_record=state.to_record())
                if connected:
                    connected = self._send_sse_event("error", {"runId": rid, "errors": state.gate_errors})
            if connected:
                self._send_sse_event("done", state.to_record())

        def _handle_ingest_resume(self, body: dict[str, Any], *, stream: bool = False) -> None:
            if app.mode != "wiki":
                return self._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
            run_id = str(body.get("runId") or "").strip()
            if not run_id:
                return self._send_json({"error": "runId is required"}, code=400)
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
                        return self._stream_ingest(chain((first,), events), first[1])
                    state = IngestState.from_record(app.store.get_graph_run(run_id)["state"])
                    return self._stream_ingest((), state)
                state = graph.resume(run_id, **options)
            except KeyError as exc:
                return self._send_json({"error": str(exc)}, code=404)
            except ValueError as exc:
                return self._send_json({"error": str(exc)}, code=400)
            code = 200 if state.status in {"certified", "rejected"} else (202 if state.status == "interrupted" else 422)
            return self._send_json(state.to_record(), code=code)

        def _handle_conversation_promote(self, conv_id: str, body: dict[str, Any]) -> None:
            if app.mode != "wiki":
                return self._send_json(
                    {"error": "Promoting conversations to raw/ is disabled in read-only/project mode"},
                    code=403,
                )
            conv = app.store.get_conversation(conv_id)
            if conv is None:
                return self._send_json({"error": "Conversation not found"}, code=404)
            title_override = str(body.get("title") or "").strip()
            try:
                saved = _promote_conversation_to_raw(app, conv, title_override=title_override)
            except ValueError as exc:
                return self._send_json({"error": str(exc)}, code=400)
            return self._send_json(saved, code=201)

        def do_POST(self) -> None:
            if not self._trusted_post():
                return self._send_json({"error": "Forbidden"}, code=403)
            route = urlparse(self.path).path
            if route in {"/api/v2/llm/config", "/api/v2/llm/models"}:
                body = self._read_json_body(allow_empty=route.endswith("/models"))
                if body is None:
                    return
                if route.endswith("/models"):
                    return self._handle_llm_models(body)
                try:
                    config = app.configure_llm(body)
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                except OSError:
                    return self._send_json({"error": "Cannot save workspace LLM settings"}, code=500)
                return self._send_json(config)
            delete_route = re.fullmatch(r"/api/v2/conversations/([^/]+)/delete", route)
            if delete_route:
                if self._read_json_body(allow_empty=True) is None:
                    return
                conv_id = unquote(delete_route[1])
                with app.conversation_lock(conv_id):
                    deleted = app.store.delete_conversation(conv_id)
                if not deleted:
                    return self._send_json({"error": "Conversation not found"}, code=404)
                return self._send_json({"deleted": True, "id": conv_id})
            if route == "/api/v2/files/upload":
                if app.mode != "wiki":
                    self.close_connection = True
                    return self._send_json({"error": "Upload is disabled in read-only/project mode"}, code=403)
                body = self._read_json_body(limit=2_100_000)
                if body is None:
                    return
                try:
                    result = _upload_markdown(app.workspace_root, body)
                except (ValueError, NotADirectoryError, FileExistsError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                except OSError:
                    return self._send_json({"error": "Cannot write to raw/inbox"}, code=400)
                return self._send_json(result, code=201)
            if route.startswith("/api/v2/conversations/") and route.endswith("/promote"):
                conv_id = route.removeprefix("/api/v2/conversations/").removesuffix("/promote").strip("/")
                if not conv_id:
                    return self._send_json({"error": "Conversation id required"}, code=400)
                body = self._read_json_body()
                if body is None:
                    return
                return self._handle_conversation_promote(conv_id, body)
            if route == "/api/v2/lint/run":
                body = self._read_json_body()
                if body is None:
                    return
                graph: WikiLintGraph = app.registry.get("wiki_lint").runner_factory()
                report = graph.run()
                return self._send_json(report.to_record(), code=200)
            if route in {"/api/v2/ingest/start", "/api/v2/ingest/start/stream"}:
                body = self._read_json_body()
                if body is None:
                    return
                return self._handle_ingest_start(body, stream=route.endswith("/stream"))
            if route in {"/api/v2/ingest/resume", "/api/v2/ingest/resume/stream"}:
                body = self._read_json_body()
                if body is None:
                    return
                return self._handle_ingest_resume(body, stream=route.endswith("/stream"))
            if route != "/api/v2/chat/stream":
                return self._send_json({"error": "Not found"}, code=404)
            body = self._read_json_body()
            if body is None:
                return

            query = str(body.get("query") or "").strip()
            if not query:
                return self._send_json({"error": "query is required"}, code=400)
            conversation_id = str(body.get("conversationId") or f"conv_{uuid.uuid4().hex[:12]}")
            model = str(body.get("model") or "")

            conv_lock = app.conversation_lock(conversation_id)
            if not conv_lock.acquire(blocking=False):
                return self._send_json({"error": "Conversation already has an active run"}, code=409)

            cancel_event = threading.Event()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()

                graph: WikiChatGraph = app.registry.get("wiki_chat").runner_factory()
                final_state = None
                disconnected = False
                for event, state in graph.run_stream(
                    query=query,
                    conversation_id=conversation_id,
                    model=model,
                    reasoning_effort=_requested_reasoning_effort(body),
                    cancel_event=cancel_event,
                ):
                    final_state = state
                    if not self._send_sse_event(event.event_type, event.data):
                        disconnected = True
                        cancel_event.set()
                        break

                if not disconnected and final_state is not None and final_state.status == "completed":
                    saved = app.store.append_turn_atomic(
                        conversation_id=conversation_id,
                        workspace_root=str(app.workspace_root),
                        user_content=query,
                        assistant_content=final_state.draft_answer,
                        receipts=final_state.verified_citations,
                        warnings=final_state.warnings,
                        run_record=final_state.to_record(),
                    )
                    self._send_sse_event(
                        "done",
                        {
                            "conversationId": saved["conversationId"],
                            "runId": saved["runId"],
                            "status": "completed",
                            "verifiedCitations": final_state.verified_citations,
                            "retrievalUsage": final_state.retrieval_usage,
                            "warnings": final_state.warnings,
                        },
                    )
            finally:
                conv_lock.release()
                self.close_connection = True

    return Handler


def create_server(app: StudioServerApp, *, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(app))
    server.daemon_threads = True
    return server
