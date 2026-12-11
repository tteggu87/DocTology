"""Deterministic, UTF-8 Markdown companions for the Studio raw document inbox."""
from __future__ import annotations

from collections.abc import Iterable
import csv
import hashlib
from html.parser import HTMLParser
from itertools import islice
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from xml.etree import ElementTree as ET
import zipfile


TEXT_SOURCE_EXTS = frozenset({".md", ".markdown", ".txt", ".json", ".yaml", ".yml"})
CONVERTIBLE_SOURCE_EXTS = frozenset({".pdf", ".docx", ".pptx", ".doc", ".rtf", ".csv", ".html", ".htm"})
ALL_INTAKE_EXTS = TEXT_SOURCE_EXTS | CONVERTIBLE_SOURCE_EXTS
MAX_BINARY_FILE_BYTES = 25_000_000
_MAX_MARKDOWN_BYTES = 1_800_000
_MAX_OFFICE_XML = 20_000_000
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def companion_extracted_relpath(original_rel_path: str) -> str:
    return f"{original_rel_path}.extracted.md"


def parse_original_source_meta(markdown_text: str) -> dict[str, Any] | None:
    """Read the flat scalar frontmatter written by Studio, ignoring other fields."""
    lines = markdown_text.lstrip("\ufeff").splitlines()
    if not lines or lines[0] != "---":
        return None
    meta = {}
    for line in lines[1:]:
        if line == "---":
            return meta if meta.get("original_source") else None
        key, sep, value = line.partition(":")
        if not sep or key not in {"original_source", "source_format", "original_sha256", "page_count", "slide_count"}:
            continue
        value = value.strip()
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


def _table(rows: Iterable[Iterable[str]]) -> str:
    lines = []
    for row in rows:
        cells = [" ".join(cell.splitlines()).replace("\\", "\\\\").replace("|", r"\|") for cell in row]
        if not cells:
            continue
        lines.append("| " + " | ".join(cells) + " |")
        if len(lines) == 1:
            lines.append("| " + " | ".join("---" for _ in cells) + " |")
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
    """Small block reader for installations without Beautiful Soup."""
    def __init__(self):
        super().__init__()
        self.tag = ""
        self.buffer = []
        self.lines = []
        self.hidden = False

    def _flush(self):
        value = "".join(self.buffer).strip()
        if self.tag and value:
            self.lines.append(_html_line(self.tag, value))
        self.buffer = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = True
        elif tag in _HTML_BLOCKS:
            self._flush()
            self.tag = tag
        elif tag == "br":
            self.buffer.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = False
        elif tag == self.tag:
            self._flush()
            self.tag = ""

    def handle_data(self, data):
        if self.tag and not self.hidden:
            self.buffer.append(data)


def _html(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig")
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        parser = _HTMLBlocks()
        parser.feed(text)
        parser.close()
        parser._flush()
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


def extract_to_markdown(file_path: Path, original_rel_path: str) -> dict[str, Any]:
    ext = Path(original_rel_path).suffix.lower()
    if ext not in CONVERTIBLE_SOURCE_EXTS:
        raise ValueError("Unsupported extension")
    if file_path.stat().st_size > MAX_BINARY_FILE_BYTES:
        raise ValueError("Document exceeds 25,000,000 bytes")
    with file_path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    count = None
    try:
        if ext == ".pdf":
            pages = _pdf_pages(file_path)
            count = len(pages)
            body = "\n\n".join(f"## Page {n}\n\n{page.strip()}" for n, page in enumerate(pages, 1))
            if not any(page.strip() for page in pages):
                body += "\n\nNo extractable text layer was found. OCR is needed."
        elif ext in {".docx", ".pptx"}:
            body, count = _office(file_path, ext)
        elif ext in {".doc", ".rtf"}:
            exe = shutil.which("textutil")
            if not exe:
                raise ValueError("Unsupported legacy Office format on this OS")
            body = _convert([exe, "-convert", "txt", "-stdout", "-encoding", "UTF-8", str(file_path)])
        elif ext == ".csv":
            csv.field_size_limit(MAX_BINARY_FILE_BYTES)
            with file_path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.reader(stream)
                body = _table(islice(reader, 500))
                if next(reader, None) is not None:
                    body += "\n\n[Table truncated after 500 rows.]"
        else:
            body = _html(file_path)
    except ValueError:
        raise
    except Exception as exc:
        # Third-party readers have distinct exceptions for corrupt or encrypted packages.
        raise ValueError(f"Could not extract {ext[1:].upper()} document: {exc}") from exc

    source = original_rel_path
    if not re.fullmatch(r"[\w./ -]+", source):
        source = json.dumps(source, ensure_ascii=False)
    meta = ["---", f"original_source: {source}", f"source_format: {ext[1:]}", f"original_sha256: {digest}"]
    if count is not None:
        key = "slide_count" if ext == ".pptx" else "page_count"
        meta.append(f"{key}: {count}")
    text = "\n".join([*meta, "---", f"# {Path(original_rel_path).stem}", "", body.strip(), ""])
    encoded = text.encode("utf-8")
    if len(encoded) > _MAX_MARKDOWN_BYTES:
        note = "\n\n[Extracted text truncated at the Studio size limit.]\n"
        text = encoded[:_MAX_MARKDOWN_BYTES - len(note)].decode("utf-8", errors="ignore").rstrip() + note
    return {"markdown": text, "sourceFormat": ext[1:], "pageCount": count, "originalSha256": digest}
