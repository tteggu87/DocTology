"""Resolve model links against the exact, revalidated text seen by a Studio chat turn."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import re
import unicodedata
from urllib.parse import quote, unquote

from studio.core.extractors import (
    CONVERTIBLE_SOURCE_EXTS, companion_extracted_relpath, extraction_issues, legacy_pdf_preview,
    parse_original_source_meta,
)
from studio.core.retrieval import ReadReceipt

ReadExcerpts = Mapping[str, ReadReceipt | Sequence[ReadReceipt]]


def receipt_windows(value: ReadReceipt | Sequence[ReadReceipt]) -> Sequence[ReadReceipt]:
    return (value,) if isinstance(value, ReadReceipt) else value

_LINK = re.compile(r"(?<![!\\])\[[^\]\n]+\]\((?:<([^>\n]+)>|((?:[^()\s]|\([^()\n]*\))+))\)")
# A turn-local source ID avoids asking a model to transcribe a long raw filename.
# Bracketed numbers, code, images, and link labels are not source IDs.
_TARGET = re.compile(
    r"(?P<ticks>`+).*?(?P=ticks)|"
    r"(?<![!\\\[])\[(?P<source>S[1-9]\d{0,2})\](?![\](\[:#])|"
    r"(?<![!\\])\[(?P<label>[^\]\n]+)\]\((?:<(?P<angle>[^>\n]+)>|(?P<plain>(?:[^()\n]|\([^()\n]*\))+))\)"
)
_LINE_REF = re.compile(r"L([1-9][0-9]{0,7})(?:-L?([1-9][0-9]{0,7}))?", re.I)
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FRONTMATTER = re.compile(r"\A\ufeff?---\r?\n.*?\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_WORD = re.compile(r"[^\W_]{2,}", re.UNICODE)
_QUOTED = re.compile(r'"([^"\n]+)"|“([^”\n]+)”|「([^」\n]+)」')
_PAGE = re.compile(r"page-(\d+)$")
_QUANTITY = re.compile(
    r"(?<![\d.,])([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(조원|억원|만원|천원|원|억|%|명|건|개)"
)


def _quantity_notes(claims: list[str], snippet: str) -> list[str]:
    """Flag differing written quantities with the same unit for review, never as a verdict."""
    quantities = {(number.replace(",", ""), unit) for number, unit in _QUANTITY.findall(snippet)}
    units = {unit for _, unit in quantities}
    notes = []
    for claim in claims:
        for number, unit in _QUANTITY.findall(claim):
            if unit in units and (number.replace(",", ""), unit) not in quantities:
                notes.append(number + unit)
    return list(dict.fromkeys(notes))[:5]


def _claim_quotes(claims: list[str]) -> list[str]:
    return [next(part.casefold() for part in match if part) for claim in claims for match in _QUOTED.findall(claim)]


def _slug(text: str) -> str:
    """Match the client's headingSlug for Unicode letters and numbers."""
    return re.sub(r"[\W_]+", "-", unicodedata.normalize("NFKC", text).lower()).strip("-")


def _lines(text: str):
    """Yield offset, line number, text and code status without normalizing source offsets."""
    fence = ""
    offset = 0
    for number, raw in enumerate(text.splitlines(keepends=True), 1):
        line = raw.rstrip("\r\n")
        match = _FENCE.match(line)
        in_code = bool(fence or match)
        if match:
            marker = match[1]
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not line[match.end():].strip():
                fence = ""
        yield offset, number, line, in_code
        offset += len(raw)


def source_ids(excerpts: ReadExcerpts) -> dict[str, str]:
    return {f"S{i}": path for i, path in enumerate(excerpts, 1)}


def normalize_citations(answer: str, excerpts: ReadExcerpts, root: Path) -> str:
    """Expand only explicit references. The resulting links still require full verification."""
    ids = source_ids(excerpts)
    aliases: dict[str, str] = {}

    def expand(match: re.Match) -> str:
        if match["ticks"]:
            return match[0]
        if match["source"]:
            path = ids.get(match["source"])
            return f"[출처](<{quote(path)}>)" if path else match[0]
        target = (match["angle"] or match["plain"]).strip()
        raw_path, _, raw_anchor = target.partition("#")
        try:
            path = unquote(raw_path, errors="strict").replace("\\", "/").removeprefix("./")
            anchor = unquote(raw_anchor, errors="strict")
        except UnicodeDecodeError:
            return match[0]
        if path not in excerpts and path.startswith("raw/") and Path(path).suffix.lower() in CONVERTIBLE_SOURCE_EXTS:
            # Only exact original/companion pairs are admissible. Never match by basename.
            companion = companion_extracted_relpath(path)
            if companion in excerpts and path not in aliases:
                aliases[path] = companion if not extraction_issues(root, companion) else path
            path = aliases.get(path, path)
        if path not in excerpts:
            return match[0]
        # Ordinary Markdown links need no rewrite. Repair naked spaces, escaped
        # Windows separators and original filenames without dropping any fragment.
        if path == unquote(raw_path) and (match["angle"] or not any(ch.isspace() for ch in target)):
            return match[0]
        fragment = "#" + quote(anchor) if anchor else ""
        return f"[{match['label']}](<{quote(path)}{fragment}>)"

    replacements = []
    start = 0
    for offset, _, line, code in _lines(answer):
        if code or "[" not in line:
            continue
        normalized = _TARGET.sub(expand, line)
        if normalized != line:
            replacements.extend((answer[start:offset], normalized))
            start = offset + len(line)
    return "".join([*replacements, answer[start:]])


def _marker_alias(key: str) -> str:
    """Equivalent spellings only. A slide, sheet or section is never a PDF page."""
    for label, names in (("page", "p|page|쪽|페이지"), ("slide", "slide|슬라이드"),
                         ("section", "section|섹션"), ("sheet", "sheet|시트")):
        match = re.fullmatch(rf"(?:{names})-?0*([1-9][0-9]{{0,8}})", key)
        if not match:
            match = re.fullmatch(rf"0*([1-9][0-9]{{0,8}})-?(?:{names})", key)
        if match:
            return label + "-" + match[1]
    return key


def answer_links(answer: str) -> dict[tuple[str, str], list[str]]:
    """Keep all distinct locations in order, even when their file paths coincide."""
    links: dict[tuple[str, str], list[str]] = {}
    for _, _, line, code in _lines(answer):
        if code:
            continue
        line = re.sub(r"(`+).+?\1", " ", line)
        previous_end = 0
        claim = ""
        for match in _LINK.finditer(line):
            target = (match[1] or match[2]).strip()
            raw_path, _, raw_anchor = target.partition("#")
            try:
                path = unquote(raw_path, errors="strict").replace("\\", "/")
                anchor = unquote(raw_anchor, errors="strict").strip()
            except UnicodeDecodeError:
                continue
            if not path or path.startswith("/") or ".." in path.split("/") or re.match(r"^\w+:", path):
                continue
            claims = links.setdefault((path, anchor), [])
            prefix = line[max(previous_end, match.start() - 600):match.start()].strip(" \t([")
            previous_end = match.end()
            if prefix.strip(".,;:"):
                claim = re.split(r"(?<=[.!?。！？])\s+", prefix)[-1][-280:]
            if claim and claim not in claims and len(claims) < 8:
                claims.append(claim)
    return links


@dataclass(frozen=True, slots=True)
class _Heading:
    title: str
    level: int
    start: int
    number: int


@dataclass(frozen=True, slots=True)
class _Line:
    text: str
    offset: int
    number: int
    heading: str


def _table_cells(receipt: ReadReceipt, line: _Line, claims: list[str]) -> list[dict]:
    """Locate literal values in a complete GFM row. Coordinates refer to the read table only."""
    if not claims or not line.text.startswith("|") or not line.text.endswith("|"):
        return []
    before = receipt.excerpt[:line.offset - receipt.offset].splitlines()
    previous = []
    for row in reversed(before):
        row = row.strip()
        if not row:
            if not previous:
                continue
            break
        if not row.startswith("|") or not row.endswith("|"):
            break
        previous.append(row)
    if len(previous) < 2:
        return []

    def cells(row):
        return [v.strip() for v in re.split(r"(?<!\\)\|", row[1:-1])]
    headers, rule, values = cells(previous[-1]), cells(previous[-2]), cells(line.text)
    if len(headers) != len(values) or len(rule) != len(values) or not all(
        re.fullmatch(r":?-+:?", sep) for sep in rule
    ):
        return []
    matches = []
    for col, value in enumerate(values, 1):
        if not value or len(value) > 120:
            continue
        pattern = r"(?<![\d.,])" + re.escape(value) + r"(?!\d|[.,]\d)" if value[0].isdigit() else re.escape(value)
        if any(re.search(pattern, claim) for claim in claims):
            matches.append({"row": len(previous), "column": col, "header": headers[col-1][:120], "value": value})
            if len(matches) == 8:
                break
    return matches


class _WindowCitationIndex:
    """Index headings globally for uniqueness, but allow evidence only within the read span."""

    def __init__(self, text: str, receipt: ReadReceipt):
        self.receipt = receipt
        self.meta = parse_original_source_meta(text) or {}
        self.is_companion = receipt.path.startswith("raw/") and any(
            receipt.path.lower().endswith(ext + ".extracted.md") for ext in CONVERTIBLE_SOURCE_EXTS
        )
        # Early PDF previews had no hashes. Their headings can only serve as
        # Markdown anchors, never a verified link to a physical original.
        self.requires_original_check = self.is_companion and not legacy_pdf_preview(self.meta)
        self.mode = self.meta.get("page_mode") or ("layout" if self.meta.get("source_format") == "pdf" else "unknown")
        self.headings: dict[str, list[_Heading]] = {}
        self.lines: list[_Line] = []
        start = receipt.offset
        end = start + receipt.length
        self.end = end
        frontmatter = _FRONTMATTER.match(text)
        body_start = frontmatter.end() if frontmatter else 0
        current = ""
        self.boundaries: list[_Heading] = []
        self.complete_lines: set[int] = set()
        for offset, number, line, in_code in _lines(text):
            if offset < body_start:
                continue
            heading = None if in_code else _HEADING.match(line)
            if heading:
                title = heading[2].strip()
                item = _Heading(title, len(heading[1]), offset, number)
                self.headings.setdefault(_slug(title), []).append(item)
                if start <= offset and offset + len(line) <= end:
                    current = title
                    self.boundaries.append(item)
                continue
            if offset >= end or offset + len(line) <= start:
                continue
            left = max(start - offset, 0)
            visible = line[left:end - offset]
            cleaned = visible.strip()
            if cleaned and not re.fullmatch(r"[|\-\s:*]+", cleaned):
                self.lines.append(_Line(cleaned, offset + left + visible.index(cleaned), number, current))
                if start <= offset and offset + len(line) <= end and not in_code:
                    self.complete_lines.add(number)

    def _valid_page(self, key: str) -> bool:
        match = _PAGE.fullmatch(key)
        if not match:
            return True
        if self.meta and self.mode != "layout":
            return False
        return len(match[1]) <= 9 and 1 <= int(match[1]) <= self.meta.get("page_count", 999_999_999)

    def _page_for(self, line: _Line) -> int | None:
        if not self.requires_original_check or self.mode != "layout":
            return None
        # Only trust parser-emitted level-2 page markers inside the read span.
        # A user's nested subsection can contain arbitrary page-like text.
        for h in reversed(self.boundaries):
            if h.start >= line.offset or h.level > 2:
                continue
            key = _slug(h.title)
            match = _PAGE.fullmatch(key)
            if h.level == 2 and match and self._valid_page(key) and len(self.headings[key]) == 1:
                return int(match[1])
            return None
        return None

    def resolve(self, anchor: str, claims: list[str], query: str) -> tuple[dict, str]:
        key = _slug(anchor)
        lines = self.lines
        heading = ""
        line_ref = _LINE_REF.fullmatch(anchor) if key not in self.headings else None
        if line_ref:
            first, last = int(line_ref[1]), int(line_ref[2] or line_ref[1])
            if last < first or last - first >= len(self.complete_lines):
                return {}, "anchor_unresolved"
            if not all(i in self.complete_lines for i in range(first, last + 1)):
                return {}, "anchor_not_read"
            lines = [line for line in lines if first <= line.number <= last]
        elif anchor:
            if key not in self.headings:
                key = _marker_alias(key)
            matches = self.headings.get(key, [])
            if not key or not matches or not self._valid_page(key):
                return {}, "anchor_unresolved"
            if len(matches) > 1:
                return {}, "anchor_ambiguous"
            item = matches[0]
            if self.requires_original_check and _PAGE.fullmatch(key) and item.level != 2:
                return {}, "anchor_unresolved"
            if item not in self.boundaries:
                return {}, "anchor_not_read"
            heading = item.title
            stop = next((h.start for h in self.boundaries if h.start > item.start and h.level <= item.level), self.end)
            lines = [line for line in self.lines if item.start < line.offset < stop]
            if not lines:
                return {}, "empty_section"
        if not lines:
            return {}, "empty_excerpt"

        words = {s.lower() for s in _WORD.findall(" ".join([query, *claims]))}
        quotes = _claim_quotes(claims)
        if quotes:
            section_text = "\n".join(line.text for line in lines).casefold()
            if not any(quote in section_text for quote in quotes):
                return {}, "quote_not_found"

        def score(line: _Line) -> tuple[int, int, int]:
            hits = words.intersection(_WORD.findall(line.text.lower()))
            heading_hits = words.intersection(_WORD.findall(line.heading.lower()))
            return (sum(quote in line.text.casefold() for quote in quotes),
                    len(hits) * 3 + len(heading_hits), sum(map(len, hits)))

        best = max(lines, key=score)
        if (not anchor or line_ref) and self._valid_page(_slug(best.heading)):
            heading = best.heading
        first = 0
        if len(best.text) > 240:
            quoted = next((m for quote in quotes if (m := re.search(re.escape(quote), best.text, re.I))), None)
            hit = quoted or max((m for m in _WORD.finditer(best.text) if m.group().lower() in words),
                                key=lambda m: len(m.group()), default=None)
            if hit:
                first = max(0, hit.start() - 80)
                if quoted:
                    first = max(first, min(hit.start(), hit.end() - 240))
        snippet = best.text[first:first + 240]
        offset = best.offset + first
        digest = hashlib.sha256(snippet.encode()).hexdigest()
        identity = [self.receipt.path, self.receipt.sha256, key, offset, len(snippet), digest]
        evidence_id = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        return {
            "readReceipt": self.receipt.to_pointer_dict(),
            "heading": heading,
            "excerpt": snippet,
            "excerptSha256": digest,
            "offset": offset,
            "length": len(snippet),
            "line": best.number,
            "tableCells": _table_cells(self.receipt, best, claims) if best.text == snippet else [],
            "quantitiesToCheck": _quantity_notes(claims, snippet),
            "pageMode": self.mode,
            "pageNumber": self._page_for(best),
            "originalVerified": self.requires_original_check and bool(self.meta.get("original_sha256")),
            "evidenceId": evidence_id,
        }, "verified"


_FAILURE_PRIORITY = {
    "empty_excerpt": 0,
    "anchor_not_read": 1,
    "anchor_unresolved": 2,
    "anchor_ambiguous": 3,
    "empty_section": 4,
    "quote_not_found": 5,
}


class CitationIndex:
    """Resolve from the best matching original window in a verified file snapshot."""

    def __init__(self, text: str, receipt: ReadReceipt | Sequence[ReadReceipt]):
        self._windows = [_WindowCitationIndex(text, window) for window in receipt_windows(receipt)]
        self.requires_original_check = any(index.requires_original_check for index in self._windows)

    def resolve(self, anchor: str, claims: list[str], query: str) -> tuple[dict, str]:
        best: dict = {}
        best_score = (-1, -1, -1)
        failure = "empty_excerpt"
        words = set(_WORD.findall(" ".join([query, *claims]).lower()))
        quotes = _claim_quotes(claims)
        for window in self._windows:
            fields, reason = window.resolve(anchor, claims, query)
            if reason != "verified":
                if _FAILURE_PRIORITY.get(reason, 2) >= _FAILURE_PRIORITY.get(failure, 0):
                    failure = reason
                continue
            hits = words.intersection(_WORD.findall(fields["excerpt"].lower()))
            score = (sum(quote in fields["excerpt"].casefold() for quote in quotes),
                     len(hits), sum(map(len, hits)))
            if score > best_score:
                best, best_score = fields, score
        return (best, "verified") if best else ({}, failure)
