"""Resolve model links against the exact, revalidated text seen by a Studio chat turn."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import unicodedata
from urllib.parse import unquote

from studio.core.extractors import CONVERTIBLE_SOURCE_EXTS, legacy_pdf_preview, parse_original_source_meta
from studio.core.retrieval import ReadReceipt

_LINK = re.compile(r"(?<![!\\])\[[^\]\n]+\]\((?:<([^>\n]+)>|((?:[^()\s]|\([^()\n]*\))+))\)")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FRONTMATTER = re.compile(r"\A\ufeff?---\r?\n.*?\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_WORD = re.compile(r"[^\W_]{2,}", re.UNICODE)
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


class CitationIndex:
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
        if anchor:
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

        def score(line: _Line) -> tuple[int, int]:
            hits = words.intersection(_WORD.findall(line.text.lower()))
            heading_hits = words.intersection(_WORD.findall(line.heading.lower()))
            return len(hits) * 3 + len(heading_hits), sum(map(len, hits))

        best = max(lines, key=score)
        if not anchor and self._valid_page(_slug(best.heading)):
            heading = best.heading
        first = 0
        if len(best.text) > 240:
            hit = max((m for m in _WORD.finditer(best.text) if m.group().lower() in words),
                      key=lambda m: len(m.group()), default=None)
            if hit:
                first = max(0, hit.start() - 80)
        snippet = best.text[first:first + 240]
        offset = best.offset + first
        digest = hashlib.sha256(snippet.encode()).hexdigest()
        identity = [self.receipt.path, self.receipt.sha256, key, offset, len(snippet), digest]
        evidence_id = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        return {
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
