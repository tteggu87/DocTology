"""Regression tests for bounded Korean and document-code candidate matching."""
import unittest

from studio.core.query_terms import (
    expanded_terms,
    identifier_matches,
    identifier_span,
    particle_base,
)


class QueryTermsTests(unittest.TestCase):
    def test_longest_particle_is_removed_once(self) -> None:
        for term, base in (
            ("예산으로부터", "예산"),
            ("알파엔진과의", "알파엔진"),
            ("베타에서는", "베타"),
            ("회의를", "회의"),
            ("서울로", "서울"),
            ("API에는", "API"),
            ("CFP-910에서", "CFP-910"),
        ):
            with self.subTest(term=term):
                self.assertEqual(particle_base(term), base)

    def test_short_or_ambiguous_stems_are_left_alone(self) -> None:
        for term in ("", "는", "사과", "회의", "신뢰도", "데이터가공", "문서이", "X는",
                     "2026년에는", "2026-01-02는", "12월에", "123은"):
            with self.subTest(term=term):
                self.assertEqual(particle_base(term), term)

    def test_expansion_preserves_originals_before_unique_variants(self) -> None:
        terms = ["알파는", "DOC-12에서", "DOC12", "알파는"]
        self.assertEqual(expanded_terms(terms), [
            "알파는", "DOC-12에서", "DOC12", "알파", "DOC-12", "DOC_12",
        ])
        many = [f"DOC-{i}는" for i in range(10, 30)]
        expanded = expanded_terms(many)
        self.assertEqual(expanded[:len(many)], many)
        self.assertEqual(len(expanded), 36)
        self.assertEqual(expanded_terms([]), [])

    def test_codes_match_across_case_separators_and_particles(self) -> None:
        for term in ("DOC-12", "doc_12는", "Doc12에서", "DOC 12"):
            for text in ("[doc12]", "wiki/DOC-12.md", "Doc_12는", "DOC 12에서도.", "DOC12와의 비교"):
                with self.subTest(term=term, text=text):
                    self.assertIs(identifier_matches(term, text), True)

    def test_reject_partial_composite_and_version_matches(self) -> None:
        for text in ("DOC-123", "adoc12", "DOC-012", "DOC12A", "DOC-12-03",
                     "DOC12_3", "DOC12.4", "DOC-12는지", "문서DOC-12", "DOC-12명"):
            with self.subTest(text=text):
                self.assertIs(identifier_matches("doc12", text), False)
        text = "DOC-123보다 DOC_12는"
        start, end = identifier_span("doc-12", text)
        self.assertEqual(text[start:end], "DOC_12")
        self.assertIsNone(identifier_span("doc-13", text))

    def test_date_and_non_code_queries_keep_ordinary_lookup(self) -> None:
        for term in ("2026-01-01", "2026", "in-2026", "May_2026", "since2024",
                     "문서", "doc", "a1", "v12", "Q4", "API-1", "foo.py", "1.23"):
            with self.subTest(term=term):
                self.assertIsNone(identifier_matches(term, term))
                self.assertEqual(expanded_terms([term]), [term])
        self.assertIs(identifier_matches("RFC-2026", "RFC2026"), True)
