"""Citation accuracy at document, read-window, heading and UI levels."""
from dataclasses import replace
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from studio.core.extractors import extract_to_markdown
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatState


class CitationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.path = "wiki/report.md"
        self.retrieval = UnifiedRetrieval(self.root)
        self.graph = WikiChatGraph(self.retrieval, CallableLLMClient(lambda _: ""))
        self.text = "# 사업 계획\r\n## Page 1\r\n원래 예산 1억\r\n## Page 2\r\n변경 예산 2억\r\n"
        (self.root / self.path).write_bytes(self.text.encode())

    def verify(self, answer, receipt=None):
        receipt = receipt or self.retrieval.read_document(self.path)
        state = ChatState("run", str(self.root), "wiki", "conv", "예산", draft_answer=answer)
        return self.graph.verify_citations(state, {receipt.path: receipt})

    def test_table_coordinates_need_an_in_window_header_and_exact_value(self):
        text = "# 예산\n| 지역 | 지원금 |\n| --- | --- |\n| 서울 | 100 |\n| 부산 | 200 |\n"
        (self.root / self.path).write_text(text)
        answer = "부산 200만원 [표](wiki/report.md)"
        hit = self.verify(answer).verified_citations[0]
        self.assertEqual(hit["tableCells"][-1], {"row": 3, "column": 2, "header": "지원금", "value": "200"})
        receipt = self.retrieval.read_document(self.path, offset=text.index("| 부산"))
        self.assertFalse(self.verify(answer, receipt).verified_citations[0]["tableCells"])

    def test_two_pages_have_distinct_reproducible_evidence_and_claims(self):
        answer = "첫 금액 1억 [원래](wiki/report.md#page-1).\n확정 2억 [변경](wiki/report.md#page-2)."
        result = self.verify(answer)
        first, second = result.verified_citations
        self.assertEqual([first["anchor"], second["anchor"]], ["page-1", "page-2"])
        self.assertEqual([first["line"], second["line"]], [3, 5])
        self.assertEqual(second["claim"], "확정 2억")
        self.assertNotEqual(first["evidenceId"], second["evidenceId"])
        for receipt in (first, second):
            self.assertTrue(self.retrieval.verify_receipt(receipt)[0])
            evidence = self.text[receipt["offset"]:receipt["offset"] + receipt["length"]]
            self.assertEqual(receipt["excerpt"], evidence)
            self.assertEqual(receipt["excerptSha256"], hashlib.sha256(evidence.encode()).hexdigest())
        self.assertEqual(self.verify(answer).verified_citations, result.verified_citations)

    def test_missing_outside_excerpt_and_ambiguous_are_excluded(self):
        part = self.retrieval.read_document(self.path, limit=self.text.index("## Page 2"))
        result = self.verify("[A](wiki/report.md#page-999) [B](wiki/report.md#page-2)", part)
        self.assertFalse(result.verified_citations)
        self.assertEqual([i["status"] for i in result.invalidated_citations], ["anchor_unresolved", "anchor_not_read"])
        self.assertIn("#page-999", result.warnings[0])
        (self.root / self.path).write_bytes((self.text + "## Page 1\nOther.").encode())
        part = self.retrieval.read_document(self.path, limit=40)
        result = self.verify("[A](wiki/report.md#Page-1)", part)
        self.assertEqual(result.invalidated_citations[0]["status"], "anchor_ambiguous")

    def test_every_direct_quote_on_an_anchor_must_match(self):
        anchor = "[변경](wiki/report.md#page-2)"
        self.assertTrue(self.verify(f'“변경 예산 2억” {anchor}.').verified_citations)
        result = self.verify(f'“변경 예산 2억” 및 “가짜 예산 8억” {anchor}.')
        self.assertFalse(result.verified_citations)
        self.assertEqual([item["reason"] for item in result.invalidated_citations], ["quote_not_found"])

    def test_mismatched_quantity_is_advisory_independent_of_provenance(self):
        result = self.verify("변경 예산 8억 [표](wiki/report.md#page-2)")
        self.assertEqual(result.verified_citations[0]["quantitiesToCheck"], ["8억"])
        self.assertIn("8억", result.warnings[0])
        self.assertEqual(self.verify("금액 1억 [1](wiki/report.md#page-1) 변경 2억 [2](wiki/report.md#page-2)").warnings, [])

    def test_encoded_fragments_do_not_use_frontmatter_or_code_as_headings(self):
        (self.root / self.path).write_text("---\n# Not real\n---\n~~~md\n## Page 4\n~~~\n## 계획 변경\n새 예산\n")
        result = self.verify("[1](wiki/report.md#not-real) [2](wiki/report.md#page-4) "
                             f"[3](wiki/report.md#{quote('계획 변경')})\n`[4](wiki/report.md#page-8)`")
        self.assertEqual(len(result.invalidated_citations), 2)
        self.assertEqual([r["heading"] for r in result.verified_citations], ["계획 변경"])

    def test_receipt_requires_real_character_span_and_excerpt_digest(self):
        receipt = self.retrieval.read_document(self.path)
        self.assertTrue(self.retrieval.verify_receipt(receipt.to_pointer_dict())[0])
        for wrong in (replace(receipt, excerpt="invented"), replace(receipt, excerpt_sha256="wrong"),
                      replace(receipt, offset=1), replace(receipt, length=9999)):
            self.assertFalse(self.retrieval.verify_receipt(wrong)[0])
            self.assertFalse(self.verify("[1](wiki/report.md#page-1)", wrong).verified_citations)
        self.assertFalse(self.retrieval.verify_receipt({"path": self.path, "sha256": receipt.sha256})[0])

    def test_section_mode_never_becomes_physical_page(self):
        (self.root / self.path).write_text(
            "---\noriginal_source: raw/form.hwp\npage_mode: section\n---\n"
            "## Page 1\npage-like text\n## Section 1\nactual section\n")
        result = self.verify("[1](wiki/report.md#page-1) [2](wiki/report.md#section-1)")
        self.assertEqual(len(result.invalidated_citations), 1)
        self.assertEqual([r["heading"] for r in result.verified_citations], ["Section 1"])
        self.assertFalse(result.verified_citations[0]["originalVerified"])

    def test_companion_requires_matching_original_and_complete_extraction(self):
        source = self.root / "raw" / "data.csv"
        source.write_bytes(b"item,amount\nalpha,100\n")
        companion = self.root / "raw/data.csv.extracted.md"
        companion.write_bytes(extract_to_markdown(source, "raw/data.csv")["markdown"].encode())
        receipt = self.retrieval.read_document("raw/data.csv.extracted.md")
        answer = "[Data](raw/data.csv.extracted.md)"
        self.assertTrue(self.verify(answer, receipt).verified_citations[0]["originalVerified"])
        source.write_bytes(b"item,amount\nalpha,200\n")
        failed = self.verify(answer, receipt)
        self.assertFalse(failed.verified_citations)
        self.assertEqual(failed.invalidated_citations[0]["status"], "extraction_unverified")
        companion.write_bytes(b"# Fabricated\nWithout a source.\n")
        self.assertFalse(self.verify(answer, self.retrieval.read_document(receipt.path)).verified_citations)

    def test_verified_page_number_survives_nested_headings(self):
        source = self.root / "raw" / "study.pdf"
        source.write_bytes(b"test document snapshot")
        with patch("studio.core.extractors._pdf_body", return_value={
            "body": "## Page 1\nIntro\n## Page 2\n### Costs\nAmount 100\n",
            "pageMode": "layout", "pageCount": 2, "engine": "test", "warnings": [],
        }):
            md = extract_to_markdown(source, "raw/study.pdf")["markdown"]
        companion = "raw/study.pdf.extracted.md"
        (self.root / companion).write_bytes(md.encode())
        receipt = self.retrieval.read_document(companion)
        result = self.verify(f"[Table]({companion}#costs)", receipt)
        self.assertEqual(result.verified_citations[0]["pageNumber"], 2)
        self.assertTrue(result.verified_citations[0]["originalVerified"])

    def test_identical_read_bodies_have_distinct_labels_and_one_prompt_copy(self):
        (self.root / "wiki/copy.md").write_bytes(self.text.encode())
        excerpts = {path: self.retrieval.read_document(path) for path in (self.path, "wiki/copy.md")}
        prompt = self.graph._build_messages(ChatState("r", str(self.root), "wiki", "c", "예산"), excerpts)[-1].content
        self.assertEqual(prompt.count("원래 예산 1억"), 1)
        for path in excerpts:
            self.assertIn(path, prompt)

    def test_browser_uses_exact_receipt_for_pages_and_copy(self):
        result = subprocess.run(["node", "--input-type=module"], input=NODE_CHECK, text=True,
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


NODE_CHECK = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import * as markdown from "./studio/web/markdown.js";
class El extends EventTarget {
  constructor(tag) { super(); this.tag = tag; this.children = []; this.dataset = {}; this.className = ""; }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute() {}
  get textContent() { return this.children.map(n=>n.textContent ?? n).join(""); }
  set textContent(s) { this.children = [s]; }
  add(tag) { const e = new El(tag); this.append(e); return e; }
  createTHead() { return this.add("thead"); }
  createTBody() { return this.add("tbody"); }
  insertRow() { return this.add("tr"); }
  querySelectorAll(sel) {
    return this.children.filter(e=>e instanceof El).flatMap(e=>[
      ...(e.className.split(" ").includes(sel.slice(1)) || e.tag === sel ? [e] : []), ...e.querySelectorAll(sel)]);
  }
}
globalThis.document = {getElementById: id=>new El(id),createElement: t=>new El(t), createDocumentFragment: ()=>new El("fragment")};
const code = fs.readFileSync("studio/web/app.js","utf8").split("/* ---------- Event Listeners")[0].replace(/^import .*;$/gm,"");
const opened = [];
const app = Function("markdown","createKnowledgeLoom","createPipelineDeck","matchMedia","opened",code +
  "\nopenDocument = (...args)=>opened.push(args); return {answerMarkdown, formatAnswerForCopy};")(
  markdown,()=>({}),()=>({}),()=>({}),opened);
const path = "wiki/report.md";
const receipts = [1,2].map(n=>({path,anchor:"page-"+n,heading:"Page "+n,sha256:"abc",excerpt:"text"+n,line:2*n,offset:n*100}));
const links = app.answerMarkdown("[A](wiki/report.md#page-1) [B](wiki/report.md#page-2) [X](wiki/report.md#page-999) [2]",receipts);
const buttons = links.querySelectorAll("button");
assert.deepEqual(buttons.map(b=>b.textContent),["A[1]","B[2]","X","[2]"]);
for (const button of buttons) button.dispatchEvent(new Event("click"));
assert.equal(opened[0][5],receipts[0]); assert.equal(opened[1][5],receipts[1]);
assert.deepEqual(opened[2],[path,"page-999"]); assert.equal(opened[3][5],receipts[1]);
assert.ok(app.formatAnswerForCopy("[A](wiki/report.md#page-1)",receipts).includes("wiki/report.md#page-2"));
const table = markdown.renderMarkdownDom("# Title\n| Name | Value |\n|---|---|\n| A | 42 |");
assert.deepEqual(table.querySelectorAll("tr").map(r=>r.dataset.sourceLine),["2","4"]);
"""
