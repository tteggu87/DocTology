"""Read-only investigation tools and the structured evidence passed to the chat planner."""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
import hashlib
from itertools import islice
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
from threading import Lock
import time

from studio.core.citations import ReadExcerpts, _lines, receipt_windows
from studio.core.extractors import extraction_issues
from studio.core.llm import LLMCancelledError
from studio.core.retrieval import (
    MAX_FILE_BYTES,
    DocumentInventory,
    ReadReceipt,
    UnifiedRetrieval,
    _extract_raw_link_targets,
    _extract_title,
    _file_stamp,
    _order_paths_newest_first,
    _read_regular_snapshot,
    _normalize,
    _trust_stat_only_cache,
    is_outlook_path,
)
from studio.core.sleek_ranking import run_bipartite_ppr


__all__ = [
    "DocumentMeta", "extract_document_meta", "collect_inventory_meta", "parse_query_directives",
    "tool_filter_meta", "tool_grep_literal", "tool_peek_outline", "tool_read_lines",
    "tool_traverse_links", "bipartite_ppr_bridge", "build_evidence_notebook", "planner_notebook_view",
]

_META_CACHE_MAX = 2048
_MAX_SCAN_FILES = 400
_MAX_SCAN_BYTES = 16_000_000
_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\r?\n([\s\S]*?)^---[ \t]*(?:\r?\n|\Z)", re.M)
_META_FIELD = re.compile(r"^([a-z_]+):[ \t]*(.*)$")
_MAIL_HEADER = re.compile(r"^(?:-\s+)?(?:\*\*)?(from|date|subject):(?:\*\*)?\s*(.+)$", re.I)
_THREAD_PREFIX = re.compile(r"^(?:(?:re|fwd|fw)\s*:|\[(?:외부|external)\])\s*", re.I)
_IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    r"[vV][0-9]{1,6}(?:\.[0-9]{1,6}){1,3}"
    r"|(?:[A-Za-z]{2,12}[-_])?[A-Za-z]{2,12}[-_]?[0-9]{1,10}(?:[-_][A-Za-z0-9]{1,12}){0,2}"
    r"|[Rr][Ee][Vv][-_][A-Za-z][0-9]{0,4}"
    r"|[A-Z]{2,12}(?:[-_][A-Z]{2,12}){1,2}"
    r")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
)
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATE_IN_QUERY = re.compile(r"(?<![0-9])([0-9]{4})[-./]([0-9]{1,2})(?:[-./]([0-9]{1,2}))?(?![0-9-])")
_KO_DATE_IN_QUERY = re.compile(
    r"(?:(?<![0-9])'?([0-9]{2}|[0-9]{4})\s*년\s*)?(?<![0-9개])([0-9]{1,2})\s*월(?:\s*([0-9]{1,2})\s*일)?"
)
_HEADING = re.compile(r"^ {0,3}(#{1,4})(?:[ \t]+(.*)|$)")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_TABLE_RULE = re.compile(r":?-+:?")


@dataclass(frozen=True, slots=True)
class DocumentMeta:
    path: str
    title: str
    date: str
    timestamp: str
    sender: str
    folder: str
    domain: str
    layer: str
    thread_key: str
    tags: tuple[str, ...]
    identifiers: tuple[str, ...]
    sha256: str


@dataclass(frozen=True, slots=True)
class _DocumentFacts:
    meta: DocumentMeta
    markdown_targets: tuple[str, ...]
    wiki_targets: tuple[str, ...]
    email_meta: DocumentMeta


_META_CACHE: OrderedDict[Path, tuple[tuple, _DocumentFacts]] = OrderedDict()
_META_LOCK = Lock()


def _norm_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _scoped_file(retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str) -> Path | None:
    if not isinstance(inv, DocumentInventory) or inv.owner is not retrieval or path not in inv:
        return None
    candidate = inv[path]
    if not retrieval._admitted_relatives_for_path(path) or candidate != retrieval.workspace_root / path:
        return None
    if path.startswith("/") or not retrieval._is_safe_regular_file(candidate, max_bytes=MAX_FILE_BYTES):
        return None
    return candidate


def _snapshot(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str,
    *, candidate: Path | None = None, before: os.stat_result | None = None,
) -> tuple[bytes, str] | None:
    candidate = candidate if candidate is not None else _scoped_file(retrieval, inv, path)
    if candidate is None:
        return None
    try:
        raw = _read_regular_snapshot(candidate, before if before is not None else candidate.lstat())
        text = raw.decode("utf-8")
        if not extraction_issues(retrieval.workspace_root, path, companion_text=text):
            return raw, text
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _check_scan_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise LLMCancelledError("Chat tool cancelled")


@dataclass
class _ScanBudget:
    files: int
    bytes: int
    cancel_check: Callable[[], bool] | None
    truncated: bool = False

    def files_in(self, retrieval: UnifiedRetrieval, inv: DocumentInventory, paths: Iterable[str]):
        for path in paths:
            _check_scan_cancel(self.cancel_check)
            if self.files <= 0 or self.bytes <= 0:
                self.truncated = True
                break
            candidate = _scoped_file(retrieval, inv, path)
            if candidate is None:
                continue
            try:
                before = candidate.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE_BYTES:
                continue
            cost = before.st_size + 1
            if cost > self.bytes:
                self.truncated = True
                continue
            self.files -= 1
            self.bytes -= cost
            yield path, candidate, before
        _check_scan_cancel(self.cancel_check)


def _identifiers(text: str, limit: int = 24) -> tuple[str, ...]:
    found: dict[str, str] = {}
    for match in _IDENTIFIER.finditer(text):
        token = match[0]
        if len(token) <= 40:
            normalized = token.lower() if token[0] in "vV" and "." in token else token.upper()
            found.setdefault(normalized, normalized)
        if len(found) >= limit:
            break
    return tuple(found)


def _scalar(value: str) -> str:
    """Read the common quoted and plain metadata scalars in minimal installs."""
    value = value.strip()
    if value.startswith('"'):
        import json

        try:
            return str(json.JSONDecoder().raw_decode(value)[0])
        except ValueError:
            return ""
    if value.startswith("'"):
        match = re.match(r"'((?:[^']|'')*)'", value)
        return match[1].replace("''", "'") if match else ""
    return re.split(r"(?:^|\s)#", value, maxsplit=1)[0].rstrip()


def _frontmatter_fields(block: str) -> dict:
    # BaseLoader keeps dates and numeric-looking identifiers as exact string scalars.
    try:
        import yaml
    except ImportError:
        fields: dict = {}
        active_tags = False
        for line in block.splitlines():
            match = _META_FIELD.match(line)
            if match:
                key, value = match.groups()
                if key == "tags" and value.strip().startswith("["):
                    fields[key] = [_scalar(item) for item in value.strip().strip("[]").split(",")]
                else:
                    fields[key] = _scalar(value)
                active_tags = key == "tags" and not value.strip()
                if active_tags:
                    fields["tags"] = []
            elif active_tags and (item := re.match(r"^\s*-\s+(.*)", line)):
                fields["tags"].append(_scalar(item[1]))
        return fields
    try:
        fields = yaml.load(block, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, RecursionError):
        return {}
    return fields if isinstance(fields, dict) else {}


def _valid_day(value: str) -> str:
    if isinstance(value, str) and _DAY.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return ""


def _timestamp(value: str) -> tuple[str, str]:
    if day := _valid_day(value):
        return day, day
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return "", ""
    return dt.date().isoformat(), dt.isoformat()


def _mail_headers(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in body[:8192].splitlines()[:32]:
        if match := _MAIL_HEADER.fullmatch(line.strip()):
            fields.setdefault(match[1].lower(), match[2].strip())
        elif line.strip() and not re.match(r"^#\s", line):
            if not re.match(r"^(?:to|cc|sent):", line, flags=re.I):
                break
    return fields


def _thread_key(subject: str) -> str:
    subject = _normalize(subject).strip()
    while prefix := _THREAD_PREFIX.match(subject):
        subject = subject[prefix.end():]
    return " ".join(subject.split())


def _parse_facts(path: str, text: str, sha256: str) -> _DocumentFacts:
    frontmatter = _FRONTMATTER.match(text, 0, 16384)
    fields = _frontmatter_fields(frontmatter[1]) if frontmatter else {}
    body = text[frontmatter.end():] if frontmatter else text
    email = is_outlook_path(path)
    headers = _mail_headers(body)

    def scalar(key: str) -> str:
        value = fields.get(key)
        return value.strip()[:512] if isinstance(value, str) else ""

    tags = fields.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    identifiers = _identifiers(body)
    link_targets = _extract_raw_link_targets(body)

    def metadata(mail: bool) -> DocumentMeta:
        subject = scalar("subject") or (headers.get("subject", "") if mail else "")
        title = scalar("title") or subject or _extract_title(body, PurePosixPath(path).stem)
        sender = scalar("from") or scalar("sender") or (headers.get("from", "") if mail else "")
        sender_email = scalar("sender_email")
        if sender_email and _normalize(sender_email) not in _normalize(sender):
            sender = f"{sender} <{sender_email}>" if sender else sender_email
        day = timestamp = ""
        for value in (scalar("date"), scalar("received"), scalar("received_at"), scalar("created"),
                      scalar("updated"), headers.get("date", "") if mail else ""):
            if value:
                day, timestamp = _timestamp(value)
                if day:
                    break
        return DocumentMeta(
            path, title.strip()[:512], day, timestamp, _normalize(sender).strip(),
            scalar("folder") or scalar("outlook_folder") or PurePosixPath(path).parent.as_posix(),
            "email" if mail else "general", "raw" if path.casefold().startswith("raw/") else "wiki",
            _thread_key(subject or title) if mail else "",
            tuple(tag.strip()[:120] for tag in tags[:64] if isinstance(tag, str) and tag.strip())
            if isinstance(tags, list) else (),
            tuple(dict.fromkeys((*_identifiers(title), *identifiers)))[:24], sha256,
        )

    email_meta = metadata(True)
    return _DocumentFacts(email_meta if email else metadata(False), *link_targets, email_meta)


def _cached_facts(candidate: Path, key: tuple) -> _DocumentFacts | None:
    with _META_LOCK:
        cached = _META_CACHE.get(candidate)
        if cached is not None and cached[0] == key:
            _META_CACHE.move_to_end(candidate)
            return cached[1]
    return None


def _document_facts(path: str, candidate: Path, before: os.stat_result) -> _DocumentFacts | None:
    trust_stat = _trust_stat_only_cache()
    try:
        key = (path, *_file_stamp(before))
        if trust_stat and (cached := _cached_facts(candidate, key)) is not None:
            return cached
        raw = _read_regular_snapshot(candidate, before)
        digest = hashlib.sha256(raw).hexdigest()
        if not trust_stat:
            key = (path, digest)
            if (cached := _cached_facts(candidate, key)) is not None:
                return cached
        facts = _parse_facts(path, raw.decode("utf-8"), digest)
    except (OSError, RuntimeError, ValueError):
        return None
    # Avoid retaining a large generated link list on the metadata cache.
    if sum(map(len, facts.markdown_targets + facts.wiki_targets)) <= 16384:
        with _META_LOCK:
            _META_CACHE[candidate] = (key, facts)
            _META_CACHE.move_to_end(candidate)
            if len(_META_CACHE) > _META_CACHE_MAX:
                _META_CACHE.popitem(last=False)
    return facts


def _scan_facts_with_status(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, paths: Iterable[str], *,
    legacy_email_targets: Collection[str], cancel_check: Callable[[], bool] | None,
    max_files: int, max_total_bytes: int,
) -> tuple[dict[str, _DocumentFacts], bool]:
    budget = _ScanBudget(min(max_files, _MAX_SCAN_FILES), min(max_total_bytes, _MAX_SCAN_BYTES), cancel_check)
    facts = {}
    for path, candidate, before in budget.files_in(retrieval, inv, paths):
        info = _document_facts(path, candidate, before)
        if info is not None:
            facts[path] = replace(info, meta=info.email_meta) if path in legacy_email_targets else info
    return facts, budget.truncated


def _scan_facts(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, paths: Iterable[str], *,
    legacy_email_targets: Collection[str], cancel_check: Callable[[], bool] | None,
    max_files: int, max_total_bytes: int,
) -> dict[str, _DocumentFacts]:
    facts, _ = _scan_facts_with_status(
        retrieval, inv, paths, legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
        max_files=max_files, max_total_bytes=max_total_bytes,
    )
    return facts


def extract_document_meta(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str, *, legacy_email_targets: Collection[str] = (),
) -> DocumentMeta | None:
    path = _norm_path(path)
    candidate = _scoped_file(retrieval, inv, path)
    if candidate is None:
        return None
    try:
        facts = _document_facts(path, candidate, candidate.lstat())
    except OSError:
        return None
    return (facts.email_meta if path in legacy_email_targets else facts.meta) if facts else None


def collect_inventory_meta(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, *,
    legacy_email_targets: Collection[str] = (), cancel_check: Callable[[], bool] | None = None,
    max_files: int = _MAX_SCAN_FILES, max_total_bytes: int = _MAX_SCAN_BYTES,
    priority_paths: Iterable[str] = (), newest_first: bool = False,
) -> dict[str, DocumentMeta]:
    _check_scan_cancel(cancel_check)
    ordered = _order_paths_newest_first(inv, inv) if newest_first else sorted(inv)
    paths = dict.fromkeys([*(path for path in priority_paths if path in inv), *ordered])
    facts = _scan_facts(
        retrieval, inv, paths, legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
        max_files=max_files, max_total_bytes=max_total_bytes,
    )
    return {path: info.meta for path, info in facts.items()}


def _newest_first(items: list[DocumentMeta]) -> list[DocumentMeta]:
    return sorted(sorted(items, key=lambda meta: meta.path), key=lambda meta: meta.date, reverse=True)


def tool_filter_meta(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, *, after: str = "", before: str = "",
    sender: str = "", folder: str = "", domain: str = "", layer: str = "", limit: int = 20,
    legacy_email_targets: Collection[str] = (), cancel_check: Callable[[], bool] | None = None,
    max_files: int = _MAX_SCAN_FILES, max_total_bytes: int = _MAX_SCAN_BYTES,
    priority_paths: Iterable[str] = (), newest_first: bool = True,
) -> dict:
    after, before = _valid_day(after), _valid_day(before)
    sender = _normalize(sender).strip()
    folder = _normalize(folder).strip().replace("\\", "/")
    _check_scan_cancel(cancel_check)
    ordered = _order_paths_newest_first(inv, inv, after=after, before=before) if newest_first else sorted(inv)
    paths = dict.fromkeys([*(path for path in priority_paths if path in inv), *ordered])
    facts, truncated = _scan_facts_with_status(
        retrieval, inv, paths, legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
        max_files=max_files, max_total_bytes=max_total_bytes,
    )
    metas = {path: info.meta for path, info in facts.items()}
    matched = _newest_first([
        meta for meta in metas.values()
        if (not after or meta.date >= after)
        and (not before or (meta.date and meta.date <= before))
        and sender in meta.sender
        and folder in _normalize(meta.folder).replace("\\", "/")
        and (not domain or domain == meta.domain)
        and (not layer or layer == meta.layer)
    ])
    keys = ("path", "title", "date", "sender", "folder")
    return {
        "tool": "filter_meta", "hits": len(matched), "totalScanned": len(metas), "truncated": truncated,
        "items": [{key: getattr(meta, key) for key in keys} for meta in matched[:max(0, limit)]],
    }


def tool_grep_literal(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, pattern: str, *, case_sensitive: bool = False,
    limit: int = 25, max_files: int = _MAX_SCAN_FILES, max_total_bytes: int = _MAX_SCAN_BYTES,
    cancel_check: Callable[[], bool] | None = None, newest_first: bool = True,
) -> dict:
    pattern = pattern.strip()
    if not 1 <= len(pattern) <= 120:
        raise ValueError("pattern must contain 1 to 120 characters")
    needle = pattern if case_sensitive else pattern.casefold()
    matches: list[dict] = []
    scanned = 0
    budget = _ScanBudget(min(max_files, _MAX_SCAN_FILES), min(max_total_bytes, _MAX_SCAN_BYTES), cancel_check)
    ordered = _order_paths_newest_first(inv, inv) if newest_first else sorted(inv)
    for path, candidate, before in budget.files_in(retrieval, inv, ordered):
        snapshot = _snapshot(retrieval, inv, path, candidate=candidate, before=before)
        if snapshot is None:
            continue
        lines = snapshot[1].splitlines()
        scanned += 1
        for index, line in enumerate(lines):
            if needle not in (line if case_sensitive else line.casefold()):
                continue
            if len(matches) >= limit:
                budget.truncated = True
                break
            matches.append({
                "path": path, "line": index + 1, "text": line[:200],
                "before": lines[index - 1][:120] if index else "",
                "after": lines[index + 1][:120] if index + 1 < len(lines) else "",
            })
        else:
            continue
        break
    return {"tool": "grep_literal", "hits": len(matches), "scannedFiles": scanned,
            "truncated": budget.truncated, "matches": matches}


def _table_cells(line: str) -> list[str]:
    # A table may omit its outer pipes. Escaped pipes are part of a cell.
    cells = _CELL_SPLIT.split(line.strip())
    if len(cells) < 2:
        return []
    if cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells.pop()
    return [cell.strip() for cell in cells]


def tool_peek_outline(retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str) -> dict:
    norm_path = _norm_path(path)
    result = {"tool": "peek_outline", "path": norm_path, "headings": [], "tables": [],
              "totalLines": 0, "totalChars": 0}
    snapshot = _snapshot(retrieval, inv, norm_path)
    if snapshot is None:
        return result
    _, text = snapshot
    lines = list(_lines(text))
    frontmatter = _FRONTMATTER.match(text, 0, 16384)
    body_start = frontmatter.end() if frontmatter else 0
    result.update(totalLines=len(lines), totalChars=len(text))
    headings, tables = result["headings"], result["tables"]
    index = 0
    while index < len(lines) and (len(headings) < 40 or len(tables) < 12):
        offset, number, line, code = lines[index]
        index += 1
        if code or offset < body_start:
            continue
        heading = _HEADING.fullmatch(line)
        if heading:
            if len(headings) < 40:
                title = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", (heading[2] or "").strip())
                headings.append({"level": len(heading[1]), "title": title[:120], "line": number, "offset": offset})
            continue
        if len(tables) >= 12 or index >= len(lines) or lines[index][3]:
            continue
        header = _table_cells(line)
        rule = _table_cells(lines[index][2])
        if not header or len(header) != len(rule) or not all(_TABLE_RULE.fullmatch(cell) for cell in rule):
            continue
        index += 1
        first_body_row = index
        while index < len(lines) and not lines[index][3] and _table_cells(lines[index][2]):
            index += 1
        tables.append({"line": number, "header": line.strip()[:160], "rows": index - first_body_row})
    return result


def tool_read_lines(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str, start_line: int, end_line: int,
    *, max_chars: int = 10000,
) -> ReadReceipt | None:
    if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line or max_chars < 1:
        return None
    norm_path = _norm_path(path)
    snapshot = _snapshot(retrieval, inv, norm_path)
    if snapshot is None:
        return None
    raw, text = snapshot
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if number == start_line:
            start = offset
        offset += len(line)
        if number == end_line:
            break
    if not text or number < start_line:
        return None
    excerpt = text[start:min(offset, start + max_chars)]
    links = [
        target for target in retrieval._resolve_outbound_links(norm_path, text, inv)
        if _scoped_file(retrieval, inv, target) is not None
    ]
    return ReadReceipt(
        path=norm_path, title=_extract_title(text, PurePosixPath(norm_path).stem),
        sha256=hashlib.sha256(raw).hexdigest(), offset=start, length=len(excerpt), total_chars=len(text),
        excerpt=excerpt, excerpt_sha256=hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
        links=links, truncated=len(excerpt) < len(text),
    )


_SLOT_PATTERNS = {
    "원인": r"원인|이유|왜|\b(?:causes?|reasons?|why)\b",
    "일정": r"일정|스케줄|기한|\b(?:schedule|deadline|milestones?)\b",
    "담당": r"담당|책임|\b(?:owners?|responsib\w*|assignee)\b",
    "조치": r"해결|조치|대응|\b(?:mitigat\w*|resolution|action items?|fix)\b",
    "비교": r"비교|차이|\b(?:vs\.?|versus|compare|differences?)\b",
    "수치": r"수치|수율|결과|성능|\b(?:yield|results?|metrics?|numbers?|performance)\b",
    "리스크": r"리스크|이슈|위험|\b(?:risks?|issues?)\b",
}
_SLOT_PATTERNS = {label: re.compile(pattern, re.I) for label, pattern in _SLOT_PATTERNS.items()}
_SLOT_LABELS = frozenset((*_SLOT_PATTERNS, "근거", "비교 대상 1", "비교 대상 2"))
_COMPARE_TERM = r"[\w][\w.-]{0,39}"
_COMPARISON = re.compile(
    rf"(?<![\w.-])({_COMPARE_TERM}?)(?:\s+(?:vs\.?|versus|and)\s+|[와과]\s+)({_COMPARE_TERM})", re.I,
)
_AGGREGATE = re.compile(
    r"(?:전체\s*요약|전부\s*(?:모아|정리)|모두\s*(?:정리|모아)|모든\s*(?:메일|문서)|"
    r"타임라인|위클리|주간\s*(?:보고|요약)|\b(?:timeline|weekly recap|"
    r"(?:all|every)\s+(?:e-?mails?|documents?)|summari[sz]e\s+(?:all|everything))\b)", re.I,
)
_BRIEFING = re.compile(
    r"종합\s*(?:브리핑|보고서)|다관점\s*정리|\b(?:comprehensive (?:briefing|report)|"
    r"(?:multi[- ]perspective|executive) (?:briefing|summary|report))\b", re.I,
)
_RELATIVE_DATE = re.compile(
    r"오늘|어제|그저께|그제|이번\s*주|지난\s*주|이번\s*달|지난\s*달|올해|작년"
    r"|(?:최근|지난)\s*([0-9]{1,6})\s*(일|주|개월|달)"
    r"|\b(today|yesterday)\b"
    r"|\b(?:(this|last)\s+(week|month|year)|(?:past|last|recent)\s+([0-9]{1,6})\s+(days?|weeks?|months?))\b",
    re.I,
)
_KO_WORD_RELATIVE = re.compile(
    r"(?:최근|지난)\s*(?:"
    r"(하루|이틀|사흘|나흘|닷새|엿새|이레|보름)"
    r"|(일주일|한\s*주일?|이주일?|두\s*주일?|삼주일?|세\s*주일?|사주일?|네\s*주일?)"
    r"|(한\s*달|일\s*개월|두\s*달|이\s*개월|세\s*달|석\s*달|삼\s*개월|네\s*달|넉\s*달|사\s*개월|반\s*년|육\s*개월|일\s*년|한\s*해)"
    r")|\b(?:past|last|recent)\s+(a|an|one|two|three|four|six)\s+(days?|weeks?|months?|years?)\b",
    re.I,
)
_KO_DAY_WORDS = {"하루": 1, "이틀": 2, "사흘": 3, "나흘": 4, "닷새": 5, "엿새": 6, "이레": 7, "보름": 15}
_KO_WEEK_WORDS = {
    "일주일": 1, "한주": 1, "한주일": 1, "이주": 2, "이주일": 2, "두주": 2, "두주일": 2,
    "삼주": 3, "삼주일": 3, "세주": 3, "세주일": 3, "사주": 4, "사주일": 4, "네주": 4, "네주일": 4,
}
_KO_MONTH_WORDS = {
    "한달": 1, "일개월": 1, "두달": 2, "이개월": 2, "세달": 3, "석달": 3, "삼개월": 3,
    "네달": 4, "넉달": 4, "사개월": 4, "반년": 6, "육개월": 6, "일년": 12, "한해": 12,
}
_EN_WORD_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "six": 6}
_RECENCY_INTENT = re.compile(
    r"최근|최신|요즘|방금|얼마\s*전|\b(?:recent|latest|newest)\b", re.I,
)
_EXPLICIT_VALUE = r'''\s*(?:"([^"\r\n]{1,120})"|'([^'\r\n]{1,120})'|([^\s,;!?]{1,120}))'''
_SENDER = re.compile(r"(?<![\w@])(?:from|sender)\s*:" + _EXPLICIT_VALUE, re.I)
_FOLDER = re.compile(r"(?<!\w)(?:folder|폴더)\s*:" + _EXPLICIT_VALUE, re.I)
_KO_SENDER = re.compile(r"([가-힣A-Za-z0-9_.@+-]{2,80}?)(?:이|가)?\s+보낸")
_EMAIL_SENDER = re.compile(r"\bfrom\s+([A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})\b", re.I)


def _month_bounds(day: date) -> tuple[date, date]:
    first = day.replace(day=1)
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1) if first.month < 12 else None
    if following is None:
        return first, first.replace(day=31)
    return first, following - timedelta(days=1)


def _subtract_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) - max(1, months)
    if total < 0:
        return date.min
    year, month = divmod(total, 12)
    month += 1
    first = date(max(1, year), month, 1)
    _, last = _month_bounds(first)
    return date(first.year, first.month, min(day.day, last.day))


def _word_relative_bounds(query: str, today: date) -> tuple[str, str]:
    match = _KO_WORD_RELATIVE.search(query)
    if not match:
        return "", ""
    ko_day, ko_week, ko_month, en_num, en_unit = match.groups()
    if ko_day:
        span = min(_KO_DAY_WORDS[ko_day] - 1, today.toordinal() - 1)
        return (today - timedelta(days=span)).isoformat(), today.isoformat()
    if ko_week:
        weeks = _KO_WEEK_WORDS[re.sub(r"\s+", "", ko_week)]
        span = min(weeks * 7 - 1, today.toordinal() - 1)
        return (today - timedelta(days=span)).isoformat(), today.isoformat()
    if ko_month:
        months = _KO_MONTH_WORDS[re.sub(r"\s+", "", ko_month)]
        return _subtract_months(today, months).isoformat(), today.isoformat()
    count = _EN_WORD_NUMS[(en_num or "").lower()]
    unit = (en_unit or "").lower()
    if unit.startswith("day"):
        span = min(count - 1, today.toordinal() - 1)
        return (today - timedelta(days=span)).isoformat(), today.isoformat()
    if unit.startswith("week"):
        span = min(count * 7 - 1, today.toordinal() - 1)
        return (today - timedelta(days=span)).isoformat(), today.isoformat()
    months = count * 12 if unit.startswith("year") else count
    return _subtract_months(today, months).isoformat(), today.isoformat()


def _relative_bounds(query: str, today: date) -> tuple[str, str]:
    match = _RELATIVE_DATE.search(query)
    if not match:
        return _word_relative_bounds(query, today)
    phrase = match[0].replace(" ", "").lower()
    ko_count, ko_unit = match[1], match[2]
    en_day = (match[3] or "").lower()
    en_rel, en_period = (match[4] or "").lower(), (match[5] or "").lower()
    en_count, en_unit = match[6], (match[7] or "").lower()
    if phrase == "오늘" or en_day == "today":
        return today.isoformat(), today.isoformat()
    if phrase == "어제" or en_day == "yesterday":
        target = today - timedelta(days=min(1, today.toordinal() - 1))
        return target.isoformat(), target.isoformat()
    if phrase in ("그제", "그저께"):
        target = today - timedelta(days=min(2, today.toordinal() - 1))
        return target.isoformat(), target.isoformat()
    if ko_count or en_count:
        count = max(1, int(ko_count or en_count))
        unit = ko_unit or en_unit
        if unit in ("일", "day", "days"):
            span = min(count - 1, today.toordinal() - 1)
            start, end = today - timedelta(days=span), today
        elif unit in ("주", "week", "weeks"):
            span = min(count * 7 - 1, today.toordinal() - 1)
            start, end = today - timedelta(days=span), today
        else:
            start, end = _subtract_months(today, count), today
        return start.isoformat(), end.isoformat()
    previous = phrase.startswith("지난") or phrase == "작년" or en_rel == "last"
    if phrase in ("올해", "작년") or en_period == "year":
        year = max(1, today.year - (1 if previous else 0))
        return date(year, 1, 1).isoformat(), date(year, 12, 31).isoformat()
    if phrase.endswith("주") or en_period == "week":
        start = today - timedelta(days=min(today.toordinal() - 1, today.weekday() + 7 * previous))
        end = start + timedelta(days=min(6, date.max.toordinal() - start.toordinal()))
    else:
        first = today.replace(day=1)
        sample = first - timedelta(days=1) if previous and first > date.min else first
        start, end = _month_bounds(sample)
    return start.isoformat(), end.isoformat()


def _calendar_bounds(query: str, today: date | None = None) -> tuple[str, str, bool]:
    ref_day = today or date.today()
    after = before = ""
    explicit = False
    ranges: list[tuple[str, str]] = []
    spans: list[tuple[int, int, str, str]] = []
    for match in _DATE_IN_QUERY.finditer(query):
        year, month, day_num = int(match[1]), int(match[2]), int(match[3]) if match[3] else None
        if day_num is not None:
            iso = _valid_day(f"{year:04d}-{month:02d}-{day_num:02d}")
            if iso:
                spans.append((match.start(), match.end(), iso, iso))
        else:
            iso = _valid_day(f"{year:04d}-{month:02d}-01")
            if iso:
                spans.append((match.start(), match.end(), iso, _month_bounds(date.fromisoformat(iso))[1].isoformat()))
    for match in _KO_DATE_IN_QUERY.finditer(query):
        raw_year = match[1]
        month = int(match[2])
        day_num = int(match[3]) if match[3] else None
        if raw_year:
            year = int(raw_year)
            if len(raw_year) == 2:
                year += 2000
        else:
            year = ref_day.year if month <= ref_day.month else max(1, ref_day.year - 1)
        if day_num is not None:
            iso = _valid_day(f"{year:04d}-{month:02d}-{day_num:02d}")
            if iso:
                spans.append((match.start(), match.end(), iso, iso))
        else:
            iso = _valid_day(f"{year:04d}-{month:02d}-01")
            if iso:
                spans.append((match.start(), match.end(), iso, _month_bounds(date.fromisoformat(iso))[1].isoformat()))
    spans.sort(key=lambda item: item[0])
    for start_idx, end_idx, start, end in spans:
        prefix = query[max(0, start_idx - 20):start_idx]
        suffix = query[end_idx:end_idx + 10]
        if re.search(r"\b(?:after|since|from)\s*:?\s*$", prefix) or re.match(r"\s*(?:이후|부터)", suffix):
            after = start
            explicit = True
        elif re.search(r"\b(?:before|until|through|to)\s*:?\s*$", prefix) or re.match(r"\s*(?:이전|까지)", suffix):
            before = end
            explicit = True
        else:
            ranges.append((start, end))
    if ranges:
        return after or ranges[0][0], before or ranges[-1][1], explicit
    return after, before, explicit


def _comparison_targets(query: str) -> tuple[str, ...]:
    comparing = _SLOT_PATTERNS["비교"].search(query)
    for match in _COMPARISON.finditer(query):
        separator = query[match.end(1):match.start(2)].strip()
        first, second = (token.rstrip(".") for token in match.groups())
        if second.endswith(("의", "을", "를", "은", "는")) and len(second) > 1:
            second = second[:-1]
        if not comparing and (
            separator == "and"
            or any(pattern.fullmatch(token) for pattern in _SLOT_PATTERNS.values() for token in (first, second))
        ):
            continue
        if first != second:
            return first, second
    return ()


def parse_query_directives(query: str, *, today: date | None = None) -> dict:
    """Extract inclusive ISO day bounds and local investigation intent."""
    query = _normalize(query)
    ref_day = today or date.today()
    cal_after, cal_before, cal_explicit = _calendar_bounds(query, ref_day)
    rel_after, rel_before = _relative_bounds(query, ref_day)
    if (rel_after or rel_before) and not cal_explicit:
        after, before = rel_after, rel_before
    elif cal_after or cal_before:
        after, before = cal_after, cal_before
    else:
        after, before = rel_after, rel_before
    sender = _SENDER.search(query)
    sender_value = next(filter(None, sender.groups()), "") if sender else ""
    if not sender_value and (sender := _EMAIL_SENDER.search(query) or _KO_SENDER.search(query)):
        sender_value = sender[1]
    folder = _FOLDER.search(query)
    slots = [label for label, pattern in _SLOT_PATTERNS.items() if pattern.search(query)]
    if _comparison_targets(query):
        slots[:0] = ["비교 대상 1", "비교 대상 2"]
    return {
        "after": after, "before": before, "sender": sender_value,
        "folder": next(filter(None, folder.groups()), "") if folder else "",
        "prefer_recent": bool(_RECENCY_INTENT.search(query) or rel_after or rel_before),
        "is_aggregate": bool(_AGGREGATE.search(query)), "is_briefing": bool(_BRIEFING.search(query)),
        "slot_labels": slots[:4] or ["근거"],
    }


_EMAIL_INTENT = re.compile(r"이메일|메일|\be-?mails?\b|\boutlook\b", re.I)
_BULK_GENERIC = frozenset("""
    전체 전부 모두 모든 요약 정리 모아 위키 원문 문서 자료 메일 이메일 타임라인 위클리 주간 월간 보고 보고서 종합
    브리핑 다관점 날짜 기간 최근 이후 이전 부터 까지 기준 오늘 어제 최신 내용 관련 대한 대해 에서 에 대해
    해줘 주세요 요약해줘 정리해줘 보여줘 알려줘 정리해주세요 요약해주세요 부탁해 및 그리고
    그럼 그러면 그래서 그건 그것 그 아까 방금 위에서 해당 이어서 계속 다음 저건 저것
    all every everything wiki documents document files file mail mails email emails outlook summary summaries
    summarize summarise aggregate recap weekly monthly daily report briefing timeline newest latest recent
    today yesterday week month days day a an the for about of on in by from to and between after since
    before until through please give me show list create related regarding
    then that this it its those these them continue next more
""".split())
_BULK_WORD = re.compile(r"[\w]+(?:[.-][\w]+)*")
_BULK_KOREAN_SUFFIX = re.compile(r"(?:에서|으로|에는|에게|부터|까지|은|는|이|가|을|를|의|에)$")


def bulk_query_terms(query: str) -> tuple[str, bool]:
    query = _normalize(query)
    email = bool(_EMAIL_INTENT.search(query) or _SENDER.search(query) or _EMAIL_SENDER.search(query)
                 or _KO_SENDER.search(query))
    for pattern in (_SENDER, _EMAIL_SENDER, _KO_SENDER, _FOLDER, _RELATIVE_DATE, _DATE_IN_QUERY, _AGGREGATE, _BRIEFING):
        query = pattern.sub(" ", query)
    terms = []
    for token in _BULK_WORD.findall(query):
        base = _BULK_KOREAN_SUFFIX.sub("", token)
        if token not in _BULK_GENERIC and base not in _BULK_GENERIC and not token.isdecimal():
            terms.append(token)
    return " ".join(terms), email


def tool_traverse_links(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, path: str, *, hops: int = 2, limit: int = 12,
    legacy_email_targets: Collection[str] = (), cancel_check: Callable[[], bool] | None = None,
    max_files: int = _MAX_SCAN_FILES, max_total_bytes: int = _MAX_SCAN_BYTES,
) -> dict:
    _check_scan_cancel(cancel_check)
    root = _norm_path(path)
    neighbors: list[dict] = []
    result = {"tool": "traverse_links", "root": root, "neighbors": neighbors}
    if _scoped_file(retrieval, inv, root) is None or limit <= 0:
        return result
    facts = _scan_facts(
        retrieval, inv, dict.fromkeys([root, *sorted(inv)]), legacy_email_targets=legacy_email_targets,
        cancel_check=cancel_check, max_files=max_files, max_total_bytes=max_total_bytes,
    )
    if root not in facts:
        return result
    outbound: dict[str, list[str]] = {}
    inbound: defaultdict[str, list[str]] = defaultdict(list)
    threads: defaultdict[str, list[DocumentMeta]] = defaultdict(list)
    for rel, info in facts.items():
        _check_scan_cancel(cancel_check)
        outbound[rel] = [
            target for target in retrieval._resolve_raw_link_targets(
                rel, info.markdown_targets, info.wiki_targets, inv,
            ) if target in facts
        ]
        for target in outbound[rel]:
            inbound[target].append(rel)
        if info.meta.thread_key:
            threads[info.meta.thread_key].append(info.meta)
    thread_paths = {key: [meta.path for meta in _newest_first(items)] for key, items in threads.items()}

    seen = {root}
    frontier = [root]
    for hop in range(1, max(1, min(hops, 2)) + 1):
        following = []
        for current in frontier:
            _check_scan_cancel(cancel_check)
            for relation, targets in (
                ("outbound", outbound[current]),
                ("backlink", inbound[current]),
                ("thread", thread_paths.get(facts[current].meta.thread_key, [])),
            ):
                for target in targets:
                    if target in seen:
                        continue
                    seen.add(target)
                    following.append(target)
                    meta = facts[target].meta
                    neighbors.append({"path": target, "title": meta.title, "relation": relation,
                                      "hop": hop, "date": meta.date})
                    if len(neighbors) == limit:
                        return result
        frontier = following
    return result


def bipartite_ppr_bridge(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, seed_scores: Mapping[str, float], query: str,
    *, max_docs: int = _MAX_SCAN_FILES, max_results: int = 3,
    legacy_email_targets: Collection[str] = (), cancel_check: Callable[[], bool] | None = None,
    max_total_bytes: int = _MAX_SCAN_BYTES,
) -> dict:
    _check_scan_cancel(cancel_check)
    started = time.perf_counter()
    ranked = sorted(
        (path for path in seed_scores if path in inv and math.isfinite(seed_scores[path]) and seed_scores[path] > 0),
        key=lambda path: (-seed_scores[path], path),
    )
    paths = dict.fromkeys([*ranked, *sorted(inv)])
    facts = _scan_facts(
        retrieval, inv, paths, legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
        max_files=max_docs, max_total_bytes=max_total_bytes,
    )
    links = {}
    for path, info in facts.items():
        _check_scan_cancel(cancel_check)
        links[path] = [
            target for target in retrieval._resolve_raw_link_targets(path, (), info.wiki_targets, inv)
            if target in facts
        ]
    link_targets = {target for outbound in links.values() for target in outbound}
    doc_anchors: dict[str, list[str]] = {}
    matched_threads: set[str] = set()
    query_key = _thread_key(query)
    for path, info in facts.items():
        _check_scan_cancel(cancel_check)
        meta = info.meta
        anchors = [f"lnk:{path}"] if path in link_targets else []
        if meta.thread_key:
            thread_anchor = f"thr:{meta.thread_key}"
            anchors.append(thread_anchor)
            if meta.thread_key == query_key or (len(meta.thread_key) >= 4 and meta.thread_key in query_key):
                matched_threads.add(thread_anchor)
        anchors.extend(f"lnk:{target}" for target in links[path][:4])
        anchors.extend("ent:" + _normalize(value) for value in meta.identifiers)
        anchors.extend(f"lnk:{target}" for target in links[path][4:])
        doc_anchors[path] = list(dict.fromkeys(anchors))[:24]
    query_anchors = {"ent:" + _normalize(value) for value in _identifiers(query)} | matched_threads
    primary = {path: seed_scores[path] for path in ranked if path in facts}
    # Keep every primary path out of the novel result even when it receives no teleport weight.
    seeds = dict.fromkeys(seed_scores, 0.0) | dict(islice(primary.items(), 8))
    result = run_bipartite_ppr(doc_anchors, seeds, query_anchors=query_anchors, max_results=min(max_results, 3))
    _check_scan_cancel(cancel_check)
    return {
        "scores": result.scores, "maxSeedScore": result.max_seed_score,
        "candidates": [
            {"path": path, "score": score, "viaAnchors": list(anchors)}
            for path, score, anchors in result.candidates
        ],
        "durationMs": int((time.perf_counter() - started) * 1000),
    }


_METRICS = {
    "수율": r"수율|\byield\b",
    "지연": r"지연|응답\s*시간|\blatency\b",
    "용량": r"용량|\b(?:capacity|storage|memory)\b",
    "처리량": r"처리량|\bthroughput\b",
    "건수": r"건수|\bcounts?\b",
    "비용": r"비용|가격|\b(?:cost|price)\b",
    "일정": r"일정|기한|\b(?:schedule|deadline|release date)\b",
    "정확도": r"정확도|\baccuracy\b",
    "불량률": r"불량률|\bdefect rate\b",
    "성공률": r"성공률|\bsuccess rate\b",
}
_METRIC_RE = re.compile("|".join(f"(?P<m{idx}>{rule})" for idx, rule in enumerate(_METRICS.values())), re.I)
_METRIC_NAMES = {f"m{idx}": name for idx, name in enumerate(_METRICS)}
_NUMBER = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,18})(?:\.[0-9]{1,8})?"
_UNIT = r"%|ms|us|s|GB|MB|TB|KB|GHz|MHz|kHz|Hz|V|mV|W|mW|ppm|건|개|명|조원|억원|만원|천원|원|대|일"
_VALUE_RE = re.compile(
    rf"(?<![\w.,+-])(?:(?P<day>{_DAY.pattern})|(?P<number>{_NUMBER})(?:[ \t]*(?P<unit>{_UNIT}))?)"
    r"(?![A-Za-z0-9_+-]|[.,]\d)", re.I,
)
_VALUE_FULL = re.compile(rf"(?P<number>{_NUMBER})(?P<unit>{_UNIT})?", re.I)
_DOC_ID = re.compile(r"doc_[1-9][0-9]{0,5}")


def _visible_lines(receipt: ReadReceipt):
    frontmatter = _FRONTMATTER.match(receipt.excerpt, 0, 16384) if receipt.offset == 0 else None
    body_start = frontmatter.end() if frontmatter else 0
    for offset, _, line, code in _lines(receipt.excerpt):
        if not code and offset >= body_start:
            yield line


def _entity_in_text(entity: str, text: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(entity)}(?![A-Za-z0-9_.-])"
    return bool(re.search(pattern, text, flags=re.I))


def _read_windows(
    excerpts_by_path: ReadExcerpts, inv: DocumentInventory, retrieval: UnifiedRetrieval,
) -> dict[str, list[ReadReceipt]]:
    read = {}
    for path in sorted(excerpts_by_path):
        if _scoped_file(retrieval, inv, path) is None:
            continue
        windows = [
            receipt for receipt in receipt_windows(excerpts_by_path[path])
            if isinstance(receipt, ReadReceipt) and receipt.path == path and receipt.excerpt
        ]
        if windows:
            latest = windows[-1].sha256
            read[path] = [receipt for receipt in windows if receipt.sha256 == latest]
    return read


def _notebook_slots(labels: list[str], query: str, lines: Mapping[str, list[str]]) -> list[dict]:
    targets = _comparison_targets(_normalize(query))
    slots = []
    for label in labels:
        if label in ("비교 대상 1", "비교 대상 2"):
            index = int(label[-1]) - 1
            paths = [
                path for path, body in lines.items()
                if index < len(targets) and any(_entity_in_text(targets[index], line) for line in body)
            ]
        elif label == "비교":
            paths = [
                path for path, body in lines.items()
                if any(_SLOT_PATTERNS[label].search(line) for line in body)
            ]
            if targets and all(any(_entity_in_text(target, line) for body in lines.values() for line in body)
                               for target in targets):
                paths = [
                    path for path, body in lines.items()
                    if any(_entity_in_text(target, line) for target in targets for line in body)
                ]
        elif label == "근거":
            paths = list(lines)
        else:
            paths = [path for path, body in lines.items() if any(_SLOT_PATTERNS[label].search(line) for line in body)]
        slots.append({"id": f"slot_{len(slots) + 1}", "label": label, "status": "covered" if paths else "open",
                      "paths": paths})
    return slots


def _mentioned_docs(
    retrieval: UnifiedRetrieval, inv: DocumentInventory, windows: Mapping[str, list[ReadReceipt]],
    identifiers: set[str], threads: set[str], *,
    legacy_email_targets: Collection[str], cancel_check: Callable[[], bool] | None,
) -> list[dict]:
    linked = {
        target
        for receipts in windows.values()
        for receipt in receipts
        for target in retrieval.excerpt_wikilinks(receipt, inv)
        if target not in windows
    }
    if not (identifiers or threads or linked):
        return []
    mentions = []
    paths = dict.fromkeys([*sorted(linked), *(sorted(set(inv) - windows.keys()) if identifiers or threads else ())])
    facts = _scan_facts(
        retrieval, inv, paths, legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
        max_files=_MAX_SCAN_FILES, max_total_bytes=_MAX_SCAN_BYTES,
    )
    for path, info in facts.items():
        meta = info.meta
        reason = ""
        if path in linked:
            reason = "wikilink"
        elif identifiers.intersection(meta.identifiers):
            reason = "identifier"
        elif meta.thread_key and meta.thread_key in threads:
            reason = "thread"
        if reason:
            mentions.append({"path": path, "title": meta.title, "reason": reason})
    reason_rank = {"wikilink": 0, "identifier": 1, "thread": 2}
    return sorted(mentions, key=lambda item: (reason_rank[item["reason"]], item["path"]))[:12]


def _distance(left: re.Match, right: re.Match) -> int:
    gap_start = min(left.end(), right.end())
    gap_end = max(left.start(), right.start())
    if re.search(r"[.!?。！？]\s", left.string[gap_start:gap_end]):
        return 81
    return max(0, gap_end - gap_start)


def _measurements(line: str, context: str = ""):
    line = context + line
    metrics = list(_METRIC_RE.finditer(line))
    identifiers = [match for match in _IDENTIFIER.finditer(line) if len(match[0]) <= 40]
    if not (metrics or identifiers):
        return
    for value in _VALUE_RE.finditer(line, len(context)):
        metric = min(metrics, key=lambda match: _distance(match, value), default=None)
        entity = min(identifiers, key=lambda match: _distance(match, value), default=None)
        if metric and _distance(metric, value) > 80:
            metric = None
        if entity and _distance(entity, value) > 80:
            entity = None
        if not (metric or entity):
            continue
        topic = _METRIC_NAMES[metric.lastgroup] if metric else ""
        identifier = _identifiers(entity[0])[0] if entity else ""
        if value["day"]:
            day = _valid_day(value["day"])
            if day and topic == "일정":
                yield (topic, identifier, "date"), day, day
        else:
            unit = value["unit"] or ""
            number = value["number"].replace(",", "")
            yield (topic, identifier, unit.lower()), Decimal(number), number + unit


def _notebook_conflicts(windows: Mapping[str, list[ReadReceipt]], dates: Mapping[str, str]) -> list[dict]:
    measurements: dict[tuple, dict[str, dict]] = {}
    for path, receipts in windows.items():
        for receipt in receipts:
            context = ""
            for line in _visible_lines(receipt):
                for key, comparable, display in _measurements(line, context):
                    measurements.setdefault(key, {}).setdefault(path, {}).setdefault(comparable, display)
                context = line[-80:] + "\n" if not _VALUE_RE.search(line) else ""
    conflicts = []
    for (metric, identifier, _), reports in sorted(measurements.items()):
        # Multiple values in a single source leave the specific comparison ambiguous.
        resolved = [
            (path, *next(iter(values.items()))) for path, values in reports.items() if len(values) == 1
        ]
        resolved.sort(key=lambda item: (dates.get(item[0], ""), item[0]))
        if len(resolved) < 2:
            continue
        earlier = resolved[0]
        later = next((item for item in reversed(resolved[1:]) if earlier[1] != item[1]), None)
        if later:
            def report(item: tuple) -> dict:
                return {"path": item[0], "date": dates.get(item[0], ""), "value": item[2]}

            conflicts.append({"topic": metric or identifier, "older": report(earlier), "newer": report(later)})
            if len(conflicts) == 3:
                break
    return conflicts


def _notebook_drills(
    clues: list[str], mentions: list[dict], windows: Mapping[str, list[ReadReceipt]], query: str,
    tried_queries: tuple[str, ...],
) -> list[dict]:
    tried = {_normalize(value).strip() for value in tried_queries}
    drills: list[dict] = []

    def add(kind: str, label: str, followup: str, target: str) -> None:
        if len(drills) < 3 and _normalize(followup).strip() not in tried:
            drills.append({"id": f"dd_{len(drills) + 1}", "kind": kind, "label": label,
                           "query": followup, "target": target})

    for identifier in clues:
        add("identifier", f"{identifier} 관련 문서 이어서 보기", identifier, identifier)
    for item in mentions:
        add("unread_doc", "언급된 문서 열기", item["path"], item["path"])
    for path, receipts in windows.items():
        if any(receipt.truncated for receipt in receipts):
            add("truncated_section", "읽지 않은 구간 보기", query, path)
    return drills


def build_evidence_notebook(
    query: str, excerpts_by_path: ReadExcerpts, inv: DocumentInventory, retrieval: UnifiedRetrieval,
    *, directives: Mapping | None = None, tried_queries: tuple[str, ...] = (),
    legacy_email_targets: Collection[str] = (), cancel_check: Callable[[], bool] | None = None,
) -> dict:
    """Extract scoped evidence, keeping display fields out of the planner projection."""
    if directives is None:
        directives = parse_query_directives(query)
    labels = list(dict.fromkeys(
        label for label in directives.get("slot_labels", ()) if isinstance(label, str) and label in _SLOT_LABELS
    ))[:4] or ["근거"]
    windows = _read_windows(excerpts_by_path, inv, retrieval)
    lines = {path: [line for window in receipts for line in _visible_lines(window)]
             for path, receipts in windows.items()}
    identifiers = dict.fromkeys(identifier for body in lines.values() for line in body for identifier in _identifiers(line))
    original = set(_identifiers(query, limit=len(query)))
    clues = [identifier for identifier in identifiers if identifier not in original][:10]
    read_meta = {
        path: meta for path, receipts in windows.items()
        if (meta := extract_document_meta(retrieval, inv, path, legacy_email_targets=legacy_email_targets))
        is not None and meta.sha256 == receipts[-1].sha256
    }
    dates = {path: meta.date for path, meta in read_meta.items() if meta.date}
    mentions = _mentioned_docs(
        retrieval, inv, windows, set(identifiers), {meta.thread_key for meta in read_meta.values() if meta.thread_key},
        legacy_email_targets=legacy_email_targets, cancel_check=cancel_check,
    )
    return {
        "slots": _notebook_slots(labels, query, lines),
        "discoveredIdentifiers": clues,
        "mentionedUnreadDocs": mentions,
        "dates": [{"path": path, "date": day} for path, day in dates.items()],
        "conflicts": _notebook_conflicts(windows, dates),
        "drillDowns": _notebook_drills(clues, mentions, windows, query, tried_queries),
    }


def _safe_identifier(value: str) -> bool:
    return isinstance(value, str) and len(value) <= 40 and _IDENTIFIER.fullmatch(value) is not None


def _safe_value(value: str) -> bool:
    return isinstance(value, str) and (bool(_valid_day(value)) or _VALUE_FULL.fullmatch(value) is not None)


def planner_notebook_view(notebook: Mapping, doc_id_by_path: Mapping[str, str]) -> dict:
    """Project only recognized enum values, server IDs and validated atomic literals."""
    def doc_id(path: str) -> str:
        value = doc_id_by_path.get(path)
        return value if isinstance(value, str) and _DOC_ID.fullmatch(value) else ""

    slots = [
        {"label": slot["label"], "status": slot["status"],
         "docIds": list(dict.fromkeys(value for path in slot.get("paths", []) if (value := doc_id(path))))}
        for slot in notebook.get("slots", [])
        if slot.get("label") in _SLOT_LABELS and slot.get("status") in ("covered", "open")
    ][:4]
    mentions = [
        {"docId": identifier, "reason": item["reason"]}
        for item in notebook.get("mentionedUnreadDocs", [])
        if item.get("reason") in ("identifier", "wikilink", "thread") and (identifier := doc_id(item.get("path")))
    ][:12]
    dates = [
        {"docId": identifier, "date": item["date"]}
        for item in notebook.get("dates", [])
        if _valid_day(item.get("date")) and (identifier := doc_id(item.get("path")))
    ]
    conflicts = []
    for conflict in notebook.get("conflicts", []):
        topic = conflict.get("topic")
        if topic not in _METRICS and not _safe_identifier(topic):
            continue
        sides = {}
        for side in ("older", "newer"):
            entry = conflict.get(side, {})
            identifier = doc_id(entry.get("path"))
            value = entry.get("value")
            if not identifier or not _safe_value(value):
                break
            sides[side] = {"docId": identifier, "date": _valid_day(entry.get("date")), "value": value}
        if len(sides) == 2:
            conflicts.append({"topic": topic, **sides})
        if len(conflicts) == 3:
            break
    return {
        "slots": slots,
        "discoveredIdentifiers": [value for value in notebook.get("discoveredIdentifiers", [])
                                  if _safe_identifier(value)][:10],
        "mentionedUnreadDocs": mentions,
        "dates": dates,
        "conflicts": conflicts,
    }
