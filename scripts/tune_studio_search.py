#!/usr/bin/env python3
"""Select a local search policy on train labels, then check it once on held-out families."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bench_studio_v2 import _evaluate, _questions, resolve_ranges  # noqa: E402
from scripts.prepare_studio_index import prepare  # noqa: E402
from studio.core.eval_vectors import prepare_semantic  # noqa: E402
from studio.core.llm import CallableLLMClient  # noqa: E402
from studio.core.onnx_config import load_onnx_config_state  # noqa: E402
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding  # noqa: E402
from studio.core.search_profiles import PROFILES, index_identity, load_profile, save_profile  # noqa: E402
from studio.graphs.chat_graph import WikiChatGraph  # noqa: E402

FIXTURE = ROOT / "benchmarks/studio_search"
QUALITY = ("readCoverage", "recallAtK", "allEntityRecall", "mrr", "top1", "pageRecall", "tableRecall",
           "evidenceRecall", "allEvidenceRecall")


def _key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def validate_splits(train, holdout, inventory):
    seen_ids, seen_queries, families = set(), set(), set()
    training_paths = {p for q in train for p in q["expected_paths"]}
    if training_paths.intersection(p for q in holdout for p in q["expected_paths"]):
        raise ValueError("Train and holdout cannot share an answer document")
    for group in (train, holdout):
        for q in group:
            if not all(isinstance(q.get(k), str) and q[k].strip() for k in ("id", "family", "bucket")):
                raise ValueError("Use id, family and bucket for every labeled query")
            if _key(q["id"]) in seen_ids or _key(q["query"]) in seen_queries:
                raise ValueError("Duplicate query or id in evaluation")
            seen_ids.add(_key(q["id"]))
            seen_queries.add(_key(q["query"]))
            if _key(q["family"]) in families:
                raise ValueError("Train and holdout cannot share a family")
            expected = set(q["expected_paths"])
            other = {ref.split("#")[0] for k in ("expected_pages", "invalid_citations") for ref in q.get(k, [])}
            other.update(row["path"] for row in q.get("expected_table_rows", []))
            if not expected.issubset(inventory) or not other.union(q.get("required_all", [])).issubset(expected):
                raise ValueError(f"Check expected paths and evidence for {q['id']}")
        families.update(_key(q["family"]) for q in group)


def _snapshot(root: Path) -> str:
    digest = hashlib.sha256()
    for rel, path in UnifiedRetrieval(root, profile="baseline").inventory().items():
        digest.update(rel.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _score(m: dict) -> float:
    return round(statistics.mean(m[k] for k in QUALITY if m[k] is not None), 6)


def _check(baseline: dict, candidate: dict, rows: list[dict], semantic: bool) -> list[str]:
    reasons = []
    if candidate["falseVerifications"]:
        reasons.append("false_verification")
    if any(q.get("invalid_citations") for q in rows) and (
            not candidate["negativeChecks"] or candidate["negativeChecks"] < baseline["negativeChecks"]):
        reasons.append("insufficient_negative_checks")
    if not candidate["readCoverage"] or candidate["warningQueries"] > baseline["warningQueries"]:
        reasons.append("coverage_or_warning")
    if semantic and (not candidate["onnxUsedQueries"] or candidate["onnxUsedQueries"] < baseline["onnxUsedQueries"]):
        reasons.append("missing_onnx_candidates")
    for k in QUALITY:
        if baseline[k] is not None and candidate[k] < baseline[k]:
            reasons.append(k + "_regression")
    if _score(candidate) <= _score(baseline):
        reasons.append("no_quality_gain")
    return reasons


def _measure(root, questions, names, limit, semantic):
    start = perf_counter()
    depth = max(limit, 20) if {"ko_precision", "ko_mixed"}.intersection(names) else limit
    candidates = prepare_semantic(root, [q["query"] for q in questions], depth) if semantic else {}
    prep_ms = round(1000 * (perf_counter() - start), 2)
    metrics = {}
    for name in names:
        retrieval = UnifiedRetrieval(root, profile=name, rerank=False,
                                     semantic_search_fn=lambda query, n: candidates.get(query, [])[:n])
        graph = WikiChatGraph(retrieval, CallableLLMClient(lambda _: ""))
        rows = []
        m = _evaluate(graph, questions, limit, observations=rows)
        by_bucket = defaultdict(list)
        for q, values in zip(questions, rows, strict=True):
            by_bucket[q["bucket"]].append(values)
        m["byBucket"] = {
            key: {"queries": len(values), "top1": round(statistics.mean(x[0] for x in values), 5),
                  "recallAtK": round(statistics.mean(x[1] for x in values), 5)}
            for key, values in sorted(by_bucket.items())
        }
        m["score"] = _score(m)
        metrics[name] = m
    return {"queries": len(questions), "semanticPrepMs": prep_ms, "profiles": metrics}


def tune(root: Path, train_file: Path, holdout_file: Path, *, limit: int = 5,
         require_onnx: bool = False, apply: bool = False) -> dict:
    root = root.resolve(strict=True)
    if not 1 <= limit <= 8 or not (root / "wiki").is_dir():
        raise ValueError("Choose a wiki and a limit between 1 and 8")
    training, held = _questions(train_file), _questions(holdout_file)
    inventory = UnifiedRetrieval(root).inventory()
    validate_splits(training, held, inventory)
    resolve_ranges(training + held, inventory)
    start_index, start_snapshot = index_identity(root), _snapshot(root)
    onboard = load_profile(root)["id"]
    status = WikiBootstrapBinding.probe_onnx_status(root)
    semantic = status["available"]
    if not semantic and (require_onnx or (status["modelConfigured"] and not status.get("disabled"))):
        raise ValueError("ONNX is not ready. Check model, packages and index freshness.")
    train = _measure(root, training, PROFILES, limit, semantic)
    scores = train["profiles"]
    if semantic and not scores[onboard]["onnxUsedQueries"]:
        raise ValueError("No ONNX candidates for training labels")
    for name, m in scores.items():
        m["reasons"] = [] if name == onboard else _check(scores[onboard], m, training, semantic)
    selected = max((name for name in scores if not scores[name]["reasons"]), key=lambda name: scores[name]["score"])
    # Freeze the choice. No other challengers see the holdout labels.
    holdout = _measure(root, held, dict.fromkeys([onboard, selected]), limit, semantic)
    base, best = (holdout["profiles"][k] for k in (onboard, selected))
    reasons = _check(base, best, held, semantic)
    if start_snapshot != _snapshot(root) or start_index != index_identity(root):
        raise ValueError("Corpus or index changed during evaluation")
    if apply and (len(held) < 10 or len({_key(q["family"]) for q in held}) < 2 or not best["negativeChecks"]):
        reasons.append("insufficient_holdout_for_apply")
    if apply and len(training) < 10:
        reasons.append("insufficient_training_labels")
    if apply and best["scanLimitedQueries"]:
        reasons.append("incomplete_scan")
    applied = apply and not reasons
    if applied:
        save_profile(root, selected, {
            "queries": len(held), "baselineTop1": base["top1"], "top1": best["top1"],
            "negativeChecks": best["negativeChecks"], "limit": limit, "baselineId": onboard,
            "baselineRecall": base["recallAtK"], "recall": best["recallAtK"],
            "falseVerifications": best["falseVerifications"],
        }, start_index)
    return {"baseline": onboard, "selectedOnTrain": selected, "recommendedProfile": onboard if reasons else selected,
            "applied": applied, "reasons": reasons, "limit": limit, "onnx": semantic, "rerank": False,
            "corpusSha256": start_snapshot, "train": train, "holdout": holdout}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Existing wiki, or model settings source in --demo")
    parser.add_argument("--demo", action="store_true", help="Evaluate the bundled synthetic corpus in a disposable wiki")
    parser.add_argument("--train", type=Path)
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--require-onnx", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Save only a validated improvement to the evaluated wiki")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.demo and (args.apply or args.train or args.holdout):
        parser.error("--demo uses bundled labels and never applies settings")
    if not args.demo and not (args.train and args.holdout):
        parser.error("Use --demo or specify both --train and --holdout")
    root = args.root.resolve()
    try:
        with TemporaryDirectory(prefix="studio-tuning-") as tmp:
            if args.demo:
                config = load_onnx_config_state(root)
                root = Path(tmp).resolve()
                shutil.copytree(FIXTURE / "corpus/wiki", root / "wiki")
                if config["configured"]:
                    prepare(root, config)
                args.train, args.holdout = FIXTURE / "train.jsonl", FIXTURE / "holdout.jsonl"
            result = tune(root, args.train, args.holdout, limit=args.limit,
                          require_onnx=args.require_onnx, apply=args.apply)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    for phase in ("train", "holdout"):
        print(phase, result[phase]["queries"], "questions")
        for name, m in result[phase]["profiles"].items():
            print(name, " ".join(f"{key}={m[key]}" for key in ("top1", "recallAtK", "mrr", "falseVerifications", "score")))
    print("Recommended", result["recommendedProfile"], "applied", result["applied"], *result["reasons"])


if __name__ == "__main__":
    main()
