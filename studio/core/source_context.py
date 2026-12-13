"""Bounded query context for the lexical lane of the large-wiki policy.

All observations are per request. Source and graph cues scale an existing
body match only. They are never evidence or a reason to admit a new file.
"""
from __future__ import annotations

from collections.abc import Mapping, Set
import re
import unicodedata

from studio.core.precision import groups_for


# A date in a question about a past measurement should not be treated as
# a request for the newest instructions.
_HISTORY = re.compile(
    r"실험|검증|테스트|후속|리뷰|시점|측정|기간|\d월|계획|처음|당시|전후|결과|회고|"
    r"몇\s*(?:건|개)|였|했|됐|졌|\b(?:benchmark|review|previous|historical|experiment|test)\b"
)
_CURRENT = re.compile(r"현재|지금|최신|\b(?:current|today|latest)\b")
_RETIRED = re.compile(
    r"(?m)^(?:status:[ \t]*(?:superseded|deprecated|archived|obsolete)|"
    r"superseded_by:[ \t]*(?!n/a\b|none\b|null\b)[^\s#][^\n]*)[ \t]*$"
)
_VERSION = re.compile(
    r"(?<![a-z0-9.])v?(\d{1,4}(?:\.\d{1,4}){1,3})(?![a-z0-9]|\.\d|\s*(?:%|초|분|시간|건|명|배|개|ms\b|seconds?\b))"
)
_YEAR = re.compile(r"(?<![0-9a-z])((?:19|20)\d{2})(?![0-9a-z]|\s*(?:개|분|초|건|명|원))")
_WORD = re.compile(r"[a-z][a-z0-9_.-]+|[가-힣]{2,}")
_FOLDER = re.compile(r"(?<![a-z0-9._-])[a-z][a-z0-9_-]{2,}(?![a-z0-9_-]|\.[a-z0-9])")
_COMMON = frozenset("docs raw wiki sources collection reference evidence guides notes src assets".split())


class SourceContext:
    """Reward a fitting source, exact edition and one corroborating linked topic."""

    def __init__(self, query: str):
        q = unicodedata.normalize("NFKC", query[:4096]).casefold()
        self.history = bool(_HISTORY.search(q))
        self.current = bool(_CURRENT.search(q)) and not self.history
        self.versions = set(_VERSION.findall(q))
        self.years = set(_YEAR.findall(q))
        self.parents = set(_FOLDER.findall(q)[:12]) - _COMMON
        self.aliases = {
            term: i
            for i, group in enumerate(groups_for(q))
            for term in group.variants if len(term) >= 2 and not term[0].isdigit()
        }
        self._topics: dict[str, int] = {}
        self._links: dict[str, float] = {}
        self._bonus: dict[str, float] = {}

    def _matches(self, label: str) -> set[int]:
        latin = set(re.findall(r"[a-z0-9]+", label))
        return {i for term, i in self.aliases.items()
                if (term in latin if term.isascii() else term in label)}

    def observe(self, path: str, title: str, headings: str, body: str) -> None:
        """Consume the same normalized fields as FieldScores without storing text."""
        parts = path.casefold().split("/")
        stem = parts[-1].removesuffix(".md")[:256]
        title = title[:240]
        named = self._matches(stem.replace("-", " ").replace("_", " "))
        titled = self._matches(title)
        self._topics[path] = len(named | titled)
        # Historical reports tend to describe an event in their title. In
        # ordinary lookups the stable topic slug survives title changes.
        if self.history:
            density = len(titled) / max(1, len(_WORD.findall(title)))
            bonus = .30 * min(density, 1)
        else:
            bonus = .08 * min(4, len(named))
        if self.parents.intersection(parts[:-1]):
            bonus += .18
        if self.current and body.startswith("---\n"):
            header, end, _ = body[4:516].partition("\n---")
            if end and _RETIRED.search(header):
                bonus -= .30
        label = title + " " + stem
        for requested, pattern in ((self.versions, _VERSION), (self.years, _YEAR)):
            if requested:
                found = set(pattern.findall(label))
                if found:
                    bonus += .30 if requested.intersection(found) else -.22
        self._bonus[path] = bonus

    def finalize(self, adjacency: Mapping[str, Set[str]]) -> None:
        self._links.clear()
        if self.history:
            return
        # A hub cannot multiply a page's authority. Use only the strongest
        # direct neighbor, excluding self-links, hubs, and off-scan edges.
        for path in self._topics:
            neighbors = adjacency.get(path)
            if not neighbors or len(neighbors) > 24:
                continue
            overlap = max((self._topics[n] for n in neighbors
                           if n in self._topics and n != path and len(adjacency.get(n, ())) <= 24), default=0)
            self._links[path] = .04 * min(3, overlap)

    def factor(self, path: str) -> float:
        bonus = self._bonus.get(path, 0) + self._links.get(path, 0)
        return 1 + min(.55, max(-.40, bonus))
