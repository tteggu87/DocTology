"""Pure-Python Sleek v3 + SCR-Lite ranking engine for DocTology Studio v2.

Adapts DuckCrab's 2026-12-09 no-reranker retrieval optimizations for Markdown/Wiki
vaults without adding external dependencies:
  1. Mean-IDF Adaptive Gate + Vector-Backbone (avoids Fusion Tax on natural queries).
  2. Seed-based local Page<->Link PPR with dynamic >= 0.15 confidence gate & 0-1 novel
     graph bridge slot reservation.
  3. SCR-Lite (Semantic Coverage Retrieval-Lite) multi-anchor coverage swap with
     deterministic missing_matched_entities reporting and 0% single-entity intervention.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
import math
import re
import time
import unicodedata


DEFAULT_MEAN_IDF_THRESHOLD = 0.55
RARE_TERM_IDF_THRESHOLD = 0.90
_RARE_TERM_MISS_WEIGHT = 0.15
DEFAULT_PPR_DAMPING = 0.85
DEFAULT_PPR_ITERATIONS = 10
DEFAULT_PPR_TOP_K_SEEDS = 8
DEFAULT_PPR_MIN_CONFIDENCE_RATIO = 0.15
DEFAULT_SCR_FLOOR_RATIO = 0.75
_RECENCY_HALF_LIFE_DAYS = 45.0

_IDENTIFIER_RE = re.compile(
    r"(?:[a-z]+_[a-z0-9_]+|[a-z]+[A-Z][a-zA-Z0-9]*|[A-Z]{2,}[0-9_-]*[A-Z0-9]+|[a-zA-Z0-9_-]+\.[a-zA-Z0-9_.-]+|v?\d+\.\d+(?:\.\d+)?)"
)
_GENERIC_ANCHORS = frozenset(
    {
        "index",
        "overview",
        "guide",
        "readme",
        "summary",
        "notes",
        "note",
        "doc",
        "docs",
        "wiki",
        "page",
        "log",
        "agents",
        "목차",
        "개요",
        "가이드",
        "요약",
        "문서",
        "위키",
        "노트",
        "로그",
    }
)
_KO_PARTICLES = (
    "으로부터",
    "에서부터",
    "에서는",
    "에서도",
    "에서의",
    "으로는",
    "으로도",
    "이라는",
    "라고",
    "하고",
    "부터",
    "까지",
    "처럼",
    "보다",
    "에서",
    "에게",
    "한테",
    "으로",
    "에는",
    "에도",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "과",
    "와",
    "의",
    "에",
    "로",
    "도",
    "만",
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _parse_iso_day(value: str) -> date | None:
    if not value or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    path: str
    title: str
    score: float
    source: str
    snippet: str = ""
    origin: str = "primary"  # "primary" | "graph_bridge" | "scr_coverage"
    ppr_score: float = 0.0
    semantic_score: float = 0.0
    lexical_score: float = 0.0
    date: str = ""


@dataclass(frozen=True, slots=True)
class PPRResult:
    scores: dict[str, float]
    top_novel_path: str | None
    top_novel_score: float
    max_seed_score: float
    confidence_ratio: float
    qualified: bool


@dataclass(frozen=True, slots=True)
class BipartitePPRResult:
    scores: dict[str, float]
    candidates: tuple[tuple[str, float, tuple[str, ...]], ...]
    max_seed_score: float
    duration_ms: int


def run_bipartite_ppr(
    doc_anchors: Mapping[str, Collection[str]],
    seed_scores: Mapping[str, float],
    *,
    query_anchors: Collection[str] = (),
    damping: float = 0.85,
    iterations: int = 10,
    min_confidence_ratio: float = 0.12,
    max_results: int = 3,
    max_anchor_df_ratio: float = 0.35,
    min_hub_df: int = 8,
) -> BipartitePPRResult:
    """Diffuse document and query-anchor priors through separate node partitions."""
    started = time.perf_counter()
    if not 0 <= damping <= 1:
        raise ValueError("damping must be between 0 and 1")
    docs = {path: tuple(sorted(set(doc_anchors[path]) - {""})) for path in sorted(doc_anchors)}
    postings: dict[str, list[str]] = {}
    for path, anchors in docs.items():
        for anchor in anchors:
            postings.setdefault(anchor, []).append(path)
    hub_limit = max(min_hub_df, int(len(docs) * max_anchor_df_ratio))
    postings = {anchor: paths for anchor, paths in postings.items() if len(paths) <= hub_limit}
    docs = {path: tuple(anchor for anchor in anchors if anchor in postings) for path, anchors in docs.items()}

    seeds = {
        path: score for path, score in sorted(seed_scores.items())
        if path in docs and math.isfinite(score) and score > 0
    }
    query_nodes = sorted(set(query_anchors).intersection(postings))
    doc_share = 0.5 if query_nodes else 1.0
    scale = max(seeds.values(), default=1.0)
    weights = {path: score / scale for path, score in seeds.items()}
    total = sum(weights.values())
    doc_prior = {path: doc_share * weight / total for path, weight in weights.items()}
    anchor_share = 0.5 if seeds else 1.0
    anchor_prior = {anchor: anchor_share / len(query_nodes) for anchor in query_nodes}
    scores, anchor_scores = doc_prior, anchor_prior
    via: dict[str, tuple[str, ...]] = {}

    for _ in range(iterations):
        dangling = sum(score for path, score in scores.items() if not docs[path])
        restart = 1 - damping + damping * dangling
        next_docs = {path: restart * value for path, value in doc_prior.items()}
        next_anchors = {anchor: restart * value for anchor, value in anchor_prior.items()}
        for path, score in scores.items():
            if docs[path] and score > 0:
                share = damping * score / len(docs[path])
                for anchor in docs[path]:
                    next_anchors[anchor] = next_anchors.get(anchor, 0.0) + share
        incoming: dict[str, list[str]] = {}
        for anchor, score in anchor_scores.items():
            if score > 0 and damping > 0:
                share = damping * score / len(postings[anchor])
                for path in postings[anchor]:
                    next_docs[path] = next_docs.get(path, 0.0) + share
                    incoming.setdefault(path, []).append(anchor)
        # First arrivals describe a route to a document. Later iterations can
        # return its own mass through a private or unrelated anchor.
        for path, anchors in incoming.items():
            via.setdefault(path, tuple(sorted(anchors)))
        scores, anchor_scores = next_docs, next_anchors

    max_seed_score = max((scores.get(path, 0.0) for path in seeds), default=0.0)
    floor = min_confidence_ratio * max_seed_score
    candidates = tuple(sorted(
        (
            (path, score, via[path]) for path, score in scores.items()
            if path not in seed_scores and score > 0 and score >= floor and path in via
        ),
        key=lambda item: (-item[1], item[0]),
    )[:max(0, max_results)])
    return BipartitePPRResult(scores, candidates, max_seed_score, int((time.perf_counter() - started) * 1000))


@dataclass(frozen=True, slots=True)
class AnchorMatch:
    label: str
    path: str


@dataclass(frozen=True, slots=True)
class SleekOutcome:
    candidates: list[RankedCandidate]
    fusion_mode: str  # "lexical_only" | "vector_backbone" | "lexical_blend"
    mean_norm_idf: float
    ppr_qualified: bool
    ppr_confidence_ratio: float
    ppr_bridge_path: str | None
    matched_anchors: list[str] = field(default_factory=list)
    missing_matched_entities: list[str] = field(default_factory=list)
    scr_swaps: int = 0
    max_norm_idf: float = 0.0
    rare_terms: tuple[str, ...] = ()


def _compute_norm_idfs(
    terms: list[str],
    doc_freq: dict[str, int],
    corpus_size: int,
) -> dict[str, float]:
    """Compute scale-invariant IDF for each observed term."""
    if not terms or corpus_size <= 0:
        return {}

    n = max(2, int(corpus_size))
    max_idf = math.log(1.0 + (n - 1.0 + 0.5) / 1.5)
    if max_idf <= 0.0:
        return {}

    norm_idfs: dict[str, float] = {}
    for term in terms:
        df = int(doc_freq.get(term, 0))
        if df <= 0:
            continue
        clamped_df = min(df, n)
        idf = math.log(1.0 + (n - clamped_df + 0.5) / (clamped_df + 0.5))
        norm_idfs[term] = max(0.0, min(1.0, idf / max_idf))
    return norm_idfs


def compute_mean_norm_idf(
    query: str,
    terms: list[str],
    doc_freq: dict[str, int],
    corpus_size: int,
) -> tuple[float, bool]:
    """Compute scale-invariant normalized Mean-IDF in [0.0, 1.0] and identifier flag."""
    idfs = _compute_norm_idfs(terms, doc_freq, corpus_size)
    return sum(idfs.values()) / max(1, len(idfs)), bool(_IDENTIFIER_RE.search(query))


def decide_fusion_mode(
    *,
    has_semantic: bool,
    mean_norm_idf: float,
    has_identifier: bool,
    mean_idf_threshold: float = DEFAULT_MEAN_IDF_THRESHOLD,
    preserve_lexical_matches: bool = False,
) -> str:
    """Mean-IDF Adaptive Gate: keep pure vector backbone on natural language queries."""
    if not has_semantic:
        return "lexical_only"
    if preserve_lexical_matches or has_identifier or mean_norm_idf >= mean_idf_threshold:
        return "lexical_blend"
    return "vector_backbone"


def compute_local_ppr(
    seed_weights: dict[str, float],
    adjacency: dict[str, set[str]],
    *,
    excluded_primary: set[str] | None = None,
    damping: float = DEFAULT_PPR_DAMPING,
    iterations: int = DEFAULT_PPR_ITERATIONS,
    min_confidence_ratio: float = DEFAULT_PPR_MIN_CONFIDENCE_RATIO,
) -> PPRResult:
    """Run bounded sparse power-iteration PPR on the local Page<->Link graph."""
    positive_seeds = {k: float(v) for k, v in seed_weights.items() if float(v) > 0.0}
    if not positive_seeds:
        return PPRResult({}, None, 0.0, 0.0, 0.0, False)

    total_seed = sum(positive_seeds.values())
    teleport = {k: v / total_seed for k, v in positive_seeds.items()}

    # Build undirected local neighborhood around seeds (up to 2 hops).
    nodes: set[str] = set(teleport.keys())
    frontier = set(teleport.keys())
    for _ in range(2):
        nxt: set[str] = set()
        for u in frontier:
            for v in adjacency.get(u, ()):
                if v != u and v not in nodes:
                    nxt.add(v)
        nodes.update(nxt)
        frontier = nxt
        if not frontier:
            break

    local_adj: dict[str, list[str]] = {}
    for u in nodes:
        nbrs = [v for v in adjacency.get(u, ()) if v in nodes and v != u]
        local_adj[u] = sorted(nbrs)

    scores: dict[str, float] = {u: teleport.get(u, 0.0) for u in nodes}
    for _ in range(max(1, int(iterations))):
        nxt_scores: dict[str, float] = {u: (1.0 - damping) * teleport.get(u, 0.0) for u in nodes}
        dangling = 0.0
        for u, val in scores.items():
            if val <= 0.0:
                continue
            nbrs = local_adj.get(u) or []
            if not nbrs:
                dangling += val
                continue
            share = damping * val / len(nbrs)
            for v in nbrs:
                nxt_scores[v] = nxt_scores.get(v, 0.0) + share
        if dangling > 0.0:
            for u, t_val in teleport.items():
                nxt_scores[u] = nxt_scores.get(u, 0.0) + damping * dangling * t_val
        scores = nxt_scores

    max_seed = max((scores.get(u, 0.0) for u in teleport), default=0.0)
    excluded = set(excluded_primary or ()) | set(teleport.keys())
    novel = [(u, s) for u, s in scores.items() if u not in excluded and s > 0.0]
    novel.sort(key=lambda item: (-item[1], item[0]))

    if not novel or max_seed <= 0.0:
        return PPRResult(scores, None, 0.0, max_seed, 0.0, False)

    top_path, top_score = novel[0]
    ratio = top_score / max_seed
    qualified = ratio >= min_confidence_ratio
    return PPRResult(
        scores=scores,
        top_novel_path=top_path if qualified else None,
        top_novel_score=top_score,
        max_seed_score=max_seed,
        confidence_ratio=ratio,
        qualified=qualified,
    )


def _match_anchor_in_query(norm_query: str, norm_alias: str) -> bool:
    """Match an anchor alias in query, allowing Korean particles after the stem."""
    if not norm_alias or len(norm_alias) < 2 or norm_alias in _GENERIC_ANCHORS:
        return False
    idx = norm_query.find(norm_alias)
    while idx != -1:
        before_ok = idx == 0 or not norm_query[idx - 1].isalnum()
        end = idx + len(norm_alias)
        if end >= len(norm_query):
            after_ok = True
        else:
            tail = norm_query[end:]
            if not tail[0].isalnum():
                after_ok = True
            else:
                after_ok = any(
                    tail.startswith(p) and (len(tail) == len(p) or not tail[len(p)].isalnum())
                    for p in _KO_PARTICLES
                )
        if before_ok and after_ok:
            return True
        idx = norm_query.find(norm_alias, idx + 1)
    return False


def extract_query_anchors(
    query: str,
    doc_titles: dict[str, str],
) -> list[AnchorMatch]:
    """Extract unambiguous document-level entity anchors mentioned in the query."""
    norm_query = _norm(query)
    if not norm_query:
        return []

    alias_to_paths: dict[str, set[str]] = {}
    alias_display: dict[str, str] = {}

    for path, title in sorted(doc_titles.items()):
        stem = path.rsplit("/", 1)[-1]
        if stem.endswith(".md"):
            stem = stem[:-3]
        candidates = [title.strip(), stem.replace("-", " ").replace("_", " ").strip()]
        for raw_alias in candidates:
            norm_a = _norm(raw_alias)
            if len(norm_a) < 2 or norm_a in _GENERIC_ANCHORS:
                continue
            alias_to_paths.setdefault(norm_a, set()).add(path)
            alias_display.setdefault(norm_a, raw_alias)

    matched_by_path: dict[str, AnchorMatch] = {}
    # Longest alias first for deterministic specificity.
    for norm_a in sorted(alias_to_paths.keys(), key=lambda s: (-len(s), s)):
        paths = alias_to_paths[norm_a]
        # Abstain on ambiguous aliases that map to multiple documents.
        if len(paths) != 1:
            continue
        target_path = next(iter(paths))
        if target_path in matched_by_path:
            continue
        if _match_anchor_in_query(norm_query, norm_a):
            matched_by_path[target_path] = AnchorMatch(label=alias_display[norm_a], path=target_path)

    return sorted(matched_by_path.values(), key=lambda item: item.path)


def apply_scr_lite(
    selected: list[RankedCandidate],
    pool: list[RankedCandidate],
    matched_anchors: list[AnchorMatch],
    *,
    limit: int,
    floor_ratio: float = DEFAULT_SCR_FLOOR_RATIO,
) -> tuple[list[RankedCandidate], list[str], int]:
    """SCR-Lite multi-anchor coverage swap. 0% intervention for single-entity queries."""
    if len(matched_anchors) < 2 or limit < 2:
        return list(selected[:limit]), [], 0

    result = list(selected[:limit])
    anchor_paths = {a.path for a in matched_anchors}
    pool_by_path = {c.path: c for c in pool}
    covered_paths = {c.path for c in result}
    swaps = 0

    for anchor in matched_anchors:
        if anchor.path in covered_paths:
            continue
        cand = pool_by_path.get(anchor.path)
        if cand is None:
            continue

        if len(result) < limit:
            promoted = RankedCandidate(
                path=cand.path,
                title=cand.title,
                score=cand.score,
                source=cand.source,
                snippet=cand.snippet,
                origin="scr_coverage",
                ppr_score=cand.ppr_score,
                semantic_score=cand.semantic_score,
                lexical_score=cand.lexical_score,
            )
            result.append(promoted)
            covered_paths.add(promoted.path)
            swaps += 1
            continue

        cutoff = result[-1].score if result else 0.0
        if cutoff > 0.0 and cand.score < cutoff * floor_ratio:
            continue

        # Find lowest-ranked evictable slot: protect index 0 (Top-1), graph_bridge, and unique anchors.
        evict_idx: int | None = None
        for idx in range(len(result) - 1, 0, -1):
            item = result[idx]
            if item.origin == "graph_bridge":
                continue
            if item.path in anchor_paths:
                continue
            evict_idx = idx
            break

        if evict_idx is None:
            continue

        evicted = result[evict_idx]
        covered_paths.discard(evicted.path)
        promoted = RankedCandidate(
            path=cand.path,
            title=cand.title,
            score=cand.score,
            source=cand.source,
            snippet=cand.snippet,
            origin="scr_coverage",
            ppr_score=cand.ppr_score,
            semantic_score=cand.semantic_score,
            lexical_score=cand.lexical_score,
        )
        result[evict_idx] = promoted
        covered_paths.add(promoted.path)
        swaps += 1

    missing = [a.label for a in matched_anchors if a.path not in covered_paths]
    return result, missing, swaps


def _rerank_passages(pool: list[RankedCandidate], terms: list[str], limit: int) -> None:
    """Optional local second pass over current Markdown snippets, before graph/coverage selection."""
    if len(terms) < 2 or not pool:
        return
    depth = min(len(pool), max(24, limit * 3), 100)
    phrase = " ".join(terms)
    boosted = []
    for item in pool[:depth]:
        passage = _norm(item.snippet)
        # Reward query terms co-occurring in a passage. Repetition alone earns no bonus.
        coverage = sum(term in passage for term in terms) / len(terms)
        bonus = 0.18 * coverage ** 2 + (0.17 if phrase in passage else 0)
        boosted.append(replace(item, score=item.score * (1 + bonus)))
    pool[:depth] = sorted(boosted, key=lambda item: (-item.score, item.path))


def rank_sleek_v3(
    *,
    query: str,
    terms: list[str],
    lexical_candidates: dict[str, RankedCandidate],
    semantic_candidates: dict[str, RankedCandidate],
    doc_freq: dict[str, int],
    corpus_size: int,
    adjacency: dict[str, set[str]],
    doc_titles: dict[str, str],
    doc_snippets: dict[str, str],
    limit: int = 12,
    mean_idf_threshold: float = DEFAULT_MEAN_IDF_THRESHOLD,
    ppr_min_confidence: float = DEFAULT_PPR_MIN_CONFIDENCE_RATIO,
    scr_floor_ratio: float = DEFAULT_SCR_FLOOR_RATIO,
    rerank: bool = False,
    lexical_weight: float = .45,
    calibrate_semantic: bool = False,
    raw_vector_coverage_incomplete: bool = False,
    lexical_term_matches: Mapping[str, Collection[str]] | None = None,
    doc_dates: Mapping[str, str] | None = None,
    today: date | None = None,
    recency_weight: float = 0.0,
) -> SleekOutcome:
    """Run Sleek v3 (Mean-IDF Gate + Vector-Backbone + Local PPR + SCR-Lite)."""
    has_semantic = bool(semantic_candidates)
    idfs = _compute_norm_idfs(terms, doc_freq, corpus_size)
    mean_norm_idf = sum(idfs.values()) / max(1, len(idfs))
    max_norm_idf = max(idfs.values(), default=0.0)
    rare_terms = {term for term, idf in idfs.items() if idf >= RARE_TERM_IDF_THRESHOLD}
    preserve_lexical_matches = bool(lexical_candidates) and (raw_vector_coverage_incomplete or bool(rare_terms))
    fusion_mode = decide_fusion_mode(
        has_semantic=has_semantic,
        mean_norm_idf=mean_norm_idf,
        has_identifier=bool(_IDENTIFIER_RE.search(query)),
        mean_idf_threshold=mean_idf_threshold,
        preserve_lexical_matches=preserve_lexical_matches,
    )
    if fusion_mode == "lexical_blend" and preserve_lexical_matches and any(
        path.startswith("raw/") for path in lexical_candidates
    ):
        # Let the strongest lexical match outrank candidates supported solely by vectors.
        lexical_weight = max(lexical_weight, .55)

    all_paths = set(lexical_candidates.keys()) | set(semantic_candidates.keys())
    max_lex = max((c.score for c in lexical_candidates.values()), default=1.0) or 1.0
    max_sem = max((c.score for c in semantic_candidates.values()), default=1.0) or 1.0
    rare_matches = set()
    if fusion_mode == "lexical_blend" and rare_terms and lexical_term_matches:
        rare_matches = {path for path in lexical_candidates
                        if not rare_terms.isdisjoint(lexical_term_matches.get(path, ()))}
    if any(path.startswith("raw/") for path in rare_matches):
        max_lex = max(lexical_candidates[path].score for path in rare_matches) or 1.0
    else:
        rare_matches.clear()

    # Closely spaced cosine values otherwise award nearly the same
    # bonus to the first and last vector candidates. Retain a floor on
    # the spread so that tiny numerical differences cannot dominate.
    sem_floor = 0.0
    if calibrate_semantic and len(semantic_candidates) >= 4:
        sem_floor = min(max_sem * .95, min(c.score for c in semantic_candidates.values()))

    ref_day = today or date.today()
    use_recency = recency_weight > 0.0 and bool(doc_dates)
    pool: list[RankedCandidate] = []
    for path in all_paths:
        lex = lexical_candidates.get(path)
        sem = semantic_candidates.get(path)
        lex_raw = lex.score if lex else 0.0
        sem_raw = sem.score if sem else 0.0
        lex_norm = min(1.0, lex_raw / max_lex) if lex_raw > 0.0 else 0.0
        if rare_matches and path not in rare_matches:
            # Matching only shared words should not swamp exact raw evidence.
            lex_norm *= _RARE_TERM_MISS_WEIGHT
        sem_norm = (sem_raw - sem_floor) / (max_sem - sem_floor) if sem_raw > 0.0 else 0.0

        if fusion_mode == "vector_backbone":
            # No-fuse: preserve pure semantic ranking; lexical-only items stay strictly below semantic hits.
            if sem_raw > 0.0:
                score = sem_raw
                source = sem.source
            else:
                score = lex_norm * 0.01
                source = lex.source if lex else "lexical_scan"
        elif fusion_mode == "lexical_blend":
            # High-IDF / identifier query: blend normalized semantic + lexical with exact lexical lift.
            score = ((1 - lexical_weight) * sem_norm) + (lexical_weight * lex_norm)
            if sem and lex:
                source = sem.source
            elif sem:
                source = sem.source
            else:
                source = lex.source if lex else "lexical_scan"
        else:
            score = lex_raw
            source = lex.source if lex else "lexical_scan"

        if score <= 0.0:
            continue

        doc_date = (doc_dates.get(path, "") if doc_dates else "") or ""
        if use_recency:
            parsed_day = _parse_iso_day(doc_date)
            if parsed_day is not None:
                age_days = max(0, (ref_day - parsed_day).days)
                decay = 2.0 ** (-age_days / _RECENCY_HALF_LIFE_DAYS)
                score *= 1.0 + recency_weight * decay
            else:
                # Keep undated wiki/note pages neutral rather than penalizing them against dated mail.
                score *= 1.0 + recency_weight * 0.5

        title = (sem.title if sem else "") or (lex.title if lex else "") or doc_titles.get(path, path)
        snippet = (lex.snippet if lex and lex.snippet else "") or (sem.snippet if sem and sem.snippet else "") or doc_snippets.get(path, "")
        pool.append(
            RankedCandidate(
                path=path,
                title=title,
                score=score,
                source=source,
                snippet=snippet,
                origin="primary",
                semantic_score=sem_raw,
                lexical_score=lex_raw,
                date=doc_date,
            )
        )

    pool.sort(key=lambda item: (-item.score, item.path))
    if rerank:
        _rerank_passages(pool, terms, limit)
    primary_cut = pool[:limit]

    # Seed-based Local Page<->Link PPR (top-ranked primary hits with rank-decay weights).
    seed_slice = [c for c in pool[:4] if c.score > 0.0]
    seed_weights = {c.path: 1.0 / (idx ** 1.5) for idx, c in enumerate(seed_slice, start=1)}
    excluded_primary = {c.path for c in primary_cut[: max(1, limit - 1)]}
    ppr = compute_local_ppr(
        seed_weights,
        adjacency,
        excluded_primary=excluded_primary,
        min_confidence_ratio=ppr_min_confidence,
    )

    selected = list(primary_cut)
    bridge_path: str | None = None
    if (
        ppr.qualified
        and ppr.top_novel_path
        and limit >= 3
        and (has_semantic or len(pool) >= limit)
        and ppr.top_novel_path in doc_titles
    ):
        bridge_path = ppr.top_novel_path
        existing_by_path = {c.path: c for c in pool}
        existing = existing_by_path.get(bridge_path)
        bridge_score = existing.score if existing else max(0.001, (selected[-1].score if selected else 0.1) * 0.85)
        bridge_cand = RankedCandidate(
            path=bridge_path,
            title=existing.title if existing else doc_titles.get(bridge_path, bridge_path),
            score=bridge_score,
            source="ppr_bridge",
            snippet=(existing.snippet if existing and existing.snippet else doc_snippets.get(bridge_path, "")),
            origin="graph_bridge",
            ppr_score=ppr.top_novel_score,
            semantic_score=existing.semantic_score if existing else 0.0,
            lexical_score=existing.lexical_score if existing else 0.0,
        )
        # Remove bridge if already present at the tail, then reserve the last slot.
        selected = [c for c in selected if c.path != bridge_path]
        if len(selected) >= limit:
            selected = selected[: limit - 1]
        selected.append(bridge_cand)

    # SCR-Lite multi-anchor coverage swap.
    anchors = extract_query_anchors(query, doc_titles)
    final_selected, missing_entities, scr_swaps = apply_scr_lite(
        selected,
        pool,
        anchors,
        limit=limit,
        floor_ratio=scr_floor_ratio,
    )

    return SleekOutcome(
        candidates=final_selected[:limit],
        fusion_mode=fusion_mode,
        mean_norm_idf=mean_norm_idf,
        max_norm_idf=max_norm_idf,
        rare_terms=tuple(term for term in idfs if term in rare_terms),
        ppr_qualified=ppr.qualified,
        ppr_confidence_ratio=ppr.confidence_ratio,
        ppr_bridge_path=bridge_path,
        matched_anchors=[a.label for a in anchors],
        missing_matched_entities=missing_entities,
        scr_swaps=scr_swaps,
    )
