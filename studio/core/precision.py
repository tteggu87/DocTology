"""First-pass lexical field scoring for Korean questions over technical notes."""
from __future__ import annotations

import math
import re
import unicodedata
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
    "쓰기": "write writes writing", "참조": "reference references referencing",
    "체크포인트": "checkpoint checkpoints", "복원력": "resilience", "영수증": "receipt receipts",
    "읽기": "read reads reading", "워크플로": "workflow workflows", "열기": "open opening",
    "업로드": "upload", "엑셀": "excel xlsx", "한글": "hwp hwpx", "스프레드시트": "spreadsheet",
    "병합": "merge merged", "이전": "previous", "제안": "proposal proposals", "요구사항": "requirements",
    "배경": "background", "시뮬레이션": "simulation", "고정": "fixed", "최소": "minimum min",
    "최대": "maximum max", "혼합": "hybrid mixed", "일정": "calendar schedule", "슬러그": "slug slugs",
    "노트": "note notes", "첨부": "attachment attachments", "데이터": "data", "테이블": "table tables",
    "금지": "forbidden prohibited", "수집": "collect collection", "단일": "single", "클라우드": "cloud",
    "엣지": "edge edges", "정점": "vertex node", "관계": "relation relationship", "포크": "fork",
    "경계": "boundary", "하니스": "harness", "인증서": "certificate", "결합": "combined blend",
    "전역": "global", "분석": "analysis analytics", "안정화": "stabilization", "동결": "freeze frozen",
    "합성": "synthetic", "메타데이터": "metadata", "사용": "usage use", "선언": "declaration declare",
    "오케스트레이션": "orchestration", "요청": "request", "불변": "invariant invariants",
    "트래픽": "traffic", "동시성": "concurrency concurrent", "보존": "preserve preservation",
    "인용": "citation citations", "일괄": "bulk batch", "업그레이드": "upgrade", "파서": "parser parsing",
    "캔버스": "canvas", "프로필": "profile profiles", "화면": "screen ui", "비공개": "private",
    "임베딩": "embedding embeddings", "별칭": "alias aliases", "기능": "feature features",
    "코어": "core", "면접": "interview", "바이너리": "binary", "이미지": "image images", "연구": "research",
    "유지보수": "maintenance", "경고": "warning warnings", "비활성": "disabled disable",
    "활성화": "enable enabled", "점수": "score scores scoring", "한도": "limit quota", "목적": "purpose",
    "저장공간": "storage", "설치": "install installation",
    "선택": "selection select choice", "업데이트": "update updates", "변환": "convert conversion",
    "유지": "keep retain", "전략": "strategy strategies", "정리": "cleanup",
    "측정": "measurement measured benchmark", "실험": "experiment benchmark", "순위": "rank ranking",
    "정확도": "accuracy", "후속": "follow-up followup", "스냅샷": "snapshot snapshots", "벤치마크": "benchmark",
    "검사기": "checker verifier", "차이": "diff difference", "실패": "failure failed error", "연산": "operation",
    "문구": "phrase text", "동의어": "synonym synonyms", "페이지": "page pages", "서버": "server servers",
    "호출": "call calls", "허용": "allowed allow", "출처": "provenance source", "줄바꿈": "newline line",
    "접두사": "prefix prefixes", "도움말": "help", "패딩": "padding", "스킬": "skill skills", "배포": "release deployment",
    "적재": "ingest ingestion", "재색인": "reindex reindexing", "마이그레이션": "migration", "크기": "size",
    "실행": "execution run", "활동": "activity", "색상": "color colors", "테마": "theme themes", "설정값": "settings",
    "필터": "filter filters", "필드": "field fields", "시계열": "time-series",
    "공백": "blank whitespace", "오류": "error errors", "재시작": "restart", "보고서": "report reports",
    "알림": "notification notifications", "이벤트": "event events", "기준": "criteria criterion", "이름": "name names",
    "가져오기": "import", "환경": "environment", "언어": "language", "시간": "time",
    "정의": "definition", "결과": "result results", "문자": "character characters", "공식": "official",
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
    for token, translation in (("팩", "pack"), ("휠", "wheel"), ("표", "table")):
        if re.search(rf"(?<![가-힣]){token}(?:이|을|를|은|는|과|의|에|에서|만)?(?![가-힣])", normalized):
            groups.append(Group((token, translation), 1.0))
    for key in _ORDERED:
        if key in compact and not any(key in prior for prior in used):
            used.add(key)
            groups.append(Group((key, *_VOCABULARY[key].split()), 1.0))
    for item in dict.fromkeys(_TERM.findall(normalized)):
        word = particle_base(item)
        if len(word) < 2 or word in _STOP or any(word in key for key in used):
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
        self.korean = re.sub("[^가-힣]", "", query[:4096])
        self.folders = set(re.findall(r"[a-z][a-z0-9_-]{3,}", query[:4096])) - {
            "wiki", "docs", "sources", "collection", "raw", "notes", "guides", "evidence",
        }
        day = re.search(r"(?<!\d)(1[0-2]|0?[1-9])월\s*([12]\d|3[01]|0?[1-9])일", query)
        month = re.search(r"(?<!\d)(1[0-2]|0?[1-9])월", query)
        self.month = f"-{int(month[1]):02}-" if month else None
        self.day = f"-{int(day[1]):02}-{int(day[2]):02}" if day else None
        self.symbol_parts = [
            set(re.split("[-_.]", g.variants[0])) for g in self.groups
            if g.weight == _COMPOUND_WEIGHT and "_" in g.variants[0]
        ]
        self.boost = {}
        self.df = Counter()
        self.doc_count = 0
        self.stats = {}
        self.code_paths = set()

    def filename_candidates(self, inventory, limit: int) -> list[str]:
        if not limit:
            return []
        terms = {v for group in self.groups for v in group.variants if len(v) >= 3}
        for key in tuple(terms):
            if "_" in key or "-" in key:
                terms.update(w for w in re.split("[-_]", key) if len(w) > 3)
        matches = []
        for path, file in inventory.items():
            stem = file.stem.casefold()
            overlap = sum(w in stem for w in terms)
            if self.day and self.day in stem:
                overlap += 2
            if overlap:
                matches.append((-overlap, path))
        return [path for _, path in sorted(matches)[:limit]]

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
            # The folder and title can disambiguate editions. They never
            # establish an answer without a matching body.
            parts = path.casefold().split("/")
            boost = 1.0
            if self.folders.intersection(parts[:-1]):
                boost += .65
            if self.day and self.day in parts[-1]:
                boost += .8
            elif self.month and self.month in parts[-1]:
                boost += .32
            front, end, _ = body[4:324].partition("\n---") if body.startswith("---\n") else ("", "", "")
            if end and re.search(r"(?m)^source_of_truth: +(?:yes|true) *$", front):
                boost += .26
            if self.symbol_parts:
                stem_parts = set(re.split("[-_.]", parts[-1]))
                if any(len(key) >= 2 and key <= stem_parts for key in self.symbol_parts):
                    boost += .40
            compact_title = re.sub("[^가-힣]", "", title[:120])
            if len(compact_title) >= 4 and compact_title in self.korean:
                boost += .45
            elif len(compact_title) >= 5:
                # Bound the effect of compound Korean titles split across query words.
                grams = {compact_title[i:i+3] for i in range(len(compact_title)-2)}
                fraction = sum(gram in self.korean for gram in grams) / len(grams)
                if fraction >= .60:
                    boost += .30 * fraction
            self.boost[path] = boost
            # Preserve literal, multi-term title matches (not inferred aliases),
            # including long API references where much of the body is boilerplate.
            direct = {g.variants[0] for g in hits if next(_positions(title, g.variants[0], 1), None) is not None}
            self.stats[path] = (len(body), hits, concept_score(aliases, title, headings, body), len(direct))

    def preview(self, path: str, text: str) -> str:
        # This short UI hint is never a receipt. Reuse the positions we
        # already found instead of normalizing every full document twice.
        if path not in self.stats:
            return text[:280]
        _, hits, _, _ = self.stats[path]
        first = min(pos for _, _, locations in hits.values() for pos in locations)
        start = max(0, min(len(text) - 280, first - 90))
        return text[start:start+280]

    def scores(self) -> Iterator[tuple[str, float]]:
        fields = {}
        passages = {}
        for path, (size, hits, translation, direct) in self.stats.items():
            score = 0.0
            windows = Counter()
            compact = Counter()
            for group, (title, heading, locations) in hits.items():
                weight = group.weight * (1 + math.log((self.doc_count + 1) / (1 + self.df[group])))
                frequency = len(locations)
                tf = frequency / (frequency + .8 + min(3, size / 7000))
                score += weight * (tf + 2.4 * title + .75 * heading)
                # Overlapping windows. A long log scattered with many repeats
                # earns less than one compact passage containing distinct cues.
                for block in {p // 350 + shift for p in locations for shift in (0, 1)}:
                    windows[block] += weight
                # A single vote per query concept and local span. Use a
                # smaller common-term floor for this independent density score.
                for block in {p // 220 + shift for p in locations for shift in (0, 1)}:
                    compact[block] += weight - .5 * group.weight
            passages[path] = max(compact.values())
            peak = max(windows.values())
            field = (score + .85 * peak) * (1 + .14 * min(6, len(hits) - 1))
            # Repeated mentions are common in long reports. Retain a floor so
            # a long document is still retrievable when its terms are specific.
            title_bonus = 12 * min(direct, 4) if direct >= 2 else 0
            # Precise compound names (flags, method names and API parameters)
            # are more discriminating than translations of general concepts.
            literal = sum(180 for group in hits if group.weight == _COMPOUND_WEIGHT)
            fields[path] = literal + (4 * field + translation) * (.1 + 1 / (1 + size / 10_000)) + title_bonus

        # Normalize per question, before candidate fusion. A strong passage
        # deep in a long report must survive the whole-document length penalty.
        best_passage = max(passages.values(), default=1)
        best_field = max(fields.values(), default=1)
        for path in fields:
            yield path, self.boost[path] * 100 * (passages[path] / best_passage + .5 * fields[path] / best_field)


def passage_offset(text: str, limit: int, query: str) -> int | None:
    """Center a read on distinct, co-located cues in the original document."""
    if len(text) <= limit or limit < 440:
        return None
    groups = groups_for(unicodedata.normalize("NFKC", query).casefold())
    if len(groups) < 3:
        return None
    # Restrict location hints to the first 64 hits per spelling. Compute
    # positions in original characters. Do not use normalized byte offsets.
    hits: dict[int, set[Group]] = {}
    folded = text.lower()
    if len(folded) != len(text):
        # Multi-codepoint folds cannot be mapped by a plain character index.
        return None
    for group in groups:
        for word in group.variants:
            if _CODE.fullmatch(word):
                continue  # Exact identifiers are located by the caller.
            for pos in _positions(folded, word, 64):
                for block in (pos // 220, pos // 220 + 1):
                    hits.setdefault(block, set()).add(group)
    if not hits:
        return None
    center = max(hits, key=lambda i: (math.fsum(g.weight for g in hits[i]), len(hits[i]), -i))
    if len(hits[center]) < 3:
        return None
    return min(len(text) - limit, max(0, center * 220 - limit // 2))
