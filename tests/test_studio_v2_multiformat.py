"""Rich-document intake, provenance, and local file delivery over the Studio HTTP API."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

from studio.api.server import StudioServerApp, create_server
from studio.core.extractors import extract_to_markdown, parse_original_source_meta
from studio.core.llm import CallableLLMClient
from studio.core.units import extract_document_outline, split_source_units


def pdf(*pages):
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    indices = []
    for text in pages:
        index = len(objects) + 1
        indices.append(f"{index} 0 R")
        objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
                        f"<< /Font << /F1 3 0 R >> >> /Contents {index + 1} 0 R >>").encode())
        stream = f"BT /F1 14 Tf 36 750 Td ({text}) Tj ET".encode() if text else b""
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(indices)}] /Count {len(pages)} >>".encode()
    output = io.BytesIO(b"")
    output.write(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(output.tell())
        output.write(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = output.tell()
    output.write(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.write(f"{offset:010d} 00000 n \n".encode())
    output.write(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return output.getvalue()


def pptx():
    ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    def para(text):
        return f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>"
    def slide(body):
        return f'<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" {ns}>{body}</p:sld>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as package:
        package.writestr("ppt/slides/slide2.xml", slide(para("Second slide")))
        table = "<a:tbl><a:tr><a:tc>" + para("Slide cell") + "</a:tc></a:tr></a:tbl>"
        package.writestr("ppt/slides/slide1.xml", slide(para("First slide") + table))
        package.writestr("ppt/notesSlides/notesSlide1.xml", slide(para("Speaker detail")))
    return out.getvalue()


def docx():
    try:
        from docx import Document
    except ImportError:
        # Minimal WordprocessingML for dependency-free test installations.
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as package:
            package.writestr("word/document.xml", """
                <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
                <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Document section</w:t></w:r></w:p>
                <w:p><w:r><w:t>Document paragraph.</w:t></w:r></w:p>
                <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Document cell</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
                </w:body></w:document>""")
        return output.getvalue()
    doc = Document()
    doc.add_heading("Document section", level=2)
    doc.add_paragraph("Document paragraph.")
    doc.add_table(rows=1, cols=2).rows[0].cells[0].text = "Document cell"
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


class TestMultiformat(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = tmp / "Sources"
        self.root = tmp / "vault"
        self.folder.mkdir()
        self.root.mkdir()
        self.app = StudioServerApp(workspace_root=self.root, mode="wiki", llm=CallableLLMClient(lambda req: ""))
        self.addCleanup(self.app.close)
        server = create_server(self.app)
        self.addCleanup(server.server_close)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, route, body=None, token=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request("GET" if body is None else "POST", "/api/v2/" + route,
                         body=json.dumps(body).encode() if body is not None else None,
                         headers={"X-Studio-Token": self.app.token if token is None else token})
            response = conn.getresponse()
            headers = dict(response.getheaders())
            data = response.read()
            if headers["Content-Type"].startswith("application/json"):
                data = json.loads(data)
            return response.status, data, headers
        finally:
            conn.close()

    def upload(self, name, data):
        return {"name": name, "contentBase64": base64.b64encode(data).decode("ascii")}

    def test_upload_batch_and_import_real_documents(self):
        fixtures = {
            "논문.pdf": (pdf("First page", "Second page"), 2, ["## Page 1", "First page", "## Page 2", "Second page"]),
            "deck.pptx": (pptx(), 2, ["## Slide 1", "First slide", "| Slide cell |", "### Notes", "Speaker detail",
                                      "## Slide 2", "Second slide"]),
            "outline.docx": (docx(), None, ["## Document section", "Document paragraph.", "| Document cell |"]),
            "readings.csv": (b'title,value\r\n"One, two",12\r\n', None, ["| title | value |", "| One, two | 12 |"]),
            "page.htm": (b"<title>Web</title><h2>Section</h2><script>hidden()</script><style>.hidden{}</style>"
                         b"<p>Detail</p><ul><li>Item</li></ul>", None, ["# Web", "## Section", "Detail", "- Item"]),
        }
        for name, (data, _, _) in fixtures.items():
            (self.folder / name).write_bytes(data)
        for intake in ("upload", "upload-batch", "import-folder"):
            with self.subTest(intake=intake):
                if intake == "upload":
                    entries = []
                    for name, (data, _, _) in fixtures.items():
                        status, entry, _ = self.request("files/upload", self.upload(name, data))
                        self.assertEqual(status, 201, entry)
                        entries.append(entry)
                elif intake == "upload-batch":
                    files = [dict(self.upload(n, v[0]), relativePath="batch/" + n) for n, v in fixtures.items()]
                    status, report, _ = self.request("files/upload-batch", {"files": files})
                    self.assertEqual((status, report["failed"]), (200, []))
                    entries = report["uploaded"]
                else:
                    status, report, _ = self.request("files/import-folder", {"folderPath": str(self.folder)})
                    self.assertEqual((status, report["failed"]), (200, []))
                    entries = report["imported"]
                self.assertEqual(len(entries), len(fixtures))
                for entry in entries:
                    original = entry["originalPath"]
                    name = Path(original).name
                    source, count, expected = fixtures[name]
                    fmt = Path(name).suffix[1:]
                    self.assertEqual(entry["path"], original + ".extracted.md")
                    self.assertEqual((entry["sourceFormat"], entry["pageCount"], entry["size"]), (fmt, count, len(source)))
                    self.assertEqual((self.root / original).read_bytes(), source)
                    content = (self.root / entry["path"]).read_bytes()
                    self.assertEqual(entry["sha256"], "sha256:" + hashlib.sha256(content).hexdigest())
                    text = content.decode()
                    meta = parse_original_source_meta(text)
                    self.assertEqual(meta["original_source"], original)
                    self.assertEqual(meta["original_sha256"], hashlib.sha256(source).hexdigest())
                    positions = [text.index(fragment) for fragment in expected]
                    self.assertEqual(positions, sorted(positions))
                    self.assertNotIn("hidden", text)
                    if fmt in {"pdf", "pptx"}:
                        units = split_source_units(self.root, entry["path"])
                        labels = ["Page 1", "Page 2"] if fmt == "pdf" else ["Slide 1", "Slide 2"]
                        self.assertEqual(len(units), 1)
                        self.assertEqual((units[0].start_byte, units[0].end_byte), (0, len(content)))
                        titles = extract_document_outline(self.root, entry["path"])
                        self.assertEqual(units[0].heading_path, titles[0])
                        for label in labels:
                            self.assertTrue(any(label in title for title in titles))
                        for unit in units:
                            self.assertEqual(unit.source_sha256, entry["sha256"])
                            excerpt = content[unit.start_byte:unit.end_byte]
                            self.assertEqual(unit.content_sha256, "sha256:" + hashlib.sha256(excerpt).hexdigest())
                    for path in (original, entry["path"]):
                        status, doc, headers = self.request("files/read?" + urlencode({"path": path}))
                        for directive in ("frame-src 'self'", "object-src 'self'", "script-src 'self'", "style-src 'self'",
                                          "frame-ancestors 'none'", "base-uri 'none'"):
                            self.assertIn(directive, headers["Content-Security-Policy"])
                        self.assertEqual((status, doc["content"], doc["path"]), (200, text, path))
                        view = doc["originalFile"]
                        self.assertEqual((view["path"], view["pageCount"], view["format"], view["inlinePreview"]),
                                         (original, count, fmt, fmt == "pdf"))
                        self.assertEqual(view["viewUrl"], "/api/v2/files/raw?" + urlencode({"path": original}))
                        for url, disposition in [(view["viewUrl"], "inline"), (view["downloadUrl"], "attachment")]:
                            status, raw, headers = self.request(url.removeprefix("/api/v2/"))
                            self.assertEqual((status, raw), (200, source))
                            self.assertTrue(headers["Content-Disposition"].startswith(disposition + ";"))
                            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                            self.assertEqual(headers["Cache-Control"], "no-store")
                            if fmt == "pdf":
                                self.assertEqual(headers["Content-Type"], "application/pdf")
        _, board, _ = self.request("ingest/sources")
        self.assertEqual(len(board["sources"]), 3 * len(fixtures))
        for source in board["sources"]:
            self.assertEqual(source["path"], source["originalPath"] + ".extracted.md")
            self.assertEqual(source["sourceFormat"], Path(source["originalPath"]).suffix[1:])

    def test_native_open_and_file_containment(self):
        directory = self.root / "raw"
        directory.mkdir()
        original = directory / 'a.pdf'
        original.write_bytes(pdf(""))
        (directory / "link.pdf").symlink_to(original)
        (directory / "alias").symlink_to(self.folder, target_is_directory=True)
        (self.folder / "x.pdf").write_bytes(pdf("Outside"))
        wiki = self.root / "wiki"
        wiki.mkdir()
        (wiki / "safe.md").write_text("# safe")
        (wiki / "fake.md").write_text("---\noriginal_source: raw/alias/x.pdf\n---\n# Fake")
        self.assertNotIn("originalFile", self.request("files/read?path=wiki/fake.md")[1])
        status, doc, _ = self.request("files/read?path=raw/a.pdf")
        self.assertEqual((status, doc["originalFile"]["format"]), (200, "pdf"))
        self.assertIn("Open original", doc["content"])
        with patch("studio.api.server._open_native_file") as opener:
            for path in ["raw/a.pdf", "wiki/safe.md"]:
                status, out, _ = self.request("files/open-native", {"path": path, "expectedRoot": str(self.root)})
                self.assertEqual((status, out), (200, {"opened": True, "path": path}))
                opener.assert_called_with(self.root / path)
            self.assertEqual(self.request("files/open-native", {"path": "raw/a.pdf"}, token="")[0], 403)
            self.assertEqual(self.request("files/open-native", {"path": "raw/a.pdf", "expectedRoot": "wrong"})[0], 409)
            for path in ("../outside", "raw/../wiki/safe.md", "state/paper.pdf", "raw/link.pdf", "raw/alias/x.pdf",
                         str(original), r"raw\..\wiki\safe.md"):
                self.assertEqual(self.request("files/raw?" + urlencode({"path": path}))[0], 400)
                self.assertEqual(self.request("files/open-native", {"path": path})[0], 400)
            self.assertEqual(opener.call_count, 2)
        with (directory / "large.pdf").open("wb") as out:
            out.truncate(30_000_001)
        self.assertEqual(self.request("files/raw?path=raw/large.pdf")[0], 400)

    def test_concurrent_dedupe_repair_collisions_and_invalid_packages(self):
        item = dict(self.upload("paper.pdf", pdf("")), dedupeByHash=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.request("files/upload", item), range(3)))
        self.assertEqual(sorted(r[0] for r in results), [200, 200, 201])
        entry = results[0][1]
        companion = self.root / entry["path"]
        text = companion.read_text()
        self.assertIn("OCR", text)
        self.assertEqual(entry["pageCount"], 1)
        companion.unlink()
        code, repaired, _ = self.request("files/upload", item)
        self.assertEqual((code, repaired["path"], companion.read_text()), (201, entry["path"], text))
        companion.write_text("independent note")
        code, second, _ = self.request("files/upload", item)
        self.assertEqual((code, second["originalPath"]), (201, "raw/inbox/paper-2.pdf"))
        self.assertEqual(companion.read_text(), "independent note")
        for item in ({"name": "bad.pdf", "contentBase64": "!?"}, self.upload("bad.docx", b"broken zip")):
            self.assertEqual(self.request("files/upload", item)[0], 400)
            self.assertFalse((companion.parent / item["name"]).exists())
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
            package.writestr("ppt/slides/slide1.xml", b" " * 20_000_001)
        self.assertEqual(self.request("files/upload", self.upload("large.pptx", buffer.getvalue()))[0], 400)

    def test_text_transport_limits_and_truncation(self):
        for name, content in [("data.csv", "열,값\n" + "항목,1\n" * 505),
                              ("web.html", "<p>visible</p><style>hidden</style>")]:
            status, entry, _ = self.request("files/upload", {"name": name, "content": content})
            self.assertEqual(status, 201)
            self.assertEqual((self.root / entry["originalPath"]).read_bytes(), content.encode())
            text = (self.root / entry["path"]).read_text()
            if name.endswith("csv"):
                self.assertNotIn("truncated after 500 rows", text)
                self.assertEqual(text.count("| 항목 |"), 505)
            else:
                self.assertNotIn("hidden", text)
        content = "안" * 640_000
        code, result, _ = self.request("files/upload-batch", {"files": [self.upload("long.csv", content.encode())]})
        self.assertEqual((code, result["failed"]), (200, []))
        rendered = (self.root / result["uploaded"][0]["path"]).read_bytes()
        self.assertLessEqual(len(rendered), 1_800_000)
        self.assertIn("truncated at", rendered.decode())
        # Exercise the 40 MB envelope with an actual 25 MB decoded document.
        large = b"h\nx\n" + b"v\n" * 12_499_998
        code, result, _ = self.request("files/upload-batch", {"files": [self.upload("large.csv", large)]})
        self.assertEqual((code, result["uploaded"][0]["size"]), (200, 25_000_000))

    def test_legacy_documents(self):
        rtf = self.folder / "sample.rtf"
        rtf.write_bytes(br"{\rtf1\ansi Stored legacy text.}")
        with patch("studio.core.extractors.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Unsupported legacy Office format on this OS"):
                extract_to_markdown(rtf, "raw/sample.rtf")
        if shutil.which("textutil"):
            doc = self.folder / "sample.doc"
            subprocess.run(["textutil", "-convert", "doc", "-output", str(doc), str(rtf)], check=True)
            for path in (rtf, doc):
                status, entry, _ = self.request("files/upload", self.upload(path.name, path.read_bytes()))
                self.assertEqual(status, 201, entry)
                self.assertIn("Stored legacy text.", (self.root / entry["path"]).read_text())

    def test_chat_verified_citations_project_heading_and_excerpt(self):
        from studio.core.retrieval import UnifiedRetrieval
        from studio.graphs.chat_graph import WikiChatGraph

        extracted = (
            "---\noriginal_source: raw/inbox/report.pdf\nsource_format: pdf\npage_count: 2\n---\n"
            "# Report\n\n## Page 1\nIntroductory context only.\n\n"
            "## Page 2\nQuantum annealing latency dropped by 42 percent in benchmark runs.\n"
        )
        target = self.root / "raw/inbox/report.pdf.extracted.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(extracted, encoding="utf-8")

        # 1. Auto-discovered page heading & excerpt when citation has no explicit fragment
        llm = CallableLLMClient(lambda _req: "Latency fell ([Report](raw/inbox/report.pdf.extracted.md)).")
        graph = WikiChatGraph(UnifiedRetrieval(self.root, mode="wiki"), llm)
        final_state = None
        for _ev, st in graph.run_stream(query="Quantum annealing latency benchmark", conversation_id="conv-1"):
            final_state = st
        self.assertIsNotNone(final_state)
        self.assertEqual(len(final_state.verified_citations), 1)
        cite = final_state.verified_citations[0]
        self.assertEqual(cite["heading"], "Page 2")
        self.assertIn("Quantum annealing latency dropped by 42 percent", cite["excerpt"])

        # 2. Explicit #page-1 fragment takes precedence for heading & section excerpt
        llm2 = CallableLLMClient(lambda _req: "See intro ([Report](raw/inbox/report.pdf.extracted.md#page-1)).")
        graph2 = WikiChatGraph(UnifiedRetrieval(self.root, mode="wiki"), llm2)
        final_state2 = None
        for _ev, st in graph2.run_stream(query="Quantum annealing latency benchmark", conversation_id="conv-2"):
            final_state2 = st
        self.assertEqual(final_state2.verified_citations[0]["heading"], "Page 1")
        self.assertIn("Introductory context only.", final_state2.verified_citations[0]["excerpt"])
