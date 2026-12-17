"""Model-free evidence checks and their live Studio chat contract."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from studio.core.evidence_check import assess_evidence
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import ReadReceipt, UnifiedRetrieval
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatState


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

    def test_local_concepts_can_cover_a_natural_question(self):
        items = evidence("The dashboard shows each server configuration change.")
        query = "서버 설정 변경이 대시보드에 어떻게 반영되는지 쉽게 알려줘"
        result = assess_evidence(query, items)
        self.assertEqual((result["status"], result["reason"]), ("supported", "local_overlap"))
        self.assertLess(result["matchedTermCount"], result["termCount"])
        for prompt in ("서버 설정 변경 방법은?", "How does the dashboard server configuration work?"):
            with self.subTest(prompt=prompt):
                self.assertEqual(assess_evidence(prompt, items)["status"], "supported")

    def test_words_in_different_spans_and_repeated_synonyms_do_not_combine(self):
        query = "서버 설정 변경이 대시보드에 어떻게 반영되는지 쉽게 알려줘"
        for items in (
            {**evidence("Server configuration."), **evidence("Dashboard change.", "wiki/other.md")},
            evidence("Server configuration." + " filler" * 200 + " Dashboard change."),
            evidence("Settings config configuration. Server server."),
        ):
            self.assertEqual(assess_evidence(query, items)["status"], "uncertain")
        for label, body, other in (("AB-31", "AB-31", "AB-32"), ("3.13", "Widget 3.13", "Widget 3.12")):
            items = {**evidence(body), **evidence(other + " server configuration", "wiki/other.md")}
            self.assertEqual(assess_evidence(label + " server configuration", items)["status"], "uncertain")

    def test_detailed_requests_need_more_than_related_terms(self):
        items = evidence("서버 설정 변경은 대시보드에 표시됩니다. 이전 기록은 총 12건입니다.")
        for query in (
            "서버 설정 변경 기록을 항목별로 나열해 줘.",
            "서버 설정 변경 기록의 가격은 얼마야?",
            "서버 설정 변경에 따른 평균 지연 시간은 얼마야?",
            "서버 설정 변경 기록에서 승인자는?",
            "서버 설정 변경 기록이 대시보드에 표시되지 않나요?",
        ):
            with self.subTest(query=query):
                self.assertEqual(assess_evidence(query, items)["status"], "uncertain")
        for query, text in (
            ("Is cache refresh disabled?", "Cache refresh is enabled."),
            ("cache refresh status", "Cache refresh status is unknown."),
            ("What is the server port number?", "The server reported 32 requests."),
        ):
            self.assertEqual(assess_evidence(query, evidence(text))["status"], "uncertain")

    def test_requested_numbers_and_units_are_not_inferred_from_dates_or_counts(self):
        query = "서버 설정 변경이 대시보드에 반영되기까지 몇 초 걸렸어?"
        for suffix in ("Updated 2026-01-07.", "12 calls.", "12 ms."):
            items = evidence("Dashboard server settings changed. " + suffix)
            self.assertEqual(assess_evidence(query, items)["reason"], "missing_quantity")
        items = evidence("Dashboard server settings changed in 12 seconds.")
        self.assertEqual(assess_evidence(query, items)["status"], "supported")
        self.assertEqual(assess_evidence("서버 설정 변경이 13초 걸렸어?", items)["status"], "uncertain")
        self.assertEqual(assess_evidence("server 1.2 seconds", items)["status"], "uncertain")
        self.assertEqual(assess_evidence("Python 3.13", evidence("Python 3.130"))["reason"], "missing_identifier")

    def test_quantity_cannot_cross_a_version_row_or_ignore_a_disclaimer(self):
        query = "How many seconds for server v3.12?"
        docs = evidence("server v3.12 | pending\nserver v3.13 | 7 seconds")
        self.assertEqual(assess_evidence(query, docs)["status"], "uncertain")
        docs = evidence("server v3.12 | 4 seconds\nserver v3.13 | 7 seconds")
        self.assertEqual(assess_evidence(query, docs)["status"], "supported")
        docs = evidence("Server | 4 seconds. Local storage only, not a speed\nclaim for network drives.")
        result = assess_evidence("How many seconds for server network drives?", docs)
        self.assertEqual(result["reason"], "qualified_request")

    def test_partial_project_context_allows_a_cautious_answer(self):
        docs = evidence("Open the project folder in a new window.")
        query = "폴더 열기 도중 다른 프로젝트로 옮기면 이전 화면이 남는 이유가 뭔가요?"
        self.assertEqual(assess_evidence(query, docs)["status"], "uncertain")

    def test_polite_endings_and_bilingual_roles_are_not_missing_evidence(self):
        for query, body in (
            ("서버 설정은 뭔가요?", "Server settings are in the installer."),
            ("서버 설정과 롤백은 무엇인가요?", "Server configuration rollback is supported."),
            ("세션 메타데이터의 필드는 뭐예요?", "Session metadata includes a field for the owner."),
            ("Python 3.13 설치는 어떻게 하나요?", "Python installation uses 3.13."),
        ):
            with self.subTest(query=query):
                self.assertEqual(assess_evidence(query, evidence(body))["status"], "supported")

    def test_polite_requests_still_require_the_named_field_and_identifier(self):
        cases = (
            ("서버 설정과 롤백은 무엇인가요?", "Server configuration changes are logged."),
            ("세션 메타데이터의 필드는 뭐예요?", "Session metadata is compressed."),
            ("서버 재시도 옵션과 기본값은 뭐예요?", "Server retries default to 15 seconds."),
            ("Python 3.13 설치는 어떻게 하나요?", "Python 3.13 introduced new features."),
            ("Python 3.13 설치는 어떻게 하나요?", "Python installation uses 3.12."),
        )
        for query, body in cases:
            with self.subTest(query=query):
                self.assertNotEqual(assess_evidence(query, evidence(body))["status"], "supported")

    def test_alternative_actions_and_disagreeing_conditions_remain_advisory(self):
        for query, response in (
            ("서버 설정을 위해 별도 도구를 추가해야 하나요?", "서버 설정을 위해 별도 도구를 추가했습니다."),
            ("서버 설정과 계정 설정이 다르면 어느 설정이 적용되나요?", "서버 설정과 계정 설정이 다르면 확인합니다."),
        ):
            with self.subTest(query=query):
                self.assertEqual(assess_evidence(query, evidence(response))["reason"], "qualified_request")

    def test_concrete_fields_and_actions_must_be_supported_in_the_same_passage(self):
        subject = "Server configuration change history. "
        for query, unrelated, related in (
            ("서버 설정 변경 기록의 메타데이터는 어느 필드에 들어가나요?", "Field notes.", "Metadata field."),
            ("서버 설정 변경을 적용한 뒤 응답이 롤백됐다고 판단해도 되나요?",
             "Response sent.", "Response after rollback."),
            ("서버 설정 변경 기록에서 첫 단계는 어떻게 확인하나요?",
             "First request. Last stage.", "First stage."),
            ("이전 서버 설정 변경 기록을 어디서 확인하나요?",
             "Previous query.", "Previous server."),
            ("서버 설정 변경 기록은 어느 필드에 저장하나요?",
             "Field change_metadata. Rejected.", "Field change_metadata."),
        ):
            with self.subTest(query=query):
                separate = {**evidence(subject + unrelated), **evidence(related, "wiki/other.md")}
                self.assertEqual(assess_evidence(query, separate)["status"], "uncertain")
                self.assertEqual(assess_evidence(query, evidence(subject + related))["status"], "supported")

    def test_date_is_one_condition_and_capability_does_not_require_a_count(self):
        query = "서버 설정 변경 기록의 12월 10일 요청은 몇 건인가요?"
        unrelated = evidence("서버 설정 변경 기록 요청 12건, 10일 처리 완료, 4건 누락.")
        related = evidence("서버 설정 변경 기록 12월 10일 요청 4건 처리 완료.")
        self.assertEqual(assess_evidence(query, unrelated)["status"], "uncertain")
        self.assertEqual(assess_evidence(query, related)["status"], "supported")
        capability = "서버 설정 변경을 대시보드에서 확인할 수 있나요?"
        self.assertEqual(assess_evidence(capability, evidence("Dashboard server settings changed."))["status"],
                         "supported")

    def test_partial_evidence_for_separate_phases_remains_advisory(self):
        docs = evidence("서버 설정 변경 기록은 대시보드에 표시한다.")
        for query in ("서버 설정 변경 기록은 처음에 어떻게 표시했어? 후속 변경은 어디에 표시해?",
                      "서버 설정 변경 기록만으로 대시보드 설정을 확인할 수 있나요?"):
            self.assertEqual(assess_evidence(query, docs)["reason"], "qualified_request")

    def test_unassessed_or_comparative_results_do_not_clear_the_gate(self):
        query = "서버 설정 변경 기록은 어느 필드에 저장하나요?"
        docs = evidence("Server configuration change history. Field change_metadata. Status=not_assessed.")
        self.assertEqual(assess_evidence(query, docs)["status"], "uncertain")
        result = assess_evidence("서버 설정 변경이 더 느려진 실험은 몇 건인가요?",
                                 evidence("서버 설정 변경 실험은 10건입니다."))
        self.assertEqual(result["reason"], "qualified_request")

    def test_order_must_bind_the_requested_object_not_the_next_clause(self):
        query = "서버 설정 변경 기록에서 체크포인트를 남기기 전에 뭘 확인해?"
        prefix = "Server configuration change history. "
        for body, status in (
            ("Before restarting, verify the checkpoint.", "uncertain"),
            ("Before saving a checkpoint, verify settings.", "supported"),
            ("체크포인트를 남기기 전에 설정을 확인합니다.", "supported"),
        ):
            with self.subTest(body=body):
                self.assertEqual(assess_evidence(query, evidence(prefix + body))["status"], status)

    def test_totals_are_not_individual_measurements(self):
        docs = evidence("서버 설정 변경 시간은 총 42초입니다.")
        for query in ("서버 설정 변경 시간은 각각 몇 초야?", "서버 설정 변경을 시간순으로 정리해 줘"):
            self.assertEqual(assess_evidence(query, docs)["reason"], "qualified_request")

    def test_incidental_korean_words_are_not_a_topic(self):
        query = "단풍나무 가지를 잘라낼 때는 어떤 순서로 작업해야 하나요?"
        items = evidence("문서 순서로 검색합니다. 인덱스 갱신 작업을 할 때는 미리 점검해야 합니다.")
        self.assertEqual(assess_evidence(query, items)["status"], "insufficient")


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
        self.assertIn("Lead with confirmed facts. Clearly separate limitations and unverified gaps.", prompt)
        self.assertIn("Do not guess", prompt)

    def test_live_warnings_follow_local_coverage_and_preserve_the_prompt(self):
        (self.root / self.path).write_text("# Settings\nDashboard server settings changed.\n")
        state, check = self.ask("서버 설정 변경이 대시보드에 어떻게 반영되는지 쉽게 알려줘")
        self.assertEqual((check["status"], check["citationStatus"]), ("supported", "verified"))
        self.assertFalse(state.warnings)
        self.assertIn("Do not guess", self.calls[-1].messages[0].content)
        state, check = self.ask("서버 설정 변경이 대시보드에 반영되기까지 몇 초 걸렸어?")
        self.assertEqual((check["status"], check["reason"]), ("uncertain", "missing_quantity"))
        self.assertTrue(any("수치" in s for s in state.warnings))
        self.assertIn("Lead with confirmed facts", self.calls[-1].messages[0].content)

    def test_answer_prompt_layouts_reuse_intent_and_keep_citations(self):
        skills = Mock()
        graph = WikiChatGraph(self.retrieval, CallableLLMClient(self.reply), skills=skills)
        excerpts = evidence("AB-123 ships in March.")
        cases = (
            ("AB-123 출시는 언제?", "lookup", None, None, "direct answer"),
            ("2026-12-17 AB-123 발송 시각은?", "lookup", None, None, "direct answer"),
            ("AB-123 vs CD-34 비교", "lookup", None, None, "Markdown comparison table"),
            ("출시 이력", "lookup", None, None, "newest-first timeline"),
            ("출시 현황", "lookup", None, {"after": "2026-12-01"}, "newest-first timeline"),
            ("프로젝트 개요", "overview", None, None, "identify unverified items"),
            ("종합 브리핑", "lookup", "briefing", None, "### headings for 현황"),
            ("모든 메일을 요약해줘", "overview", "aggregate", None, "Lead with a > summary"),
        )
        for query, intent, mode, directives, expected in cases:
            with self.subTest(query=query):
                state = ChatState("r", str(self.root), "wiki", "c", query, intent=intent)
                if mode:
                    state.retrieval_usage["mapReduce"] = {"mode": mode}
                    messages = graph._bulk_messages(state, excerpts, {}, directives=directives)
                else:
                    messages = graph._build_messages(state, excerpts, directives=directives)
                prompt = messages[0].content
                self.assertEqual(prompt.count("Suggested layout:"), 1)
                self.assertIn(expected, prompt)
                self.assertIn("knowledgeable colleague", prompt)
                self.assertIn("exact source ID, e.g. [S1]", prompt)
                self.assertIn("supports all of them", prompt)
        self.assertEqual(skills.mock_calls, [])
        self.assertEqual(self.calls, [])

    def test_uncited_invalid_and_mixed_answers_have_distinct_status_and_warnings(self):
        for answer, expected in (("March.", "uncited"), ("[Gone](wiki/gone.md)", "invalid"),
                                 ("[OK](wiki/record.md) [Gone](wiki/gone.md)", "partial")):
            with self.subTest(expected=expected):
                self.answer = answer
                state, check = self.ask("AB-123")
                self.assertEqual((check["status"], check["citationStatus"]), ("supported", expected))
                self.assertTrue(any("인용" in line for line in state.warnings))
                self.assertEqual(bool(state.verified_citations), expected == "partial")
