"""Model-free evidence checks and their live Studio chat contract."""
from pathlib import Path
import tempfile
import unittest

from studio.core.evidence_check import assess_evidence
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import ReadReceipt, UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph


def evidence(text, path="wiki/record.md"):
    return {path: ReadReceipt(path, "Title", "hash", 0, len(text), len(text), text, "digest")}


class EvidenceCheckTests(unittest.TestCase):
    def test_missing_or_blank_excerpts_cannot_be_replaced_by_history(self):
        history = [{"role": "assistant", "receipts": [{"path": "wiki/record.md", "excerpt": "Alpha"}]}]
        for items in ({}, evidence("  \n"), {"other": evidence("Alpha")["wiki/record.md"]}):
            check = assess_evidence("Alpha", items, history=history, intent="overview")
            self.assertEqual((check["status"], check["reason"]), ("insufficient", "no_excerpts"))

    def test_identifier_requires_whole_code_in_each_requested_case(self):
        for decoy in ("AB-123", "XAB-12", "AB12.5", "AB-12-04", "AB-12명", "AB-012"):
            with self.subTest(decoy=decoy):
                check = assess_evidence("AB-12와 CD-34 비교", evidence(f"{decoy} CD34", "wiki/AB-12.md"))
                self.assertEqual((check["status"], check["reason"]), ("insufficient", "missing_identifier"))
                self.assertEqual(check["missingIdentifiers"], ["ab-12"])
        for term in ("AB-12", "ab12", "AB_12", "AB 12"):
            self.assertEqual(assess_evidence(term, evidence("ab_12에서도"))["status"], "supported")
        items = {**evidence("AB-12"), **evidence("CD 34", "wiki/other.md")}
        self.assertEqual(assess_evidence("AB-12와 CD-34 비교", items)["status"], "supported")

    def test_generic_instructions_and_substrings_are_not_topic_matches(self):
        items = evidence("The overview of cart documents and sources.")
        self.assertEqual(assess_evidence("What is the art?", items)["reason"], "no_overlap")
        self.assertEqual(assess_evidence("overview", items, intent="overview")["reason"], "overview")
        self.assertEqual(assess_evidence("자료 전체 요약해주세요", items, intent="overview")["reason"], "overview")
        self.assertEqual(assess_evidence("lunar overview", items, intent="overview")["status"], "insufficient")
        self.assertEqual(assess_evidence("Record.md summary", items, intent="overview")["status"], "uncertain")

    def test_cli_options_and_versions_are_exact(self):
        docs = evidence("Release 2.3.40 added --dry-run. Use --help for details.")
        for query in ("Release v2.3.4", "Release --dry", "Release --help-extra"):
            self.assertEqual(assess_evidence(query, docs)["reason"], "missing_identifier")
        self.assertFalse(assess_evidence("Release v2.3.40 --dry-run", docs)["missingIdentifiers"])

    def test_natural_terms_preserve_particles_and_partial_or_cross_language_context(self):
        items = evidence("Alpha는 회의에서 예산을 정했다.")
        self.assertEqual(assess_evidence("Alpha 회의 예산은?", items)["status"], "supported")
        result = assess_evidence("회의 예산과 일정", items)
        self.assertEqual((result["status"], result["reason"]), ("uncertain", "partial_overlap"))
        self.assertEqual((result["termCount"], result["matchedTermCount"]), (3, 2))
        for query in ("결론", "project 결론"):
            check = assess_evidence(query, evidence("Final decision"))
            self.assertEqual((check["status"], check["reason"]), ("uncertain", "cross_language"))

    def test_compound_codes_and_commit_prefixes_are_not_interchangeable(self):
        docs = evidence("Commit abcd1234ff implemented EXP-302-2-FINAL.")
        for query in ("커밋 abcd123의 결과", "EXP-302-2-FINAL은?"):
            self.assertFalse(assess_evidence(query, docs)["missingIdentifiers"])
        for query in ("커밋 abcd124의 결과", "EXP-302-2-FINAL-V2는?", "EXP-302-2"):
            self.assertEqual(assess_evidence(query, docs)["reason"], "missing_identifier")

    def test_follow_up_requires_reopening_and_does_not_override_an_explicit_code(self):
        items = evidence("새로 읽은 내용")
        history = [{"role": "assistant", "receipts": [{"path": "wiki/record.md", "excerpt": "AB12"}]}]
        self.assertEqual(assess_evidence("그건?", items, history=history)["reason"], "follow_up")
        self.assertEqual(assess_evidence("그러면 AB-12는?", items, history=history)["status"], "insufficient")
        self.assertEqual(assess_evidence("별자리", items, history=history)["status"], "insufficient")
        other = evidence("다른 문서", "wiki/other.md")
        self.assertEqual(assess_evidence("그건?", other, history=history)["status"], "insufficient")


class EvidenceChatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.path = "wiki/record.md"
        (self.root / self.path).write_text("# Schedule\nAB-123 ships in March.\n", encoding="utf-8")
        self.calls = []
        self.answer = "See [Schedule](wiki/record.md)."
        self.retrieval = UnifiedRetrieval(self.root, semantic_search_fn=lambda *_: [
            {"path": self.path, "semantic_score": 0.999},
        ])
        self.graph = WikiChatGraph(self.retrieval, CallableLLMClient(self.reply))

    def reply(self, request):
        self.calls.append(request)
        return self.answer

    def ask(self, query):
        pairs = list(self.graph.run_stream(query=query, conversation_id="example"))
        state = pairs[-1][1]
        self.assertEqual(state.status, "completed", state.warnings)
        self.assertEqual(state.draft_answer, "".join(e.data["text"] for e, _ in pairs if e.event_type == "token"))
        citations = next(e.data for e, _ in pairs if e.event_type == "citations")
        self.assertEqual(citations["warnings"], state.warnings)
        return state, state.to_record()["retrieval_usage"]["evidenceCheck"]

    def test_decoy_abstains_without_calling_model_and_matches_offline_decision(self):
        for query in ("AB-12 schedule", "volcanic eruption"):
            state, check = self.ask(query)
            self.assertFalse(self.calls)
            self.assertEqual(check["citationStatus"], "abstained")
            self.assertEqual(check["status"], "insufficient")
            self.assertTrue(state.read_receipts)
            self.assertFalse(state.verified_citations)
            self.assertTrue(any("근거 부족" in line for line in state.warnings))
            receipt = self.retrieval.read_document(self.path)
            offline = assess_evidence(query, {self.path: receipt})
            self.assertEqual(check, {**offline, "citationStatus": "abstained"})
            self.assertNotIn("March", str(state.to_record()))

    def test_weak_evidence_is_visible_and_prompt_requires_explicit_limitations(self):
        state, check = self.ask("schedule budget")
        self.assertEqual((check["status"], check["citationStatus"]), ("uncertain", "verified"))
        self.assertTrue(any("불확실" in line for line in state.warnings))
        prompt = self.calls[0].messages[0].content
        self.assertIn("Start with the limitations", prompt)
        self.assertIn("Do not guess", prompt)

    def test_uncited_invalid_and_mixed_answers_have_distinct_status_and_warnings(self):
        for answer, expected in (("March.", "uncited"), ("[Gone](wiki/gone.md)", "invalid"),
                                 ("[OK](wiki/record.md) [Gone](wiki/gone.md)", "partial")):
            with self.subTest(expected=expected):
                self.answer = answer
                state, check = self.ask("AB-123")
                self.assertEqual((check["status"], check["citationStatus"]), ("supported", expected))
                self.assertTrue(any("인용" in line for line in state.warnings))
                self.assertEqual(bool(state.verified_citations), expected == "partial")
