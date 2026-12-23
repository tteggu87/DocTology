#!/usr/bin/env python3
"""Standalone Windows Classic Outlook -> Markdown exporter for DocTology Studio v2.

Reads mail directly from a locally logged-in Classic Outlook desktop client via
MAPI COM (`win32com.client.Dispatch("Outlook.Application") -> GetNamespace("MAPI")`)
and writes Studio v2-ready Markdown files (plus optional local `assets/` images
with rewritten `cid:` links and optional local OCR text) into a `raw/` directory.

Zero runtime dependency on `studio/`. Requires `pywin32` on Windows (and
optionally `html2text` for richer HTML-to-Markdown conversion; falls back to
Python stdlib `html.parser` when `html2text` is absent).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape, unescape
from html.parser import HTMLParser
import importlib
import importlib.util
import json
import os
from pathlib import Path
import queue
import re
import stat
import sys
import tempfile
import threading
from time import perf_counter
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import unquote
from uuid import uuid4

# MAPI constants & property tags (Classic Outlook Object Model)
OL_CLASS_MAIL = 43
OL_MAIL_ITEM = 0
OL_ATTACH_BY_VALUE = 1
OL_ATTACH_EMBEDDED_ITEM = 5
OL_ATTACH_OLE = 6
PR_ATTACH_CONTENT_ID = "http://schemas.microsoft.com/mapi/proptag/0x3712001F"
PR_ATTACH_CONTENT_LOCATION = "http://schemas.microsoft.com/mapi/proptag/0x3713001F"
PR_ATTACH_FLAGS = "http://schemas.microsoft.com/mapi/proptag/0x37140003"
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001F"
PR_CONTENT_COUNT = "http://schemas.microsoft.com/mapi/proptag/0x36020003"
PR_CONTENT_UNREAD = "http://schemas.microsoft.com/mapi/proptag/0x36030003"
PR_MESSAGE_DELIVERY_TIME = "http://schemas.microsoft.com/mapi/proptag/0x0E060040"
PR_HASATTACH = "http://schemas.microsoft.com/mapi/proptag/0x0E1B000B"
PR_SENDER_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x5D01001F"
PR_SENDER_EMAIL_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x0C1F001F"
PR_SENDER_ADDRTYPE = "http://schemas.microsoft.com/mapi/proptag/0x0C1E001F"
PR_INTERNET_MESSAGE_ID = "http://schemas.microsoft.com/mapi/proptag/0x1035001F"
PR_SUBJECT = "http://schemas.microsoft.com/mapi/proptag/0x0037001F"
PR_SENDER_NAME = "http://schemas.microsoft.com/mapi/proptag/0x0C1A001F"
PR_DISPLAY_TO = "http://schemas.microsoft.com/mapi/proptag/0x0E04001F"
PR_DISPLAY_CC = "http://schemas.microsoft.com/mapi/proptag/0x0E03001F"
PR_CONVERSATION_TOPIC = "http://schemas.microsoft.com/mapi/proptag/0x0070001F"
PR_DEPARTMENT_NAME = "http://schemas.microsoft.com/mapi/proptag/0x3A18001F"

_MAIL_META_PROPS = (
    PR_SUBJECT,
    PR_SENDER_NAME,
    PR_SENDER_ADDRTYPE,
    PR_SENDER_EMAIL_ADDRESS,
    PR_SENDER_SMTP_ADDRESS,
    PR_DISPLAY_TO,
    PR_DISPLAY_CC,
    PR_CONVERSATION_TOPIC,
    PR_INTERNET_MESSAGE_ID,
    PR_HASATTACH,
)
_ATTACH_META_PROPS = (
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_CONTENT_LOCATION,
    PR_ATTACH_FLAGS,
)
_EX_SMTP_CACHE_MAX = 10_000
_EX_SMTP_CACHE_LOCK = threading.Lock()
_EX_DEPT_CACHE_LOCK = threading.Lock()
_HTML2TEXT_TLS = threading.local()
_OUTLOOK_HTML_BLOAT_RE = re.compile(
    r"<(head|script|style|noscript|title|xml)\b[^>]*>.*?</\1\s*>"
    r"|<!--\[if\s+gte\s+mso\s+\d+\]>.*?<!\[endif\]-->",
    re.IGNORECASE | re.DOTALL,
)

_PREVIEW_COLUMNS = (
    "EntryID", "Subject", "SenderName", PR_MESSAGE_DELIVERY_TIME, "MessageClass", PR_HASATTACH,
    PR_SENDER_SMTP_ADDRESS, PR_SENDER_EMAIL_ADDRESS, PR_SENDER_ADDRTYPE, PR_INTERNET_MESSAGE_ID,
)

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
DOCUMENT_ATTACHMENT_EXTS = frozenset({
    ".pdf", ".docx", ".doc", ".pptx", ".xlsx", ".xls", ".hwp", ".hwpx", ".hml", ".hwpml",
    ".rtf", ".csv", ".txt", ".md", ".html", ".htm",
})
MAX_ATTACHMENT_BYTES = 25_000_000
MAX_MARKDOWN_BYTES = 2_000_000  # Studio v2 retrieval's UTF-8 document limit.
_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_UNSAFE_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_INVISIBLE_HTML_RE = re.compile(
    r"<!--.*?(?:-->|$)|<(head|script|style|noscript|title)\b[^>]*>.*?(?:</\1\s*>|$)",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"""<(?:[^>"']|"[^"]*"|'[^']*')*>""")
_SRC_ATTR_RE = re.compile(
    r"""(?<![\w-])src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_ALT_ATTR_RE = re.compile(
    r"""(?<![\w-])alt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_CID_MD_RE = re.compile(r"!\[([^\]]*)\]\((cid:[^)\s]+)\)", re.IGNORECASE)
_FRONTMATTER_ENTRY_RE = re.compile(r'^outlook_entry_id:\s*"?([^"\r\n]+)"?\s*$', re.MULTILINE)
_FRONTMATTER_KEY_RE = re.compile(r'^outlook_dedup_key:[ \t]*"?(sha256:[a-f0-9]{64})"?[ \t]*$', re.MULTILINE)
_FRONTMATTER_MSGID_RE = re.compile(r'^internet_message_id:[ \t]*"?([^"\r\n]+)"?[ \t]*$', re.MULTILINE)
_FRONTMATTER_FROM_RE = re.compile(r'^from:[ \t]*"?([^"\r\n]*)"?[ \t]*$', re.MULTILINE)
_FRONTMATTER_SUBJECT_RE = re.compile(r'^subject:[ \t]*"?([^"\r\n]*)"?[ \t]*$', re.MULTILINE)
_FRONTMATTER_RECEIVED_RE = re.compile(r'^received_at:[ \t]*"?([^"\r\n]+)"?[ \t]*$', re.MULTILINE)
_EMAIL_IN_BRACKETS_RE = re.compile(r"<([^<>\s]+@[^<>\s]+)>")
_INDEX_FILENAME = ".outlook_export_index.json"


@dataclass(frozen=True, slots=True)
class FolderInfo:
    """Metadata for one Classic Outlook MAPI folder."""

    store_name: str
    full_path: str
    name: str
    item_count: int
    unread_count: int = 0
    entry_id: str = ""
    store_id: str = ""
    depth: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "storeName": self.store_name,
            "fullPath": self.full_path,
            "name": self.name,
            "itemCount": self.item_count,
            "unreadCount": self.unread_count,
            "entryId": self.entry_id,
            "storeId": self.store_id,
            "depth": self.depth,
        }


@dataclass(slots=True)
class AttachmentData:
    """Portable attachment data. Never retains an Outlook COM proxy."""

    filename: str
    content_id: str = ""
    content_location: str = ""
    is_inline: bool = False
    size: int = 0
    attach_type: int = OL_ATTACH_BY_VALUE
    content_bytes: bytes | None = None
    staged_path: Path | None = None
    oversized: bool = False

    @property
    def suffix(self) -> str:
        return Path(self.filename).suffix.lower()

    @property
    def is_image(self) -> bool:
        return self.suffix in IMAGE_EXTS

    @property
    def is_document(self) -> bool:
        return self.suffix in DOCUMENT_ATTACHMENT_EXTS

    def read_bytes(self) -> bytes:
        if self.content_bytes is not None:
            return self.content_bytes
        if self.staged_path is not None:
            return self.staged_path.read_bytes()
        raise ValueError(f"No attachment data: {self.filename}")


@dataclass(slots=True)
class EmailMessage:
    """Normalized representation of a Classic Outlook MailItem."""

    entry_id: str
    store_id: str
    folder_path: str
    subject: str
    sender_name: str = ""
    sender_email: str = ""
    sender_department: str = ""
    to: str = ""
    cc: str = ""
    received_at: datetime | None = None
    conversation_id: str = ""
    conversation_topic: str = ""
    body_html: str = ""
    body_text: str = ""
    attachments: list[AttachmentData] = field(default_factory=list)
    internet_message_id: str = ""

    @property
    def dedup_key(self) -> str:
        raw = f"{self.store_id}:{self.entry_id}" if self.store_id else self.entry_id
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def message_id_key(self) -> str:
        return _message_id_key_for(self.internet_message_id)

    @property
    def meta_fingerprint(self) -> str:
        return _meta_fingerprint_for(self.sender_email or self.sender_name, self.subject, self.received_at)

    @property
    def lookup_keys(self) -> tuple[str, ...]:
        keys = [self.dedup_key, f"legacy:{self.entry_id}"]
        if self.message_id_key:
            keys.append(self.message_id_key)
        if self.meta_fingerprint:
            keys.append(self.meta_fingerprint)
        return tuple(keys)


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Outcome summary for an export batch."""

    output_dir: str
    scanned: int = 0
    exported: int = 0
    skipped: int = 0
    failed: int = 0
    images_saved: int = 0
    attachments_saved: int = 0
    exported_files: tuple[str, ...] = ()
    exported_by_key: tuple[tuple[str, str], ...] = ()
    errors: tuple[dict[str, str], ...] = ()
    index_error: str = ""
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "outputDir": self.output_dir,
            "scanned": self.scanned,
            "exported": self.exported,
            "skipped": self.skipped,
            "failed": self.failed,
            "imagesSaved": self.images_saved,
            "attachmentsSaved": self.attachments_saved,
            "exportedFiles": list(self.exported_files),
            "exportedByKey": dict(self.exported_by_key),
            "errors": list(self.errors),
            "indexError": self.index_error,
            "cancelled": self.cancelled,
        }


def sanitize_filename(name: str, *, fallback: str = "untitled", max_len: int = 80) -> str:
    """Make a Windows/macOS/Linux-safe filename component without path traversal."""
    cleaned = _UNSAFE_FS_RE.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        suffix = Path(cleaned).suffix
        if suffix and len(suffix) <= 12:
            cleaned = cleaned[: max(1, max_len - len(suffix))].rstrip(" .") + suffix
        else:
            cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def _normalize_dt(value: Any) -> datetime | None:
    """Convert Outlook COM datetime / ISO string / Python datetime into UTC-aware datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if isinstance(value, datetime):
        # pywintypes.datetime is a datetime subclass; normalize via components to drop COM quirks.
        tz = value.tzinfo
        base = datetime(
            value.year, value.month, value.day,
            value.hour, value.minute, value.second, value.microsecond,
            tzinfo=tz, fold=value.fold,
        )
        return base.astimezone(timezone.utc) if tz is not None else base.replace(tzinfo=timezone.utc)
    return None


def _probe_module(name: str, *, load: bool = False) -> tuple[bool, str]:
    try:
        spec = importlib.util.find_spec(name)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if spec is None:
        return False, ""
    if not load:
        return True, ""
    try:
        importlib.import_module(name)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def outlook_availability() -> dict[str, Any]:
    """Report whether this host can connect to Windows Classic Outlook via MAPI COM."""
    is_windows = sys.platform == "win32"
    pywin32_error = ""
    if is_windows:
        ok_com, err_com = _probe_module("pythoncom", load=True)
        ok_client, err_client = _probe_module("win32com.client", load=True)
        has_pywin32 = ok_com and ok_client
        pywin32_error = err_com or err_client
    else:
        has_pywin32 = False
    has_html2text, _ = _probe_module("html2text", load=False)
    if not is_windows:
        reason = "로컬 Classic Outlook 연동은 Windows 환경에서만 사용할 수 있습니다."
    elif not has_pywin32:
        if pywin32_error:
            reason = (
                f"pywin32 런타임을 불러오지 못했습니다 ({pywin32_error}). "
                "Windows 설치본을 다시 빌드하거나 pywin32 설치 상태를 확인하세요."
            )
        elif getattr(sys, "frozen", False):
            reason = (
                "이 데스크톱 설치본에 pywin32가 포함되지 않았습니다. "
                "최신 Build-Studio-Windows.bat로 다시 빌드해 주세요."
            )
        else:
            reason = "pywin32가 설치되어 있지 않습니다. Windows 환경에서 `pip install pywin32`로 설치하세요."
    else:
        reason = "Windows Classic Outlook 연동 준비됨"
    return {
        "available": bool(is_windows and has_pywin32),
        "platform": sys.platform,
        "pywin32": has_pywin32,
        "html2text": has_html2text,
        "reason": reason,
    }


def target_subdir_for_folder(folder_path: str) -> str:
    """Build a safe subdirectory name under raw/outlook/ from an Outlook folder path."""
    parts = [p for p in _normalize_folder_path(folder_path).split("/") if p]
    # Drop the leading store name (e.g. email address) when a subfolder name exists.
    tail = parts[1:] if len(parts) > 1 else parts
    cleaned = [re.sub(r"[\s%#()]+", "_", sanitize_filename(p, fallback="mail", max_len=28)).strip("_") for p in tail]
    slug = "_".join(c for c in cleaned if c)
    return sanitize_filename(slug, fallback="inbox", max_len=60)


def _dedup_key_for(store_id: str, entry_id: str) -> str:
    raw = f"{store_id}:{entry_id}" if store_id else entry_id
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_internet_message_id(raw: Any) -> str:
    text = _text_property(raw).strip()
    if text.startswith("<") and text.endswith(">") and len(text) > 2:
        text = text[1:-1].strip()
    return text.casefold()


def _message_id_key_for(raw: Any) -> str:
    norm = _normalize_internet_message_id(raw)
    if not norm:
        return ""
    return "msgid:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _normalize_sender_for_fingerprint(raw: Any) -> str:
    text = _text_property(raw).strip()
    if not text:
        return ""
    match = _EMAIL_IN_BRACKETS_RE.search(text)
    if match:
        return match.group(1).strip().casefold()
    return re.sub(r"\s+", " ", text).casefold()


def _meta_fingerprint_for(sender: Any, subject: Any, received_at: datetime | str | None) -> str:
    if isinstance(received_at, str):
        raw_dt = received_at.strip()
        if not raw_dt:
            return ""
        try:
            dt = _normalize_dt(datetime.fromisoformat(raw_dt))
        except ValueError:
            return ""
    else:
        dt = _normalize_dt(received_at)
    if dt is None:
        return ""
    norm_sender = _normalize_sender_for_fingerprint(sender)
    norm_subject = re.sub(r"\s+", " ", _text_property(subject)).strip().casefold()
    if not (norm_sender or norm_subject):
        return ""
    utc_sec = dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    payload = f"{norm_sender}\x1f{norm_subject}\x1f{utc_sec}"
    return "meta:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _item_internet_message_id(item: Any) -> str:
    accessor = getattr(item, "PropertyAccessor", None)
    value = _text_property(_safe_com_prop(accessor, PR_INTERNET_MESSAGE_ID, ""))
    if not value:
        value = _text_property(getattr(item, "InternetMessageID", ""))
    return value


def _extended_skip_modes(skip_keys: set[str] | None) -> tuple[bool, bool]:
    for key in skip_keys or ():
        if key.startswith("meta:"):
            return True, True
    return any(key.startswith("msgid:") for key in skip_keys or ()), False


def _matches_extended_skip(
    item: Any,
    skip_keys: set[str],
    *,
    received_at: datetime | None,
    ex_smtp_cache: dict[str, str],
    match_metadata: bool,
) -> bool:
    msgid_key = _message_id_key_for(_item_internet_message_id(item))
    if msgid_key and msgid_key in skip_keys:
        return True
    if match_metadata:
        subject = _text_property(getattr(item, "Subject", "")) or "(제목 없음)"
        sender = _resolve_sender_email(item, ex_smtp_cache) or _text_property(getattr(item, "SenderName", ""))
        meta_key = _meta_fingerprint_for(sender, subject, received_at)
        if meta_key and meta_key in skip_keys:
            return True
    return False


def _normalize_folder_path(path: str) -> str:
    parts = [part.strip() for part in path.replace("\\", "/").split("/") if part.strip()]
    return "/".join(parts)


def dedupe_folder_paths(folder_paths: Iterable[str], *, include_subfolders: bool = False) -> list[str]:
    paths: dict[str, str] = {}
    for folder_path in folder_paths:
        normalized = _normalize_folder_path(folder_path)
        if not normalized:
            raise ValueError("Folder path must not be empty")
        paths.setdefault(normalized.casefold(), normalized)
    if not include_subfolders:
        return list(paths.values())
    return [
        path for key, path in paths.items()
        if not any(key[:index] in paths for index, char in enumerate(key) if char == "/")
    ]


_LINK_REPARSE_TAGS = frozenset({
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
})


def _is_link_reparse_point(info: os.stat_result) -> bool:
    """Distinguish NTFS symlinks/junctions from non-link reparse points such as OneDrive cloud folders."""
    attrs = getattr(info, "st_file_attributes", 0)
    if not (isinstance(attrs, int) and (attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))):
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    if isinstance(tag, int) and tag != 0:
        return tag in _LINK_REPARSE_TAGS
    return True


def _check_output_path(path: Path, *, directory: bool = False) -> bool:
    """Reject symlinks and Windows symlink/junction reparse points while allowing OneDrive cloud folders."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or _is_link_reparse_point(info):
        raise ValueError(f"Linked output path is forbidden: {path}")
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise ValueError(f"Unexpected output path type: {path}")
    return True


def _check_output_dir(directory: Path) -> None:
    # Check parents first so a linked folder cannot redirect checks on its children.
    for part in (*reversed(directory.parents), directory):
        if sys.platform == "darwin" and part in (Path("/var"), Path("/tmp")) and part != directory:
            # macOS maps these system directories to /private.
            if part.resolve() == Path("/private") / part.name:
                continue
        _check_output_path(part, directory=True)


def atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    fsync: bool = True,
    validate_dir: bool = True,
) -> None:
    """Write bytes atomically in the target directory with optional fsync + os.replace."""
    if validate_dir:
        _check_output_dir(target.parent)
    _check_output_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(target.parent),
            prefix=".outlook-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(target))
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_text(
    target: Path,
    text: str,
    *,
    fsync: bool = True,
    validate_dir: bool = True,
) -> None:
    atomic_write_bytes(target, text.encode("utf-8"), fsync=fsync, validate_dir=validate_dir)


def _yaml_quote(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _normalize_cid(value: str) -> str:
    cleaned = unquote((value or "").strip())
    if cleaned.lower().startswith("cid:"):
        cleaned = cleaned[4:]
    cleaned = cleaned.strip("<>").strip()
    return cleaned.lower()


def _safe_com_prop(accessor: Any, prop_tag: str, default: Any = "") -> Any:
    if accessor is None:
        return default
    try:
        val = accessor.GetProperty(prop_tag)
        return default if val is None else val
    except Exception:
        return default


def _safe_com_props(accessor: Any, prop_tags: tuple[str, ...]) -> tuple[Any, ...] | None:
    if accessor is None:
        return None
    try:
        get_props = getattr(accessor, "GetProperties", None)
        if not callable(get_props):
            return None
        values = get_props(list(prop_tags))
    except Exception:
        return None
    if isinstance(values, (tuple, list)) and len(values) == len(prop_tags):
        return tuple(values)
    return None


def _text_property(value: Any) -> str:
    # MAPI can return a numeric error in place of a missing string.
    return value.strip() if isinstance(value, str) else ""


def _store_ex_cache(ex_cache: dict[str, str] | None, raw_addr: str, resolved: str) -> None:
    if ex_cache is None or not raw_addr or not resolved:
        return
    with _EX_SMTP_CACHE_LOCK:
        existing = ex_cache.get(raw_addr)
        # Never overwrite a resolved SMTP address with an unresolved raw Exchange DN.
        if existing and "@" in existing and "@" not in resolved:
            return
        if len(ex_cache) >= _EX_SMTP_CACHE_MAX and raw_addr not in ex_cache:
            try:
                del ex_cache[next(iter(ex_cache))]
            except (StopIteration, KeyError):
                pass
        ex_cache[raw_addr] = resolved


def _resolve_sender_email(
    item: Any,
    ex_cache: dict[str, str] | None = None,
    *,
    sender_type: str | None = None,
    raw_addr: str | None = None,
    preloaded_smtp: str | None = None,
    ex_dept_cache: dict[str, str] | None = None,
) -> str:
    resolved_type = (
        sender_type.strip().upper()
        if isinstance(sender_type, str) and sender_type.strip()
        else _text_property(getattr(item, "SenderEmailType", "")).upper()
    )
    resolved_raw = (
        raw_addr.strip()
        if isinstance(raw_addr, str) and raw_addr.strip()
        else _text_property(getattr(item, "SenderEmailAddress", ""))
    )
    if resolved_type != "EX":
        return resolved_raw

    # A valid per-message SMTP property already loaded via GetProperties() takes precedence at zero COM cost.
    smtp = preloaded_smtp.strip() if isinstance(preloaded_smtp, str) else ""
    if smtp:
        _store_ex_cache(ex_cache, resolved_raw, smtp)
        return smtp

    cached: str | None = None
    if ex_cache is not None and resolved_raw:
        with _EX_SMTP_CACHE_LOCK:
            cached = ex_cache.get(resolved_raw)
        if cached and "@" in cached:
            return cached

    if preloaded_smtp is None:
        try:
            accessor = getattr(item, "PropertyAccessor", None)
        except Exception:
            accessor = None
        smtp = _text_property(_safe_com_prop(accessor, PR_SENDER_SMTP_ADDRESS))
        if smtp:
            _store_ex_cache(ex_cache, resolved_raw, smtp)
            return smtp

    # Avoid hammering offline GAL lookups when this EX DN already failed resolution.
    if cached:
        return cached

    sender = None
    department = ""
    dept_checked = False
    try:
        sender = item.Sender
        ex_user = sender.GetExchangeUser()
        smtp = _text_property(ex_user.PrimarySmtpAddress)
        if ex_dept_cache is not None:
            department = _text_property(getattr(ex_user, "Department", ""))
            dept_checked = True
    except Exception:
        pass
    if sender is not None and not smtp:
        try:
            smtp = _text_property(_safe_com_prop(sender.PropertyAccessor, PR_SMTP_ADDRESS))
        except Exception:
            pass
    if ex_dept_cache is not None and sender is not None and (dept_checked or resolved_raw not in ex_dept_cache):
        if not department:
            try:
                department = _text_property(
                    _safe_com_prop(getattr(sender, "PropertyAccessor", None), PR_DEPARTMENT_NAME)
                )
            except Exception:
                pass
        _store_ex_dept_cache(ex_dept_cache, resolved_raw, department)
    resolved = smtp or resolved_raw
    _store_ex_cache(ex_cache, resolved_raw, resolved)
    return resolved


def _store_ex_dept_cache(ex_dept_cache: dict[str, str] | None, key: str, department: str) -> None:
    if ex_dept_cache is None or not key:
        return
    with _EX_DEPT_CACHE_LOCK:
        if len(ex_dept_cache) >= _EX_SMTP_CACHE_MAX and key not in ex_dept_cache:
            try:
                del ex_dept_cache[next(iter(ex_dept_cache))]
            except (StopIteration, KeyError):
                pass
        ex_dept_cache[key] = department


def _resolve_sender_department(
    item: Any,
    ex_dept_cache: dict[str, str] | None = None,
    *,
    sender_type: str | None = None,
    raw_addr: str | None = None,
    sender_email: str = "",
) -> str:
    """Look up Exchange GAL/OAB department once per sender (caching empty results too)."""
    resolved_raw = (
        raw_addr.strip()
        if isinstance(raw_addr, str) and raw_addr.strip()
        else _text_property(getattr(item, "SenderEmailAddress", ""))
    )
    cache_key = resolved_raw or (sender_email or "").strip().casefold()
    if ex_dept_cache is not None and cache_key:
        with _EX_DEPT_CACHE_LOCK:
            if cache_key in ex_dept_cache:
                return ex_dept_cache[cache_key]

    resolved_type = (
        sender_type.strip().upper()
        if isinstance(sender_type, str) and sender_type.strip()
        else _text_property(getattr(item, "SenderEmailType", "")).upper()
    )
    if resolved_type != "EX":
        _store_ex_dept_cache(ex_dept_cache, cache_key, "")
        return ""

    department = ""
    sender = None
    try:
        sender = item.Sender
    except Exception:
        sender = None
    if sender is not None:
        try:
            ex_user = sender.GetExchangeUser()
            if ex_user is not None:
                department = _text_property(getattr(ex_user, "Department", ""))
        except Exception:
            pass
        if not department:
            try:
                department = _text_property(
                    _safe_com_prop(getattr(sender, "PropertyAccessor", None), PR_DEPARTMENT_NAME)
                )
            except Exception:
                pass
    _store_ex_dept_cache(ex_dept_cache, cache_key, department)
    return department


def _folder_counts(folder: Any) -> tuple[int, int]:
    try:
        total, unread = folder.PropertyAccessor.GetProperties([PR_CONTENT_COUNT, PR_CONTENT_UNREAD])
        if all(type(count) is int and 0 <= count <= 0x7FFFFFFF for count in (total, unread)):
            return total, unread
    except Exception:
        pass
    try:
        total = int(folder.Items.Count)
    except Exception:
        total = 0
    try:
        unread = int(getattr(folder, "UnReadItemCount", 0) or 0)
    except Exception:
        unread = 0
    return total, unread


def _is_mail_folder(folder: Any) -> bool:
    try:
        item_type = getattr(folder, "DefaultItemType", None)
    except Exception:
        return True
    return not isinstance(item_type, int) or item_type == OL_MAIL_ITEM


def _date_cutoffs(
    since_days: int | None, since: datetime | None, until: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    if since_days is not None:
        if since_days < 0:
            raise ValueError("since_days must be >= 0")
        if since is not None:
            raise ValueError("Specify either since_days or since, not both")
        since = datetime.now(timezone.utc) - timedelta(days=since_days)
    return _normalize_dt(since), _normalize_dt(until)


def _within_cutoffs(received: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if received is None:
        return since is None and until is None
    return (since is None or since <= received) and (until is None or received <= until)


def _preview_table(folder: Any) -> Any:
    """Open an unfiltered MAPI table with explicit UTC delivery-time and sender columns."""
    table = folder.GetTable()
    columns = table.Columns
    columns.RemoveAll()
    for name in _PREVIEW_COLUMNS:
        columns.Add(name)
    return table


def _row_values(row: Any) -> tuple[Any, ...]:
    get_values = getattr(row, "GetValues", None)
    if callable(get_values):
        values = tuple(get_values())
        if len(values) == len(_PREVIEW_COLUMNS):
            return values
    item_getter = getattr(row, "Item", None)
    if callable(item_getter):
        return tuple(item_getter(name) for name in _PREVIEW_COLUMNS)
    if callable(row):
        return tuple(row(name) for name in _PREVIEW_COLUMNS)
    return tuple(row[name] for name in _PREVIEW_COLUMNS)


def _normalize_table_batch(batch: Any) -> list[tuple[Any, ...]]:
    """Transpose Microsoft Outlook Table.GetArray() column-major 2D SAFEARRAYs into row tuples."""
    ncols = len(_PREVIEW_COLUMNS)
    if not batch:
        return []
    seq = tuple(batch)
    if len(seq) != ncols or not all(isinstance(col, (tuple, list)) for col in seq):
        raise ValueError("Unexpected Outlook Table.GetArray() column-major shape")
    col_lengths = {len(col) for col in seq}
    if len(col_lengths) != 1:
        raise ValueError("Inconsistent column lengths in Outlook Table.GetArray()")
    nrows = next(iter(col_lengths))
    return [tuple(seq[c][r] for c in range(ncols)) for r in range(nrows)]


def _table_rows(table: Any) -> Iterator[tuple[Any, ...]]:
    """Prefer Row.GetValues() via GetNextRow() to avoid COM SAFEARRAY layout ambiguity."""
    get_next = getattr(table, "GetNextRow", None)
    if callable(get_next):
        while not table.EndOfTable:
            row = get_next()
            if row is None:
                break
            yield _row_values(row)
        return
    get_array = getattr(table, "GetArray", None)
    if callable(get_array):
        while not table.EndOfTable:
            batch = get_array(128)
            rows = _normalize_table_batch(batch)
            if not rows:
                break
            yield from rows
        return
    raise NotImplementedError("Outlook table exposes neither GetNextRow nor GetArray")


def _sort_received(collection: Any, *, table: bool = False) -> bool:
    candidates = (PR_MESSAGE_DELIVERY_TIME, "ReceivedTime", "[ReceivedTime]") if table else ("[ReceivedTime]",)
    for prop in candidates:
        try:
            collection.Sort(prop, True)
            return True
        except Exception:
            continue
    return False


def _item_identity(item: Any) -> tuple[str, str]:
    parent = getattr(item, "Parent", None)
    return (
        str(getattr(item, "EntryID", "") or ""),
        str(getattr(parent, "StoreID", "") or getattr(item, "StoreID", "") or ""),
    )


class _FallbackHTMLToMarkdown(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown fallback when `html2text` is not installed."""

    _SKIP_TAGS = frozenset({"script", "style", "head", "noscript", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._skip_depth = 0
        self._link_stack: list[tuple[str, list[str]]] = []
        self._in_pre = False
        self._table_row: list[str] | None = None
        self._table_rows: list[list[str]] = []

    def _emit(self, text: str) -> None:
        if self._link_stack:
            self._link_stack[-1][1].append(text)
        elif self._table_row is not None:
            if not self._table_row:
                self._table_row.append(text)
            else:
                self._table_row[-1] += text
        else:
            self._out.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        # Void elements (including meta and link) never open a skipped subtree.
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            level = min(6, int(tag[1]) + 1)
            self._emit(f"\n\n{'#' * level} ")
        elif tag in {"p", "div", "section", "article"}:
            self._emit("\n\n")
        elif tag == "br":
            self._emit("  \n")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag == "li":
            self._emit("\n- ")
        elif tag == "blockquote":
            self._emit("\n\n> ")
        elif tag == "pre":
            self._in_pre = True
            self._emit("\n\n```\n")
        elif tag == "code" and not self._in_pre:
            self._emit("`")
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag == "a":
            self._link_stack.append((attr_map.get("href", "").strip(), []))
        elif tag == "img":
            src = attr_map.get("src", "").strip()
            alt = attr_map.get("alt", "").strip().replace("\n", " ")
            if src:
                self._emit(f"\n\n![{alt}]({src})\n\n")
        elif tag == "table":
            self._table_rows = []
        elif tag == "tr":
            self._table_row = []
        elif tag in {"td", "th"} and self._table_row is not None:
            self._table_row.append("")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag == "code" and not self._in_pre:
            self._emit("`")
        elif tag == "pre":
            self._in_pre = False
            self._emit("\n```\n\n")
        elif tag == "a" and self._link_stack:
            href, chunks = self._link_stack.pop()
            label = "".join(chunks).strip()
            if href and label and label != href:
                self._emit(f"[{label}]({href})")
            elif label:
                self._emit(label)
            elif href:
                self._emit(href)
        elif tag == "tr" and self._table_row is not None:
            cleaned = [re.sub(r"\s+", " ", cell).strip().replace("|", r"\|") for cell in self._table_row]
            if any(cleaned):
                self._table_rows.append(cleaned)
            self._table_row = None
        elif tag == "table" and self._table_rows:
            cols = max(len(r) for r in self._table_rows)
            lines = []
            for idx, row in enumerate(self._table_rows):
                padded = row + [""] * (cols - len(row))
                lines.append("| " + " | ".join(padded) + " |")
                if idx == 0:
                    lines.append("| " + " | ".join(["---"] * cols) + " |")
            self._table_rows = []
            self._emit("\n\n" + "\n".join(lines) + "\n\n")
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol"}:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_pre:
            self._emit(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._emit(collapsed)

    def markdown(self) -> str:
        text = "".join(self._out)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def _strip_outlook_html_bloat(html_text: str) -> str:
    """Remove Word/Outlook head/style/xml/mso-conditional blocks while keeping non-MSO content."""
    return _OUTLOOK_HTML_BLOAT_RE.sub("", html_text)


def html_to_markdown(html_text: str) -> str:
    """Convert Outlook HTML to clean UTF-8 Markdown (prefers `html2text`, falls back to stdlib)."""
    if not html_text or not html_text.strip():
        return ""
    cleaned_html = _strip_outlook_html_bloat(html_text)
    if not cleaned_html.strip():
        return ""
    try:
        import html2text  # type: ignore[import-not-found]
    except ImportError:
        parser = _FallbackHTMLToMarkdown()
        parser.feed(cleaned_html)
        parser.close()
        return parser.markdown()

    converter = getattr(_HTML2TEXT_TLS, "converter", None)
    if converter is None:
        converter = html2text.HTML2Text()
        converter.body_width = 0  # Critical for Korean text, URLs, and Markdown tables.
        converter.unicode_snob = True
        converter.ignore_images = False
        converter.ignore_links = False
        converter.protect_links = True
        converter.bypass_tables = False
        converter.mark_code = True
        _HTML2TEXT_TLS.converter = converter
    try:
        converter.reset()
        text = converter.handle(cleaned_html)
    except BaseException:
        _HTML2TEXT_TLS.converter = None
        raise
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _image_label(value: str) -> str:
    return re.sub(r"[\[\]\r\n]", "_", value)


def rewrite_html_cid_sources(
    html_text: str,
    cid_map: dict[str, str],
    location_map: dict[str, str] | None = None,
) -> tuple[str, set[str]]:
    """Rewrite `<img src="cid:...">` in HTML before Markdown conversion.

    Returns `(rewritten_html, used_asset_relpaths)` so callers know which saved
    images were already embedded inline vs. attached separately.
    """
    used: set[str] = set()
    loc_lookup = {k.lower(): v for k, v in (location_map or {}).items()}

    def _replace_img(match: re.Match[str]) -> str:
        tag = match.group(0)
        src_match = _SRC_ATTR_RE.search(tag)
        if not src_match:
            return tag
        raw_src = unescape(src_match.group(1) or src_match.group(2) or src_match.group(3) or "").strip()
        replacement: str | None = None
        if raw_src.lower().startswith("cid:"):
            key = _normalize_cid(raw_src)
            replacement = cid_map.get(key)
            if replacement is None and "@" in key:
                # Some Outlook templates drop or alter the @domain suffix in cid references.
                short_key = key.split("@", 1)[0]
                replacement = cid_map.get(short_key)
        elif raw_src.lower() in loc_lookup:
            replacement = loc_lookup[raw_src.lower()]
        if replacement is None:
            return tag
        used.add(replacement)
        start, end = src_match.span()
        tag = f'{tag[:start]}src="{replacement}"{tag[end:]}'
        # Keep brackets in Outlook-generated alt text from closing the Markdown label.
        def clean_alt(attr: re.Match[str]) -> str:
            value = unescape(attr[1] or attr[2] or attr[3] or "")
            return f'alt="{escape(_image_label(value))}"'

        return _ALT_ATTR_RE.sub(clean_alt, tag, count=1)

    rewritten = _IMG_TAG_RE.sub(_replace_img, html_text)
    return rewritten, used


def _default_ocr_image(image_path: Path) -> str:
    """Optional offline OCR via local `pytesseract` + `Pillow` (returns empty string if unavailable)."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
        import pytesseract  # type: ignore[import-not-found]
    except ImportError:
        return ""
    lang = os.getenv("STUDIO_OCR_LANG", "kor+eng")
    try:
        with Image.open(image_path) as img:
            text = pytesseract.image_to_string(img, lang=lang)
    except Exception:
        return ""
    return re.sub(r"\n{3,}", "\n\n", (text or "").strip())


class OutlookMailService:
    """Classic Outlook MAPI COM service with thread-safe CoInitialize lifecycle."""

    def __init__(
        self,
        *,
        coinitialize: bool | None = None,
        app_factory: Callable[[], Any] | None = None,
        pythoncom_module: Any | None = None,
        ex_smtp_cache: dict[str, str] | None = None,
        ex_dept_cache: dict[str, str] | None = None,
    ) -> None:
        self._coinitialize_pref = coinitialize
        self._app_factory = app_factory
        self._pythoncom = pythoncom_module
        self._com_initialized = False
        self._owner_thread = threading.current_thread()
        self._app: Any = None
        self._namespace: Any = None
        self._closed = False
        self.fetch_errors: list[dict[str, str]] = []
        self.last_preview_meta: dict[str, Any] = {}
        self._ex_smtp_cache: dict[str, str] = ex_smtp_cache if ex_smtp_cache is not None else {}
        self._ex_dept_cache: dict[str, str] = ex_dept_cache if ex_dept_cache is not None else {}

    def _check_thread(self) -> None:
        if threading.current_thread() is not self._owner_thread:
            raise RuntimeError("OutlookMailService must be used and closed on its creating thread")

    def _ensure_connected(self) -> Any:
        self._check_thread()
        if self._closed:
            raise RuntimeError("OutlookMailService is already closed")
        if self._namespace is not None:
            return self._namespace

        factory = self._app_factory
        if factory is None:
            if sys.platform != "win32":
                raise RuntimeError("Classic Outlook MAPI COM is only available on Windows (win32).")
            try:
                import pythoncom  # type: ignore[import-not-found]
                import win32com.client  # type: ignore[import-not-found]
            except (ImportError, OSError) as exc:
                if getattr(sys, "frozen", False):
                    raise RuntimeError(
                        f"Bundled pywin32 could not be loaded ({type(exc).__name__}: {exc}). "
                        "Rebuild the Windows desktop bundle with Build-Studio-Windows.bat."
                    ) from exc
                raise RuntimeError("Install pywin32 with: python -m pip install pywin32") from exc
            self._pythoncom = pythoncom

            def factory() -> Any:
                try:
                    return win32com.client.Dispatch("Outlook.Application")
                except Exception as first_exc:
                    try:
                        from win32com.client import dynamic  # type: ignore[import-not-found]
                        return dynamic.Dispatch("Outlook.Application")
                    except Exception:
                        raise first_exc

        need_com = self._coinitialize_pref
        if need_com is None:
            need_com = self._owner_thread is not threading.main_thread()
        com = self._pythoncom
        if need_com and com is not None:
            # CoInitialize silently ignores RPC_E_CHANGED_MODE in pywin32.
            if hasattr(com, "CoInitializeEx"):
                com.CoInitializeEx(com.COINIT_APARTMENTTHREADED)
            else:
                com.CoInitialize()
            self._com_initialized = True
        try:
            self._app = factory()
            self._namespace = self._app.GetNamespace("MAPI")
        except Exception as exc:
            self.close()
            detail = f" ({type(exc).__name__}: {exc})" if str(exc) else f" ({type(exc).__name__})"
            raise RuntimeError(
                "Failed to connect to Classic Outlook via COM. Ensure Classic Outlook "
                f"(not New Outlook) is installed and logged in on this Windows user session.{detail}"
            ) from exc
        return self._namespace

    def close(self) -> None:
        """Release COM references and balance successful initialization on the owner thread."""
        self._check_thread()
        self._namespace = None
        self._app = None
        self._closed = True
        if self._com_initialized:
            self._com_initialized = False
            self._pythoncom.CoUninitialize()

    def __enter__(self) -> "OutlookMailService":
        self._ensure_connected()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def list_folders(self) -> list[FolderInfo]:
        """Return every accessible store folder with store name, full path, and mail count."""
        ns = self._ensure_connected()
        results: list[FolderInfo] = []

        def _walk(folder: Any, store_name: str, prefix: str, depth: int) -> None:
            name = str(getattr(folder, "Name", "") or "")
            full_path = f"{prefix}/{name}" if prefix else name
            if _is_mail_folder(folder):
                item_count, unread_count = _folder_counts(folder)
                results.append(FolderInfo(
                    store_name=store_name,
                    full_path=full_path,
                    name=name,
                    item_count=item_count,
                    unread_count=unread_count,
                    entry_id=str(getattr(folder, "EntryID", "") or ""),
                    store_id=str(getattr(folder, "StoreID", "") or ""),
                    depth=depth,
                ))
            elif depth:
                return
            try:
                for sub in getattr(folder, "Folders", ()) or ():
                    _walk(sub, store_name, full_path, depth + 1)
            except Exception:
                return

        for root_folder in ns.Folders:
            store_name = str(getattr(root_folder, "Name", "") or "")
            _walk(root_folder, store_name, "", 0)
        return results

    def resolve_folder(self, folder_path: str) -> Any:
        """Resolve a full folder path like `user@company.com/받은 편지함/프로젝트`."""
        ns = self._ensure_connected()
        target = _normalize_folder_path(folder_path)
        if not target:
            raise ValueError("Folder path must not be empty")
        parts = target.split("/")

        def _find_child(container: Any, name: str) -> Any | None:
            wanted = name.casefold()
            for child in container:
                if str(getattr(child, "Name", "") or "").strip().casefold() == wanted:
                    return child
            return None

        current = _find_child(ns.Folders, parts[0])
        if current is None:
            available = [str(getattr(f, "Name", "")) for f in ns.Folders]
            raise FileNotFoundError(
                f"Outlook store not found: {parts[0]!r} (available: {', '.join(available)})"
            )
        for segment in parts[1:]:
            nxt = _find_child(current.Folders, segment)
            if nxt is None:
                raise FileNotFoundError(f"Outlook folder not found: {target!r} (missing {segment!r})")
            current = nxt
        return current

    def fetch_messages(self, folder_path: str, **options: Any) -> list[EmailMessage]:
        """Collect iter_messages for small callers. Inspect fetch_errors after completion."""
        return list(self.iter_messages(folder_path, **options))

    def _walk_folders(self, folder: Any, path: str, recursive: bool) -> Iterator[tuple[Any, str]]:
        yield folder, path
        if recursive:
            for child in getattr(folder, "Folders", ()) or ():
                if _is_mail_folder(child):
                    yield from self._walk_folders(child, f"{path}/{child.Name}", recursive)

    def iter_folder_paths(self, folder_path: str) -> Iterator[str]:
        """Enumerate a selected folder and its mail descendants without counting items."""
        for _, path in self._walk_folders(self.resolve_folder(folder_path), folder_path, True):
            yield path

    def list_message_previews(
        self,
        folder_path: str,
        *,
        since_days: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = 100,
        include_subfolders: bool = False,
        existing_dir: Path | None = None,
        workspace_existing: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        return self.list_multi_folder_previews(
            [folder_path], since_days=since_days, since=since, until=until, limit=limit,
            include_subfolders=include_subfolders,
            existing_dir_resolver=(lambda _: (existing_dir, "")) if existing_dir is not None else None,
            workspace_existing=workspace_existing,
        )

    def list_multi_folder_previews(
        self,
        folder_paths: Iterable[str],
        *,
        since_days: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = 100,
        include_subfolders: bool = False,
        existing_dir_resolver: Callable[[str], tuple[Path, str]] | None = None,
        workspace_existing: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        self._check_thread()
        self.fetch_errors.clear()
        self.last_preview_meta.clear()
        start = perf_counter()
        cutoff_since, cutoff_until = _date_cutoffs(since_days, since, until)
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1")

        indexes: dict[Path, dict[str, str]] = {}
        previews: dict[str, dict[str, Any]] = {}
        seen_msgids: set[str] = set()
        modes: set[str] = set()
        ws_existing = workspace_existing or {}
        def _cached_index(directory: Path) -> dict[str, str]:
            key = directory.resolve()
            if key not in indexes:
                try:
                    indexes[key] = load_destination_index(directory)
                except (OSError, ValueError):
                    indexes[key] = {}
            return indexes[key]

        def _lookup_exported(mapping: dict[str, str], keys: tuple[str, ...]) -> str:
            for key in keys:
                if key and (hit := mapping.get(key)):
                    return hit
            return ""

        for root_path in dedupe_folder_paths(folder_paths, include_subfolders=include_subfolders):
            root = self.resolve_folder(root_path)
            root_rel_dir = ""
            root_existing: dict[str, str] = {}
            if existing_dir_resolver is not None:
                root_dir, root_rel_dir = existing_dir_resolver(root_path)
                root_existing = _cached_index(root_dir)
            for folder, path in self._walk_folders(root, root_path, include_subfolders):
                rel_dir = ""
                existing: dict[str, str] = {}
                if existing_dir_resolver is not None:
                    directory, rel_dir = existing_dir_resolver(path)
                    existing = _cached_index(directory)

                try:
                    rows = self._table_previews(folder, cutoff_since, cutoff_until, limit)
                    modes.add("table")
                except Exception:
                    rows = self._item_previews(folder, path, cutoff_since, cutoff_until, limit)
                    modes.add("items")

                for row in rows:
                    entry_id, store_id = row["entryId"], row["storeId"]
                    dedup_key = _dedup_key_for(store_id, entry_id)
                    msgid_key = _message_id_key_for(row.get("internetMessageId", ""))
                    if dedup_key in previews or (msgid_key and msgid_key in seen_msgids):
                        continue
                    meta_key = _meta_fingerprint_for(
                        row.get("senderEmail") or row.get("senderName", ""),
                        row.get("subject", ""),
                        row.get("receivedAt", ""),
                    )
                    candidate_keys = (dedup_key, f"legacy:{entry_id}", msgid_key, meta_key)
                    exported = _lookup_exported(existing, candidate_keys)
                    resolved_rel = rel_dir
                    if not exported and path != root_path and root_existing:
                        legacy_exported = _lookup_exported(root_existing, candidate_keys)
                        if legacy_exported:
                            exported = legacy_exported
                            resolved_rel = root_rel_dir
                    if not exported and ws_existing:
                        ws_exported = _lookup_exported(ws_existing, candidate_keys)
                        if ws_exported:
                            exported = ws_exported
                            if "/" in ws_exported:
                                subdir, filename = ws_exported.rsplit("/", 1)
                                resolved_rel = f"raw/outlook/{subdir}"
                                exported = filename
                            else:
                                resolved_rel = "raw/outlook"
                    if msgid_key:
                        seen_msgids.add(msgid_key)
                    previews[dedup_key] = {
                        **row, "dedupKey": dedup_key, "folderPath": path, "outputRelDir": resolved_rel,
                        "alreadyExported": bool(exported), "exportedFile": exported,
                    }
        self.last_preview_meta = {
            "durationMs": round((perf_counter() - start) * 1000),
            "mode": "mixed" if len(modes) > 1 else next(iter(modes), "items"),
        }
        return sorted(previews.values(), key=lambda row: row["receivedAt"], reverse=True)[:limit]

    def _table_previews(
        self, folder: Any, since: datetime | None, until: datetime | None, limit: int | None,
    ) -> list[dict[str, Any]]:
        if not callable(getattr(folder, "GetTable", None)):
            raise NotImplementedError("GetTable unavailable")
        table = _preview_table(folder)
        sorted_desc = _sort_received(table, table=True)
        store_id = _text_property(getattr(folder, "StoreID", ""))
        previews = []
        for entry, subject, name, date, message_class, has_attach, smtp, addr, _, internet_msg_id in _table_rows(table):
            cls = _text_property(message_class).casefold()
            if cls and cls != "ipm.note" and not cls.startswith("ipm.note."):
                continue
            received = _normalize_dt(date)
            if sorted_desc and received is not None and since and received < since:
                break
            if not _within_cutoffs(received, since, until) or not _text_property(entry):
                continue
            has_attachments = (has_attach is True) or (type(has_attach) is int and has_attach in (1, -1))
            raw_email = _text_property(smtp) or _text_property(addr)
            if raw_email.upper().startswith(("/O=", "/CN=")):
                with _EX_SMTP_CACHE_LOCK:
                    cached_smtp = self._ex_smtp_cache.get(raw_email)
                raw_email = cached_smtp if (cached_smtp and "@" in cached_smtp) else ""
            previews.append({
                "entryId": entry, "storeId": store_id, "subject": _text_property(subject) or "(제목 없음)",
                "senderName": _text_property(name),
                "senderEmail": raw_email,
                "receivedAt": received.isoformat() if received else "",
                "internetMessageId": _text_property(internet_msg_id),
                "imageCount": 0, "attachmentCount": 0, "attachmentDetailsAvailable": False,
                "hasAttachments": has_attachments,
            })
            if sorted_desc and limit is not None and len(previews) >= limit:
                break
        return sorted(previews, key=lambda row: row["receivedAt"], reverse=True)[:limit]

    def _item_previews(
        self, folder: Any, path: str, since: datetime | None, until: datetime | None, limit: int | None,
    ) -> list[dict[str, Any]]:
        items = folder.Items
        sorted_desc = _sort_received(items)
        previews = []
        for item in items:
            try:
                if getattr(item, "Class", None) != OL_CLASS_MAIL:
                    continue
                received = _normalize_dt(getattr(item, "ReceivedTime", None))
                if sorted_desc and received is not None and since and received < since:
                    break
                if not _within_cutoffs(received, since, until):
                    continue
                entry_id, store_id = _item_identity(item)
                image_count = attachment_count = 0
                for att in getattr(item, "Attachments", None) or ():
                    if int(getattr(att, "Type", OL_ATTACH_BY_VALUE) or OL_ATTACH_BY_VALUE) != OL_ATTACH_BY_VALUE:
                        continue
                    filename = str(getattr(att, "FileName", "") or getattr(att, "DisplayName", "") or "")
                    if Path(filename).suffix.lower() in IMAGE_EXTS:
                        image_count += 1
                    else:
                        attachment_count += 1
                previews.append({
                    "entryId": entry_id, "storeId": store_id,
                    "subject": _text_property(getattr(item, "Subject", "")) or "(제목 없음)",
                    "senderName": _text_property(getattr(item, "SenderName", "")),
                    "senderEmail": _resolve_sender_email(
                        item, self._ex_smtp_cache, ex_dept_cache=self._ex_dept_cache
                    ),
                    "receivedAt": received.isoformat() if received else "",
                    "internetMessageId": _item_internet_message_id(item),
                    "imageCount": image_count, "attachmentCount": attachment_count,
                    "hasAttachments": bool(image_count or attachment_count), "attachmentDetailsAvailable": True,
                })
            except Exception as exc:
                self._record_item_error(item, path, exc)
            if sorted_desc and limit is not None and len(previews) >= limit:
                break
        return sorted(previews, key=lambda row: row["receivedAt"], reverse=True)[:limit]

    def _record_item_error(self, item: Any, path: str, exc: Exception) -> None:
        error = {"folder": path, "error": str(exc)}
        try:
            error["entryId"] = str(item.EntryID)
        except Exception:
            pass
        self.fetch_errors.append(error)

    def _iter_folder_messages_via_table(
        self,
        folder: Any,
        path: str,
        *,
        cutoff_since: datetime | None,
        cutoff_until: datetime | None,
        limit: int | None,
        processed: int,
        save_images: bool,
        min_image_bytes: int,
        save_attachments: bool = False,
        dedup_keys: set[str] | None,
        skip_dedup_keys: set[str] | None,
        match_extended: bool,
        match_metadata: bool,
        on_skip: Callable[[str, str], None] | None,
        cancel_check: Callable[[], bool] | None,
        temp_dir: Path | None,
        asset_staging_dir: Path | None,
        attachment_staging_dir: Path | None = None,
    ) -> Iterator[EmailMessage]:
        ns = self._ensure_connected()
        get_item = getattr(ns, "GetItemFromID", None)
        if not callable(getattr(folder, "GetTable", None)) or not callable(get_item):
            raise NotImplementedError("GetTable or GetItemFromID unavailable")
        table = _preview_table(folder)
        sorted_desc = _sort_received(table, table=True)
        folder_store_id = _text_property(getattr(folder, "StoreID", ""))
        rows_iter = _table_rows(table)
        yielded_any = False
        for entry, subject, name, date, message_class, _has_attach, smtp, addr, _, internet_msg_id in rows_iter:
            if cancel_check is not None and cancel_check():
                return
            if limit is not None and processed >= limit:
                return
            cls = _text_property(message_class).casefold()
            if cls and cls != "ipm.note" and not cls.startswith("ipm.note."):
                continue
            received = _normalize_dt(date)
            if sorted_desc and received is not None and cutoff_since and received < cutoff_since:
                break
            if not _within_cutoffs(received, cutoff_since, cutoff_until):
                continue
            entry_id = _text_property(entry)
            if not entry_id:
                continue
            store_id = folder_store_id
            dedup_key = _dedup_key_for(store_id, entry_id)
            if dedup_keys is not None and not ({dedup_key, entry_id} & dedup_keys):
                continue
            if skip_dedup_keys:
                quick_skip = bool({dedup_key, f"legacy:{entry_id}"} & skip_dedup_keys)
                if not quick_skip and match_extended:
                    raw_msgid = _text_property(internet_msg_id)
                    if raw_msgid and len(raw_msgid) < 255:
                        msgid_key = _message_id_key_for(raw_msgid)
                        if msgid_key and msgid_key in skip_dedup_keys:
                            quick_skip = True
                    if not quick_skip and match_metadata:
                        raw_subj = _text_property(subject) or "(제목 없음)"
                        if len(raw_subj) < 255:
                            sender_hint = _text_property(smtp) or _text_property(addr) or _text_property(name)
                            meta_key = _meta_fingerprint_for(sender_hint, raw_subj, received)
                            if meta_key and meta_key in skip_dedup_keys:
                                quick_skip = True
                if quick_skip:
                    processed += 1
                    yielded_any = True
                    if on_skip is not None:
                        on_skip(entry_id, store_id)
                    continue
            item = None
            try:
                item = get_item(entry_id, store_id) if store_id else get_item(entry_id)
                if getattr(item, "Class", None) != OL_CLASS_MAIL:
                    continue
                actual_entry, actual_store = _item_identity(item)
                identity = (actual_entry or entry_id, actual_store or store_id)
                item_received = _normalize_dt(getattr(item, "ReceivedTime", None)) or received
                if not _within_cutoffs(item_received, cutoff_since, cutoff_until):
                    continue
                if skip_dedup_keys and (
                    _dedup_key_for(identity[1], identity[0]) in skip_dedup_keys
                    or (
                        match_extended
                        and _matches_extended_skip(
                            item, skip_dedup_keys, received_at=item_received,
                            ex_smtp_cache=self._ex_smtp_cache, match_metadata=match_metadata,
                        )
                    )
                ):
                    processed += 1
                    yielded_any = True
                    if on_skip is not None:
                        on_skip(*identity)
                    continue
                message = self._extract_mail_item(
                    item, path, item_received,
                    save_images=save_images, min_image_bytes=min_image_bytes,
                    save_attachments=save_attachments,
                    temp_dir=temp_dir, asset_staging_dir=asset_staging_dir,
                    attachment_staging_dir=attachment_staging_dir, identity=identity,
                )
            except NotImplementedError:
                if not yielded_any:
                    raise
                self.fetch_errors.append({"folder": path, "entryId": entry_id, "error": "GetItemFromID unavailable"})
                continue
            except Exception as exc:
                if item is not None:
                    self._record_item_error(item, path, exc)
                else:
                    self.fetch_errors.append({"folder": path, "entryId": entry_id, "error": str(exc)})
                continue
            finally:
                del item
            processed += 1
            yielded_any = True
            yield message
            del message
            self._ensure_connected()

    def iter_messages(
        self,
        folder_path: str,
        *,
        since_days: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        include_subfolders: bool = False,
        save_images: bool = True,
        min_image_bytes: int = 1024,
        save_attachments: bool = False,
        dedup_keys: set[str] | None = None,
        skip_dedup_keys: set[str] | None = None,
        on_skip: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        asset_staging_dir: Path | None = None,
        attachment_staging_dir: Path | None = None,
    ) -> Iterator[EmailMessage]:
        """Yield detached mail on this thread, excluding undated items only for bounded periods."""
        self._check_thread()
        self.fetch_errors.clear()
        cutoff_since, cutoff_until = _date_cutoffs(since_days, since, until)
        root = self.resolve_folder(folder_path)
        processed = 0
        match_extended, match_metadata = _extended_skip_modes(skip_dedup_keys)
        with tempfile.TemporaryDirectory(prefix="outlook_att_") as tmp:
            temp_path = Path(tmp)
            for folder, path in self._walk_folders(root, _normalize_folder_path(folder_path), include_subfolders):
                if cancel_check is not None and cancel_check():
                    return
                if limit is not None and processed >= limit:
                    return
                if callable(getattr(folder, "GetTable", None)) and callable(getattr(self._namespace, "GetItemFromID", None)):
                    table_skipped = 0

                    def _table_skip(entry_id: str, store_id: str) -> None:
                        nonlocal table_skipped
                        table_skipped += 1
                        if on_skip is not None:
                            on_skip(entry_id, store_id)

                    table_yielded = 0
                    try:
                        for message in self._iter_folder_messages_via_table(
                            folder, path,
                            cutoff_since=cutoff_since, cutoff_until=cutoff_until,
                            limit=limit, processed=processed,
                            save_images=save_images, min_image_bytes=min_image_bytes,
                            save_attachments=save_attachments,
                            dedup_keys=dedup_keys, skip_dedup_keys=skip_dedup_keys,
                            match_extended=match_extended, match_metadata=match_metadata,
                            on_skip=_table_skip, cancel_check=cancel_check,
                            temp_dir=temp_path, asset_staging_dir=asset_staging_dir,
                            attachment_staging_dir=attachment_staging_dir,
                        ):
                            table_yielded += 1
                            yield message
                        processed += table_yielded + table_skipped
                        if limit is not None and processed >= limit:
                            return
                        continue
                    except Exception:
                        if table_yielded or table_skipped:
                            raise
                items = folder.Items
                sorted_desc = _sort_received(items)
                for item in items:
                    if cancel_check is not None and cancel_check():
                        return
                    if limit is not None and processed >= limit:
                        return
                    try:
                        if getattr(item, "Class", None) != OL_CLASS_MAIL:
                            continue
                        received = _normalize_dt(getattr(item, "ReceivedTime", None))
                        if sorted_desc and received is not None and cutoff_since and received < cutoff_since:
                            break
                        if not _within_cutoffs(received, cutoff_since, cutoff_until):
                            continue
                        identity = _item_identity(item)
                        entry_id, store_id = identity
                        dedup_key = _dedup_key_for(store_id, entry_id)
                        if dedup_keys is not None and not ({dedup_key, entry_id} & dedup_keys):
                            continue
                        if skip_dedup_keys and (
                            ({dedup_key, f"legacy:{entry_id}"} & skip_dedup_keys)
                            or (
                                match_extended
                                and _matches_extended_skip(
                                    item, skip_dedup_keys, received_at=received,
                                    ex_smtp_cache=self._ex_smtp_cache, match_metadata=match_metadata,
                                )
                            )
                        ):
                            processed += 1
                            if on_skip is not None:
                                on_skip(entry_id, store_id)
                            continue
                        message = self._extract_mail_item(
                            item, path, received, save_images=save_images, min_image_bytes=min_image_bytes,
                            save_attachments=save_attachments,
                            temp_dir=temp_path, asset_staging_dir=asset_staging_dir,
                            attachment_staging_dir=attachment_staging_dir, identity=identity,
                        )
                    except Exception as exc:
                        self._record_item_error(item, path, exc)
                        continue
                    finally:
                        del item
                    processed += 1
                    yield message
                    del message
                    self._ensure_connected()
                if limit is not None and processed >= limit:
                    return

    def iter_messages_by_refs(
        self,
        refs: Iterable[dict[str, str]],
        *,
        save_images: bool = True,
        min_image_bytes: int = 1024,
        save_attachments: bool = False,
        skip_dedup_keys: set[str] | None = None,
        on_skip: Callable[[str, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        asset_staging_dir: Path | None = None,
        attachment_staging_dir: Path | None = None,
    ) -> Iterator[EmailMessage]:
        """Look up selected mail directly by EntryID and optional StoreID."""
        ns = self._ensure_connected()
        self.fetch_errors.clear()
        get_item = getattr(ns, "GetItemFromID", None)
        if not callable(get_item):
            raise NotImplementedError("GetItemFromID unavailable")
        match_extended, match_metadata = _extended_skip_modes(skip_dedup_keys)
        with tempfile.TemporaryDirectory(prefix="outlook_att_") as tmp:
            temp_path = Path(tmp)
            for ref in refs:
                if cancel_check is not None and cancel_check():
                    return
                entry_id, store_id, path = ref["entryId"], ref.get("storeId", ""), ref["folderPath"]
                if skip_dedup_keys and ({_dedup_key_for(store_id, entry_id), f"legacy:{entry_id}"} & skip_dedup_keys):
                    if on_skip is not None:
                        on_skip(entry_id, store_id)
                    continue
                item = None
                try:
                    item = get_item(entry_id, store_id) if store_id else get_item(entry_id)
                    if getattr(item, "Class", None) != OL_CLASS_MAIL:
                        raise ValueError("Outlook item is not a mail message")
                    actual_entry, actual_store = _item_identity(item)
                    identity = (actual_entry or entry_id, actual_store or store_id)
                    received = _normalize_dt(getattr(item, "ReceivedTime", None))
                    if skip_dedup_keys and (
                        _dedup_key_for(identity[1], identity[0]) in skip_dedup_keys
                        or (
                            match_extended
                            and _matches_extended_skip(
                                item, skip_dedup_keys, received_at=received,
                                ex_smtp_cache=self._ex_smtp_cache, match_metadata=match_metadata,
                            )
                        )
                    ):
                        if on_skip is not None:
                            on_skip(*identity)
                        continue
                    message = self._extract_mail_item(
                        item, path, received,
                        save_images=save_images, min_image_bytes=min_image_bytes,
                        save_attachments=save_attachments,
                        temp_dir=temp_path, asset_staging_dir=asset_staging_dir,
                        attachment_staging_dir=attachment_staging_dir, identity=identity,
                    )
                except NotImplementedError:
                    raise
                except Exception as exc:
                    self.fetch_errors.append({"folder": path, "entryId": entry_id, "error": str(exc)})
                    continue
                finally:
                    del item
                yield message
                del message
                self._ensure_connected()

    def _extract_mail_item(
        self,
        item: Any,
        folder_path: str,
        received_at: datetime | None,
        *,
        save_images: bool = True,
        min_image_bytes: int = 1024,
        save_attachments: bool = False,
        temp_dir: Path | None = None,
        asset_staging_dir: Path | None = None,
        attachment_staging_dir: Path | None = None,
        identity: tuple[str, str] | None = None,
    ) -> EmailMessage:
        if temp_dir is None and asset_staging_dir is None and attachment_staging_dir is None and (save_images or save_attachments):
            with tempfile.TemporaryDirectory(prefix="outlook_att_") as tmp:
                return self._extract_mail_item(
                    item, folder_path, received_at, save_images=save_images, min_image_bytes=min_image_bytes,
                    save_attachments=save_attachments,
                    temp_dir=Path(tmp), asset_staging_dir=asset_staging_dir,
                    attachment_staging_dir=attachment_staging_dir, identity=identity,
                )
        entry_id, store_id = identity or _item_identity(item)
        attachments: list[AttachmentData] = []
        staging_dir_ready = False
        att_staging_dir_ready = False
        try:
            # Batch scalar metadata (including PR_HASATTACH) in 1 COM RPC before touching Attachments.
            try:
                item_accessor = getattr(item, "PropertyAccessor", None)
            except Exception:
                item_accessor = None
            meta_batch = _safe_com_props(item_accessor, _MAIL_META_PROPS)
            has_attach_prop: Any = None
            if meta_batch is not None:
                (
                    raw_subject, raw_sender_name, raw_sender_type, raw_sender_addr,
                    raw_sender_smtp, raw_to, raw_cc, raw_conv_topic, raw_msgid, has_attach_prop,
                ) = meta_batch
                subject_val = raw_subject.strip() if isinstance(raw_subject, str) else _text_property(getattr(item, "Subject", ""))
                sender_name_val = raw_sender_name.strip() if isinstance(raw_sender_name, str) else _text_property(getattr(item, "SenderName", ""))
                sender_type_val = raw_sender_type if isinstance(raw_sender_type, str) else None
                sender_addr_val = raw_sender_addr if isinstance(raw_sender_addr, str) else None
                sender_smtp_val = raw_sender_smtp if isinstance(raw_sender_smtp, str) else ""
                to_val = raw_to.strip() if isinstance(raw_to, str) else _text_property(getattr(item, "To", ""))
                cc_val = raw_cc.strip() if isinstance(raw_cc, str) else _text_property(getattr(item, "CC", ""))
                conv_topic_val = raw_conv_topic.strip() if isinstance(raw_conv_topic, str) else _text_property(getattr(item, "ConversationTopic", ""))
                msgid_val = raw_msgid.strip() if isinstance(raw_msgid, str) else _item_internet_message_id(item)
                sender_email_val = _resolve_sender_email(
                    item,
                    self._ex_smtp_cache,
                    sender_type=sender_type_val,
                    raw_addr=sender_addr_val,
                    preloaded_smtp=sender_smtp_val,
                    ex_dept_cache=self._ex_dept_cache,
                )
                sender_dept_val = _resolve_sender_department(
                    item,
                    self._ex_dept_cache,
                    sender_type=sender_type_val,
                    raw_addr=sender_addr_val,
                    sender_email=sender_email_val,
                )
            else:
                subject_val = str(getattr(item, "Subject", "") or "").strip()
                sender_name_val = str(getattr(item, "SenderName", "") or "").strip()
                sender_email_val = _resolve_sender_email(
                    item, self._ex_smtp_cache, ex_dept_cache=self._ex_dept_cache
                )
                sender_dept_val = _resolve_sender_department(
                    item,
                    self._ex_dept_cache,
                    sender_email=sender_email_val,
                )
                to_val = str(getattr(item, "To", "") or "").strip()
                cc_val = str(getattr(item, "CC", "") or "").strip()
                conv_topic_val = str(getattr(item, "ConversationTopic", "") or "").strip()
                msgid_val = _item_internet_message_id(item)

            body_html = str(getattr(item, "HTMLBody", "") or "")
            no_attachments = (has_attach_prop is False) or (type(has_attach_prop) is int and has_attach_prop == 0)
            skip_attachments = no_attachments and ("cid:" not in body_html.lower())
            raw_attachments = None if skip_attachments else getattr(item, "Attachments", None)
            if raw_attachments is not None:
                for idx, att in enumerate(raw_attachments):
                    att_type = int(getattr(att, "Type", OL_ATTACH_BY_VALUE) or OL_ATTACH_BY_VALUE)
                    if att_type != OL_ATTACH_BY_VALUE:
                        continue
                    fname = str(getattr(att, "FileName", "") or getattr(att, "DisplayName", "") or "attachment")
                    size = int(getattr(att, "Size", 0) or 0)
                    raw_bytes = None
                    staged_path: Path | None = None
                    oversized = False
                    ext = Path(fname).suffix.lower()
                    if save_images and ext in IMAGE_EXTS:
                        if 0 < size < min_image_bytes:
                            continue
                        if asset_staging_dir is not None:
                            if not staging_dir_ready:
                                asset_staging_dir.mkdir(parents=True, exist_ok=True)
                                staging_dir_ready = True
                            destination = asset_staging_dir / f".outlook-att-{uuid4().hex[:12]}_{idx}{ext}"
                            try:
                                att.SaveAsFile(str(destination))
                                actual_size = destination.stat().st_size
                            except BaseException:
                                destination.unlink(missing_ok=True)
                                raise
                            if min_image_bytes > 0 and actual_size < min_image_bytes:
                                destination.unlink(missing_ok=True)
                                continue
                            staged_path = destination
                            size = actual_size
                        else:
                            assert temp_dir is not None
                            destination = temp_dir / f"att_{idx}{ext}"
                            try:
                                att.SaveAsFile(str(destination))
                                raw_bytes = destination.read_bytes()
                            finally:
                                destination.unlink(missing_ok=True)
                    elif save_attachments and ext in DOCUMENT_ATTACHMENT_EXTS:
                        if size > MAX_ATTACHMENT_BYTES:
                            oversized = True
                        elif attachment_staging_dir is not None:
                            if not att_staging_dir_ready:
                                attachment_staging_dir.mkdir(parents=True, exist_ok=True)
                                att_staging_dir_ready = True
                            destination = attachment_staging_dir / f".outlook-doc-{uuid4().hex[:12]}_{idx}{ext}"
                            try:
                                att.SaveAsFile(str(destination))
                                actual_size = destination.stat().st_size
                            except BaseException:
                                destination.unlink(missing_ok=True)
                                raise
                            if actual_size > MAX_ATTACHMENT_BYTES:
                                destination.unlink(missing_ok=True)
                                oversized = True
                            else:
                                staged_path = destination
                                size = actual_size
                        elif temp_dir is not None:
                            destination = temp_dir / f"doc_{idx}{ext}"
                            try:
                                att.SaveAsFile(str(destination))
                                actual_size = destination.stat().st_size
                                if actual_size > MAX_ATTACHMENT_BYTES:
                                    oversized = True
                                else:
                                    raw_bytes = destination.read_bytes()
                                    size = actual_size
                            finally:
                                destination.unlink(missing_ok=True)
                    accessor = getattr(att, "PropertyAccessor", None)
                    batch_att = _safe_com_props(accessor, _ATTACH_META_PROPS)
                    if batch_att is not None:
                        cid_raw, loc_raw, flags_raw = batch_att
                        content_id = _text_property(cid_raw)
                        content_loc = _text_property(loc_raw)
                        flags = flags_raw if type(flags_raw) is int and 0 <= flags_raw <= 0x7FFFFFFF else 0
                    else:
                        content_id = str(_safe_com_prop(accessor, PR_ATTACH_CONTENT_ID, "") or "").strip()
                        content_loc = str(_safe_com_prop(accessor, PR_ATTACH_CONTENT_LOCATION, "") or "").strip()
                        flags = _safe_com_prop(accessor, PR_ATTACH_FLAGS, 0)
                    is_inline = bool(content_id or content_loc or (isinstance(flags, int) and (flags & 4)))
                    attachments.append(
                        AttachmentData(
                            filename=fname,
                            content_id=content_id,
                            content_location=content_loc,
                            is_inline=is_inline,
                            size=size,
                            attach_type=att_type,
                            content_bytes=raw_bytes,
                            staged_path=staged_path,
                            oversized=oversized,
                        )
                    )

            visible_html = _INVISIBLE_HTML_RE.sub("", body_html)
            has_visible_body = (
                any(
                    any(value and value.strip() for value in src.groups())
                    for tag in _IMG_TAG_RE.findall(visible_html) if (src := _SRC_ATTR_RE.search(tag))
                )
                or unescape(_HTML_TAG_RE.sub("", visible_html)).strip()
            )
            return EmailMessage(
                entry_id=entry_id,
                store_id=store_id,
                folder_path=folder_path,
                subject=subject_val or "(제목 없음)",
                sender_name=sender_name_val,
                sender_email=sender_email_val,
                sender_department=sender_dept_val,
                to=to_val,
                cc=cc_val,
                received_at=received_at,
                conversation_id=str(getattr(item, "ConversationID", "") or "").strip(),
                conversation_topic=conv_topic_val,
                body_html=body_html,
                body_text="" if has_visible_body else str(getattr(item, "Body", "") or ""),
                attachments=attachments,
                internet_message_id=msgid_val,
            )
        except BaseException:
            for att in attachments:
                if att.staged_path is not None:
                    try:
                        att.staged_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise


def _file_stamp(path: Path) -> list[int] | None:
    """Return [size, mtime_ns] for a validated regular file, or None if missing."""
    if not _check_output_path(path):
        return None
    info = path.lstat()
    return [int(info.st_size), int(info.st_mtime_ns)]


def _load_export_index_with_stamps(
    index_path: Path, target_dir: Path,
) -> tuple[dict[str, str], dict[str, list[int]]]:
    """Use store-qualified keys plus Message-ID / legacy metadata fallback keys, returning validated stamps."""
    mapping: dict[str, str] = {}
    valid_stamps: dict[str, list[int]] = {}
    indexed_names: set[str] = set()
    if _check_output_path(index_path):
        try:
            payload = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        raw_stamps = payload.get("stamps") if isinstance(payload, dict) else None
        stamps = raw_stamps if isinstance(raw_stamps, dict) else {}
        validated_names: dict[str, bool] = {}

        def _is_valid_name(name: Any) -> bool:
            if not (isinstance(name, str) and name.endswith(".md")
                    and name == sanitize_filename(name, max_len=255)
                    and not name.startswith(".")):
                return False
            if name in validated_names:
                return validated_names[name]
            valid = False
            try:
                current_stamp = _file_stamp(target_dir / name)
                saved_stamp = stamps.get(name)
                if (
                    current_stamp is not None
                    and isinstance(saved_stamp, list)
                    and len(saved_stamp) == 2
                    and all(type(part) is int for part in saved_stamp)
                    and saved_stamp == current_stamp
                ):
                    valid = True
                    valid_stamps[name] = current_stamp
            except (OSError, ValueError):
                valid = False
            validated_names[name] = valid
            return valid

        version = payload.get("version") if isinstance(payload, dict) else 1
        is_v2 = isinstance(version, int) and version >= 2
        for field_name, pattern in (
            ("entries", r"sha256:[a-f0-9]{64}"),
            ("messageIds", r"msgid:[a-f0-9]{64}"),
            ("metaFingerprints", r"meta:[a-f0-9]{64}"),
        ):
            if field_name != "entries" and not is_v2:
                continue
            bucket = payload.get(field_name) if isinstance(payload, dict) else None
            if not isinstance(bucket, dict):
                continue
            for key, name in bucket.items():
                if not (isinstance(key, str) and re.fullmatch(pattern, key) and _is_valid_name(name)):
                    continue
                mapping[key] = name
                if field_name == "entries" and is_v2:
                    indexed_names.add(name)

    # Recover committed or externally replaced documents whose stamp is missing or changed.
    for md_file in target_dir.glob("*.md"):
        if md_file.name in indexed_names or md_file.name.lower().endswith(".extracted.md"):
            continue
        try:
            stamp = _file_stamp(md_file)
            if stamp is None:
                continue
            with md_file.open(encoding="utf-8", errors="replace") as stream:
                head = stream.read(8192)
        except (OSError, ValueError):
            continue
        if not head.startswith("---\n"):
            continue
        header = head[4:].partition("\n---\n")[0]
        matched = False
        if match := _FRONTMATTER_KEY_RE.search(header):
            mapping[match[1]] = md_file.name
            matched = True
        elif not re.search(r"^outlook_dedup_key:", header, re.MULTILINE):
            if entry := _FRONTMATTER_ENTRY_RE.search(header):
                mapping["legacy:" + entry[1].strip()] = md_file.name
                matched = True
        if msgid_match := _FRONTMATTER_MSGID_RE.search(header):
            if msgid_key := _message_id_key_for(msgid_match[1]):
                mapping[msgid_key] = md_file.name
                matched = True
        else:
            from_match = _FRONTMATTER_FROM_RE.search(header)
            subj_match = _FRONTMATTER_SUBJECT_RE.search(header)
            recv_match = _FRONTMATTER_RECEIVED_RE.search(header)
            meta_key = _meta_fingerprint_for(
                from_match[1] if from_match else "",
                subj_match[1] if subj_match else "",
                recv_match[1] if recv_match else "",
            )
            if meta_key:
                mapping[meta_key] = md_file.name
                matched = True
        if matched:
            valid_stamps[md_file.name] = stamp
    return mapping, valid_stamps


def _load_export_index(index_path: Path, target_dir: Path) -> dict[str, str]:
    """Use store-qualified keys plus Message-ID / legacy metadata fallback keys."""
    return _load_export_index_with_stamps(index_path, target_dir)[0]


def load_destination_index_with_stamps(target_dir: Path) -> tuple[dict[str, str], dict[str, list[int]]]:
    _check_output_dir(target_dir)
    return _load_export_index_with_stamps(target_dir / _INDEX_FILENAME, target_dir)


def load_destination_index(target_dir: Path) -> dict[str, str]:
    _check_output_dir(target_dir)
    return _load_export_index(target_dir / _INDEX_FILENAME, target_dir)


def load_workspace_outlook_indexes(
    outlook_root: Path,
) -> tuple[dict[Path, tuple[dict[str, str], dict[str, list[int]]]], dict[str, str]]:
    """Load per-directory (mapping, stamps) and merged workspace keys in a single pass."""
    by_dir: dict[Path, tuple[dict[str, str], dict[str, list[int]]]] = {}
    merged: dict[str, str] = {}
    if not outlook_root.exists() or not _check_output_path(outlook_root, directory=True):
        return by_dir, merged
    try:
        root_idx, root_stamps = load_destination_index_with_stamps(outlook_root)
        by_dir[outlook_root.resolve()] = (root_idx, root_stamps)
        merged.update(root_idx)
    except (OSError, ValueError):
        pass
    try:
        children = sorted(outlook_root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return by_dir, merged
    for child in children:
        if child.name.startswith(".") or child.name in {"assets", "attachments"}:
            continue
        try:
            if not child.is_dir() or not _check_output_path(child, directory=True):
                continue
            sub_idx, sub_stamps = load_destination_index_with_stamps(child)
        except (OSError, ValueError):
            continue
        by_dir[child.resolve()] = (sub_idx, sub_stamps)
        for key, filename in sub_idx.items():
            merged.setdefault(key, f"{child.name}/{filename}")
    return by_dir, merged


def load_workspace_outlook_index(outlook_root: Path) -> dict[str, str]:
    """Merge export indexes across all non-symlink subdirectories under raw/outlook/."""
    return load_workspace_outlook_indexes(outlook_root)[1]


def _save_export_index(
    index_path: Path,
    mapping: dict[str, str],
    *,
    stamps: dict[str, list[int]] | None = None,
) -> None:
    target_dir = index_path.parent
    entries = {k: v for k, v in mapping.items() if k.startswith("sha256:")}
    message_ids = {k: v for k, v in mapping.items() if k.startswith("msgid:")}
    meta_fingerprints = {k: v for k, v in mapping.items() if k.startswith("meta:")}
    out_stamps: dict[str, list[int]] = {}
    all_names = set(entries.values()) | set(message_ids.values()) | set(meta_fingerprints.values())
    for name in all_names:
        if stamps is not None and name in stamps:
            out_stamps[name] = stamps[name]
            continue
        try:
            stamp = _file_stamp(target_dir / name)
            if stamp is not None:
                out_stamps[name] = stamp
                if stamps is not None:
                    stamps[name] = stamp
        except (OSError, ValueError):
            continue
    payload = {
        "version": 2,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "entries": entries,
        "messageIds": message_ids,
        "metaFingerprints": meta_fingerprints,
        "stamps": out_stamps,
    }
    atomic_write_text(index_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", fsync=True)


def _render_email_markdown(
    msg: EmailMessage,
    body_md: str,
    *,
    saved_assets: list[str],
    extra_images: list[tuple[str, str]],
    non_image_attachments: list[AttachmentData],
    ocr_by_asset: dict[str, str],
    saved_attachments: dict[int, tuple[str, str, str]] | None = None,
) -> str:
    received_iso = msg.received_at.isoformat() if msg.received_at else ""
    sender = f"{msg.sender_name} <{msg.sender_email}>" if (msg.sender_name and msg.sender_email) else (
        msg.sender_email or msg.sender_name
    )

    frontmatter = [
        "---",
        'source: "outlook"',
        f"outlook_entry_id: {_yaml_quote(msg.entry_id)}",
        f"outlook_dedup_key: {_yaml_quote(msg.dedup_key)}",
        f"folder: {_yaml_quote(msg.folder_path)}",
        f"subject: {_yaml_quote(msg.subject)}",
        f"from: {_yaml_quote(sender)}",
        f"to: {_yaml_quote(msg.to)}",
    ]
    if msg.sender_department:
        frontmatter.append(f"sender_department: {_yaml_quote(msg.sender_department)}")
    if msg.cc:
        frontmatter.append(f"cc: {_yaml_quote(msg.cc)}")
    if received_iso:
        frontmatter.append(f"received_at: {_yaml_quote(received_iso)}")
    if msg.conversation_id:
        frontmatter.append(f"conversation_id: {_yaml_quote(msg.conversation_id)}")
    if msg.internet_message_id:
        frontmatter.append(f"internet_message_id: {_yaml_quote(msg.internet_message_id)}")
    if saved_assets:
        frontmatter.append(f"assets: {json.dumps(saved_assets, ensure_ascii=False)}")
    frontmatter.append("---")

    def cell(value: str) -> str:
        return value.replace("|", r"\|")

    meta_lines = [
        f"# {msg.subject}",
        "",
        "| 항목 | 내용 |",
        "| --- | --- |",
        f"| 보낸 사람 | {cell(sender)} |",
        f"| 받는 사람 | {cell(msg.to)} |",
    ]
    if msg.cc:
        meta_lines.append(f"| 참조 | {cell(msg.cc)} |")
    if received_iso:
        meta_lines.append(f"| 수신 시각 | {received_iso} |")
    meta_lines.append(f"| 폴더 | {cell(msg.folder_path)} |")

    sections = ["\n".join(frontmatter), "\n".join(meta_lines), "## 본문\n\n" + (body_md or "(본문 없음)")]

    if ocr_by_asset:
        inline_ocr_lines: list[str] = []
        for rel_asset, text in ocr_by_asset.items():
            if not text.strip():
                continue
            quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
            inline_ocr_lines.append(f"### 이미지 텍스트 ({rel_asset})\n\n{quoted}")
        if inline_ocr_lines:
            sections.append("## 이미지 추출 텍스트\n\n" + "\n\n".join(inline_ocr_lines))

    if extra_images:
        img_lines = [f"![{alt}]({rel_path})" for alt, rel_path in extra_images]
        sections.append("## 첨부 이미지\n\n" + "\n\n".join(img_lines))

    if non_image_attachments:
        att_info = saved_attachments or {}
        att_lines: list[str] = []
        for idx, att in enumerate(non_image_attachments):
            size_label = f" ({att.size:,} bytes)" if att.size else ""
            if idx in att_info:
                att_rel, extracted_rel, extract_warn = att_info[idx]
                line = f"- [{_image_label(att.filename)}]({att_rel}){size_label}"
                if extracted_rel:
                    line += f" · [텍스트 추출본]({extracted_rel})"
                elif extract_warn:
                    line += f" (텍스트 추출 실패: {extract_warn})"
                att_lines.append(line)
            elif att.oversized:
                att_lines.append(f"- {att.filename}{size_label} (25MB 초과 미저장)")
            else:
                att_lines.append(f"- {att.filename}{size_label}")
        sections.append("## 첨부 파일\n\n" + "\n".join(att_lines))

    return "\n\n".join(sections).rstrip() + "\n"


def _cleanup_staged_attachments(msg: EmailMessage) -> None:
    for att in msg.attachments:
        if att.staged_path is not None:
            try:
                att.staged_path.unlink(missing_ok=True)
            except OSError:
                pass


def _claim_keys(msg: EmailMessage) -> tuple[str, ...]:
    keys = [msg.dedup_key, f"legacy:{msg.entry_id}"]
    if msg.message_id_key:
        keys.append(msg.message_id_key)
    elif msg.meta_fingerprint:
        keys.append(msg.meta_fingerprint)
    return tuple(keys)


def export_messages_to_raw(
    messages: Iterable[EmailMessage],
    output_dir: Path,
    *,
    save_images: bool = True,
    min_image_bytes: int = 1024,
    save_attachments: bool = False,
    extract_attachments: bool = False,
    attachment_extractor: Callable[[Path, str], str] | None = None,
    dest_rel_dir: str = "",
    enable_ocr: bool = False,
    ocr_fn: Callable[[Path], str] | None = None,
    dry_run: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    existing_index: dict[str, str] | None = None,
    existing_stamps: dict[str, list[int]] | None = None,
    extra_skip_keys: set[str] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    workers: int = 1,
) -> ExportResult:
    """Export normalized emails into `output_dir` (e.g. `<wiki>/raw/outlook/<folder>`)."""
    target_dir = Path(os.path.abspath(output_dir))
    _check_output_dir(target_dir)
    assets_dir = target_dir / "assets"
    _check_output_path(assets_dir, directory=True)
    attachments_dir = target_dir / "attachments"
    if save_attachments:
        _check_output_path(attachments_dir, directory=True)
    index_path = target_dir / _INDEX_FILENAME
    if existing_index is None:
        existing, stamps_map = _load_export_index_with_stamps(index_path, target_dir)
    else:
        existing = existing_index.copy()
        stamps_map = existing_stamps.copy() if existing_stamps is not None else {}

    scanned = 0
    exported = 0
    skipped = 0
    failed = 0
    images_saved = 0
    attachments_saved = 0
    exported_files_seq: list[tuple[int, str]] = []
    exported_by_key_seq: list[tuple[int, tuple[str, str]]] = []
    errors: list[dict[str, str]] = []
    ocr_runner = ocr_fn or (_default_ocr_image if enable_ocr else None)
    index_error = ""
    worker_count = 1 if dry_run else max(1, min(int(workers or 1), 8))
    state_lock = threading.Lock()
    in_flight_keys: set[str] = set()
    dir_ready = False

    def _flush_index() -> None:
        nonlocal index_error
        try:
            _save_export_index(index_path, existing, stamps=stamps_map)
        except (OSError, ValueError) as exc:
            # Committed documents can rebuild the cache on the next run.
            index_error = str(exc)
        else:
            index_error = ""

    def _notify(status: str, subject: str) -> None:
        if on_progress is not None:
            on_progress({
                "processed": scanned,
                "exported": exported,
                "skipped": skipped,
                "failed": failed,
                "imagesSaved": images_saved,
                "attachmentsSaved": attachments_saved,
                "status": status,
                "subject": subject,
            })

    def _process_one(seq: int, msg: EmailMessage, claimed_keys: tuple[str, ...]) -> None:
        nonlocal scanned, exported, failed, images_saved, attachments_saved, dir_ready
        staged_to_cleanup: set[Path] = {
            att.staged_path for att in msg.attachments if att.staged_path is not None
        }
        try:
            short_hash = hashlib.sha256(msg.dedup_key.encode("utf-8")).hexdigest()[:10]
            date_prefix = msg.received_at.strftime("%Y-%m-%d") if msg.received_at else "undated"
            base_slug = sanitize_filename(msg.subject, fallback="mail", max_len=64)
            md_filename = f"{date_prefix}_{short_hash}_{base_slug}.md"
            md_path = target_dir / md_filename
            _check_output_path(md_path)

            cid_map: dict[str, str] = {}
            location_map: dict[str, str] = {}
            saved_assets: list[str] = []
            saved_image_entries: list[tuple[str, str, bytes | None, Path | None]] = []
            non_image_attachments: list[AttachmentData] = []
            ocr_by_asset: dict[str, str] = {}

            img_index = 0
            for att in msg.attachments:
                if not att.is_image:
                    non_image_attachments.append(att)
                    continue
                if not save_images:
                    continue
                raw_bytes: bytes | None = None
                staged_path = att.staged_path
                if staged_path is not None:
                    actual_size = staged_path.stat().st_size
                    if min_image_bytes > 0 and actual_size < min_image_bytes:
                        continue
                else:
                    raw_bytes = att.read_bytes()
                    if min_image_bytes > 0 and len(raw_bytes) < min_image_bytes:
                        continue
                img_index += 1
                ext = att.suffix
                safe_img = re.sub(r"[^\w-]+", "_", Path(att.filename).stem)[:36] or "image"
                asset_name = f"{short_hash}_{img_index:02d}_{safe_img}{ext}"
                asset_rel = f"assets/{asset_name}"
                _check_output_path(assets_dir / asset_name)
                saved_assets.append(asset_rel)
                saved_image_entries.append((att.filename, asset_rel, raw_bytes, staged_path))

                if att.content_id:
                    norm_cid = _normalize_cid(att.content_id)
                    cid_map[norm_cid] = asset_rel
                    if "@" in norm_cid:
                        cid_map.setdefault(norm_cid.split("@", 1)[0], asset_rel)
                if att.content_location:
                    location_map[att.content_location.strip().lower()] = asset_rel

                if enable_ocr and ocr_runner is not None and not dry_run:
                    if staged_path is not None:
                        extracted_text = (ocr_runner(staged_path) or "").strip()
                    else:
                        assert raw_bytes is not None
                        with tempfile.TemporaryDirectory(prefix="outlook_ocr_") as tmp:
                            preview = Path(tmp) / asset_name
                            preview.write_bytes(raw_bytes)
                            extracted_text = (ocr_runner(preview) or "").strip()
                    if extracted_text:
                        ocr_by_asset[asset_rel] = extracted_text

            used_inline_assets: set[str] = set()
            if msg.body_html.strip():
                rewritten_html, used_inline_assets = rewrite_html_cid_sources(
                    msg.body_html, cid_map, location_map
                )
                body_md = html_to_markdown(rewritten_html)
                if not body_md.strip():
                    body_md = msg.body_text.strip()
                    used_inline_assets.clear()
                # Catch any remaining cid: links that survived HTML parsing.
                def _md_cid_sub(match: re.Match[str]) -> str:
                    alt, cid_uri = match.group(1), match.group(2)
                    key = _normalize_cid(cid_uri)
                    rel = cid_map.get(key) or (cid_map.get(key.split("@", 1)[0]) if "@" in key else None)
                    if not rel:
                        return match.group(0)
                    used_inline_assets.add(rel)
                    return f"![{alt}]({rel})"

                body_md = _CID_MD_RE.sub(_md_cid_sub, body_md)
            else:
                body_md = msg.body_text.strip()

            extra_images = [
                (_image_label(fname), rel)
                for fname, rel, _, _ in saved_image_entries if rel not in used_inline_assets
            ]
            saved_doc_entries: list[tuple[int, str, bytes | None, Path | None]] = []
            saved_attachments_meta: dict[int, tuple[str, str, str]] = {}
            doc_index = 0
            if save_attachments and not dry_run:
                for idx, att in enumerate(non_image_attachments):
                    if att.oversized or not att.is_document:
                        continue
                    if att.staged_path is None and att.content_bytes is None:
                        continue
                    if att.staged_path is not None:
                        if att.staged_path.stat().st_size > MAX_ATTACHMENT_BYTES:
                            att.oversized = True
                            continue
                    elif att.content_bytes is not None and len(att.content_bytes) > MAX_ATTACHMENT_BYTES:
                        att.oversized = True
                        continue
                    doc_index += 1
                    safe_doc = sanitize_filename(att.filename, fallback="document", max_len=64)
                    doc_name = f"{short_hash}_{doc_index:02d}_{safe_doc}"
                    doc_rel = f"attachments/{doc_name}"
                    _check_output_path(attachments_dir / doc_name)
                    saved_doc_entries.append((idx, doc_rel, att.content_bytes, att.staged_path))

            if cancel_check is not None and cancel_check():
                with state_lock:
                    for key in claimed_keys:
                        in_flight_keys.discard(key)
                return

            if not dry_run and saved_doc_entries:
                if not dir_ready:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    dir_ready = True
                attachments_dir.mkdir(parents=True, exist_ok=True)
                for idx, doc_rel, data, staged_path in saved_doc_entries:
                    dest_doc = target_dir / doc_rel
                    if staged_path is not None:
                        _check_output_path(dest_doc)
                        os.replace(str(staged_path), str(dest_doc))
                        staged_to_cleanup.discard(staged_path)
                    else:
                        assert data is not None
                        atomic_write_bytes(dest_doc, data, fsync=False, validate_dir=False)
                    extracted_rel = ""
                    extract_warn = ""
                    if extract_attachments and attachment_extractor is not None:
                        rel_source = f"{dest_rel_dir}/{doc_rel}" if dest_rel_dir else doc_rel
                        try:
                            extracted_text = attachment_extractor(dest_doc, rel_source)
                            if extracted_text:
                                comp_path = dest_doc.with_name(dest_doc.name + ".extracted.md")
                                _check_output_path(comp_path)
                                atomic_write_text(comp_path, extracted_text, fsync=False, validate_dir=False)
                                extracted_rel = f"{doc_rel}.extracted.md"
                        except Exception as exc:
                            extract_warn = str(exc)[:120]
                    saved_attachments_meta[idx] = (doc_rel, extracted_rel, extract_warn)

            markdown_doc = _render_email_markdown(
                msg,
                body_md,
                saved_assets=saved_assets,
                extra_images=extra_images,
                non_image_attachments=non_image_attachments,
                ocr_by_asset=ocr_by_asset,
                saved_attachments=saved_attachments_meta,
            )

            encoded = markdown_doc.encode("utf-8")
            if len(encoded) > MAX_MARKDOWN_BYTES:
                raise ValueError(
                    f"Markdown size {len(encoded):,} bytes exceeds Studio limit {MAX_MARKDOWN_BYTES:,} bytes"
                )
            md_stamp: list[int] | None = None
            if cancel_check is not None and cancel_check():
                with state_lock:
                    for key in claimed_keys:
                        in_flight_keys.discard(key)
                return
            if not dry_run:
                if not dir_ready:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    dir_ready = True
                for _, relative, data, staged_path in saved_image_entries:
                    dest_asset = target_dir / relative
                    if staged_path is not None:
                        _check_output_path(dest_asset)
                        dest_asset.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(str(staged_path), str(dest_asset))
                        staged_to_cleanup.discard(staged_path)
                    else:
                        assert data is not None
                        atomic_write_bytes(dest_asset, data, fsync=False, validate_dir=False)
                atomic_write_bytes(md_path, encoded, fsync=False, validate_dir=False)
                md_stamp = _file_stamp(md_path)

            with state_lock:
                existing[msg.dedup_key] = md_filename
                if msg.message_id_key:
                    existing[msg.message_id_key] = md_filename
                elif msg.meta_fingerprint:
                    existing[msg.meta_fingerprint] = md_filename
                if md_stamp is not None:
                    stamps_map[md_filename] = md_stamp
                if extra_skip_keys is not None:
                    extra_skip_keys.add(msg.dedup_key)
                    if msg.message_id_key:
                        extra_skip_keys.add(msg.message_id_key)
                    elif msg.meta_fingerprint:
                        extra_skip_keys.add(msg.meta_fingerprint)
                for key in claimed_keys:
                    in_flight_keys.discard(key)
                images_saved += len(saved_image_entries)
                attachments_saved += len(saved_doc_entries)
                exported += 1
                scanned += 1
                exported_files_seq.append((seq, md_path.as_posix()))
                exported_by_key_seq.append((seq, (msg.dedup_key, md_path.as_posix())))
                if not dry_run and exported % 100 == 0:
                    _flush_index()
                _notify("exported", msg.subject)
        except Exception as exc:
            with state_lock:
                for key in claimed_keys:
                    in_flight_keys.discard(key)
                scanned += 1
                failed += 1
                errors.append({"entryId": msg.entry_id, "subject": msg.subject, "error": str(exc)})
                _notify("failed", msg.subject)
        finally:
            for leftover in staged_to_cleanup:
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass

    cancelled = False
    seq_counter = 0
    if worker_count == 1:
        for msg in messages:
            if cancel_check is not None and cancel_check():
                _cleanup_staged_attachments(msg)
                cancelled = True
                break
            if not msg.entry_id:
                _cleanup_staged_attachments(msg)
                scanned += 1
                failed += 1
                errors.append({"subject": msg.subject, "error": "Missing EntryID"})
                _notify("failed", msg.subject)
                continue
            lookup = msg.lookup_keys
            if any(key in existing or (extra_skip_keys is not None and key in extra_skip_keys) for key in lookup):
                _cleanup_staged_attachments(msg)
                scanned += 1
                skipped += 1
                _notify("skipped", msg.subject)
                continue
            seq_counter += 1
            _process_one(seq_counter, msg, _claim_keys(msg))
    else:
        work_queue: queue.Queue[tuple[int, EmailMessage, tuple[str, ...]] | None] = queue.Queue(maxsize=32)

        def _worker_loop() -> None:
            while True:
                job = work_queue.get()
                if job is None:
                    return
                seq, msg, claimed = job
                if cancel_check is not None and cancel_check():
                    _cleanup_staged_attachments(msg)
                    with state_lock:
                        for key in claimed:
                            in_flight_keys.discard(key)
                    continue
                _process_one(seq, msg, claimed)

        threads = [
            threading.Thread(target=_worker_loop, name=f"outlook-export-worker-{idx}", daemon=True)
            for idx in range(worker_count)
        ]
        for thread in threads:
            thread.start()
        try:
            for msg in messages:
                if cancel_check is not None and cancel_check():
                    _cleanup_staged_attachments(msg)
                    cancelled = True
                    break
                if not msg.entry_id:
                    _cleanup_staged_attachments(msg)
                    with state_lock:
                        scanned += 1
                        failed += 1
                        errors.append({"subject": msg.subject, "error": "Missing EntryID"})
                        _notify("failed", msg.subject)
                    continue
                lookup = msg.lookup_keys
                claimed = _claim_keys(msg)
                with state_lock:
                    if any(
                        key in existing
                        or key in in_flight_keys
                        or (extra_skip_keys is not None and key in extra_skip_keys)
                        for key in lookup
                    ):
                        scanned += 1
                        skipped += 1
                        _notify("skipped", msg.subject)
                        already_present = True
                    else:
                        in_flight_keys.update(claimed)
                        already_present = False
                if already_present:
                    _cleanup_staged_attachments(msg)
                    continue
                seq_counter += 1
                while True:
                    if cancel_check is not None and cancel_check():
                        _cleanup_staged_attachments(msg)
                        with state_lock:
                            for key in claimed:
                                in_flight_keys.discard(key)
                        cancelled = True
                        break
                    try:
                        work_queue.put((seq_counter, msg, claimed), timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if cancelled:
                    break
        finally:
            if cancelled:
                # Drain queued-but-unstarted items immediately so cancellation returns promptly.
                while True:
                    try:
                        pending = work_queue.get_nowait()
                    except queue.Empty:
                        break
                    if pending is not None:
                        _, pending_msg, pending_claimed = pending
                        _cleanup_staged_attachments(pending_msg)
                        with state_lock:
                            for key in pending_claimed:
                                in_flight_keys.discard(key)
            for _ in threads:
                work_queue.put(None)
            for thread in threads:
                thread.join()

    if not cancelled and cancel_check is not None and cancel_check():
        cancelled = True
    if not dry_run and (exported or (existing and not index_path.exists())):
        _flush_index()
    if existing_index is not None:
        existing_index.update(existing)
    if existing_stamps is not None:
        existing_stamps.update(stamps_map)

    exported_files_seq.sort(key=lambda item: item[0])
    exported_by_key_seq.sort(key=lambda item: item[0])
    return ExportResult(
        index_error=index_error,
        cancelled=cancelled,
        output_dir=target_dir.as_posix(),
        scanned=scanned,
        exported=exported,
        skipped=skipped,
        failed=failed,
        images_saved=images_saved,
        attachments_saved=attachments_saved,
        exported_files=tuple(path for _, path in exported_files_seq),
        exported_by_key=tuple(pair for _, pair in exported_by_key_seq),
        errors=tuple(errors),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export local Windows Classic Outlook emails to Studio v2 Markdown under raw/."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    folders_cmd = sub.add_parser("folders", help="List Outlook stores, full folder paths, and mail counts.")
    folders_cmd.add_argument("--json", action="store_true", help="Output JSON.")

    export_cmd = sub.add_parser("export", help="Export emails from a selected Outlook folder to Markdown.")
    export_cmd.add_argument("--folder", required=True, help='Full Outlook folder path, e.g. "user@co.com/받은 편지함".')
    export_cmd.add_argument("--out", required=True, type=Path, help="Destination directory under raw/ (e.g. wiki/raw/outlook/inbox).")
    period = export_cmd.add_mutually_exclusive_group()
    period.add_argument("--days", type=int, default=None, help="Fetch only emails received in the last N days.")
    period.add_argument("--all", action="store_true", help="Fetch emails across the entire time range.")
    export_cmd.add_argument("--limit", type=int, default=None, help="Maximum number of emails to fetch.")
    export_cmd.add_argument("--subfolders", action="store_true", help="Include child folders recursively.")
    export_cmd.add_argument("--no-images", action="store_true", help="Do not save image attachments into assets/.")
    export_cmd.add_argument("--save-attachments", action="store_true", help="Save document attachments (PDF/Office/HWP/etc.) into attachments/.")
    export_cmd.add_argument(
        "--min-image-bytes",
        type=int,
        default=1024,
        help="Skip tiny images (e.g. tracking pixels) smaller than this byte threshold (0 keeps all).",
    )
    export_cmd.add_argument("--ocr", action="store_true", help="Run optional offline OCR on saved images.")
    export_cmd.add_argument("--dry-run", action="store_true", help="Scan and report without writing files.")
    export_cmd.add_argument("--json", action="store_true", help="Output JSON summary.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    with OutlookMailService() as service:
        if args.command == "folders":
            folders = service.list_folders()
            if args.json:
                print(json.dumps([f.to_dict() for f in folders], ensure_ascii=False, indent=2))
            else:
                for f in folders:
                    print(f"[{f.store_name}] {f.full_path} ({f.item_count} items, {f.unread_count} unread)")
            return 0

        since_days = None if args.all else args.days
        target_dir = Path(os.path.abspath(args.out))
        existing_index, existing_stamps = load_destination_index_with_stamps(target_dir)
        staging_dir = None if (args.dry_run or args.no_images) else (target_dir / "assets")
        if staging_dir is not None:
            _check_output_path(staging_dir, directory=True)
        att_staging_dir = None if (args.dry_run or not args.save_attachments) else (target_dir / "attachments")
        if att_staging_dir is not None:
            _check_output_path(att_staging_dir, directory=True)
        messages = service.iter_messages(
            args.folder,
            since_days=since_days,
            limit=args.limit,
            include_subfolders=args.subfolders,
            save_images=not args.no_images,
            min_image_bytes=max(0, args.min_image_bytes),
            save_attachments=args.save_attachments,
            skip_dedup_keys=set(existing_index),
            asset_staging_dir=staging_dir,
            attachment_staging_dir=att_staging_dir,
        )
        result = export_messages_to_raw(
            messages,
            args.out,
            save_images=not args.no_images,
            min_image_bytes=max(0, args.min_image_bytes),
            save_attachments=args.save_attachments,
            enable_ocr=args.ocr,
            dry_run=args.dry_run,
            existing_index=existing_index,
            existing_stamps=existing_stamps,
            workers=4,
        )
        if service.fetch_errors:
            count = len(service.fetch_errors)
            result = replace(result, scanned=result.scanned + count, failed=result.failed + count,
                             errors=(*result.errors, *service.fetch_errors))
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(
                f"Exported {result.exported} / {result.scanned} emails "
                f"(skipped={result.skipped}, failed={result.failed}, images={result.images_saved}) -> {result.output_dir}"
            )
            for error in result.errors:
                print(f"{error.get('entryId') or error.get('folder') or error.get('subject')}: {error['error']}",
                      file=sys.stderr)
            if result.index_error:
                print(f"Index write failed: {result.index_error}", file=sys.stderr)
        return 1 if result.failed or result.index_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
