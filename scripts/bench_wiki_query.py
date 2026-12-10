#!/usr/bin/env python3
"""4-profile A/B benchmark harness for DocTology wiki query (Sleek v3 + SCR-Lite)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio.core.retrieval import UnifiedRetrieval, _extract_terms
from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3


DEFAULT_CORPUS = ROOT / "benchmarks" / "wiki_query" / "corpus"
DEFAULT_QUERIES = ROOT / "benchmarks" / "wiki_query" / "golden_queries.jsonl"


def _load_queries(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        items.append(json.loads(stripped))
    return items


def _rrf_merge(
    lex_paths: list[str],
    sem_paths: list[str],
    *,
    limit: int,
    k: int = 60,
) -> list[str]:
    scores: dict[str, float] = {}
    for idx, p in enumerate(lex_paths, start=1):
        scores[p] = scores.get(p, 0.0) + 1.0 / (k + idx)
    for idx, p in enumerate(sem_paths, start=1):
        scores[p] = scores.get(p, 0.0) + 1.0 / (k + idx)
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [p for p, _ in ordered[:limit]]


def _eval_query_metrics(
    ranked_paths: list[str],
    expected_paths: list[str],
    *,
    required_all: list[str] | None = None,
) -> tuple[float, float, float, float]:
    """Return (top1, recall_at_k, mrr, all_entity_recall)."""
    expected_set = set(expected_paths)
    top1 = 1.0 if ranked_paths and ranked_paths[0] in expected_set else 0.0
    hits = len(set(ranked_paths) & expected_set)
    recall = hits / max(1, len(expected_set))
    mrr = 0.0
    for idx, p in enumerate(ranked_paths, start=1):
        if p in expected_set:
            mrr = 1.0 / idx
            break
    req = set(required_all or expected_paths)
    all_ent = 1.0 if req and req.issubset(set(ranked_paths)) else 0.0
    return top1, recall, mrr, all_ent


def run_benchmark(corpus_dir: Path, queries_path: Path, *, limit: int = 5) -> dict[str, Any]:
    queries = _load_queries(queries_path)
    ret_lex = UnifiedRetrieval(corpus_dir, mode="wiki")

    profiles = ("lexical_only", "pure_vector", "naive_rrf", "sleek_v3_scr_lite")
    agg: dict[str, dict[str, Any]] = {
        prof: {
            "top1": [],
            "recall": [],
            "mrr": [],
            "all_entity": [],
            "lat_ms": [],
            "by_bucket": {},
        }
        for prof in profiles
    }

    for q in queries:
        query_text = str(q["query"])
        bucket = str(q["bucket"])
        expected_paths = list(q["expected_paths"])
        required_all = list(q.get("required_all") or expected_paths)
        sem_map: dict[str, float] = {str(k): float(v) for k, v in (q.get("semantic_scores") or {}).items()}

        def _fake_sem(_query: str, _lim: int, _sem=sem_map) -> list[dict[str, Any]]:
            return [
                {"path": path, "title": path, "semantic_score": score}
                for path, score in sorted(_sem.items(), key=lambda x: (-x[1], x[0]))
            ]

        ret_sem = UnifiedRetrieval(corpus_dir, mode="wiki", semantic_search_fn=_fake_sem)

        # 1. lexical_only
        t0 = time.perf_counter()
        res_lex = ret_lex.search(query_text, limit=limit)
        dt_lex = (time.perf_counter() - t0) * 1000.0
        lex_paths = [c.path for c in res_lex.candidates]

        # 2. pure_vector
        t0 = time.perf_counter()
        sem_ranked = [p for p, _ in sorted(sem_map.items(), key=lambda x: (-x[1], x[0]))][:limit]
        dt_sem = (time.perf_counter() - t0) * 1000.0

        # 3. naive_rrf
        t0 = time.perf_counter()
        res_lex_wide = ret_lex.search(query_text, limit=max(limit * 2, 10))
        sem_wide = [p for p, _ in sorted(sem_map.items(), key=lambda x: (-x[1], x[0]))][: max(limit * 2, 10)]
        rrf_paths = _rrf_merge([c.path for c in res_lex_wide.candidates], sem_wide, limit=limit)
        dt_rrf = (time.perf_counter() - t0) * 1000.0

        # 4. sleek_v3_scr_lite
        t0 = time.perf_counter()
        res_sleek = ret_sem.search(query_text, limit=limit)
        dt_sleek = (time.perf_counter() - t0) * 1000.0
        sleek_paths = [c.path for c in res_sleek.candidates]

        runs = {
            "lexical_only": (lex_paths, dt_lex),
            "pure_vector": (sem_ranked, dt_sem),
            "naive_rrf": (rrf_paths, dt_rrf),
            "sleek_v3_scr_lite": (sleek_paths, dt_sleek),
        }

        for prof, (paths, lat) in runs.items():
            t1, rec, mrr, all_e = _eval_query_metrics(paths, expected_paths, required_all=required_all)
            entry = agg[prof]
            entry["top1"].append(t1)
            entry["recall"].append(rec)
            entry["mrr"].append(mrr)
            entry["all_entity"].append(all_e)
            entry["lat_ms"].append(lat)
            b_entry = entry["by_bucket"].setdefault(bucket, {"top1": [], "recall": [], "mrr": [], "all_entity": []})
            b_entry["top1"].append(t1)
            b_entry["recall"].append(rec)
            b_entry["mrr"].append(mrr)
            b_entry["all_entity"].append(all_e)

    summary: dict[str, Any] = {"totalQueries": len(queries), "limit": limit, "profiles": {}}
    for prof, entry in agg.items():
        lats = sorted(entry["lat_ms"])
        p95_idx = min(len(lats) - 1, max(0, int(round(0.95 * (len(lats) - 1))))) if lats else 0
        buckets_out = {}
        for b_name, b_vals in sorted(entry["by_bucket"].items()):
            buckets_out[b_name] = {
                "count": len(b_vals["top1"]),
                "top1": round(statistics.mean(b_vals["top1"]), 4),
                "recallAtK": round(statistics.mean(b_vals["recall"]), 4),
                "mrr": round(statistics.mean(b_vals["mrr"]), 4),
                "allEntityRecall": round(statistics.mean(b_vals["all_entity"]), 4),
            }
        summary["profiles"][prof] = {
            "top1": round(statistics.mean(entry["top1"]), 4) if entry["top1"] else 0.0,
            "recallAtK": round(statistics.mean(entry["recall"]), 4) if entry["recall"] else 0.0,
            "mrr": round(statistics.mean(entry["mrr"]), 4) if entry["mrr"] else 0.0,
            "allEntityRecall": round(statistics.mean(entry["all_entity"]), 4) if entry["all_entity"] else 0.0,
            "p50Ms": round(statistics.median(lats), 3) if lats else 0.0,
            "p95Ms": round(lats[p95_idx], 3) if lats else 0.0,
            "buckets": buckets_out,
        }
    return summary


def format_markdown(summary: dict[str, Any]) -> str:
    lines = [
        f"# DocTology Wiki Query Benchmark ({summary['totalQueries']} queries, k={summary['limit']})",
        "",
        "| Profile | Top-1 | Recall@5 | MRR | All-Entity Recall | p50 (ms) | p95 (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for prof, vals in summary["profiles"].items():
        lines.append(
            f"| `{prof}` | {vals['top1']*100:.1f}% | {vals['recallAtK']*100:.1f}% | "
            f"{vals['mrr']:.4f} | {vals['allEntityRecall']*100:.1f}% | {vals['p50Ms']:.2f} | {vals['p95Ms']:.2f} |"
        )
    lines.append("")
    lines.append("## Bucket Breakdown (`sleek_v3_scr_lite` vs `pure_vector`)")
    lines.append("| Bucket | Pure Vector R@5 | Sleek v3 R@5 | Pure Vector All-Ent | Sleek v3 All-Ent |")
    lines.append("| :--- | :---: | :---: | :---: | :---: |")
    pv_b = summary["profiles"]["pure_vector"]["buckets"]
    sk_b = summary["profiles"]["sleek_v3_scr_lite"]["buckets"]
    for b_name in sorted(sk_b.keys()):
        lines.append(
            f"| `{b_name}` | {pv_b[b_name]['recallAtK']*100:.1f}% | {sk_b[b_name]['recallAtK']*100:.1f}% | "
            f"{pv_b[b_name]['allEntityRecall']*100:.1f}% | {sk_b[b_name]['allEntityRecall']*100:.1f}% |"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    summary = run_benchmark(args.corpus_dir, args.queries, limit=args.limit)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_markdown(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
