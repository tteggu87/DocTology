"""Companion integrity and diagnostic contracts on exact, temporary source snapshots."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio.core import extractors as ex


class ExtractionQualityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "raw").mkdir()
        self.enterContext(patch.dict(os.environ, {
            "STUDIO_OCR": "0", "STUDIO_KORDOC_DIR": "off", "STUDIO_KORDOC_PDF": "",
        }))

    def render(self, suffix, data=b"dummy"):
        self.source = self.root / ("raw/한글 문서" + suffix)
        self.source.write_bytes(data)
        result = ex.extract_to_markdown(self.source, self.source.relative_to(self.root).as_posix())
        self.companion = self.source.with_name(self.source.name + ".extracted.md")
        self.relative = self.companion.relative_to(self.root).as_posix()
        self.companion.write_bytes(result["markdown"].encode("utf-8"))
        self.assertTrue(ex.body_digest_matches(result["markdown"]))
        meta = ex.parse_original_source_meta(result["markdown"])
        self.assertEqual(meta["extraction_status"], result["extractionStatus"])
        self.assertEqual(meta["extraction_version"], result["extractionVersion"])
        self.assertEqual(meta["body_sha256"], result["bodySha256"])
        self.assertEqual(meta["extraction_warnings"], result["extractionWarnings"])
        return result

    def issues(self):
        return ex.extraction_issues(self.root, self.relative)

    def test_csv_final_row_survives_and_original_and_companion_are_independently_bound(self):
        data = "도시,원\n" + "부산,30\n" * 499 + "서울,99999999\n"
        rendered = self.render(".csv", data.encode())["markdown"]
        self.assertIn("| 서울 | 99999999 |", rendered)
        self.assertEqual(self.issues(), [])
        for changed in (rendered.replace("99999999", "123"), rendered.replace("\n---\n", "\nx: 1\n---\n"),
                        rendered.replace("page_mode: unknown", "page_mode: layout")):
            self.companion.write_bytes(changed.encode())
            self.assertIn("COMPANION_CHANGED", self.issues())
            self.assertFalse(ex.body_digest_matches(changed))
        self.companion.write_bytes(rendered.encode())
        self.source.write_bytes(data.replace("99999999", "11111111").encode())
        self.assertIn("ORIGINAL_CHANGED", self.issues())
        self.source.unlink()
        self.assertIn("MISSING_ORIGINAL", self.issues())
        backup = self.root / "outside.csv"
        backup.write_bytes(data.encode())
        self.source.symlink_to(backup)
        self.assertIn("MISSING_ORIGINAL", self.issues())

    def test_bounded_preview_is_marked_partial_even_when_reopened(self):
        res = self.render(".csv", ("값\n" + "안" * 640_000).encode())
        self.assertLessEqual(self.companion.stat().st_size, 1_800_000)
        self.assertEqual(res["extractionStatus"], "partial")
        self.assertIn("TRUNCATED_TABLE", self.issues())
        self.assertIn("TRUNCATED_TEXT", self.issues())

    def test_legacy_markers_require_refresh_and_plain_markdown_is_independent(self):
        self.render(".csv", b"name,value\nAmount,1000\n")
        legacy = "---\noriginal_source: raw/한글 문서.csv\nsource_format: csv\n---\n[Table truncated after 500 rows.]"
        self.companion.write_text(legacy, encoding="utf-8")
        self.assertIn("TRUNCATED_TABLE", self.issues())
        self.assertIn("STALE_EXTRACTION", self.issues())
        self.assertFalse(ex.body_digest_matches(legacy))
        self.companion.write_text("# Edited", encoding="utf-8")
        self.assertEqual(self.issues(), ["INVALID_EXTRACTION_META"])
        (self.root / "raw/note.md").write_text(legacy, encoding="utf-8")
        self.assertEqual(ex.extraction_issues(self.root, "raw/note.md"), [])

    def test_blank_page_and_low_confidence_need_review(self):
        with patch.object(ex, "_pdf_pages", return_value=["text", "", "end"]):
            result = self.render(".pdf")
            self.assertIn("NEEDS_OCR", self.issues())
            self.assertIn("## Page 3", result["markdown"])
            self.assertEqual(ex.parse_original_source_meta(result["markdown"])["ocr_pages"], "2")
            with patch.object(ex.local_ocr, "ocr_pdf_pages", return_value=(["text", "scan", "end"], ["OCR_LOW_CONF"])):
                result = self.render(".pdf")
                self.assertIn("OCR_LOW_CONF", self.issues())
                self.assertIn("## Page 2\n\nscan", result["markdown"])
            with patch.object(ex.local_ocr, "ocr_pdf_pages", return_value=(["text", "recovered", "end"], [])):
                result = self.render(".pdf")
                self.assertIn("OCR_APPLIED", result["extractionWarnings"])
                self.assertEqual(self.issues(), [])

    def test_image_ocr_disabled_is_not_a_successful_conversion(self):
        result = self.render(".jpg")
        self.assertEqual(result["extractionStatus"], "partial")
        self.assertIn("NEEDS_OCR", self.issues())

    def test_kordoc_pdf_fallback_and_explicit_selection_are_distinct_and_opt_in(self):
        fallback = {"body": "## Page 1\n\nA", "pageCount": 1, "pageMode": "layout",
                    "warnings": ["PARTIAL_PARSE"], "engine": "test"}
        with patch.object(ex.kordoc, "engine_identity", return_value="test"), patch.object(
            ex.kordoc, "extract_kordoc", return_value=fallback,
        ) as parser, patch.object(ex, "_pdf_pages", side_effect=ValueError("reader")) as reader:
            with self.assertRaisesRegex(ValueError, "reader"):
                self.render(".pdf")
            parser.assert_not_called()
            with patch.dict(os.environ, STUDIO_KORDOC_PDF="1"):
                result = self.render(".pdf")
                self.assertEqual(self.issues(), ["PARTIAL_PARSE"])
            self.assertEqual(reader.call_count, 2)
            with patch.dict(os.environ, STUDIO_KORDOC_PDF="force"):
                forced = self.render(".pdf")
                self.assertEqual(reader.call_count, 2)
                self.assertEqual(parser.call_count, 2)
                self.assertNotEqual(result["extractionVersion"], forced["extractionVersion"])
                self.assertEqual(self.issues(), ["PARTIAL_PARSE"])

    def test_html_table_keeps_cell_text_and_flags_merged_cells_for_review(self):
        html = ("<h1>Budget</h1><table><caption>Amounts</caption><tr><th>Region</th><th>Price</th></tr>"
                "<tr><td>부산</td><td><p>1 <b>억</b></p><script>hidden</script></td></tr>"
                "</table><p>End.</p>")
        result = self.render(".html", html.encode())
        self.assertEqual(self.issues(), [])
        text = result["markdown"]
        self.assertNotIn("hidden", text)
        self.assertIn("| Region | Price |\n| --- | --- |\n| 부산 | 1 억 |", text)
        self.assertLess(text.index("Amounts"), text.index("| Region"))
        self.assertLess(text.index("| 부산"), text.index("End."))
        self.render(".html", html.replace("<td>부산", '<td rowspan="2">부산').encode())
        self.assertEqual(self.issues(), ["PARTIAL_PARSE"])

    def test_engine_change_and_parser_warning_require_review(self):
        with patch.object(ex.kordoc, "engine_identity", return_value="test-a"), patch.object(
            ex.kordoc, "extract_kordoc", return_value={
                "body": "## Section 1\n\nparagraph", "pageCount": 1, "pageMode": "section",
                "warnings": ["PARTIAL_PARSE"], "engine": "test-a",
            },
        ):
            result = self.render(".hwpx")
            self.assertEqual(result["pageMode"], "section")
            self.assertEqual(self.issues(), ["PARTIAL_PARSE"])
        self.assertIn("STALE_EXTRACTION", self.issues())
