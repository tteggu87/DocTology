"""Small bilingual query vocabulary for mixed Korean and English technical notes.

Each group contributes at most one match, regardless of spelling or repetitions.
No document names, rankings, labels or inferred facts are stored in this map.
"""
from __future__ import annotations

from functools import lru_cache
import re
import unicodedata

# Query stems on the left, equivalent English index terms on the right.
_TERMS = {
    "감지": "detection watcher", "감시": "watcher watch", "갱신": "refresh update",
    "공유": "shared sharing", "구성": "configuration", "그리기": "render rendering",
    "기본": "defaults default", "내보내기": "export", "대기열": "queue", "동시": "concurrent concurrency",
    "라이브러리": "library", "로딩": "loading load", "루트": "root", "명령": "command cli",
    "목표": "target", "문자열": "substring literal", "변수": "variable", "버튼": "button",
    "백분율": "percentage percentages", "보호": "guard protection", "복원": "restore",
    "분리": "separation split", "빌드": "build", "상태": "status state", "서명": "signature",
    "속도": "performance speed", "숨김": "hidden", "시각": "mtime timestamp", "시작": "start startup",
    "실행파일": "executable", "압축": "compression compact", "앱에서": "app", "에이전트": "agent",
    "옵션": "option flag", "외부": "external", "유효성": "validation", "의존": "dependency dependencies",
    "이관": "migration", "이식": "portability", "인터페이스": "interface", "자동화": "automation",
    "자바스크립트": "javascript", "작업공간": "workspace", "재개": "resume", "점검": "check checks",
    "절차": "procedure", "정렬": "order sorting", "진행": "progress", "처리량": "throughput",
    "초기화": "initialization reset", "추적": "tracking trace", "출력": "output", "코드": "code",
    "키워드": "keyword lexical", "터미널": "terminal", "통계": "statistics metrics",
    "통합": "integration", "프런트엔드": "frontend", "플래그": "flag", "항목": "entries items",
    "형식": "format", "호환": "compatibility", "후보": "candidate candidates",
    "가상환경": "venv virtualenv", "검증": "verification validation verified", "검색": "search retrieval",
    "결정": "decision", "경로": "path paths", "계정": "account", "권한": "permission permissions",
    "그래프": "graph", "기본값": "default defaults", "기본설정": "defaults", "기록": "history log",
    "날짜": "date", "누락": "missing omitted", "다운로드": "download", "단계": "stage stages",
    "대시보드": "dashboard", "대화": "conversation chat", "도구": "tools tool", "동기화": "sync",
    "드라이브": "drive drives", "등록": "register", "디렉터리": "directory directories", "런타임": "runtime",
    "로그인": "login", "로컬": "local", "루프": "loop", "리뷰": "review", "링크": "links link",
    "맥에서": "macos", "맥용": "macos", "메모리": "memory", "모델": "model models",
    "모듈": "module modules", "목록": "inventory list", "문단": "paragraph", "문서": "document documents",
    "버전": "version", "벡터": "vector vectors", "변경": "change changed", "병렬": "parallel concurrent",
    "복구": "recovery recover", "복사": "copy copied", "브라우저": "browser", "비교": "comparison compare",
    "사용량": "usage", "삭제": "delete remove", "색인": "index indexing", "서버": "server",
    "선택": "selection picker", "설정": "settings configuration config", "설치": "install installation",
    "성능": "performance latency", "세션": "session", "소유": "ownership owner", "수정": "modified mtime",
    "스냅샷": "snapshot snapshots", "스레드": "thread", "스튜디오": "studio", "스키마": "schema",
    "스킬": "skill skills", "실패": "failure failed", "실행기": "launcher launchers",
    "연결": "connection connect", "오류": "error errors", "요청": "request", "원문": "raw source",
    "윈도우": "windows", "이동식": "removable", "인덱스": "index", "인용": "citation citations",
    "임베딩": "embedding embeddings", "일괄": "batch", "자동": "automatic automation", "작업자": "worker workers",
    "잠금": "lock", "재구축": "rebuild", "재시도": "retry retries", "저장": "storage save",
    "정규화": "normalization", "제한": "limit limits bounded", "종료": "exit shutdown", "중복": "duplicate",
    "지연": "latency", "질의": "query", "채팅": "chat", "청크": "chunk chunks", "초안": "draft drafts",
    "최적화": "optimization", "추출": "extraction", "취소": "cancel cancellation", "캐시": "cache caching",
    "토큰": "token tokens", "테스트": "test tests", "파이썬": "python", "파일": "file files",
    "폴더": "folder directory", "프로세스": "process", "플러그인": "plugin", "해시": "hash checksum",
    "환경변수": "environment", "화면": "ui", "회귀": "regression", "확장": "extension",
    "위키": "wiki", "보관소": "vault", "승인": "approval approve", "병합": "merge merged",
    "리팩터링": "refactor refactoring", "관찰": "observability observations", "관측": "observability observations",
    "퍼센트": "percentage percent", "재사용": "reuse reused", "새로고침": "refresh",
    "브리지": "bridge", "영수증": "receipt receipts", "워크플로": "workflow workflows",
    "시뮬레이션": "simulation", "혼합": "hybrid mixed", "수집": "collect collection", "단일": "single",
    "경계": "boundary", "하니스": "harness", "결합": "combined blend", "전역": "global",
    "분석": "analysis analytics", "메타데이터": "metadata", "오케스트레이션": "orchestration",
    "불변": "invariant invariants", "동시성": "concurrency concurrent", "보존": "preserve preservation",
    "파서": "parser parsing", "프로필": "profile profiles", "비공개": "private", "별칭": "alias aliases",
    "기능": "feature features", "유지보수": "maintenance", "경고": "warning warnings", "비활성": "disabled disable",
    "활성화": "enable enabled", "한도": "limit quota", "저장공간": "storage", "변환": "convert conversion",
    "유지": "keep retain", "전략": "strategy strategies", "정리": "cleanup", "측정": "measurement measured benchmark",
    "실험": "experiment benchmark", "순위": "rank ranking", "정확도": "accuracy", "벤치마크": "benchmark",
    "차이": "diff difference", "문구": "phrase text", "페이지": "page pages", "호출": "call calls",
    "허용": "allowed allow", "출처": "provenance source", "접두사": "prefix prefixes", "도움말": "help",
    "배포": "release deployment", "적재": "ingest ingestion", "재색인": "reindex reindexing",
    "마이그레이션": "migration", "크기": "size", "실행": "execution run", "공백": "blank whitespace",
    "재시작": "restart", "보고서": "report reports", "가져오기": "import", "환경": "environment",
    "시간": "time", "문자": "character characters", "격리": "isolation isolate", "분할": "split partition",
    "이력": "history log", "문맥": "context", "접근": "access", "폴링": "poll polling",
    "기각": "rejection rejected", "대안": "alternative alternatives", "중단": "abort interrupt", "원자": "atomic",
}


def concepts(query: str) -> tuple[str, ...]:
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", query).casefold())
    # Prefer specific compounds over an overlapping shorter stem.
    groups = dict.fromkeys(v for k, v in sorted(_TERMS.items(), key=lambda pair: -len(pair[0]))
                           if k in normalized)
    return tuple(groups)[:10]


@lru_cache(maxsize=128)
def _match(group: str):
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(group.split()) + r")(?![a-z0-9])")


def concept_score(groups: tuple[str, ...], title: str, headings: str, body: str) -> float:
    # Count literal hits before applying field boosts. Do not award a full
    # title bonus to a one-off incidental occurrence deep in a long document.
    matches = 0
    score = 0
    for group in groups:
        pattern = _match(group)
        if not any(word in body for word in group.split()):
            continue
        count = 0
        for _ in pattern.finditer(body):
            count += 1
            if count == 6:
                break
        if not count:
            continue
        score += 20 + 10 * count
        if pattern.search(title):
            score += 110
        elif pattern.search(headings):
            score += 36
        matches += 1
    return score * (1 + min(4, max(0, matches - 1)) * .25)
