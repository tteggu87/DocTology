"""Conservative, model-free triage of the excerpts available to a Studio turn.

A supported result means lexical coverage only. It cannot establish that a
particular answer is true. Candidate scores, saved excerpts and filenames
are never substituted for the text opened this turn.
"""
from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING

from studio.core.query_terms import identifier_matches, particle_base
from studio.core.technical_terms import concepts

if TYPE_CHECKING:
    from studio.core.retrieval import ReadReceipt


# Preserve a spaced acronym + number as one code, but not e.g. "budget 2026".
_TOKEN = re.compile(r"\b[A-Z]{2,32} [0-9]{2,20}[가-힣]*\b|\w+(?:-\w+)*")
_LITERAL = re.compile(
    r"(?<![a-z0-9_-])(?:--[a-z][a-z0-9_-]{2,63}|v?\d{1,4}\.\d{1,4}\.\d{1,4}(?:\.\d{1,4})?)"
    r"(?![a-z0-9_-]|\.\d)", re.ASCII,
)
_COMPOUND = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9]{1,30}(?:[-_][a-z0-9]{1,48}){2,10}(?![a-z0-9_-])")
_HEX = re.compile(r"(?<![a-z0-9])[a-f0-9]{7,64}(?![a-z0-9])")
_HASH_CONTEXT = re.compile(r"커밋|지문|해시|commit|hash|sha-?256|fingerprint")
_GENERIC = frozenset(
    "a an the of in on to at from for as by is are was were does do did has have what why how "
    "when where who which can you tell me about and or please explain show give find compare vs "
    "versus overview summary summarize structure wiki documents document source sources all files "
    "위키 문서 자료 파일 전체 요약 요약해줘 요약해주세요 개요 구조 목록 내용 원문 출처 근거 비교 각각 차이 설명 설명해줘 "
    "어떻게 무엇 무엇인가 무슨 어떤 언제 어디 왜 뭐야 알려줘 알려주세요 찾아줘 해줘 대한 대해 "
    "한 할 수 때 몇 또 좀 다 된 되는 중 등 이 그 저 있는 있어 있나 인가 가능해 했어 어떤지".split()
)
_FOLLOW_UP = re.compile(
    r"^(?:그(?:건|것|럼|러면|래서|\s)|이어서|계속|다음|더\s|왜\b|"
    r"(?:then|that|this|it|continue|next|why|more|and|what about)\b)"
)


def _terms(query: str) -> tuple[list[str], list[str]]:
    words: dict[str, None] = {}
    codes: dict[str, None] = {}
    for token in _TOKEN.findall(unicodedata.normalize("NFKC", query)):
        term = particle_base(token.casefold())
        if identifier_matches(term, "") is not None:
            codes.setdefault(term, None)
        elif token.casefold() not in _GENERIC and term not in _GENERIC and len(words) < 36:
            words.setdefault(term, None)
    return list(words), list(codes)


def _different_scripts(words: list[str], text: str) -> bool:
    """Part of a mixed-language question may require translation."""
    def scripts(value: str) -> set[str]:
        return {unicodedata.name(c, "").split(" ")[0] for c in set(value) if c.isalpha()}

    query_scripts = scripts("".join(words))
    document_scripts = scripts(text)
    return bool(document_scripts and query_scripts - document_scripts)


def assess_evidence(
    query: str, excerpts: dict[str, ReadReceipt], *, history: list[dict] | None = None,
    intent: str = "lookup",
) -> dict:
    """Return the same compact decision for offline evaluation and live chat."""
    words, codes = _terms(query)
    passages = {
        path: unicodedata.normalize("NFKC", receipt.excerpt).casefold()
        for path, receipt in excerpts.items()
        if receipt.path == path and receipt.excerpt.strip()
    }
    text = "\n".join(passages.values())
    norm = unicodedata.normalize("NFKC", query).casefold()
    hashes = ({h for h in _HEX.findall(norm) if any(c.isalpha() for c in h)}
              if _HASH_CONTEXT.search(norm) else set())
    codes = [code for code in codes if code not in hashes]
    missing = [code for code in codes if not identifier_matches(code, text)]
    # Do not accept --dry-run for --dry or version 2.3.40 for 2.3.4.
    requested = {s.removeprefix("v") for s in _LITERAL.findall(norm)}
    if requested:
        actual = {s.removeprefix("v") for s in _LITERAL.findall(text)}
        missing.extend(sorted(requested - actual))
    identifiers = {s for s in _COMPOUND.findall(norm) if any(c.isdigit() for c in s)}
    if identifiers:
        missing.extend(sorted(identifiers.difference(_COMPOUND.findall(text))))
    if hashes:
        identifiers.update(hashes)
        actual_hashes = _HEX.findall(text)
        missing.extend(h for h in sorted(hashes) if not any(value.startswith(h) for value in actual_hashes))
    missing = list(dict.fromkeys(missing))
    # Match English words as tokens (e.g. "art" is not "cart"). Allow Korean
    # particles and languages without inter-word whitespace to stay attached.
    tokens = set(_TOKEN.findall(text))
    tokens.update(particle_base(t) for t in list(tokens) if t[0].isascii() and not t.isascii())
    def has_signal(word: str) -> bool:
        if word.isascii():
            return word in tokens
        return word in text or any(t in tokens for g in concepts(word) for t in g.split())

    hits = sum(has_signal(word) for word in words)
    count = len(codes) + len(words) + len(requested) + len(identifiers)
    matched = count - len(words) - len(missing) + hits

    def decision(status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, "termCount": count,
                "matchedTermCount": matched, "missingIdentifiers": missing}

    if not passages:
        return decision("insufficient", "no_excerpts")
    if missing:
        return decision("insufficient", "missing_identifier")
    if matched and matched == count:
        return decision("supported", "term_overlap")
    # One coincidental word among many unrelated terms cannot justify a
    # confident response. Retain follow-ups, filenames and language bridges.
    if (matched <= 1 and count >= 5 and not (history or codes or identifiers or requested)
            and ".md" not in norm and not concepts(norm) and not _different_scripts(words, text)):
        return decision("insufficient", "no_overlap")
    if matched:
        return decision("uncertain", "partial_overlap")
    if intent == "overview" and not count:
        return decision("supported", "overview")
    if history and history[-1].get("role") == "assistant" and _FOLLOW_UP.search(query.strip().casefold()):
        if any(item.get("path") in passages for item in history[-1].get("receipts", [])):
            return decision("uncertain", "follow_up")
    if not count:
        return decision("uncertain", "weak_query")
    # A directly named file can be relevant even if its name is absent from
    # the body. This permits a cautious summary, never an ID match.
    if any(path.lower().endswith(".md") and path.casefold().split("/")[-1] in query.casefold() for path in passages):
        return decision("uncertain", "weak_query")
    if _different_scripts(words, text):
        return decision("uncertain", "cross_language")
    return decision("insufficient", "no_overlap")
