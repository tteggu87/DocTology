"""Bounded lexical query expansion for Studio's normalized search text."""
from __future__ import annotations

from functools import lru_cache
import re


# Longest first. Remove at most one suffix, so a second pass cannot eat the noun.
KO_PARTICLES = (
    "으로부터", "에서부터", "에서는", "에서도", "에서의", "으로는", "으로도",
    "으로서", "으로써", "이라는", "이라고", "에게는", "한테는", "부터는", "까지는",
    "라고", "하고", "부터", "까지", "처럼", "보다", "에서", "에게", "한테",
    "으로", "에는", "에도", "과의", "와의", "이나", "이며", "이고", "이란",
    "은", "는", "이", "가", "을", "를", "과", "와", "의", "에", "로", "도", "만",
)
_PARTICLE_PATTERN = "|".join(KO_PARTICLES)
_ID = re.compile(r"([a-zA-Z]{2,32})[-_ ]?([0-9]{2,20})")
_DATE_PREFIXES = frozenset(
    "in on at by of to for from the what which when since until after before during circa "
    "jan feb mar apr may jun jul aug sep sept oct nov dec january february march april "
    "june july august september october november december".split()
)
_STEM = re.compile(r"[가-힣a-zA-Z][가-힣a-zA-Z0-9_-]+")


def _code(base: str) -> tuple[str, str] | None:
    match = _ID.fullmatch(base)
    if not match or match[1].lower() in _DATE_PREFIXES:
        return None
    return match[1], match[2]


def particle_base(term: str) -> str:
    """Offer a candidate stem, retaining numbers, dates and one-letter names."""
    for suffix in KO_PARTICLES:
        if not term.endswith(suffix):
            continue
        base = term[:-len(suffix)]
        if _code(base):
            return base
        if not _STEM.fullmatch(base) or not base[-1].isalpha():
            return term
        if "가" <= base[-1] <= "힣":
            # Paired particles depend on the preceding syllable's final consonant.
            final = (ord(base[-1]) - ord("가")) % 28
            if suffix in ("은", "이", "을", "과", "과의") and not final:
                return term
            if suffix in ("는", "가", "를", "와", "와의") and final:
                return term
            if suffix == "로" and final not in (0, 8):  # vowel or rieul
                return term
            # Ambiguous noun endings, e.g. 신뢰도 and 무역항만.
            if suffix in ("도", "만"):
                return term
        return base
    return term


def expanded_terms(terms: list[str]) -> list[str]:
    """Keep originals first, then bases and alternate spellings for candidate lookup."""
    originals = list(dict.fromkeys(t for t in terms if t))[:36]
    bases = [particle_base(t) for t in originals]
    result = dict.fromkeys(originals + bases)
    for base in bases:
        if code := _code(base):
            prefix, digits = code
            for sep in ("-", "", "_"):
                result[prefix + sep + digits] = None
    return list(result)[:36]


@lru_cache(maxsize=128)
def _identifier_pattern(term: str) -> tuple[str, re.Pattern[str]] | None:
    code = _code(particle_base(term))
    if not code:
        return None
    prefix, digits = code
    # Respect Unicode word boundaries even though the code itself is ASCII.
    # A decimal/version continuation is distinct, while ".md" is a file extension.
    return digits, re.compile(
        rf"(?<![\w-])(?ai:{prefix})[-_ ]?{digits}(?=(?:{_PARTICLE_PATTERN})?(?![\w-]|\.\d))"
    )


def identifier_span(term: str, text: str) -> tuple[int, int] | None:
    """Return offsets of the first matching code, excluding any Korean particle."""
    spec = _identifier_pattern(term)
    if not spec:
        return None
    digits, pattern = spec
    # Avoid a boundary-regex scan over each entire document for absent numbers.
    match = pattern.search(text) if digits in text else None
    return match.span() if match else None


def identifier_matches(term: str, text: str) -> bool | None:
    """Match a whole code, or return None to use ordinary lexical matching."""
    if not _identifier_pattern(term):
        return None
    return identifier_span(term, text) is not None
