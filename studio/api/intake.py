"""Safe workspace file intake, upload, folder import, and extraction helpers."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
from itertools import count
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from typing import Any
import uuid

from studio.core.extra_index import refresh_extra
from studio.core.extractors import (
    ALL_INTAKE_EXTS,
    CONVERTIBLE_SOURCE_EXTS,
    MAX_BINARY_FILE_BYTES,
    OCRProvider,
    TEXT_SOURCE_EXTS,
    body_digest_matches,
    companion_extracted_relpath,
    extract_to_markdown,
    extraction_issues,
    parse_original_source_meta,
)
from studio.core.onnx_config import _check_index_paths, _ensure_schema, onnx_reindex_writer, queue_onnx_refresh
from studio.core.retrieval import WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index
from studio.core.safe_files import open_directory as _open_directory, read_regular_file as _read_intake_file

_IGNORED_DIRS = frozenset({".git", "state", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"})
_ALLOWED_EXTS = TEXT_SOURCE_EXTS
_MAX_RAW_BYTES = 30_000_000
_INTAKE_LOCKS = tuple(threading.Lock() for _ in range(32))
_MAX_FILE_BYTES = 2_000_000
_PICKER_UNAVAILABLE = "이 환경에서는 기본 폴더 선택 창을 사용할 수 없습니다. 경로를 직접 입력해 주세요."
_SLUG_RE = re.compile(r"[^a-zA-Z0-9가-힣_-]+")
_RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _server_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("studio.api.server")
    return getattr(mod, name, default) if mod is not None else default


def _relative_path(value: str) -> Path:
    if (
        not isinstance(value, str)
        or any(c in value for c in ("\\", ":", "\x00"))
        or any(p in {"", ".", ".."} for p in value.split("/"))
    ):
        raise ValueError("Unsafe relative path")
    return Path(value)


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


def _intake_segment(value: str) -> str:
    segment = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value).strip()
    if (
        not segment
        or segment.startswith(".")
        or segment.endswith(".")
        or re.search(r'[/\\:<>"|?*]', segment)
        or segment.split(".")[0].rstrip().upper() in _RESERVED_FILENAMES
    ):
        raise ValueError("Unsafe file or directory name")
    return segment


def _bool_option(body: dict[str, Any], key: str, *, default: bool) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _intake_limit(path: Path) -> int:
    return MAX_BINARY_FILE_BYTES if path.suffix.lower() in CONVERTIBLE_SOURCE_EXTS else _MAX_FILE_BYTES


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


def _extraction_details(root: Path, relative: str, meta: dict[str, Any] | None, *,
                        ocr_id: str | None = None) -> dict[str, Any]:
    """The live original and companion determine whether the displayed extraction is usable."""
    try:
        issues = extraction_issues(root, relative, ocr_id=ocr_id)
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


def _store_intake_file(root: Path, relative: Path, data: bytes, dedupe: bool, *,
                       ocr_provider: OCRProvider | None = None) -> dict[str, Any]:
    digest = hashlib.sha256(data).hexdigest()
    convertible = relative.suffix.lower() in CONVERTIBLE_SOURCE_EXTS
    ocr_id = ocr_provider.identity if ocr_provider else None
    extract_fn = _server_attr("extract_to_markdown", extract_to_markdown)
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
            result.update(
                path=companion_extracted_relpath(rel),
                originalPath=rel,
                sourceFormat=relative.suffix[1:].lower(),
            )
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
                if not (
                    existing
                    and previous_meta
                    and previous_meta["original_source"] == rel
                    and previous_meta.get("original_sha256") == digest
                    and body_digest_matches(prior_text)
                ):
                    # An old unverified companion or a user's edits must survive re-import.
                    continue
                if previous_meta.get("extraction_status") == "complete":
                    details = _extraction_details(root, result["path"], previous_meta, ocr_id=ocr_id)
                    if not details["extractionIssues"]:
                        return {
                            **result,
                            **details,
                            "skipped": True,
                            "sha256": "sha256:" + hashlib.sha256(previous).hexdigest(),
                        }

            # Extract from the exact submitted snapshot, never reopen a swappable workspace path in a converter.
            with tempfile.TemporaryDirectory() as staging:
                snapshot = Path(staging) / name
                snapshot.write_bytes(data)
                if ocr_provider is None:
                    extraction = extract_fn(snapshot, rel)
                else:
                    extraction = extract_fn(snapshot, rel, ocr_provider=ocr_provider)
            markdown = extraction["markdown"].encode("utf-8")
            if (
                previous_meta
                and previous_meta.get("extraction_status") == "complete"
                and extraction["extractionStatus"] != "complete"
            ):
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
            return {**result, **_extraction_details(root, result["path"], meta, ocr_id=ocr_id)}


def _upload_file(root: Path, body: dict[str, Any], dedupe: bool, *,
                       ocr_provider: OCRProvider | None = None) -> dict[str, Any]:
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
    return _store_intake_file(root, Path("raw/inbox") / relative, data, dedupe, ocr_provider=ocr_provider)


def _record_intake(report: dict, category: str, entry: dict) -> None:
    if entry.get("skipped"):
        skipped = {"path": entry["path"], "sha256": entry["sha256"], "reason": "duplicate_hash"}
        if "originalPath" in entry:
            skipped.update({key: value for key, value in entry.items() if key != "skipped"})
        report["skipped"].append(skipped)
    else:
        report[category].append(entry)


def _refresh_after_intake(root: Path, result: dict, *, async_vector: bool = False) -> dict:
    """Refresh search after the import commits, preserving the saved files on failure."""
    raw_refresh = WikiBootstrapBinding.refresh_raw_fts_index(root)
    if raw_refresh["status"] != "skipped":
        result["rawIndexRefresh"] = raw_refresh

    if async_vector:
        try:
            if WikiBootstrapBinding.is_semantic_configured(root):
                def refresh(progress):
                    report = _refresh_intake_vectors(root, {}, raw_refresh, on_progress=progress)
                    return report.get("vectorRefresh", {"status": "off"})

                queue_onnx_refresh(root, refresh)
                result["vectorRefresh"] = {"status": "queued", "background": True}
        except Exception:
            result["vectorRefresh"] = {"status": "error", "reason": "reindex_required"}
        return result
    with onnx_reindex_writer(root):
        return _refresh_intake_vectors(root, result, raw_refresh)


def _refresh_intake_vectors(root: Path, result: dict, raw_refresh: dict, *, on_progress=None) -> dict:
    refresh_fn = _server_attr("refresh_extra", refresh_extra)
    try:
        if (root / "state/wiki_index.sqlite").is_file():
            _check_index_paths(root)
            try:
                if on_progress is None:
                    refreshed = refresh_fn(root)
                else:
                    def progress(**counts):
                        on_progress({
                            "stage": "extra", "stageIndex": 1, "stageTotal": 1,
                            "label": "원문·추가 위키 벡터 생성 중", **counts,
                        })

                    progress(completed=0, total=None)
                    refreshed = refresh_fn(root, on_progress=progress, background=True)
            except Exception as exc:
                mod = WikiBootstrapBinding._load_module(root)
                if mod is None or not isinstance(exc, (mod.IndexStateError, mod.indexer.RebuildError)):
                    raise
            else:
                if refreshed["status"] != "off":
                    result["vectorRefresh"] = refreshed
                return result
        elif not WikiBootstrapBinding.is_semantic_configured(root):
            return result

        _ensure_schema(root)
        recovered = (
            refresh_wiki_retrieval_index(root, on_progress=on_progress, background=True)
            if on_progress is not None else refresh_wiki_retrieval_index(root)
        )
        if "rawIndexRefresh" in recovered and raw_refresh["status"] != "refreshed":
            result["rawIndexRefresh"] = recovered["rawIndexRefresh"]
        extra = recovered.get("extra")
        if recovered["status"] == "refreshed" and extra and extra["status"] in ("ready", "empty"):
            result["vectorRefresh"] = extra
        else:
            result["vectorRefresh"] = {"status": "error", "reason": "reindex_required"}
    except Exception:
        result["vectorRefresh"] = {"status": "error", "reason": "reindex_required"}
    return result


def _upload_batch(root: Path, body: dict, *, ocr_provider: OCRProvider | None = None) -> dict:
    files = body.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 200 or not all(isinstance(f, dict) for f in files):
        raise ValueError("files must contain between 1 and 200 objects")
    dedupe = _bool_option(body, "dedupeByHash", default=True)
    report = {"uploaded": [], "skipped": [], "failed": []}
    for item in files:
        try:
            _record_intake(report, "uploaded", _upload_file(root, item, dedupe, ocr_provider=ocr_provider))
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


def _import_folder(root: Path, body: dict, *, ocr_provider: OCRProvider | None = None) -> dict:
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
        dirs[:] = sorted(
            d
            for d in dirs
            if recursive and not d.startswith(".") and d not in _IGNORED_DIRS and not _linked_directory(current / d)
        )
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
                item = _store_intake_file(root, target, data, dedupe, ocr_provider=ocr_provider)
                _record_intake(report, "imported", item)
            except (OSError, ValueError) as exc:
                report["failed"].append({"name": relative.as_posix(), "error": str(exc)})
        if truncated:
            break
    return {
        **report,
        "importRoot": import_root.as_posix(),
        "truncated": truncated,
        "summary": {k: len(v) for k, v in report.items()},
    }


def _pick_native_folder() -> str:
    if sys.platform == "darwin":
        command = [
            "/usr/bin/osascript",
            "-e",
            '''activate
try
    return POSIX path of (choose folder with prompt "가져올 폴더를 선택하세요")
on error number -128
    return ""
end try''',
        ]
    elif sys.platform == "win32" and (powershell := shutil.which("powershell.exe")):
        command = [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-Command",
            '''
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
} finally { $dialog.Dispose() }''',
        ]
    else:
        raise NotImplementedError(_PICKER_UNAVAILABLE)
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=120, check=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise NotImplementedError(_PICKER_UNAVAILABLE) from None
    return result.stdout.rstrip("\r\n")
