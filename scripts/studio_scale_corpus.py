"""Stage a disposable Studio benchmark wiki from tracked docs and synthetic notes."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]

_TOPICS = (
    "위키 링크", "문서 검색", "벡터 색인", "원문 인용", "변경 이력", "세션 복구",
    "표 추출", "로컬 OCR", "대시보드", "파일 동기화", "읽기 권한", "문단 분할",
    "SQLite 백업", "일괄 등록", "모델 설정", "PDF 미리보기",
)
_PLACES = ("도서관", "자료실", "연구소", "박물관", "편집실", "기록관", "교육원", "출판사", "상담실", "통계실")
_EVENTS = (
    "정기 점검에서", "다국어 시연 중에", "이관 시험에서", "신규 직원 교육 중에", "월말 감사에서",
    "오프라인 실습 중에", "주간 회의에서", "내부 검수 중에", "사용자 조사에서", "야간 작업 중에",
)
_OBSERVATIONS = (
    "처리 시간의 편차를 측정했다.", "화면 구성을 비교했다.", "누락된 항목을 발견했다.",
    "이전 버전과 결과가 달랐다.", "예시 자료를 교체했다.", "실패 사례를 따로 모았다.",
    "한글 파일명을 다시 확인했다.", "중복 요청이 두 건 발생했다.",
)
_FOLLOW_UP = (
    "상세 기록은 담당자에게 전달했다.", "다음 회의에서 원인을 검토한다.",
    "작업 순서를 안내서에 추가했다.", "표본을 늘려 다시 시험한다.", "별도 조치 없이 종료했다.",
)


def _note(index: int) -> bytes:
    # Permute the Cartesian product so the small run samples the same range as the large one.
    value = index * 7919
    parts = []
    for choices in (_TOPICS, _PLACES, _EVENTS, _OBSERVATIONS, _FOLLOW_UP):
        value, position = divmod(value, len(choices))
        parts.append(choices[position])
    topic, place, event, observation, follow_up = parts
    return f"# {place} {topic}\n\n{event} {observation} {follow_up}\n".encode()


def _tracked_docs(root: Path, commit: str | None) -> list[tuple[Path, bytes]]:
    command = (["ls-tree", "-r", "-z", commit] if commit else ["ls-files", "--stage", "-z"])
    records = subprocess.check_output(["git", *command, "--", "docs"], cwd=root)
    docs = []
    for record in records.split(b"\0"):
        if not record:
            continue
        metadata, name = record.split(b"\t", 1)
        mode, _, identifier = metadata.split()
        path = Path(os.fsdecode(name))
        if path.suffix != ".md" or mode not in (b"100644", b"100755"):
            continue
        if path.is_absolute() or ".." in path.parts or path.parts[0] != "docs":
            raise ValueError(f"Unexpected document path: {path}")
        if commit:
            content = subprocess.check_output(["git", "cat-file", "blob", identifier.decode()], cwd=root)
        else:
            if identifier != b"0":
                raise ValueError(f"Unmerged document: {path}")
            source = root / path
            if source.resolve() != source or not source.is_file():
                raise ValueError(f"Missing or symlinked document: {path}")
            content = source.read_bytes()
        docs.append((path, content))
    if not docs:
        raise ValueError("No tracked Markdown files in docs/")
    return sorted(docs)


def stage_corpus(target: Path, size: int, *, source_root: Path = ROOT, revision: str | None = None) -> dict:
    """Build size total pages (zero means docs alone) from the working tree or a Git revision."""
    if size < 0 or size > 10_000:
        raise ValueError("Expected a corpus size from 0 to 10000")
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise ValueError("Expected an empty, non-symlink target directory")
    root = source_root.resolve(strict=True)
    commit = None
    if revision is not None:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"], cwd=root
        ).decode().strip()
    docs = _tracked_docs(root, commit)
    total = size or len(docs)
    if total < len(docs):
        raise ValueError("Requested size is smaller than the tracked document set")
    target.mkdir(parents=True, exist_ok=True)
    wiki = target / "wiki"
    wiki.mkdir()
    digest = hashlib.sha256()

    def write(relative: Path, content: bytes) -> None:
        path = wiki / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(content)
        digest.update(relative.as_posix().encode() + b"\0" + hashlib.sha256(content).digest())

    for index in range(total - len(docs)):
        write(Path("concepts") / f"sample-{index:05d}.md", _note(index))
    for relative, content in docs:
        write(Path("sources") / relative, content)
    result = {"size": size, "real_docs": len(docs), "distractors": total - len(docs),
              "total_docs": total, "sha256": digest.hexdigest()}
    if commit:
        result["revision"] = commit
    return result
