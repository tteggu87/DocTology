"""Offline OCR contracts and real, generated image/PDF smoke tests."""
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from studio.core import local_ocr
from studio.core.extractors import extract_to_markdown


class LocalOcrTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"STUDIO_OCR": "1", "STUDIO_OCR_LANG": "eng"}))

    def test_default_never_spawns_ocr_workers(self):
        os.environ.pop("STUDIO_OCR")
        with patch("subprocess.run") as run:
            self.assertEqual(local_ocr.ocr_identity(), "off")
            self.assertEqual(local_ocr.ocr_image(self.root / "scan.png"), ("", ["NEEDS_OCR"]))
            pages = ["existing", "", "last"]
            self.assertEqual(local_ocr.ocr_pdf_pages(self.root / "book.pdf", pages), (pages, ["NEEDS_OCR"]))
            run.assert_not_called()

    def test_missing_language_pack_is_not_silently_ignored(self):
        os.environ["STUDIO_OCR_LANG"] = "kor+eng"
        (self.root / "eng.traineddata").write_bytes(b"test")
        with patch.object(shutil, "which", return_value="tesseract"), patch.object(
            local_ocr, "_data_dir", return_value=self.root
        ):
            self.assertEqual(local_ocr.ocr_identity(), "unavailable")
            pack = self.root / "kor.traineddata"
            pack.write_bytes(b"sample")
            first = local_ocr.ocr_identity()
            self.assertTrue(first.startswith("local-v1-"))
            pack.write_bytes(b"new version")
            self.assertNotEqual(local_ocr.ocr_identity(), first)
            os.environ["STUDIO_OCR_LANG"] = "../eng"
            self.assertEqual(local_ocr.ocr_identity(), "unavailable")

    def test_empty_low_confidence_and_overflow_are_actionable(self):
        def fake_tsv(_cmd, out, *_args, **_kwargs):
            out.write(b"heading\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t14.00\ttest\n")
            out.seek(0)

        with patch.object(local_ocr, "_settings", return_value=("tesseract", "eng", [])), \
                patch.object(local_ocr, "_run") as run:
            self.assertEqual(local_ocr._recognize(None, 0), ("", ["OCR_FAILED"]))
            run.side_effect = fake_tsv
            self.assertEqual(local_ocr._recognize(None, 0), ("test", ["OCR_LOW_CONF"]))
            with patch.object(local_ocr, "_MAX_TSV_BYTES", 2):
                self.assertEqual(local_ocr._recognize(None, 0), ("", ["OCR_LIMIT"]))

    def test_partial_scan_render_limits_and_failure_keep_page_order(self):
        path = self.root / "test.pdf"
        original = ["page one", " ", "page three", ""]
        with patch.object(shutil, "which", return_value="pdftoppm"), patch.object(
            local_ocr, "_run"
        ) as render, patch.object(local_ocr, "_recognize", return_value=("second", [])):
            with patch.object(local_ocr, "_MAX_PAGES", 1):
                pages, warnings = local_ocr.ocr_pdf_pages(path, original)
                self.assertEqual(pages, ["page one", "second", "page three", ""])
                self.assertEqual(warnings, ["OCR_LIMIT"])
                self.assertEqual(render.call_args.args[0][1:5], ["-f", "2", "-l", "2"])
                self.assertEqual(render.call_count, 1)
            render.side_effect = subprocess.TimeoutExpired("pdftoppm", 12)
            self.assertEqual(local_ocr.ocr_pdf_pages(path, original), (original, ["OCR_FAILED"]))
        self.assertEqual(original[1], " ")

    def test_expired_deadline_and_worker_environment(self):
        with patch("subprocess.run") as run, patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-pass"}):
            with self.assertRaises(subprocess.TimeoutExpired):
                local_ocr._run(["pdftoppm"], io.BytesIO(), time.monotonic() - 1)
            run.assert_not_called()
            local_ocr._run(["pdftoppm"], io.BytesIO(), time.monotonic() + 80)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 12)
            self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])

    def _real_fixture(self, text, languages, font_paths):
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            self.skipTest("image fixture generation needs Pillow")
        if not shutil.which("tesseract") or not shutil.which("pdftoppm"):
            self.skipTest("needs Tesseract and Poppler")
        os.environ["STUDIO_OCR_LANG"] = languages
        if local_ocr.ocr_identity() == "unavailable":
            self.skipTest(f"missing local Tesseract languages: {languages}")
        font = next((p for p in font_paths if Path(p).is_file()), None)
        if not font:
            self.skipTest("no compatible local font")
        Image.init()  # Register JPEG encoding used internally by the PDF writer.
        image = Image.new("RGB", (1600, 380), "white")
        ImageDraw.Draw(image).text((60, 85), text, fill="black", font=ImageFont.truetype(font, 80))
        image.save(self.root / "sample.png")
        image.save(self.root / "sample.pdf", resolution=160)
        for filename in ("sample.png", "sample.pdf"):
            result = extract_to_markdown(self.root / filename, "raw/" + filename)
            self.assertIn(text.replace(" ", ""), result["markdown"].replace(" ", ""))
            self.assertIn("OCR_APPLIED", result["extractionWarnings"])
            self.assertNotIn("OCR_FAILED", result["extractionWarnings"])
            self.assertNotIn("NEEDS_OCR", result["extractionWarnings"])
        self.assertEqual(result["pageMode"], "layout")
        self.assertIn("## Page 1", result["markdown"])

    def test_real_raster_and_image_only_pdf(self):
        self._real_fixture("STUDIO REVIEW 2026", "eng", (
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ))

    def test_real_korean_raster_and_image_only_pdf(self):
        self._real_fixture("서울시 사업 계획 2026", "kor+eng", (
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "C:/Windows/Fonts/malgun.ttf",
        ))


if __name__ == "__main__":
    unittest.main()
