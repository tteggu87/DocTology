"""Localhost HTTP + SSE transport for DocTology Studio v2."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import datetime as dt
import difflib
import hashlib
from itertools import chain, count, islice
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
import uuid

from studio.core import kordoc, local_ocr
from studio.core.checkpoint import create_checkpointer
from studio.core.impact import source_impact
from studio.core.extractors import (
    ALL_INTAKE_EXTS, CONVERTIBLE_SOURCE_EXTS, MAX_BINARY_FILE_BYTES, TEXT_SOURCE_EXTS,
    body_digest_matches, companion_extracted_relpath, extract_to_markdown,
    extraction_issues, parse_original_source_meta,
)
from studio.core.extra_index import refresh_extra
from studio.core.gates import file_digest, validate_source_path
from studio.core.reasoning import reasoning_profile
from studio.core.llm import CallableLLMClient, LLMClient, OpenAICompatibleClient, discover_models, save_llm_config
from studio.core.onnx_config import (
    get_onnx_reindex_status, load_onnx_config_state, rebuild_onnx_vectors, save_onnx_config, scan_onnx_folder,
)
from studio.core.outlook_mail import (
    OutlookMailService, export_messages_to_raw, outlook_availability, target_subdir_for_folder,
)
from studio.core.retrieval import DocumentInventory, UnifiedRetrieval
from studio.core.skills import SkillLoader
from studio.core.source_status import source_outcomes
from studio.core.store import StudioStore
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.ingest_graph import IngestControls, WikiIngestGraph, unit_drafted_event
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
    "/lint_actions.js": ("lint_actions.js", "application/javascript; charset=utf-8"),
    "/pipeline_deck.js": ("pipeline_deck.js", "application/javascript; charset=utf-8"),
}
_IGNORED_DIRS = frozenset({".git", "state", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"})
_ALLOWED_EXTS = TEXT_SOURCE_EXTS
_MAX_RAW_BYTES = 30_000_000
_INTAKE_LOCKS = tuple(threading.Lock() for _ in range(32))
_MAX_FILE_BYTES = 2_000_000
_DEFAULT_JSON_BODY_LIMIT = 5 * 1024 * 1024
_PICKER_UNAVAILABLE = "이 환경에서는 기본 폴더 선택 창을 사용할 수 없습니다. 경로를 직접 입력해 주세요."
_STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; frame-src 'self'; object-src 'self'; frame-ancestors 'none'; base-uri 'none'"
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


def _document_relations(
    app: "StudioServerApp", path: str, inventory: DocumentInventory | None = None,
) -> dict[str, list[dict[str, str]]]:
    graph = app.retrieval.build_knowledge_graph(inventory=inventory)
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
        elif root.resolve(strict=True) != root:
            raise ValueError("Symlinked directory is forbidden")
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


def _intake_segment(value: str) -> str:
    segment = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value).strip()
    if (not segment or segment.startswith(".") or segment.endswith(".")
            or re.search(r'[/\\:<>"|?*]', segment)
            or segment.split(".")[0].rstrip().upper() in _RESERVED_FILENAMES):
        raise ValueError("Unsafe file or directory name")
    return segment


def _bool_option(body: dict[str, Any], key: str, *, default: bool) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _intake_limit(path: Path) -> int:
    return MAX_BINARY_FILE_BYTES if path.suffix.lower() in CONVERTIBLE_SOURCE_EXTS else _MAX_FILE_BYTES


def _read_intake_file(path: Path, parent: int | None, limit: int) -> bytes:
    """Bound the actual read and verify the opened file before copying bytes."""
    before = os.stat(path, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ValueError(f"Expected a regular file of at most {limit:,} bytes")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, dir_fd=parent), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("File changed during intake")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"File exceeds {limit:,} bytes")
    return data


@contextmanager
def _staged_bytes(base: Path, parent: int | None, data: bytes):
    temp = base / f".{uuid.uuid4().hex}.tmp"
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield temp
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass  # An atomic refresh may have moved the staged file into place.


def _extraction_details(root: Path, relative: str, meta: dict[str, Any] | None) -> dict[str, Any]:
    """The live original and companion determine whether the displayed extraction is usable."""
    try:
        issues = extraction_issues(root, relative)
    except (OSError, ValueError):
        issues = ["INVALID_EXTRACTION_META"]
    if not meta and not issues:
        return {}
    meta = meta or {}
    return {
        "pageCount": meta.get("page_count", meta.get("slide_count")),
        "pageMode": meta.get("page_mode", "unknown"),
        "extractionStatus": "partial" if issues else meta.get("extraction_status", "unknown"),
        "extractionVersion": meta.get("extraction_version"),
        "extractionEngine": meta.get("extraction_engine"),
        "extractionWarnings": meta.get("extraction_warnings", []),
        "extractionIssues": issues,
    }


def _store_intake_file(root: Path, relative: Path, data: bytes, dedupe: bool) -> dict[str, Any]:
    digest = hashlib.sha256(data).hexdigest()
    convertible = relative.suffix.lower() in CONVERTIBLE_SOURCE_EXTS
    # Preserve pair identity across concurrent uploads, including a text file named *.extracted.md.
    lock = _INTAKE_LOCKS[hash(root / relative.parent) % len(_INTAKE_LOCKS)]
    with lock, _open_directory(root, relative.parent, create=True) as parent:
        base = root / relative.parent if parent is None else Path()
        for number in count(1):
            name = relative.name if number == 1 else f"{relative.stem}-{number}{relative.suffix}"
            rel = relative.with_name(name).as_posix()
            dest = base / name
            result = {"path": rel, "size": len(data), "sha256": "sha256:" + digest}
            try:
                os.stat(dest, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                existing = False
            else:
                if not dedupe:
                    continue
                try:
                    if _read_intake_file(dest, parent, _intake_limit(relative)) != data:
                        continue
                except (FileNotFoundError, ValueError):
                    continue
                existing = True
            if not convertible:
                if existing:
                    return {**result, "skipped": True}
                with _staged_bytes(base, parent, data) as temp:
                    try:
                        os.link(temp, dest, src_dir_fd=parent, dst_dir_fd=parent)
                    except FileExistsError:
                        continue
                return result

            companion = base / companion_extracted_relpath(name)
            result.update(path=companion_extracted_relpath(rel), originalPath=rel, sourceFormat=relative.suffix[1:].lower())
            previous = previous_meta = None
            try:
                previous = _read_intake_file(companion, parent, _MAX_FILE_BYTES)
                prior_text = previous.decode("utf-8")
            except FileNotFoundError:
                pass
            except ValueError:
                continue  # An unrelated entry occupies the companion's name.
            else:
                previous_meta = parse_original_source_meta(prior_text)
                if not (existing and previous_meta and previous_meta["original_source"] == rel
                        and previous_meta.get("original_sha256") == digest and body_digest_matches(prior_text)):
                    # An old unverified companion or a user's edits must survive re-import.
                    continue
                if previous_meta.get("extraction_status") == "complete":
                    details = _extraction_details(root, result["path"], previous_meta)
                    if not details["extractionIssues"]:
                        return {**result, **details, "skipped": True,
                                "sha256": "sha256:" + hashlib.sha256(previous).hexdigest()}

            # Extract from the exact submitted snapshot, never reopen a swappable workspace path in a converter.
            with tempfile.TemporaryDirectory() as staging:
                snapshot = Path(staging) / name
                snapshot.write_bytes(data)
                extraction = extract_to_markdown(snapshot, rel)
            markdown = extraction["markdown"].encode("utf-8")
            if (previous_meta and previous_meta.get("extraction_status") == "complete"
                    and extraction["extractionStatus"] != "complete"):
                raise ValueError("Re-extraction is incomplete. Previous companion preserved.")
            meta = parse_original_source_meta(extraction["markdown"])
            result["sha256"] = "sha256:" + hashlib.sha256(markdown).hexdigest()
            with _staged_bytes(base, parent, markdown) as staged_markdown:
                if existing and _read_intake_file(dest, parent, _intake_limit(relative)) != data:
                    raise ValueError("Original changed during extraction. Please re-import the current file.")
                if previous is not None:
                    # Recheck after the (possibly slow) conversion, before replacing only our generated file.
                    if _read_intake_file(companion, parent, _MAX_FILE_BYTES) != previous:
                        raise ValueError("Companion changed during extraction. Edits were preserved.")
                    if previous == markdown:
                        result["skipped"] = True
                    else:
                        os.replace(staged_markdown, companion, src_dir_fd=parent, dst_dir_fd=parent)
                        result["reextracted"] = True
                else:
                    if not existing:
                        with _staged_bytes(base, parent, data) as temp:
                            os.link(temp, dest, src_dir_fd=parent, dst_dir_fd=parent)
                    try:
                        os.link(staged_markdown, companion, src_dir_fd=parent, dst_dir_fd=parent)
                    except OSError:
                        if not existing:
                            os.unlink(dest, dir_fd=parent)
                        raise
            return {**result, **_extraction_details(root, result["path"], meta)}


def _upload_file(root: Path, body: dict[str, Any], dedupe: bool) -> dict[str, Any]:
    name = body.get("name")
    if not isinstance(name, str) or ("relativePath" not in body and re.search(r"[\x00-\x1f\x7f]", name.strip())):
        raise ValueError("Invalid filename")
    name = _intake_segment(name)
    ext = Path(name).suffix.lower()
    if ext not in ALL_INTAKE_EXTS:
        raise ValueError("Unsupported extension")
    path = body.get("relativePath", name)
    if not isinstance(path, str):
        raise ValueError("relativePath must be a string")
    parts = path.replace("\\", "/").split("/")
    if len(parts) > 8:
        raise ValueError("relativePath exceeds 8 segments")
    relative = Path(*(_intake_segment(part) for part in parts))
    if relative.name != name:
        raise ValueError("relativePath must end with the supplied filename")
    limit = _intake_limit(relative)
    if "contentBase64" in body:
        encoded = body["contentBase64"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((limit + 2) // 3):
            raise ValueError("Invalid or oversized base64 content")
        data = base64.b64decode(encoded, validate=True)
        if ext in TEXT_SOURCE_EXTS:
            data.decode("utf-8")
    else:
        content = body.get("content")
        if not isinstance(content, str) or ext not in TEXT_SOURCE_EXTS | {".csv", ".html", ".htm", ".rtf", ".hml", ".hwpml"}:
            raise ValueError("Provide contentBase64 for binary documents or content for text")
        data = content.encode("utf-8")
    if len(data) > limit:
        raise ValueError(f"File exceeds {limit:,} bytes")
    return _store_intake_file(root, Path("raw/inbox") / relative, data, dedupe)


def _record_intake(report: dict, category: str, entry: dict) -> None:
    if entry.get("skipped"):
        skipped = {"path": entry["path"], "sha256": entry["sha256"], "reason": "duplicate_hash"}
        if "originalPath" in entry:
            skipped.update({key: value for key, value in entry.items() if key != "skipped"})
        report["skipped"].append(skipped)
    else:
        report[category].append(entry)


def _refresh_after_intake(root: Path, result: dict) -> dict:
    """Import is already committed. A failed vector update must not duplicate it on retry."""
    if (root / "state/wiki_index.sqlite").is_file():
        try:
            refreshed = refresh_extra(root)
            if refreshed["status"] != "off":
                result["vectorRefresh"] = refreshed
        except Exception:
            result["vectorRefresh"] = {"status": "error", "reason": "reindex_required"}
    return result


def _upload_batch(root: Path, body: dict) -> dict:
    files = body.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 200 or not all(isinstance(f, dict) for f in files):
        raise ValueError("files must contain between 1 and 200 objects")
    dedupe = _bool_option(body, "dedupeByHash", default=True)
    report = {"uploaded": [], "skipped": [], "failed": []}
    for item in files:
        try:
            _record_intake(report, "uploaded", _upload_file(root, item, dedupe))
        except (OSError, ValueError) as exc:
            name = item.get("name")
            report["failed"].append({"name": name if isinstance(name, str) else "", "error": str(exc)})
    return {**report, "summary": {k: len(v) for k, v in report.items()}}


def _linked_directory(path: Path) -> bool:
    # On Python 3.11 a Windows junction need not report itself as a symlink.
    return path.is_symlink() or (os.name == "nt" and path.resolve() != path.absolute())


def _directory_contains(parent: Path, child: Path) -> bool:
    if child.is_relative_to(parent):
        return True
    # Case and Unicode aliases on macOS can name the same directory.
    try:
        parent_stat = parent.stat()
    except FileNotFoundError:
        return False
    for ancestor in (child, *child.parents):
        try:
            if os.path.samestat(parent_stat, ancestor.stat()):
                return True
        except FileNotFoundError:
            continue
    return False


def _import_folder(root: Path, body: dict) -> dict:
    folder = body.get("folderPath")
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        raise ValueError("An absolute folderPath is required")
    source = Path(folder)
    if _linked_directory(source) or not source.is_dir():
        raise ValueError("folderPath must be an existing non-symlink directory")
    source = source.resolve(strict=True)
    if source.parent == source or source.samefile(root) or any(_directory_contains(root / d, source) for d in ("wiki", "state")):
        raise ValueError("Cannot import this directory")
    slug = _SLUG_RE.sub("-", source.name.lower()).strip("-")[:80] or "folder"
    if slug.upper() in _RESERVED_FILENAMES:
        slug = "folder-" + slug
    import_root = Path("raw/imports") / slug
    destination = root / import_root
    if _directory_contains(source, destination) or _directory_contains(destination, source):
        raise ValueError("Source and destination must not overlap")
    recursive = _bool_option(body, "recursive", default=True)
    dedupe = _bool_option(body, "dedupeByHash", default=True)
    try:
        limit = min(max(1, int(body.get("maxFiles", 500))), 500)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Invalid maxFiles") from None
    report = {"imported": [], "skipped": [], "failed": []}
    matched = 0
    truncated = False

    def walk_error(exc: OSError) -> None:
        report["failed"].append({"name": os.path.relpath(exc.filename, source), "error": str(exc)})

    for directory, dirs, files in os.walk(source, followlinks=False, onerror=walk_error):
        current = Path(directory)
        dirs[:] = sorted(d for d in dirs if recursive and not d.startswith(".") and d not in _IGNORED_DIRS
                         and not _linked_directory(current / d))
        for name in sorted(files):
            path = current / name
            if name.startswith(".") or path.suffix.lower() not in ALL_INTAKE_EXTS:
                continue
            relative = path.relative_to(source)
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > _intake_limit(path):
                    continue
                if matched == limit:
                    truncated = True
                    break
                matched += 1
                target = import_root.joinpath(*(_intake_segment(p) for p in relative.parts))
                with _open_directory(source, relative.parent) as parent:
                    data = _read_intake_file(path if parent is None else Path(name), parent, _intake_limit(path))
                _record_intake(report, "imported", _store_intake_file(root, target, data, dedupe))
            except (OSError, ValueError) as exc:
                report["failed"].append({"name": relative.as_posix(), "error": str(exc)})
        if truncated:
            break
    return {**report, "importRoot": import_root.as_posix(), "truncated": truncated,
            "summary": {k: len(v) for k, v in report.items()}}


def _pick_native_folder() -> str:
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", '''activate
try
    return POSIX path of (choose folder with prompt "가져올 폴더를 선택하세요")
on error number -128
    return ""
end try''']
    elif sys.platform == "win32" and (powershell := shutil.which("powershell.exe")):
        command = [powershell, "-NoProfile", "-NonInteractive", "-STA", "-Command", '''
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.RootFolder = [System.Environment+SpecialFolder]::MyComputer
$dialog.ShowNewFolderButton = $false
try {
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::Write($dialog.SelectedPath)
    }
} finally { $dialog.Dispose() }''']
    else:
        raise NotImplementedError(_PICKER_UNAVAILABLE)
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=120, check=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise NotImplementedError(_PICKER_UNAVAILABLE) from None
    return result.stdout.rstrip("\r\n")


def _workspace_document(root: Path, path: str) -> Path:
    rel = _relative_path(path)
    if len(rel.parts) < 2 or rel.parts[0] not in {"raw", "wiki"}:
        raise ValueError("Document must be under raw/ or wiki/")
    absolute, _ = validate_source_path(root, rel.as_posix())
    if absolute != root / rel:
        raise ValueError("Linked document paths are forbidden")
    return absolute


def _original_file(root: Path, path: str, meta: dict[str, Any]) -> dict[str, Any]:
    original = _workspace_document(root, path)
    if not path.startswith("raw/"):
        raise ValueError("Original source must be under raw/")
    fmt = original.suffix.lower().lstrip(".")
    url = "/api/v2/files/raw?" + urlencode({"path": path})
    return {"path": path, "format": fmt, "pageCount": meta.get("page_count", meta.get("slide_count")),
            "pageMode": meta.get("page_mode", "unknown"),
            "originalSha256": meta.get("original_sha256"),
            "inlinePreview": fmt == "pdf", "viewUrl": url, "downloadUrl": url + "&download=1"}


_PREVIEW_CHARS = 24_000
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _focused_preview(text: str, focus: int) -> tuple[str, int, int]:
    """Match the citation index's Unicode offsets and one-based splitlines numbering."""
    focus = min(focus, len(text) - 1)  # A previously cited file may have shrunk.
    start = max(0, min(focus - _PREVIEW_CHARS // 2, len(text) - _PREVIEW_CHARS))
    if not start:
        return text[:_PREVIEW_CHARS], 0, 1
    # Prefer a complete first line, retaining the focus even in a very long line.
    boundary = _LINE_BREAK.search(text, start - 1, focus)
    if boundary:
        start = boundary.end()
    line = 1 + sum(1 for _ in _LINE_BREAK.finditer(text, 0, start))
    return text[start:start + _PREVIEW_CHARS], start, line


def _resolve_document_target(
    app: "StudioServerApp", path: str,
) -> tuple[bool, str, dict[str, Any] | None, bool]:
    """Resolve a requested document path to its readable Markdown/original target.

    Returns (is_direct_convertible, target_relpath, original_info, has_companion).
    """
    root = app.workspace_root
    direct = path.startswith("raw/") and Path(path).suffix.lower() in CONVERTIBLE_SOURCE_EXTS
    if direct:
        original = _original_file(root, path, {})
        companion = companion_extracted_relpath(path)
        if not (root / companion).exists():
            return True, path, original, False
        _workspace_document(root, companion)
        return True, companion, original, True
    return False, path, None, True


def _read_document(
    app: "StudioServerApp", path: str, *, focus_offset: int = 0, include_relations: bool = True,
) -> dict[str, Any]:
    root = app.workspace_root
    direct, read_path, original, has_companion = _resolve_document_target(app, path)
    if direct and not has_companion:
        assert original is not None
        title = Path(path).name
        content = f"# {title}\n\n[Open original document]({original['viewUrl']})\n"
        result = {"path": path, "title": title, "sha256": hashlib.sha256(content.encode()).hexdigest(),
                  "content": content, "totalChars": len(content), "truncated": False, "offset": 0, "firstLine": 1,
                  "originalFile": original}
        if include_relations:
            result["relations"] = _document_relations(app, path)
        return result
    inventory = app.retrieval.inventory() if include_relations else None
    receipt = app.retrieval.read_document(
        read_path,
        limit=_PREVIEW_CHARS,
        inventory=inventory,
        resolve_links=include_relations,
    )
    meta = parse_original_source_meta(receipt.excerpt)
    content, offset, first_line = receipt.excerpt, 0, 1
    if receipt.truncated and focus_offset > _PREVIEW_CHARS // 2:
        text, reason = app.retrieval.verified_receipt_text(receipt)
        if text is None:
            raise ValueError(f"Document changed while loading preview: {reason}")
        content, offset, first_line = _focused_preview(text, focus_offset)
    if meta and companion_extracted_relpath(meta["original_source"]) == read_path:
        try:
            original = _original_file(root, meta["original_source"], meta)
        except (OSError, ValueError):
            pass
    result = {"path": path if direct else receipt.path, "title": receipt.title, "sha256": receipt.sha256,
              "totalChars": receipt.total_chars, "truncated": receipt.truncated, "content": content,
              "offset": offset, "firstLine": first_line}
    if include_relations:
        result["relations"] = _document_relations(app, receipt.path, inventory)
    result.update(_extraction_details(root, read_path, meta))
    if original:
        result["originalFile"] = original
    return result


def _read_document_relations(app: "StudioServerApp", path: str) -> dict[str, Any]:
    root = app.workspace_root
    direct, target_path, _, _ = _resolve_document_target(app, path)
    if not direct:
        norm = str(path).replace("\\", "/").lstrip("/")
        if not app.retrieval._admitted_relatives_for_path(norm):
            raise ValueError(f"Document is outside allowed {app.mode} surface: {path}")
        if not app.retrieval._is_safe_regular_file(root / norm):
            raise FileNotFoundError(f"Document not found or unsafe: {path}")
        target_path = norm
    return {"path": path if direct else target_path, "relations": _document_relations(app, target_path)}


def _open_native_file(abs_path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(abs_path))
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([command, str(abs_path)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


_RAW_MIME = {
    ".hwp": "application/x-hwp", ".hwpx": "application/hwp+zip",
    ".hml": "text/plain; charset=utf-8", ".hwpml": "text/plain; charset=utf-8",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
    ".pdf": "application/pdf", ".doc": "application/msword", ".rtf": "application/rtf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".csv": "text/csv; charset=utf-8",
    **dict.fromkeys(TEXT_SOURCE_EXTS, "text/plain; charset=utf-8"),
}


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


def _read_raw_meta_and_digest(fpath: Path) -> tuple[dict[str, Any] | None, str]:
    """Read a raw source file once to compute its SHA-256 and parse leading extraction metadata."""
    hasher = hashlib.sha256()
    head_parts: list[bytes] = []
    head_len = 0
    with fpath.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            if head_len < 24000:
                take = chunk[: 24000 - head_len]
                head_parts.append(take)
                head_len += len(take)
    head_text = b"".join(head_parts).decode("utf-8", errors="replace")
    return parse_original_source_meta(head_text), f"sha256:{hasher.hexdigest()}"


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

    outcomes = source_outcomes(app.workspace_root, app.store)
    with app._raw_board_cache_lock:
        cache_snapshot = dict(app._raw_board_cache)
    new_cache_entries: dict[str, tuple[tuple[int, int, int, int, int], dict[str, Any] | None, str]] = {}
    seen_rels: set[str] = set()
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
                info = fpath.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    continue
                stat_key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                cached = cache_snapshot.get(rel)
                if cached is not None and cached[0] == stat_key:
                    _, cached_meta, live_sha = cached
                    meta = dict(cached_meta) if cached_meta is not None else None
                else:
                    meta, live_sha = _read_raw_meta_and_digest(fpath)
                    new_cache_entries[rel] = (stat_key, dict(meta) if meta is not None else None, live_sha)
                size = info.st_size
                seen_rels.add(rel)
            except OSError:
                continue

            outcome = outcomes.get(rel)
            board_status = outcome.status(live_sha) if outcome else "new"
            details = _extraction_details(app.workspace_root, rel, meta)
            if details.get("extractionIssues"):
                board_status = "needs_review"
            receipt = outcome.receipt if outcome else {}
            original_info = {}
            if meta and companion_extracted_relpath(meta["original_source"]) == rel:
                try:
                    source = _original_file(app.workspace_root, meta["original_source"], meta)
                    original_info = {"sourceFormat": source["format"], "originalPath": source["path"]}
                except (OSError, ValueError):
                    pass
            items.append(
                {
                    **original_info,
                    **details,
                    "path": rel,
                    "size": size,
                    "sha256": live_sha,
                    "status": board_status,
                    "lastRunId": outcome.run_id if outcome else None,
                    "totalUnits": receipt.get("totalUnits", 0),
                    "projectedUnits": receipt.get("projectedUnits", 0),
                    "omittedUnits": receipt.get("omittedUnits", 0),
                }
            )

    with app._raw_board_cache_lock:
        if new_cache_entries:
            app._raw_board_cache.update(new_cache_entries)
        stale_rels = [key for key in app._raw_board_cache if key not in seen_rels]
        for key in stale_rels:
            app._raw_board_cache.pop(key, None)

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


def _list_workspace_files(
    workspace_root: Path, *, mode: str, offset: int = 0, limit: int = 500, query: str = ""
) -> dict[str, Any]:
    """Filter the entire visible inventory while keeping only a single page in memory."""
    import unicodedata

    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("offset must be non-negative and limit must be between 1 and 500")
    needle = unicodedata.normalize("NFC", query.strip()).casefold()
    root = Path(workspace_root).resolve()
    files: list[dict[str, Any]] = []
    total = matched = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".") and not (cur_dir / d).is_symlink()
        )
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = cur_dir / fname
            if fpath.suffix.lower() not in _ALLOWED_EXTS:
                continue
            try:
                info = fpath.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            total += 1
            rel = fpath.relative_to(root).as_posix()
            if needle and needle not in unicodedata.normalize("NFC", rel).casefold():
                continue
            matched += 1
            if matched <= offset or len(files) >= limit:
                continue
            top = rel.split("/", 1)[0] if "/" in rel else "root"
            if mode == "wiki":
                group = top if top in {"wiki", "raw", "docs"} else "other"
            else:
                group = top if top in {"docs", "wiki"} else "project"
            files.append({"path": rel, "group": group, "size": info.st_size})
    return {
        "files": files, "total": total, "matched": matched, "offset": offset, "limit": limit,
        "nextOffset": offset + limit if offset + limit < matched else None,
    }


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
        self.retrieval = UnifiedRetrieval(self.workspace_root, mode=mode, profile=search_profile,
                                          rerank=search_profile is None and os.getenv("STUDIO_RERANK") == "1")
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
        self.ingest_controls = IngestControls()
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
        self._outlook_factory = outlook_factory
        self._outlook_lock = threading.Lock()
        self._raw_board_cache_lock = threading.Lock()
        self._raw_board_cache: dict[
            str, tuple[tuple[int, int, int, int, int], dict[str, Any] | None, str]
        ] = {}

    def invalidate_raw_board_cache(self) -> None:
        with self._raw_board_cache_lock:
            self._raw_board_cache.clear()

    def create_outlook_service(self) -> OutlookMailService:
        if self._outlook_factory is not None:
            return self._outlook_factory()
        return OutlookMailService(coinitialize=True)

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

    def llm_config(self) -> dict[str, Any]:
        with self._llm_lock:
            if isinstance(self.llm, OpenAICompatibleClient):
                return {**self.llm.public_config(), "source": self._llm_source}
            return {**_llm_health(self.llm), "apiKeyPreview": "", "source": "stub"}

    def _resolve_llm_settings(self, body: dict[str, Any]) -> OpenAICompatibleClient:
        """Build a validated candidate under _llm_lock, without mutating the live client."""
        config = self.llm.private_config() if isinstance(self.llm, OpenAICompatibleClient) else {}
        if any(field in body and body[field] != config.get(field) for field in ("baseUrl", "defaultModel")):
            if config.pop("reasoningFormat", None) or ":" in config.get("defaultReasoningEffort", ""):
                config.pop("defaultReasoningEffort", None)
        for field in ("baseUrl", "apiKey", "defaultModel", "defaultReasoningEffort", "reasoningFormat"):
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
                                      reasoning_format=config.get("reasoningFormat", "auto"),
                                      default_reasoning_effort=config.get("defaultReasoningEffort", ""))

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
                self.llm.configure(base_url=config["baseUrl"], api_key=config["apiKey"],
                                   clear_api_key=not config["apiKey"], default_model=config["defaultModel"],
                                   reasoning_format=config.get("reasoningFormat", "auto"),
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
                               skills=self.skills, checkpointer=self.checkpointer, controls=self.ingest_controls)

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
                        "extraction": {"kordoc": kordoc.engine_identity(), "ocr": local_ocr.ocr_identity()},
                        "rerank": app.retrieval.rerank,
                    }
                )
            if route == "/api/v2/session":
                # Only in-memory data here. Optional OCR, PATH and model probes
                # must not delay the first interactive controls in the browser.
                return self._send_json({
                    "token": app.token,
                    "startup": {"workspaceRoot": str(app.workspace_root), "mode": app.mode,
                                "graphs": app.registry.list_specs(mode=app.mode)},
                })
            if route == "/api/v2/llm/config":
                return self._send_json(app.llm_config())
            if route == "/api/v2/llm/models":
                return self._handle_llm_models({})
            if route == "/api/v2/graphs":
                return self._send_json({"graphs": app.registry.list_specs(mode=app.mode)})
            if route == "/api/v2/retrieval/status":
                return self._send_json(app.retrieval.get_retrieval_status())
            if route == "/api/v2/onnx/config":
                try:
                    return self._send_json(load_onnx_config_state(app.workspace_root))
                except (OSError, ValueError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
            if route == "/api/v2/onnx/reindex/status":
                if app.mode != "wiki":
                    return self._send_json({"error": "ONNX settings require wiki mode"}, code=403)
                return self._send_json(get_onnx_reindex_status(app.workspace_root))
            if route == "/api/v2/graph":
                return self._send_json(app.retrieval.build_knowledge_graph())
            if route == "/api/v2/files":
                qs = parse_qs(parsed_url.query, keep_blank_values=True)
                try:
                    page = _list_workspace_files(
                        app.workspace_root, mode=app.mode,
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
            if route == "/api/v2/outlook/status":
                return self._send_json(app.outlook_status())
            if route == "/api/v2/outlook/folders":
                try:
                    with app._outlook_lock, app.create_outlook_service() as svc:
                        folders = [f.to_dict() for f in svc.list_folders()]
                except RuntimeError as exc:
                    return self._send_json({"error": str(exc)}, code=503)
                except Exception as exc:
                    return self._send_json({"error": f"Outlook 폴더 조회 실패: {exc}"}, code=500)
                return self._send_json({"folders": folders})
            if route == "/api/v2/ingest/impact":
                if app.mode != "wiki":
                    return self._send_json({"error": "Source comparison requires wiki mode"}, code=403)
                path = parse_qs(parsed_url.query).get("path", [""])[0]
                try:
                    return self._send_json(source_impact(app.workspace_root, app.store, path))
                except (OSError, ValueError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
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

        def _read_json_body(self, *, limit: int = _DEFAULT_JSON_BODY_LIMIT, allow_empty: bool = False) -> dict[str, Any] | None:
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
            parallelism = body.get("parallelism")
            if parallelism is not None and (type(parallelism) is not int or not 1 <= parallelism <= 8):
                return self._send_json({"error": "parallelism must be an integer from 1 to 8"}, code=400)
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
                events = graph.start_stream(raw_sources, run_id=rid, parallelism=parallelism, **options)
                return self._stream_ingest(events, state, fill_missing_drafts=True)
            graph: WikiIngestGraph = app.registry.get("wiki_ingest").runner_factory()
            state = graph.start(raw_sources, parallelism=parallelism, **options)
            code = 200 if state.status in {"certified", "cancelled"} else (202 if state.status == "interrupted" else 422)
            return self._send_json(state.to_record(), code=code)

        def _start_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.close_connection = True

        def _stream_lint(self) -> None:
            self._start_sse()
            try:
                graph: WikiLintGraph = app.registry.get("wiki_lint").runner_factory()
                for event, _ in graph.run_stream():
                    if not self._send_sse_event(event.event_type, event.data):
                        return
            except Exception as exc:
                self._send_sse_event("error", {"error": str(exc)})

        def _stream_ingest(
            self,
            events: Iterable[tuple[GraphEvent, IngestState]],
            state: IngestState,
            *,
            fill_missing_drafts: bool = False,
        ) -> None:
            self._start_sse()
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
                if fill_missing_drafts and connected and state.status != "cancelled":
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
            code = 200 if state.status in {"certified", "rejected", "cancelled"} else (
                202 if state.status == "interrupted" else 422
            )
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
            return self._send_json(_refresh_after_intake(app.workspace_root, saved), code=201)

        def do_POST(self) -> None:
            if not self._trusted_post():
                return self._send_json({"error": "Forbidden"}, code=403)
            route = urlparse(self.path).path
            if route in {"/api/v2/onnx/config", "/api/v2/onnx/reindex", "/api/v2/onnx/scan-folder"}:
                if app.mode != "wiki":
                    self.close_connection = True
                    return self._send_json({"error": "ONNX settings require wiki mode"}, code=403)
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    if route.endswith("/scan-folder"):
                        return self._send_json(scan_onnx_folder(body.get("folderPath", "")))
                    if body.get("expectedRoot") is None:
                        return self._send_json({"error": "expectedRoot is required"}, code=400)
                    if route.endswith("/reindex"):
                        if "passages" in body:
                            if type(body["passages"]) is not bool:
                                raise ValueError("passages must be a boolean")
                            return self._send_json(rebuild_onnx_vectors(app.workspace_root, passages=body["passages"]))
                        return self._send_json(rebuild_onnx_vectors(app.workspace_root))
                    return self._send_json(save_onnx_config(app.workspace_root, body))
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                except RuntimeError as exc:
                    return self._send_json({"error": str(exc)}, code=409)
                except OSError as exc:
                    return self._send_json({"error": str(exc)}, code=500)
            if route == "/api/v2/llm/reasoning":
                # Local only. A company gateway may not expose a model catalog.
                body = self._read_json_body()
                if body is None:
                    return
                model_id = body.get("model")
                if not isinstance(model_id, str) or not model_id.strip():
                    return self._send_json({"error": "model is required"}, code=400)
                try:
                    profile = reasoning_profile({}, model_id.strip(), body.get("reasoningFormat", "auto"))
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(profile)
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
                except PermissionError:
                    if app.mode != "wiki":
                        return self._send_json({"error": "Project mode requires persist=false"}, code=403)
                    return self._send_json({"error": "Cannot save workspace LLM settings"}, code=500)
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
                limit = {"/api/v2/files/upload": 2_100_000, "/api/v2/files/upload-batch": 40_000_000}.get(route, _DEFAULT_JSON_BODY_LIMIT)
                body = self._read_json_body(limit=limit)
                if body is None:
                    return
                try:
                    if route.endswith(("/upload-batch", "/import-folder")):
                        batch = route.endswith("/upload-batch")
                        result = (_upload_batch if batch else _import_folder)(app.workspace_root, body)
                        if result["uploaded" if batch else "imported"]:
                            app.invalidate_raw_board_cache()
                            _refresh_after_intake(app.workspace_root, result)
                        return self._send_json(result)
                    dedupe = _bool_option(body, "dedupeByHash", default=False)
                    result = _upload_file(app.workspace_root, body, dedupe)
                    if not result.get("skipped"):
                        app.invalidate_raw_board_cache()
                        _refresh_after_intake(app.workspace_root, result)
                except (OSError, ValueError) as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json(result, code=200 if result.get("skipped") else 201)
            if route.startswith("/api/v2/conversations/") and route.endswith("/promote"):
                conv_id = route.removeprefix("/api/v2/conversations/").removesuffix("/promote").strip("/")
                if not conv_id:
                    return self._send_json({"error": "Conversation id required"}, code=400)
                body = self._read_json_body()
                if body is None:
                    return
                app.invalidate_raw_board_cache()
                return self._handle_conversation_promote(conv_id, body)
            if route == "/api/v2/lint/run":
                body = self._read_json_body()
                if body is None:
                    return
                graph: WikiLintGraph = app.registry.get("wiki_lint").runner_factory()
                report = graph.run()
                return self._send_json(report.to_record(), code=200)
            if route == "/api/v2/lint/run/stream":
                if self._read_json_body() is None:
                    return
                return self._stream_lint()
            if route == "/api/v2/outlook/messages":
                body = self._read_json_body()
                if body is None:
                    return
                folder = body.get("folder")
                if not isinstance(folder, str) or not folder.strip():
                    return self._send_json({"error": "folder is required"}, code=400)
                days = body.get("days")
                if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0 or days > 36500):
                    return self._send_json({"error": "days must be a non-negative integer or null"}, code=400)
                limit = body.get("limit", 100)
                if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
                    return self._send_json({"error": "limit must be between 1 and 500"}, code=400)
                try:
                    subfolders = _bool_option(body, "subfolders", default=False)
                    subdir_override = body.get("targetSubdir", "")
                    if not isinstance(subdir_override, str):
                        raise ValueError("targetSubdir must be a string")
                    dest_dir, rel_dir = _outlook_destination(app.workspace_root, folder, subdir_override)
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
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
                    return self._send_json({"error": str(exc)}, code=404)
                except RuntimeError as exc:
                    return self._send_json({"error": str(exc)}, code=503)
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)
                return self._send_json({
                    "folder": folder,
                    "outputRelDir": rel_dir,
                    "messages": previews,
                    "errors": fetch_errors,
                })
            if route in {"/api/v2/outlook/export", "/api/v2/outlook/export/stream"}:
                stream_mode = route.endswith("/stream")
                body = self._read_json_body()
                if body is None:
                    return
                if app.mode != "wiki":
                    return self._send_json({"error": "Outlook export is disabled in read-only/project mode"}, code=403)
                folder = body.get("folder")
                if not isinstance(folder, str) or not folder.strip():
                    return self._send_json({"error": "folder is required"}, code=400)
                days = body.get("days")
                if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0 or days > 36500):
                    return self._send_json({"error": "days must be a non-negative integer or null"}, code=400)
                limit = body.get("limit")
                if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000):
                    return self._send_json({"error": "limit must be between 1 and 2000"}, code=400)
                dedup_keys_raw = body.get("dedupKeys")
                dedup_keys: set[str] | None = None
                if dedup_keys_raw is not None:
                    if not isinstance(dedup_keys_raw, list) or not all(isinstance(k, str) and k.strip() for k in dedup_keys_raw):
                        return self._send_json({"error": "dedupKeys must be a list of strings"}, code=400)
                    dedup_keys = {k.strip() for k in dedup_keys_raw}
                min_img = body.get("minImageBytes", 1024)
                if isinstance(min_img, bool) or not isinstance(min_img, int) or not 0 <= min_img <= 5_000_000:
                    return self._send_json({"error": "minImageBytes must be between 0 and 5000000"}, code=400)
                try:
                    subfolders = _bool_option(body, "subfolders", default=False)
                    save_images = _bool_option(body, "saveImages", default=True)
                    enable_ocr = _bool_option(body, "enableOcr", default=False)
                    subdir_override = body.get("targetSubdir", "")
                    if not isinstance(subdir_override, str):
                        raise ValueError("targetSubdir must be a string")
                    dest_dir, rel_dir = _outlook_destination(app.workspace_root, folder, subdir_override)
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=400)

                expected_total = len(dedup_keys) if dedup_keys is not None else limit
                if stream_mode:
                    self._start_sse()
                    self._send_sse_event("start", {"total": expected_total, "outputRelDir": rel_dir})

                def _emit_progress(info: dict[str, Any]) -> None:
                    if stream_mode:
                        self._send_sse_event("progress", {**info, "total": expected_total})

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
                        result = export_messages_to_raw(
                            stream,
                            dest_dir,
                            save_images=save_images,
                            min_image_bytes=min_img,
                            enable_ocr=enable_ocr,
                            on_progress=_emit_progress if stream_mode else None,
                        )
                        fetch_errors = list(svc.fetch_errors)
                except FileNotFoundError as exc:
                    if stream_mode:
                        self._send_sse_event("error", {"error": str(exc)})
                        return
                    return self._send_json({"error": str(exc)}, code=404)
                except RuntimeError as exc:
                    if stream_mode:
                        self._send_sse_event("error", {"error": str(exc)})
                        return
                    return self._send_json({"error": str(exc)}, code=503)
                except (OSError, ValueError) as exc:
                    if stream_mode:
                        self._send_sse_event("error", {"error": str(exc)})
                        return
                    return self._send_json({"error": str(exc)}, code=400)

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
                        self._send_sse_event("phase", {"phase": "indexing", "message": "검색 색인 갱신 중…"})
                    _refresh_after_intake(app.workspace_root, payload)
                if stream_mode:
                    self._send_sse_event("done", payload)
                    return
                return self._send_json(payload, code=200)
            if route == "/api/v2/ingest/cancel":
                body = self._read_json_body()
                if body is None:
                    return
                if app.mode != "wiki":
                    return self._send_json({"error": "Ingest is disabled in read-only/project mode"}, code=403)
                if body.get("expectedRoot") is None:
                    return self._send_json({"error": "expectedRoot is required"}, code=400)
                run_id = body.get("runId")
                if not isinstance(run_id, str) or not run_id.strip():
                    return self._send_json({"error": "runId is required"}, code=400)
                if not app.ingest_controls.cancel(run_id):
                    return self._send_json({"error": "Run is inactive or past the cancellation point"}, code=409)
                return self._send_json({"runId": run_id, "status": "cancelling"}, code=202)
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
                try:
                    history = app.store.chat_context(conversation_id, str(app.workspace_root))
                except ValueError as exc:
                    return self._send_json({"error": str(exc)}, code=409)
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
                    history=history,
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
