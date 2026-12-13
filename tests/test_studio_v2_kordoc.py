"""Offline adapter contracts, with optional live tests against an installed npm engine."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from studio.core import kordoc


def workbook() -> bytes:
    buf = io.BytesIO()
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006"
    sheet = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", f'<Types xmlns="{package}/content-types">'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
                   'officedocument.spreadsheetml.sheet.main+xml"/></Types>')
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{sheet}" xmlns:r="{office}"><sheets>'
                   '<sheet name="상반기" sheetId="1" r:id="rId1"/><sheet name="하반기" sheetId="2" r:id="rId2"/>'
                   '</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{package}/relationships">'
                   + ''.join(f'<Relationship Id="rId{i}" Type="{office}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                             for i in (1, 2)) + '</Relationships>')
        for i in (1, 2):
            z.writestr(f"xl/worksheets/sheet{i}.xml", f'<worksheet xmlns="{sheet}"><sheetData>'
                       '<row r="1"><c r="A1" t="inlineStr"><is><t>항목</t></is></c>'
                       '<c r="B1" t="inlineStr"><is><t>금액</t></is></c></row>'
                       '<row r="2"><c r="A2" t="inlineStr"><is><t>예산</t></is></c>'
                       f'<c r="B2"><v>{i}0000</v></c></row></sheetData></worksheet>')
    return buf.getvalue()


class KordocAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.snapshot = self.tmp / "예산.hwpx"

    def test_missing_and_disabled_engine_are_actionable(self):
        for path, expected in (("off", "kordoc-disabled"), (str(self.tmp), "kordoc-unavailable")):
            with patch.dict(os.environ, STUDIO_KORDOC_DIR=path):
                self.assertEqual(kordoc.engine_identity(), expected)
                with self.assertRaisesRegex(ValueError, "Node.js"):
                    kordoc.extract_kordoc(self.snapshot, ".hwpx")

    def fake_engine(self, javascript: str) -> None:
        if not shutil.which("node"):
            self.skipTest("requires Node.js")
        (self.tmp / "dist").mkdir(exist_ok=True)
        (self.tmp / "dist/index.js").write_text(javascript, encoding="utf-8")
        (self.tmp / "package.json").write_text(json.dumps({"name": "kordoc", "version": "4.0.9", "type": "module"}))
        self.enterContext(patch.dict(os.environ, STUDIO_KORDOC_DIR=str(self.tmp), OPENAI_API_KEY="must-not-leak"))
        self.snapshot.write_bytes(b"exact snapshot")

    def test_bridge_does_not_assign_unaligned_pages_or_drop_warnings(self):
        self.fake_engine("""
export async function parse(bytes, options) {
  if (process.env.OPENAI_API_KEY || options.ocr !== false || options.hancomFallback !== false ||
      options.formulaOcr !== false || bytes.toString() !== 'exact snapshot') throw Error();
  return {success:true, fileType:'hwpx', markdown:'summary and notes',
      metadata:{pageMode:'section',pageCount:1}, pages:[{pageNumber:1,markdown:'summary'}],
      warnings:[{code:'TRUNCATED_TABLE'}]};
}
""")
        result = kordoc.extract_kordoc(self.snapshot, ".hwpx")
        self.assertEqual(result["pageMode"], "unknown")
        self.assertEqual(result["body"], "summary and notes")
        self.assertCountEqual(result["warnings"], ["TRUNCATED_TABLE", "UNALIGNED_PAGES"])
        self.assertTrue(result["engine"].startswith("kordoc-4.0.9-"))
        with self.assertRaisesRegex(ValueError, "FORMAT_MISMATCH"):
            kordoc.extract_kordoc(self.snapshot, ".pdf")

    def test_merge_coordinates_are_table_relative_and_require_unambiguous_alignment(self):
        self.fake_engine("""
const text = '| 지원금 | |\\n| --- | --- |\\n| 1 | 2 |';
export function parse() { return {success:true, fileType:'hwpx', markdown:text,
    blocks:[{table:{cells:[[{colSpan:2}]]}}]}; }
export function blocksToChunks() { return [{text, table:{merges:[{row:0,col:0,rowSpan:1,colSpan:2}]}}]; }
""")
        result = kordoc.extract_kordoc(self.snapshot, ".hwpx")
        self.assertIn("R1C1–R1C2", result["body"])
        self.assertIn("| 1 | 2 |", result["body"])
        self.assertFalse(result["warnings"])

    def test_worker_timeout_is_bounded(self):
        self.fake_engine("export function parse() { return new Promise(() => setTimeout(() => {}, 90000)); }")
        with patch.object(kordoc, "_TIMEOUT", 0.2), self.assertRaisesRegex(ValueError, "PARSE_TIMEOUT"):
            kordoc.extract_kordoc(self.snapshot, ".hwpx")

    def test_output_limit_fails_before_partial_document_is_returned(self):
        self.fake_engine("export function parse() { return {success:true, fileType:'hwpx', markdown:'A'.repeat(500)}; }")
        with patch.object(kordoc, "_MAX_OUTPUT", 100), self.assertRaisesRegex(ValueError, "OUTPUT_TOO_LARGE"):
            kordoc.extract_kordoc(self.snapshot, ".hwpx")


@unittest.skipUnless(kordoc._engine()[1], "requires optional local kordoc and Node.js")
class LiveKordocTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_hwpml_with_no_page_mode_preserves_text_without_page_claims(self):
        file = self.tmp / "자료.hml"
        file.write_text('<?xml version="1.0" encoding="UTF-8"?><HWPML Version="2.8"><BODY>'
                        '<SECTION Id="0"><P><TEXT><CHAR>예산 보고 2026</CHAR></TEXT></P>'
                        '</SECTION></BODY></HWPML>', encoding="utf-8")
        result = kordoc.extract_kordoc(file, file.suffix)
        self.assertIn("예산 보고 2026", result["body"])
        self.assertNotIn("## Page", result["body"])

    def test_xlsx_sheets_are_not_physical_pages(self):
        file = self.tmp / "계획.xlsx"
        file.write_bytes(workbook())
        result = kordoc.extract_kordoc(file, file.suffix)
        self.assertEqual((result["pageMode"], result["pageCount"], result["warnings"]), ("sheet", 2, []))
        self.assertNotIn("## Page", result["body"])
        for label in ("## Sheet 1", "## Sheet 2", "상반기", "하반기", "| 예산 | 10000 |", "| 예산 | 20000 |"):
            self.assertIn(label, result["body"])

    def test_real_hancom_sections_and_tables(self):
        _, node, entry = kordoc._engine()
        # @rhwp/core is needed only to generate a binary HWP fixture, not to read it.
        generate = """
import {pathToFileURL} from 'node:url';
import {writeFileSync} from 'node:fs';
import {createRequire} from 'node:module';
const {markdownToHwpx,hwpxToHwp} = await import(pathToFileURL(process.argv[1]).href);
const bytes = await markdownToHwpx('# 지원 사업\\n가. 기한\\n\\n| 금액 | 기간 |\\n|---|---|\\n|300|5월|');
writeFileSync('plan.hwpx', Buffer.from(bytes));
try { createRequire(process.argv[1]).resolve('@rhwp/core'); }
catch { process.exit(0); }
writeFileSync('plan.hwp', await hwpxToHwp(bytes));
"""
        subprocess.run([node, "--input-type=module", "-e", generate, str(entry)],
                       cwd=self.tmp, check=True, timeout=20)
        self.assertTrue((self.tmp / "plan.hwpx").is_file())
        for file in self.tmp.glob("plan.*"):
            with self.subTest(format=file.suffix):
                result = kordoc.extract_kordoc(file, file.suffix)
                self.assertEqual((result["pageMode"], result["pageCount"], result["warnings"]), ("section", 1, []))
                self.assertNotIn("## Page", result["body"])
                for label in ("## Section 1", "### 지원 사업", "가. 기한", "| 금액 | 기간 |", "| 300 | 5월 |"):
                    self.assertIn(label, result["body"])
