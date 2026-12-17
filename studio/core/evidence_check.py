"""Conservative, model-free triage of the excerpts available to a Studio turn.

A supported result means lexical coverage only. It cannot establish that a
particular answer is true. Candidate scores, saved excerpts and filenames
are never substituted for the text opened this turn.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from math import ceil

from studio.core.citations import ReadExcerpts, ReadReceipt, receipt_windows
from studio.core.query_terms import identifier_matches, particle_base
from studio.core.technical_terms import _TERMS, concepts


# Preserve a spaced acronym + number as one code, but not e.g. "budget 2026".
_TOKEN = re.compile(r"\b[A-Z]{2,32} [0-9]{2,20}[가-힣]*\b|\w+(?:-\w+)*")
_LITERAL = re.compile(
    r"(?<![a-z0-9_-])(?:--[a-z][a-z0-9_-]{2,63}|v?\d{1,4}(?:\.\d{1,4}){1,3})"
    r"(?![a-z0-9_-]|\.\d)", re.ASCII,
)
_DECIMAL_UNIT = re.compile(
    r"\s*(?:%|초|분|시간|건|개|원|억|명|일|달|배|개월|년|점|밀리초|"
    r"(?:[kmgt]?b|m?s|minutes?|seconds?|hours?|days?|percent)\b)"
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
    "한 할 수 때 몇 또 좀 다 된 되는 중 등 이 그 저 있는 있어 있나 인가 가능해 했어 어떤지 "
    "어디서 어디에 되나요 되죠 돼요 되나 돼 뭔가요 뭐예요 뭐였죠 뭐지 무엇인가요 무엇인지 무엇일까요 "
    "궁금해요 궁금해 있어요 있나요 있죠 하죠 하나요 인가요 주세요 "
    "줘 알려 알려줄래 정리해 설명해 설명해주세요 보여줘 확인해 알려줄래요 "
    "describe briefly could would should work works used using many much".split()
)
_GENERIC_EXPANSION = frozenset("정리 방법 확인 관련 이슈 현황 update status issue issues information details".split())
_FOLLOW_UP = re.compile(
    r"^(?:그(?:건|것|럼|러면|래서|\s)|이어서|계속|다음|더\s|왜\b|"
    r"(?:then|that|this|it|continue|next|why|more|and|what about)\b)"
)

# A lexical match cannot distinguish a condition from its opposite or
# reconstruct an individual observation from a published aggregate.
_QUALIFIED = re.compile(
    r"않|없|못한|못했|없이|제외|아니|(?:^|\s)안\s|(?:켠|켜면|끄면|끄고|끈)\b|비활성|활성화|"
    r"\b(?:not|never|without|except|excluding|disabled?|enabled?|no)\b|"
    r"(?:처음|초기|이전|당초)[^?]{0,120}\?\s*(?:후속|나중|이후|변경|수정)|"
    r"하기만|만으로|만\s+(?:넘겨|전달해|제공해|지정해)|만\s*해도|\b(?:solely|only by)\b|"
    r"다르(?:면|다면)|별도(?:의)?\s+[^?]{1,40}?(?:추가|제거|도입|교체|설치)|"
    r"더\s*(?:빠르|느리|느려|빨라|높아|낮아|많아|적어)|"
    r"때마다|어느\s*순서|다르게|비었|비어\s*있|서로\s*다른|"
    r"별로|각각|나열|순서대로|순으로|\s중(?:에서)?\s|가장\s|최[댓솟]값|정확[한히]|원문[을은]?\s*(?:그대로|인용|보여|가져)|전체\s*경로|"
    r"몇[^?]{1,45}몇|차이[가는를]?\s*얼마|\bhow (?:much )?(?:faster|slower|higher|lower)\b|"
    r"(?:중|가운데|중에서)\s.{0,36}(?:몇|얼마)|(?:한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*(?:개|건|명|회)[로가를씩의 ]|"
    r"\b(?:each|per|breakdown|exact|verbatim|individual|slowest|fastest)\b"
)
_ASK_VALUE = re.compile(
    r"몇|얼마|\s(?:수(?!\s*있)|개수|횟수)(?:[를는가와의]|\b)|중앙값|평균|합계|번호|"
    r"\b(?:how (?:much|many|long)|number|count|median|average|total|duration)\b"
)
_NUMBER = re.compile(r"(?<![a-z0-9_.-])\d+(?:,\d{3})*(?:\.\d+)?(?![\d_]|[.-]\d)")
_NUMBER_WORD = re.compile(r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen)\b")
_UNITS = (
    (r"몇\s*초|\bseconds?\b", r"\d\s*(?:초|s(?:ec(?:onds?)?)?\b)"),
    (r"(?:몇\s*)?밀리초|\bms|\bmilliseconds?\b", r"\d\s*(?:밀리초|ms\b|milliseconds?\b)"),
    (r"몇\s*(?:%|퍼센트)|\bwhat percent", r"\d\s*(?:%|퍼센트|percent)"),
    (r"몇\s*바이트|\bhow many bytes", r"\d\s*(?:바이트|bytes?\b)"),
    (r"몇\s*분|\bminutes?\b", r"\d\s*(?:분|min(?:utes?)?\b)"),
    (r"몇\s*시간|\bhours?\b", r"\d\s*(?:시간|h(?:ours?)?\b)"),
    (r"포트\s*번호|\bport number", r"(?:\bport\b|포트)\D{0,12}\d{1,5}\b|:\d{2,5}\b"),
)
_UNAVAILABLE = re.compile(
    r"기각|철회|반려(?:\b|되|된)|폐기된|거부된|\b(?:rejected|withdrawn|discarded)\b|기록되지 않|확인되지 않|미확인|확인 불가|자료가 없|"
    r"\bnot (?:a |an )?(?:speed\s+|performance\s+)?(?:claim|estimate|prediction|benchmark)\b|"
    r"\b(?:unverified|unknown|not[ _-](?:assessed|recorded|available|documented|tested|measured))\b"
)
_METRICS = frozenset("순위 평균 중앙값 최대값 최댓값 최솟값 최소값 가격 비용 예산 일정 날짜 유사도 비율 정확도".split())

# Additional common terms for attributes and operations in read prose.
# Keep these local to triage: they do not change ranking or expand a search.
_ATTRIBUTES = {
    "폴더": "folder directory", "체크포인트": "checkpoint checkpoints", "명령줄": "cli command",
    "열기": "open opening", "프로젝트": "project projects",
    "위치": "location anchor", "엑셀": "excel xlsx", "한글": "hwp hwpx korean",
    "시험": "test tests testing", "검사": "check checks", "계획": "plan planning",
    "프로세스": "process", "설치": "install installation", "이벤트": "event events",
    "네트워크": "network", "무선": "wireless", "원격": "remote", "이동식": "removable",
    "읽기": "read reads reading", "읽은": "read reads", "호출": "call calls", "권한": "permissions",
    "포트": "port ports", "바이트": "byte bytes", "자산": "asset assets", "스크립트": "script scripts",
    "브리지": "bridge", "클라이언트": "client", "배치": "batch", "분기": "branch branches",
    "순위": "rank ranking", "단어": "word token", "정수": "integer", "본문": "body bodies",
    "스캔": "scan", "지문": "fingerprint fingerprints", "마크다운": "markdown",
    "접근성": "access accessibility", "미디어": "media", "재사용": "reuse reused",
    "타이머": "timer timers", "자원": "resource resources", "서버": "servers",
    "평균": "average mean", "중앙값": "median", "유사도": "similarity",
    "예산": "budget", "비용": "cost", "가격": "price", "일정": "schedule",
    "최대값": "maximum max", "최소값": "minimum min", "정확도": "accuracy", "비율": "ratio rate",
}


# A topic match alone says little about a requested field or a conditional
# action. Require the role in the matching window and count each concept once.
_ROLES = {
    "조건": "condition conditions criteria criterion", "타임아웃": "timeout",
    "예외": "exception exceptions", "태스크": "task tasks", "파서": "parser parsers",
    "혼합": "hybrid", "필터": "filter filters", "플러그인": "plugin plugins",
    "합성": "synthetic", "동시성": "concurrent concurrency", "최신성": "recency",
    "업데이트": "update updated", "프로토콜": "protocol", "메시지": "message messages",
    "런타임": "runtime runtimes", "프레임워크": "framework", "플랫폼": "platform",
    "서비스": "service", "전송": "transport", "베타": "beta",
    "지침": "guidance guidelines instructions", "절차": "procedure steps",
    "테이블": "table tables", "필드": "field fields", "메타데이터": "metadata",
    "페이지": "page pages", "컬럼": "column columns", "속성": "attribute attributes",
    "변수": "variable variables", "옵션": "option options flag flags",
    "세션": "session sessions", "파일명": "filename filenames",
    "서버": "server servers", "주소": "address url", "경로": "path paths",
    "설정": "settings configuration config", "권한": "permission permissions",
    "교체": "replace replaced replacing replacement", "롤백": "rollback revert reverted",
    "수집": "collect collection collected ingest ingestion fetch download",
    "삭제": "remove delete deleted deletion", "저장": "store storage save saved",
    "변경": "change changed update updated", "복구": "recovery recover restore",
    "설치": "installation installed install", "승인": "approval approve approved",
    "실패": "fail failed failure", "검증": "validate validation verify verification",
    "쓰기": "write writes writing", "체크포인트": "checkpoint checkpoints",
    "제출": "submit submission submitted", "배포": "deploy deployment release",
    "업그레이드": "upgrade upgrading", "조회": "query lookup read search",
    "시작": "start started startup", "종료": "stop exit shutdown",
}
_ROLE = re.compile(
    r"(?:어떤|어느|무슨|여러|다른)\s+([가-힣]{2,})|"
    r"\b([가-힣]{2,})(?:는|은)(?=\s+(?:어느|어떤|무슨|어디))|"
    r"\b([가-힣]{2,})(?:를|을)\s+(?:적용|사용|실행|완료|허용|검증|시도|수행|조회)|"
    r"\b([가-힣]{2,})\s+(?:전|후)(?:에|까지|부터|\b)|"
    r"\b([가-힣]{2,}?)(?:하면|되면|됐다면|됐다고|된다고|했다면|한\s*뒤|한\s*후|할\s*때)"
)
_ORDER = {
    "첫": r"(?:첫(?:\s*번째)?|최초|처음|\b(?:first|initial)\b)",
    "이전": r"(?:이전|기존|직전|종전|\b(?:prior|earlier|previous|former|old)\b)",
}


def _aliases(word: str) -> set[str]:
    """Keep role and bilingual signal matching consistent across both gates."""
    groups = (*concepts(word), _ATTRIBUTES.get(word, ""), _ROLES.get(word, ""))
    return {term for group in groups for term in group.split()}


def _required_roles(query: str) -> dict[str, set[str]]:
    roles = {}
    for match in _ROLE.finditer(query):
        word = particle_base(match[match.lastindex])
        if word in _ROLES:
            roles[word] = set(_ROLES[word].split())
    # A named attribute of a second entity cannot be inferred from the
    # first entity. Use the original noun before Korean case particles.
    for word in re.findall(r"\b([가-힣]{2,})(?:에서|의|에|를|을|과|와|이|가)\b", query):
        if word in _ATTRIBUTES:
            roles[word] = _aliases(word)
    return roles


def _scoped_terms(query: str) -> list[re.Pattern[str]]:
    """Keep modifiers adjacent to their subject instead of crediting unrelated hits."""
    required = []
    for marker, word in re.findall(r"\b(첫|이전)\s+([가-힣]{2,})", query):
        word = particle_base(word)
        if word in _GENERIC:
            continue
        aliases = (_TERMS.get(word, ""), _ATTRIBUTES.get(word, ""))
        terms = {term for group in aliases for term in group.split()}
        if terms:
            variants = "|".join(re.escape(term) for term in sorted(terms))
            required.append(re.compile(rf"{_ORDER[marker]}\s*(?:{word}|(?:{variants})\b)"))
    # An event that must precede another needs evidence of that order
    # and of the action's object in the same clause.
    for noun in re.findall(r"\b([가-힣]{2,})(?:을|를)\s+\w+기\s*전(?:에|까지|\b)", query):
        names = {noun, *_TERMS.get(noun, "").split(), *_ROLES.get(noun, "").split()}
        subject = "|".join(re.escape(n) for n in sorted(names))
        required.append(re.compile(
            rf"(?:{subject})[^.,?!\n]{{0,36}}(?:기\s*전|에\s*앞서)|"
            rf"\b(?:before|prior to)\b[^.,?!\n]{{0,48}}(?:{subject})\b"
        ))
    # Month and day cannot be supplied by unrelated counts in the window.
    for month, day in re.findall(r"(?<!\d)(\d{1,2})월\s*(\d{1,2})일", query):
        required.append(re.compile(rf"(?<!\d)0?{int(month)}월\s*0?{int(day)}일"))
    return required


def _literals(text: str) -> set[str]:
    # A decimal with a unit is a measurement, not a version identifier.
    return {m[0].removeprefix("v") for m in _LITERAL.finditer(text)
            if not (m[0][0].isdigit() and m[0].count(".") == 1 and _DECIMAL_UNIT.match(text, m.end()))}


def _groups(words: list[str]) -> list[set[str]]:
    """One vote per concept, even if phrasing repeats a synonym."""
    groups: list[set[str]] = []
    for word in words:
        if len(word) < 2 or word[0].isdigit():
            continue
        choices = {word, *_aliases(word)}
        for existing in groups:
            if existing & choices:
                existing.update(choices)
                break
        else:
            groups.append(choices)
    return groups


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _incidental(words: list[str], passages: list[str], text: str) -> bool:
    """Scattered short Korean words (often verb endings) are weak topic evidence."""
    if len(words) < 5 or any(w[0].isdigit() for w in words) or _different_scripts(words, text):
        return False
    translated = concepts(" ".join(words))
    if len(translated) >= 2 or any(w in _ATTRIBUTES or w.isascii() for w in words):
        return False
    if any(len(w) >= 3 and not w.endswith("별") and w in text for w in words):
        return False
    return not any(sum(len(w) >= 2 and w in body for w in words) >= ceil(len(words) / 2)
                   for body in passages)


def _local_support(query: str, words: list[str], passages: list[str], codes: list[str],
                   *, complete: bool) -> str:
    """Require distinct query concepts and requested values in the same read window."""
    if _QUALIFIED.search(query):
        return "qualified_request"
    if not words:
        return "missing_quantity" if _ASK_VALUE.search(query) else "term_overlap"
    literals = _literals(query)
    numbers = _numbers(query) - literals
    units = [pattern for request, pattern in _UNITS if re.search(request, query)]
    quantitative = bool(_ASK_VALUE.search(query) or units)
    groups = _groups(words)
    # Only allow partial wording in a longer Korean question. Keep every
    # explicit Latin name and preserve short requests for multiple attributes.
    latin = {w for w in words if w.isascii() and w[0].isalpha()}
    known = [g for g in groups if any(s.isascii() for s in g)]
    if not complete and (len(words) < 5 or not re.search("[가-힣]", query)):
        return "partial_overlap"
    # Require a majority of the translatable terms plus a floor on coverage
    # of the whole question. One explicit number may supply a third signal.
    floor = min(len(known), max(2, ceil(len(known) * .6)))
    coverage = .30 if len(known) >= 3 else .40
    threshold = len(groups) if complete else max(3, ceil(len(groups) * coverage))
    attribute = re.search(r"([가-힣]{2,})(?:은|는|이|가|을|를)\s*(?:뭐|얼마|몇|알려|찾아|무엇|[?]|$)", query)
    roles = _required_roles(query)
    scoped = _scoped_terms(query)
    reason = "partial_overlap"
    width = 480 if units else 960
    # A specific initial noun may be the only named subject of a long question.
    topic = groups[0] if groups and groups[0] not in known and len(words[0]) >= 3 else None
    for text in passages:
        for start in range(0, len(text), width // 2):
            span = text[start:start + width]
            tokens = set(re.findall(r"[a-z0-9]+", span))
            tokens.update(_TOKEN.findall(span))
            if (not latin.issubset(tokens) or any(not identifier_matches(code, span) for code in codes)
                    or (literals and not literals.issubset(_literals(span)))):
                continue
            hits = [g for g in groups if g & tokens or any(not s.isascii() and s in span for s in g)]
            # Preserve the question's topic. A cluster of generic verbs and
            # familiar product words can otherwise pass for an unrelated subject.
            if not complete and (topic and topic not in hits or not any(g in hits for g in groups[:2])):
                continue
            if not complete and sum(g in known for g in hits) < floor:
                continue
            if len(hits) + int(bool(numbers) and not complete) < threshold:
                continue
            if attribute and attribute[1] in words and not any(attribute[1] in g for g in hits):
                continue
            if any(g & _METRICS and g not in hits for g in groups):
                continue
            if quantitative and any(g & {"network", "wireless", "remote", "removable"} and g not in hits
                                    for g in groups):
                continue
            if any(word not in span and terms.isdisjoint(tokens) for word, terms in roles.items()):
                continue
            if any(not marker.search(span) for marker in scoped):
                continue
            values = _numbers(span)
            if (not numbers.issubset(values) or any(not re.search(unit, span) for unit in units)
                    or (quantitative and not (values - numbers or _NUMBER_WORD.search(span)))):
                reason = "missing_quantity"
                continue
            # A neighbouring version in another table row may own the
            # number. Never join its value to the requested release.
            if units and literals and _literals(span) - literals and not any(
                literals.issubset(_literals(line)) and all(re.search(unit, line) for unit in units)
                for line in span.splitlines()
            ):
                reason = "missing_quantity"
                continue
            if _UNAVAILABLE.search(span):
                reason = "qualified_request"
                continue
            return "term_overlap" if complete else "local_overlap"
    return reason


def _terms(query: str) -> tuple[list[str], list[str]]:
    words: dict[str, None] = {}
    codes: dict[str, None] = {}
    for token in _TOKEN.findall(unicodedata.normalize("NFKC", query)):
        term = particle_base(token.casefold())
        if identifier_matches(term, "") is not None:
            codes.setdefault(term, None)
        elif token.casefold() not in _GENERIC and term not in _GENERIC and len(words) < 36:
            words.setdefault(term, None)
    if len(words) >= 4:
        # Only discard a generic request for instructions after the query
        # supplies enough other words to describe a specific operation.
        words.pop("방법", None)
    return list(words), list(codes)


def _different_scripts(words: list[str], text: str) -> bool:
    """Part of a mixed-language question may require translation."""
    def scripts(value: str) -> set[str]:
        return {unicodedata.name(c, "").split(" ")[0] for c in set(value) if c.isalpha()}

    query_scripts = scripts("".join(words))
    document_scripts = scripts(text)
    return bool(document_scripts and query_scripts - document_scripts)


def assess_evidence(
    query: str, excerpts: ReadExcerpts, *, history: list[dict] | None = None,
    intent: str = "lookup", expanded_queries: Sequence[str] | None = None,
    expanded_excerpts: Sequence[ReadReceipt] | None = None,
) -> dict:
    """Return the same compact decision for offline evaluation and live chat."""
    words, codes = _terms(query)
    passages = []
    paths = set()
    for path, value in excerpts.items():
        for receipt in receipt_windows(value):
            if receipt.path == path and receipt.excerpt.strip():
                passages.append(unicodedata.normalize("NFKC", receipt.excerpt).casefold())
                paths.add(path)
    text = "\n".join(passages)
    norm = unicodedata.normalize("NFKC", query).casefold()
    hashes = ({h for h in _HEX.findall(norm) if any(c.isalpha() for c in h)}
              if _HASH_CONTEXT.search(norm) else set())
    codes = [code for code in codes if code not in hashes]
    missing = [code for code in codes if not identifier_matches(code, text)]
    # Do not accept --dry-run for --dry or version 2.3.40 for 2.3.4.
    requested = _literals(norm)
    if requested:
        actual = _literals(text)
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
        return word in text or not _aliases(word).isdisjoint(tokens)

    hits = sum(has_signal(word) for word in words)
    count = len(codes) + len(words) + len(requested) + len(identifiers)
    matched = count - len(words) - len(missing) + hits

    def decision(status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, "termCount": count,
                "matchedTermCount": matched, "missingIdentifiers": missing}

    def no_overlap() -> dict:
        if not expanded_queries:
            return decision("insufficient", "no_overlap")
        if expanded_excerpts is None:
            followup_text = text
            followup_tokens = tokens
        else:
            followup_passages = [
                unicodedata.normalize("NFKC", receipt.excerpt).casefold()
                for receipt in expanded_excerpts if receipt.excerpt.strip()
            ]
            if not followup_passages:
                return decision("insufficient", "no_overlap")
            followup_text = "\n".join(followup_passages)
            followup_tokens = set(_TOKEN.findall(followup_text))
            followup_tokens.update(
                particle_base(t) for t in list(followup_tokens) if t[0].isascii() and not t.isascii()
            )

        def has_followup_signal(word: str) -> bool:
            if word.isascii():
                return word in followup_tokens
            return word in followup_text or not _aliases(word).isdisjoint(followup_tokens)

        for expanded in expanded_queries:
            expanded_words, expanded_codes = _terms(expanded)
            if (any(word not in _GENERIC_EXPANSION and (len(word) >= 2 or not word.isascii()) and has_followup_signal(word)
                    for word in expanded_words)
                    or any(identifier_matches(code, followup_text) for code in expanded_codes)):
                return decision("uncertain", "expanded_match")
        return decision("insufficient", "no_overlap")

    if not passages:
        return decision("insufficient", "no_excerpts")
    if missing:
        return decision("insufficient", "missing_identifier")
    # One coincidental word among many unrelated terms cannot justify a
    # confident response. Retain follow-ups, filenames and language bridges.
    if (not (history or codes or identifiers or requested) and ".md" not in norm
            and ((matched <= 2 and _incidental(words, passages, text))
                 or (matched <= 1 and count >= 5 and not concepts(norm) and not _different_scripts(words, text)))):
        return no_overlap()
    if matched:
        reason = _local_support(norm, words, passages, codes, complete=matched == count)
        status = "supported" if reason in ("term_overlap", "local_overlap") else "uncertain"
        return decision(status, reason)
    if intent == "overview" and not count:
        return decision("supported", "overview")
    if history and history[-1].get("role") == "assistant" and _FOLLOW_UP.search(query.strip().casefold()):
        if any(item.get("path") in paths for item in history[-1].get("receipts", [])):
            return decision("uncertain", "follow_up")
    if not count:
        return decision("uncertain", "weak_query")
    # A directly named file can be relevant even if its name is absent from
    # the body. This permits a cautious summary, never an ID match.
    if any(path.lower().endswith(".md") and path.casefold().split("/")[-1] in query.casefold() for path in paths):
        return decision("uncertain", "weak_query")
    if _different_scripts(words, text):
        return decision("uncertain", "cross_language")
    return no_overlap()
