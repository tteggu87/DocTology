"""First-pass lexical field scoring for Korean questions over technical notes."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

from studio.core.query_terms import identifier_span, particle_base
from studio.core.technical_terms import _TERMS, concept_score

# Technical vocabulary, not document ids. Include both spellings in the same
# group so mentioning a translation twice does not double the score.
_VOCABULARY = {
    **_TERMS, "읽기전용": "readonly read-only", "롤백": "rollback", "교체": "replace replacement",
    "검사": "check checks", "접근": "access", "거절": "rejection rejected", "지문": "fingerprint fingerprints",
    "스크립트": "script scripts", "시스템": "system", "작성자": "writer", "상한": "limit cap bounded",
    "생성기": "generator bootstrap", "보관소": "vault", "설계": "design architecture", "구현": "implementation",
    "게이트": "gate gates", "계약": "contract", "저장소": "repository repo", "인증": "authentication certification",
    "배치": "batch batches", "드래프트": "draft drafts", "프로젝트": "project", "트랜잭션": "transaction",
    "승인": "approval approve", "잠금": "lock lease", "실행기": "launch launchers launcher",
    "클릭": "click", "오프라인": "offline", "대상": "target", "폴더": "folder directory folders directories",
    "로컬": "local localhost", "연결": "connection connect connected", "도우미": "helper help",
    "쉘": "shell", "셸": "shell", "리팩터링": "refactor refactoring", "관찰": "observability observations",
    "퍼센트": "percentage percent", "재사용": "reuse reused", "새로고침": "refresh",
    "암호": "password encryption", "패키지": "package packages", "기간": "period duration",
    "금액": "amount", "거래": "transaction", "단가": "price", "수량": "quantity", "반환": "return response",
    "요약": "summary", "운영": "operation operations", "브리지": "bridge", "계층": "layer layers",
    "응답": "response", "전송": "send delivery", "정책": "policy", "서명": "signature",
}
_ORDERED = sorted(_VOCABULARY, key=len, reverse=True)
_STOP = frozenset("대한 대해 무엇 무슨 경우 어떤 알려줘 가능 왜 언제 어디 어떻게 어느 무엇인가 하나요 있을 있나 있어 어떤지 주세요 되는 위해 하는 했어 있나요 the and for how what when does".split())
_TERM = re.compile(r"--[a-z][a-z0-9-]+|[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)*|[가-힣]+|\d+(?:\.\d+)*")
_COMPOUND_WEIGHT = 2.8
_CODE = re.compile(r"[a-z]{2,32}[-_]?\d{2,20}$")


@dataclass(frozen=True)
class Group:
    variants: tuple[str, ...]
    weight: float


def groups_for(normalized: str) -> tuple[Group, ...]:
    normalized = normalized[:4096]
    compact = re.sub(r"\s+", "", normalized)
    groups = []
    used = set()
    for key in _ORDERED:
        if key in compact and not any(key in prior for prior in used):
            used.add(key)
            groups.append(Group((key, *_VOCABULARY[key].split()), 1.0))
    for item in dict.fromkeys(_TERM.findall(normalized)):
        word = particle_base(item)
        if len(word) < 2 or word in _STOP or any(key in word or word in key for key in used):
            continue
        if word.isascii():
            weight = _COMPOUND_WEIGHT if any(c in word for c in "-_.") or _CODE.fullmatch(word) else 1.65
        else:
            weight = .85
        groups.append(Group((word,), weight))
        if len(groups) >= 22:
            break
    return tuple(groups[:22])


def _positions(text: str, term: str, limit: int) -> Iterator[int]:
    """Count bounded literal matches without confusing API with capital or ID-12 with ID-123."""
    if _CODE.fullmatch(term):
        match = identifier_span(term, text)
        if match is not None:
            yield match[0]
        return
    offset = 0
    latin = term.isascii()
    for _ in range(4 * limit):
        at = text.find(term, offset)
        if at < 0:
            return
        offset = at + len(term)
        if latin:
            if at and text[at - 1].isascii() and text[at - 1].isalnum():
                continue
            if offset < len(text) and text[offset].isascii() and text[offset].isalnum():
                continue
        yield at
        limit -= 1
        if limit <= 0:
            return


class FieldScores:
    """One document-frequency count per concept, with local co-occurrence and title evidence."""

    def __init__(self, query: str):
        self.groups = groups_for(query)
        self.df = Counter()
        self.doc_count = 0
        self.stats = {}
        self.code_paths = set()

    def observe(self, path: str, title: str, headings: str, body: str, aliases: tuple[str, ...]) -> None:
        self.doc_count += 1
        hits = {}
        for group in self.groups:
            positions = []
            in_title = in_heading = False
            for term in group.variants:
                if term not in body and not _CODE.fullmatch(term):
                    continue
                pos = list(_positions(body, term, 7))
                if not pos:
                    continue
                positions.extend(pos)
                in_title |= next(_positions(title, term, 1), None) is not None
                in_heading |= next(_positions(headings, term, 1), None) is not None
            if positions:
                self.df[group] += 1
                hits[group] = (in_title, in_heading, positions)
        if hits:
            # Preserve literal, multi-term title matches (not inferred aliases),
            # including long API references where much of the body is boilerplate.
            direct = {g.variants[0] for g in hits if next(_positions(title, g.variants[0], 1), None) is not None}
            self.stats[path] = (len(body), hits, concept_score(aliases, title, headings, body), len(direct))

    def scores(self) -> Iterator[tuple[str, float]]:
        for path, (size, hits, translation, direct) in self.stats.items():
            score = 0.0
            windows = Counter()
            for group, (title, heading, locations) in hits.items():
                weight = group.weight * (1 + math.log((self.doc_count + 1) / (1 + self.df[group])))
                frequency = len(locations)
                tf = frequency / (frequency + .8 + min(3, size / 7000))
                score += weight * (tf + 2.4 * title + .75 * heading)
                # Overlapping windows. A long log scattered with many repeats
                # earns less than one compact passage containing distinct cues.
                for block in {p // 350 + shift for p in locations for shift in (0, 1)}:
                    windows[block] += weight
            peak = max(windows.values())
            field = (score + .85 * peak) * (1 + .14 * min(6, len(hits) - 1))
            # Repeated mentions are common in long reports. Retain a floor so
            # a long document is still retrievable when its terms are specific.
            title_bonus = 12 * min(direct, 4) if direct >= 2 else 0
            # Precise compound names (flags, method names and API parameters)
            # are more discriminating than translations of general concepts.
            literal = sum(180 for group in hits if group.weight == _COMPOUND_WEIGHT)
            yield path, literal + (4 * field + translation) * (.1 + 1 / (1 + size / 10_000)) + title_bonus
