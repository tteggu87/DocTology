"""Small, explicit local search policies. None calls a reranking service or model."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from studio.core.query_terms import identifier_matches, particle_base


@dataclass(frozen=True)
class SearchProfile:
    label: str
    bm25: bool
    idf_threshold: float
    lexical_weight: float
    bridge_ratio: float
    anchor_floor: float


PROFILES = {
    "baseline": SearchProfile("Sleek 기본", False, .55, .45, .15, .75),
    "ko_lexical": SearchProfile("한국어·코드 일치", False, .55, .45, .15, .75),
    "ko_balanced": SearchProfile("한국어·의미 균형", True, .42, .55, .15, .75),
    "ko_graph": SearchProfile("한국어·연결 탐색", True, .60, .45, .08, .55),
    "ko_technical": SearchProfile("한영 기술 문서", True, .42, .75, .20, .70),
    "ko_mixed": SearchProfile("위키·원문 통합 검색", True, .42, .40, .20, .70),
    "ko_precision": SearchProfile("제목·본문 정밀 검색", True, .35, .82, .20, .70),
}
_VERSION = 1
_NAME = "studio_search_profile.json"


def term_hits(term: str, text: str) -> bool:
    code = identifier_matches(term, text)
    return code if code is not None else particle_base(term) in text


class LocalScores:
    """Collect one count per original term. Expanded variants never inflate DF."""

    def __init__(self, terms: list[str]):
        self.terms = terms
        self.lengths: dict[str, int] = {}
        self.tf: dict[str, dict[str, int]] = {}
        self.df = dict.fromkeys(terms, 0)
        self.codes = {t for t in terms if identifier_matches(t, "") is not None}
        self.code_hits = False

    def observe(self, path: str, title: str, rel: str, headings: str, body: str) -> float:
        self.lengths[path] = max(1, len(body))
        counts = {}
        score = 0.0
        for term in self.terms:
            code = term in self.codes
            if code:
                count = int(term_hits(term, body))
            else:
                count = body.count(particle_base(term))
            structural = (60 * term_hits(term, title) + 40 * term_hits(term, rel)
                          + 25 * term_hits(term, headings))
            if not count and not structural:
                continue
            self.df[term] += 1
            counts[term] = count
            if code:
                self.code_hits = True
                score += 180
            score += structural + 5 * min(5, count)
        if counts:
            self.tf[path] = counts
        return score

    def bm25(self) -> dict[str, float]:
        # Document length is measured before expansion, using normalized characters
        # so a Korean compound does not count as a single long token.
        n = len(self.lengths)
        avg = sum(self.lengths.values()) / max(n, 1)
        idf = {t: math.log1p((n - df + .5) / (df + .5)) for t, df in self.df.items()}
        scores = {}
        for path, counts in self.tf.items():
            k = 1.2 * (.25 + .75 * self.lengths[path] / avg)
            scores[path] = sum(idf[t] * 2.2 * tf / (tf + k) for t, tf in counts.items())
        return scores


def index_identity(root: Path) -> str:
    """Bind a promoted profile to the local index generation and embedding settings."""
    from studio.core.model_preferences import disabled
    identity = hashlib.sha256()
    if disabled(root):
        identity.update(b"studio-lexical-only")
    for name in ("retrieval_config.json", "wiki_index.sqlite", "raw_index.sqlite", "studio_search.sqlite", "studio_passages.sqlite", "studio_extra_vectors.sqlite"):
        path = root / "state" / name
        if path.is_symlink():
            raise ValueError("Unexpected symlink in search state")
        if path.exists():
            stat = path.stat()
            identity.update(f"{name}/{stat.st_dev}/{stat.st_ino}/{stat.st_size}/{stat.st_mtime_ns}".encode())
    return identity.hexdigest()


def load_profile(root: Path) -> dict:
    default = {"id": "baseline", "source": "default"}
    path = root / "state" / _NAME
    try:
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("Unsafe profile path")
        if not path.exists():
            return default
        if not path.is_file() or path.stat().st_size > 4096:
            raise ValueError("Invalid profile file")
        saved = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(saved, dict) or saved.get("version") != _VERSION
                or saved.get("id") not in PROFILES or saved.get("index") != index_identity(root)):
            raise ValueError("Profile or index has changed")
        validation = saved["validation"]
        if (not isinstance(validation, dict) or type(validation.get("queries")) is not int
                or validation["queries"] <= 0 or validation.get("falseVerifications") != 0
                or not all(type(validation[k]) in (int, float) and 0 <= validation[k] <= 1
                           for k in ("baselineTop1", "top1", "baselineRecall", "recall"))):
            raise ValueError("Missing validation")
        return {"id": saved["id"], "source": "validated", "validation": validation}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {**default, "source": "fallback", "reason": "색인 또는 설정 변경 · 다시 평가하세요."}


def save_profile(root: Path, name: str, validation: dict, expected_index: str) -> None:
    path = root / "state" / _NAME
    if name not in PROFILES or path.parent.is_symlink() or path.is_symlink() or not (root / "wiki").is_dir():
        raise ValueError("Invalid profile or workspace")
    path.parent.mkdir(exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".studio_profile-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump({"version": _VERSION, "id": name, "validation": validation, "index": expected_index},
                      output, allow_nan=False)
        if index_identity(root) != expected_index:
            raise ValueError("Index changed during evaluation")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
