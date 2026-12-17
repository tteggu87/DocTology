"""Deterministic, UTF-8 Markdown companions for the Studio raw document inbox."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import csv
import hashlib
from html.parser import HTMLParser
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from xml.etree import ElementTree as ET
import zipfile

from studio.core import kordoc, local_ocr


TEXT_SOURCE_EXTS = frozenset({".md", ".markdown", ".txt", ".json", ".yaml", ".yml"})
CONVERTIBLE_SOURCE_EXTS = frozenset({
    ".gif", ".bmp", ".pdf", ".docx", ".pptx", ".doc", ".rtf", ".csv", ".html", ".htm", *kordoc.AVAILABLE_EXTS,
})
ALL_INTAKE_EXTS = TEXT_SOURCE_EXTS | CONVERTIBLE_SOURCE_EXTS
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_INFORMATIONAL = frozenset({"PAGE_BOUNDARY_APPROXIMATE", "OCR_APPLIED"})
_META_FIELDS = {
    "original_source", "source_format", "original_sha256", "page_count", "slide_count",
    "extraction_status", "extraction_version", "extraction_warnings", "body_sha256",
    "page_mode", "extraction_sha256", "ocr_pages", "extraction_engine",
}
_TRUNCATION_NOTE = "[Extracted text truncated at the Studio size limit.]"
MAX_BINARY_FILE_BYTES = 25_000_000
_MAX_MARKDOWN_BYTES = 1_800_000
_MAX_OFFICE_XML = 20_000_000
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def companion_extracted_relpath(original_rel_path: str) -> str:
    return f"{original_rel_path}.extracted.md"


def parse_original_source_meta(markdown_text: str) -> dict[str, Any] | None:
    """Read bounded Studio frontmatter without parsing the document as YAML."""
    lines = markdown_text[:24000].lstrip("\ufeff").splitlines()
    if not lines or lines[0] != "---":
        return None
    meta = {}
    for line in lines[1:]:
        if line == "---":
            return meta if meta.get("original_source") else None
        key, sep, value = line.partition(":")
        if not sep or key not in _META_FIELDS:
            continue
        if key in meta:
            return None
        value = value.strip()
        if key == "extraction_warnings":
            try:
                codes = json.loads(value)
            except (ValueError, RecursionError):
                return None
            if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
                return None
            meta[key] = codes
            continue
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                return None
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        else:
            value = value.split(" #", 1)[0].rstrip()
        if not isinstance(value, str):
            return None
        if key in {"page_count", "slide_count"}:
            if re.fullmatch(r"[0-9]{1,9}", value):
                meta[key] = int(value)
        else:
            meta[key] = value
    return None


def _distribution(*packages: str) -> str:
    for package in packages:
        try:
            return f"{package}-{metadata.version(package)}"
        except metadata.PackageNotFoundError:
            pass
    return "system"


def _pdf_mode() -> str:
    return {"1": "fallback", "force": "force"}.get(os.getenv("STUDIO_KORDOC_PDF", ""), "builtin")


@dataclass(frozen=True, slots=True)
class OCRProvider:
    identity: str
    ocr_image: Callable[[Path], tuple[str, list[str]]]
    ocr_pdf_pages: Callable[[Path, list[str]], tuple[list[str], list[str]]]


# Graph gates, citation checks and index refreshes can run below several layers
# of library calls. Scope their live lookup to one request, never process-wide.
_request_ocr_id: ContextVar[Callable[[], str] | None] = ContextVar("request_ocr_id", default=None)


@contextmanager
def use_ocr_identity(resolve: Callable[[], str]):
    token = _request_ocr_id.set(resolve)
    try:
        yield
    finally:
        _request_ocr_id.reset(token)


def extraction_identity(ext: str, *, ocr_id: str | None = None) -> str:
    """Stable conversion identity. Changes invalidate only the affected formats."""
    ext = "." + ext.lower().lstrip(".")
    components = ["studio-2", ext[1:]]
    if ext in _IMAGE_EXTS or (ext == ".pdf" and _pdf_mode() != "force"):
        components.append(ocr_id if ocr_id is not None else local_ocr.ocr_identity())
    if ext == ".pdf":
        components.append(_pdf_mode())
        if _pdf_mode() != "force":
            components.append(_distribution("pypdf", "PyMuPDF"))
    if ext in {".htm", ".html"}:
        components.append(_distribution("beautifulsoup4"))
    if ((ext in kordoc.AVAILABLE_EXTS and ext not in _IMAGE_EXTS)
            or (ext == ".pdf" and _pdf_mode() != "builtin")):
        components.append(kordoc.engine_identity())
    return ":".join(components)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def body_digest_matches(markdown: str) -> bool:
    """Check body and header for accidental edits before replacing a companion."""
    meta = parse_original_source_meta(markdown)
    header, sep, body = markdown.partition("\n---\n")
    if not (meta and sep and meta.get("body_sha256") == _digest(body)):
        return False
    unsigned, _, seal = header.rpartition("\nextraction_sha256: ")
    return bool(unsigned and seal == meta.get("extraction_sha256") == _digest(unsigned + sep + body))


def legacy_pdf_preview(meta: dict[str, Any]) -> bool:
    """An early Markdown-only preview is usable as text, with no claim on the binary."""
    return meta.get("source_format") == "pdf" and not (
        {"extraction_status", "original_sha256", "extraction_version", "body_sha256"} & meta.keys()
    )


def extraction_issues(root: Path, relative: str, *, allow_legacy_preview: bool = False,
                      ocr_id: str | None = None, companion_text: str | None = None) -> list[str]:
    """Verify the original against a supplied companion snapshot or reopen both files."""
    suffix = ".extracted.md"
    if not relative.lower().endswith(suffix):
        return []
    original = relative[:-len(suffix)]
    ext = Path(original).suffix.lower()
    if ext not in CONVERTIBLE_SOURCE_EXTS:
        return []
    parts = Path(relative).parts
    if not parts or parts[0] != "raw" or ".." in parts or "\\" in relative:
        return ["INVALID_EXTRACTION_META"]
    path = root
    for part in parts:
        path /= part
        if path.is_symlink():
            return ["INVALID_EXTRACTION_META"]
    text = companion_text
    if text is None:
        try:
            if not path.is_file() or path.stat().st_size > _MAX_MARKDOWN_BYTES:
                return ["INVALID_EXTRACTION_META"]
            with path.open("rb") as stream:
                raw = stream.read(_MAX_MARKDOWN_BYTES + 1)
            if len(raw) > _MAX_MARKDOWN_BYTES:
                return ["INVALID_EXTRACTION_META"]
            text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            return ["INVALID_EXTRACTION_META"]
    meta = parse_original_source_meta(text)
    if not meta or meta["original_source"] != original or meta.get("source_format") != ext[1:]:
        return ["INVALID_EXTRACTION_META"]
    issues = [code for code in meta.get("extraction_warnings", []) if code not in _INFORMATIONAL]
    if "extraction_version" not in meta:
        # Legacy companions used human-readable footers and no body checksum.
        for marker, code in (("[Table truncated after 500 rows.]", "TRUNCATED_TABLE"),
                             (_TRUNCATION_NOTE, "TRUNCATED_TEXT"),
                             ("No extractable text layer was found. OCR is needed.", "NEEDS_OCR")):
            if marker in text:
                issues.append(code)
    elif not body_digest_matches(text):
        issues.append("COMPANION_CHANGED")
    if allow_legacy_preview and legacy_pdf_preview(meta) and not issues:
        return ["LEGACY_PREVIEW"]
    if ocr_id is None and (ext in _IMAGE_EXTS or ext == ".pdf") and (resolve := _request_ocr_id.get()):
        ocr_id = resolve()
    if meta.get("extraction_version") != extraction_identity(ext, ocr_id=ocr_id):
        issues.append("STALE_EXTRACTION")
    if meta.get("extraction_status") != "complete" and not issues:
        issues.append("PARTIAL_PARSE")
    source = root / original
    try:
        if source.is_symlink() or not source.is_file():
            issues.append("MISSING_ORIGINAL")
        elif source.stat().st_size > MAX_BINARY_FILE_BYTES:
            issues.append("ORIGINAL_CHANGED")
        else:
            with source.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != meta.get("original_sha256"):
                    issues.append("ORIGINAL_CHANGED")
    except OSError:
        issues.append("MISSING_ORIGINAL")
    return list(dict.fromkeys(issues))


def _table(rows: Iterable[Iterable[str]]) -> str:
    lines = []
    size = 0
    for row in rows:
        cells = [" ".join(cell.splitlines()).replace("\\", "\\\\").replace("|", r"\|") for cell in row]
        if not cells:
            continue
        lines.append("| " + " | ".join(cells) + " |")
        size += len(lines[-1].encode("utf-8")) + 1
        if len(lines) == 1:
            lines.append("| " + " | ".join("---" for _ in cells) + " |")
            size += len(lines[-1]) + 1
        if size > _MAX_MARKDOWN_BYTES:
            # The final encoder marks this preview partial. Do not materialize
            # millions of remaining CSV rows once a preview already exceeds it.
            break
    return "\n".join(lines)


def _convert(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{Path(command[0]).name} could not extract this document") from exc
    return result.stdout.decode("utf-8", errors="replace")


def _pdf_pages(path: Path) -> list[str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        pass
    else:
        return [page.extract_text() or "" for page in PdfReader(path).pages]
    try:
        import fitz
    except ImportError:
        pass
    else:
        with fitz.open(path) as document:
            return [page.get_text() for page in document]
    executable = shutil.which("pdftotext")
    if not executable:
        raise ValueError("PDF extraction requires pypdf, PyMuPDF, or pdftotext")
    pages = _convert([executable, "-layout", str(path), "-"]).split("\f")
    if len(pages) > 1 and not pages[-1].strip():
        pages.pop()
    return pages


class _OfficeXMLTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("Office document XML must not declare a DTD")


def _xml(package: zipfile.ZipFile, name: str) -> ET.Element:
    parser = ET.XMLParser(target=_OfficeXMLTree())
    return ET.fromstring(package.read(name), parser=parser)


def _paragraph(element: ET.Element, ns: str) -> str:
    parts = []
    for node in element.iter():
        if node.tag == ns + "t":
            parts.append(node.text or "")
        elif node.tag in {ns + "tab", ns + "br", ns + "cr"}:
            parts.append(" ")
    return "".join(parts).strip()


def _office_blocks(element: ET.Element, ns: str):
    if element.tag == ns + "tbl":
        rows = []
        for row in element.findall(ns + "tr"):
            cells = []
            for cell in row.findall(ns + "tc"):
                paragraphs = (_paragraph(p, ns) for p in cell.iter(ns + "p"))
                cells.append(" ".join(filter(None, paragraphs)))
            rows.append(cells)
        yield _table(rows)
    elif element.tag == ns + "p":
        text = _paragraph(element, ns)
        style = element.find(f"{_W}pPr/{_W}pStyle")
        if style is not None:
            heading = re.fullmatch(r"heading\s*([1-6])", style.get(_W + "val", ""), re.I)
            if heading and text:
                text = "#" * int(heading[1]) + " " + text
        if text:
            yield text
    else:
        for child in element:
            yield from _office_blocks(child, ns)


def _office(path: Path, ext: str) -> tuple[str, int | None]:
    # Only open document XML, never embedded packages, media or external relationships.
    with zipfile.ZipFile(path) as package:
        members = package.infolist()
        if sum(item.file_size for item in members if item.filename.endswith(".xml")) > _MAX_OFFICE_XML:
            raise ValueError("Office XML exceeds 20,000,000 bytes")
        if ext == ".docx":
            return "\n\n".join(_office_blocks(_xml(package, "word/document.xml"), _W)), None
        names = set(package.namelist())
        slides = sorted(int(m[1]) for name in names if (m := re.fullmatch(r"ppt/slides/slide([1-9][0-9]*)\.xml", name)))
        if not slides:
            raise ValueError("Presentation contains no slides")
        sections = []
        for number in slides:
            sections.append(f"## Slide {number}")
            slide = _xml(package, f"ppt/slides/slide{number}.xml")
            sections.extend(_office_blocks(slide, _A))
            notes = f"ppt/notesSlides/notesSlide{number}.xml"
            if notes in names:
                text = "\n\n".join(_office_blocks(_xml(package, notes), _A))
                if text:
                    sections.extend(("### Notes", text))
        return "\n\n".join(sections), len(slides)


_HTML_BLOCKS = {"title", "p", "li", *(f"h{i}" for i in range(1, 7))}


def _html_line(tag: str, value: str) -> str:
    text = " ".join(value.split())
    if tag == "title":
        return "# " + text
    if tag == "li":
        return "- " + text
    if tag.startswith("h"):
        return "#" * int(tag[1]) + " " + text
    return text


class _HTMLBlocks(HTMLParser):
    """Read HTML blocks and simple tables in document order, without fetching assets."""
    def __init__(self):
        super().__init__()
        self.tag = ""
        self.buffer = []
        self.lines = []
        self.hidden = False
        self.table_depth = 0
        self.rows: list[list[str]] = []
        self.row: list[str] = []
        self.cell: list[str] | None = None
        self.partial = False

    def _flush(self):
        value = "".join(self.buffer).strip()
        if self.tag and value:
            self.lines.append(_html_line(self.tag, value))
        self.buffer = []

    def _end_cell(self):
        if self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None

    def _end_row(self):
        self._end_cell()
        if self.row:
            if self.rows and len(self.rows[0]) != len(self.row):
                self.partial = True
            self.rows.append(self.row)
            self.row = []

    def _end_table(self):
        self._end_row()
        if self.rows:
            self.lines.append(_table(self.rows))
            self.rows = []
        else:
            self.partial = True

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = True
        elif tag == "table":
            self._flush()
            self.table_depth += 1
            if self.table_depth > 1:
                self.partial = True
        elif self.table_depth:
            if tag == "tr":
                self._end_row()
            elif tag in {"td", "th"}:
                self._end_cell()
                self.cell = []
                if any(key in {"colspan", "rowspan"} and value != "1" for key, value in attrs):
                    self.partial = True
            elif self.cell is not None and tag in {"p", "li", "br"}:
                self.cell.append(" ")
        elif tag in _HTML_BLOCKS:
            self._flush()
            self.tag = tag
        elif tag == "br":
            self.buffer.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = False
        elif self.table_depth:
            if tag in {"td", "th"}:
                self._end_cell()
            elif tag == "tr":
                self._end_row()
            elif tag == "table":
                self.table_depth -= 1
                if not self.table_depth:
                    self._end_table()
        elif tag == self.tag:
            self._flush()
            self.tag = ""

    def handle_data(self, data):
        if self.hidden:
            return
        if self.cell is not None:
            self.cell.append(data)
        elif self.table_depth and data.strip():
            self.lines.append(data.strip())  # caption
        elif self.tag:
            self.buffer.append(data)


def _html(path: Path, warnings: list[str]) -> str:
    text = path.read_text(encoding="utf-8-sig")
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        BeautifulSoup = None
    if BeautifulSoup is None or re.search(r"<table\b", text, re.I):
        parser = _HTMLBlocks()
        parser.feed(text)
        parser.close()
        parser._flush()
        if parser.table_depth:
            parser._end_table()
        if parser.partial or parser.table_depth:
            warnings.append("PARTIAL_PARSE")
        return "\n\n".join(parser.lines)
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    lines = []
    for tag in soup.find_all(_HTML_BLOCKS):
        # Nested list/paragraph elements emit their own text once.
        if tag.find(_HTML_BLOCKS):
            value = " ".join(s.strip() for s in tag.find_all(string=True) if s.find_parent(_HTML_BLOCKS) is tag)
        else:
            value = tag.get_text(" ", strip=True)
        if value.strip():
            lines.append(_html_line(tag.name, value))
    return "\n\n".join(lines)


def _pdf_body(path: Path, ocr_provider: OCRProvider | None = None) -> dict[str, Any]:
    if _pdf_mode() == "force":
        return kordoc.extract_kordoc(path, ".pdf")
    engine = _distribution("pypdf", "PyMuPDF")
    try:
        pages = _pdf_pages(path)
    except Exception:
        # Do not lose the built-in reader's error if the optional fallback is off.
        if (_pdf_mode() != "fallback"
                or kordoc.engine_identity() in {"kordoc-disabled", "kordoc-unavailable"}):
            raise
        return kordoc.extract_kordoc(path, ".pdf")

    warnings: list[str] = []
    missing = [n for n, page in enumerate(pages, 1) if not page.strip()]
    if missing:
        pages, warnings = (ocr_provider or local_ocr).ocr_pdf_pages(path, pages)
        if any(pages[n - 1].strip() for n in missing):
            warnings.append("OCR_APPLIED")
        if any(not p.strip() for p in pages):
            warnings.append("NEEDS_OCR")
    body = "\n\n".join(f"## Page {n}\n\n{page.strip()}" for n, page in enumerate(pages, 1))
    if not any(page.strip() for page in pages):
        warnings.append("NEEDS_OCR")
        body += "\n\nNo extractable text layer was found. OCR is needed."
    return {"body": body, "pageCount": len(pages), "pageMode": "layout",
            "engine": engine, "warnings": warnings, "ocrPages": missing}


def _render_companion(
    original: str, digest: str, version: str, *, body: str, engine: str,
    count: int | None, mode: str, warnings: list[str], ocr_pages: list[int],
) -> dict[str, Any]:
    ext = Path(original).suffix.lower()
    source = original if re.fullmatch(r"[\w./ -]+", original) else json.dumps(original, ensure_ascii=False)
    fields = ["---", f"original_source: {source}", f"source_format: {ext[1:]}", f"original_sha256: {digest}",
              f"extraction_version: {json.dumps(version)}", f"extraction_engine: {json.dumps(engine)}",
              f"page_mode: {mode}"]
    if count is not None:
        key = "slide_count" if mode == "slide" else "page_count"
        fields.append(f"{key}: {count}")
    if ocr_pages:
        # Keep frontmatter bounded even in a document with thousands of blank pages.
        fields.append("ocr_pages: " + json.dumps(",".join(map(str, ocr_pages[:100]))))
    if not body.strip():
        warnings.append("EMPTY_EXTRACTION")
    payload = f"# {Path(original).stem}\n\n{body.strip()}\n"
    codes = list(dict.fromkeys(warnings))
    # Include header bytes in the preview cap. Recompute after adding diagnostics,
    # and keep UTF-8 boundaries and the digest of the actual saved preview.
    for attempt in range(2):
        status = "partial" if any(code not in _INFORMATIONAL for code in codes) else "complete"
        prefix = "\n".join([*fields, f"extraction_status: {status}", f"extraction_warnings: {json.dumps(codes)}"])
        placeholder = f"{prefix}\nbody_sha256: {'0' * 64}\nextraction_sha256: {'0' * 64}\n---\n"
        remaining = _MAX_MARKDOWN_BYTES - len(placeholder.encode("utf-8"))
        if remaining < 100:
            raise ValueError("Extraction metadata exceeds the Studio size limit")
        encoded = payload.encode("utf-8")
        if len(encoded) <= remaining:
            break
        if attempt == 0:
            codes.append("TRUNCATED_TEXT")
            if ext == ".csv":
                codes.append("TRUNCATED_TABLE")
        else:
            note = f"\n\n{_TRUNCATION_NOTE}\n"
            payload = encoded[:remaining - len(note)].decode("utf-8", errors="ignore").rstrip() + note
    body_sha = _digest(payload)
    header = f"{prefix}\nbody_sha256: {body_sha}"
    content = "\n---\n" + payload
    text = f"{header}\nextraction_sha256: {_digest(header + content)}{content}"
    return {"markdown": text, "sourceFormat": ext[1:], "pageCount": count, "originalSha256": digest,
            "pageMode": mode, "extractionStatus": status, "extractionVersion": version,
            "extractionWarnings": codes, "bodySha256": body_sha, "extractionEngine": engine}


def extract_to_markdown(file_path: Path, original_rel_path: str, *,
                        ocr_provider: OCRProvider | None = None) -> dict[str, Any]:
    ext = Path(original_rel_path).suffix.lower()
    if ext not in CONVERTIBLE_SOURCE_EXTS:
        raise ValueError("Unsupported extension")
    if file_path.stat().st_size > MAX_BINARY_FILE_BYTES:
        raise ValueError("Document exceeds 25,000,000 bytes")
    with file_path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    ocr_id = ocr_provider.identity if ocr_provider else None
    version = extraction_identity(ext, ocr_id=ocr_id)
    count = None
    engine, mode = "studio", "unknown"
    warnings: list[str] = []
    ocr_pages: list[int] = []
    try:
        if ext in _IMAGE_EXTS:
            body, warnings = (ocr_provider or local_ocr).ocr_image(file_path)
            engine = ocr_id or local_ocr.ocr_identity()
            if body.strip():
                warnings.append("OCR_APPLIED")
        elif ext == ".pdf" or ext in kordoc.AVAILABLE_EXTS:
            result = _pdf_body(file_path, ocr_provider) if ext == ".pdf" else kordoc.extract_kordoc(file_path, ext)
            body, count, mode = result["body"], result["pageCount"], result["pageMode"]
            engine, warnings = result["engine"], list(result["warnings"])
            ocr_pages = result.get("ocrPages", [])
        elif ext in {".docx", ".pptx"}:
            body, count = _office(file_path, ext)
            if ext == ".pptx":
                mode = "slide"
                if any(not page.strip() for page in re.split(r"(?m)^## Slide [0-9]+$", body)[1:]):
                    warnings.append("PARTIAL_PARSE")
        elif ext in {".doc", ".rtf"}:
            exe = shutil.which("textutil")
            if not exe:
                raise ValueError("Unsupported legacy Office format on this OS")
            engine = "textutil"
            body = _convert([exe, "-convert", "txt", "-stdout", "-encoding", "UTF-8", str(file_path)])
        elif ext == ".csv":
            csv.field_size_limit(MAX_BINARY_FILE_BYTES)
            with file_path.open(encoding="utf-8-sig", newline="") as stream:
                body = _table(csv.reader(stream, strict=True))
        else:
            body = _html(file_path, warnings)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not extract {ext[1:].upper()} document: {exc}") from exc
    return _render_companion(original_rel_path, digest, version, body=body, engine=engine,
                             count=count, mode=mode, warnings=warnings, ocr_pages=ocr_pages)
