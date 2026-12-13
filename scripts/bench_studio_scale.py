#!/usr/bin/env python3
"""Measure retrieval and evidence checks over a disposable, pinned copy of real project docs."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
from math import ceil
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bench_studio_v2 import _evaluate, _questions  # noqa: E402
from scripts.prepare_studio_index import prepare  # noqa: E402
from scripts.studio_scale_corpus import stage_corpus  # noqa: E402
from scripts.tune_studio_search import validate_splits  # noqa: E402
from studio.core.eval_vectors import prepare_semantic  # noqa: E402
from studio.core.evidence_check import assess_evidence  # noqa: E402
from studio.core.llm import CallableLLMClient  # noqa: E402
from studio.core.onnx_config import load_onnx_config_state  # noqa: E402
from studio.core.retrieval import UnifiedRetrieval  # noqa: E402
from studio.core.search_profiles import PROFILES  # noqa: E402
from studio.graphs.chat_graph import WikiChatGraph  # noqa: E402
from studio.graphs.state import ChatState  # noqa: E402

LABELS = ROOT / "benchmarks/studio_real"
REVISION = "4597f50abe22e2a6ec010b17e82099eb842852fc"


def no_model(_request):
    raise AssertionError("Evaluation must not invoke an LLM")


@contextmanager
def staged(args):
    """A prebuilt fixture may be reused only after checking the inventory and corpus fingerprint."""
    with TemporaryDirectory(prefix="studio-scale-") as tmp:
        workspace = Path(tmp).resolve()
        manifest = stage_corpus(workspace, args.size, revision=REVISION)
        if args.prepared:
            root = args.prepared.resolve(strict=True)
            inv = UnifiedRetrieval(root).inventory()
            digest = hashlib.sha256()
            for rel, path in inv.items():
                digest.update(rel.removeprefix("wiki/").encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
            if digest.hexdigest() != manifest["sha256"]:
                raise ValueError("The prepared corpus differs from the pinned benchmark")
        else:
            root = workspace
            settings = load_onnx_config_state(args.model_from.resolve())
            if not settings["configured"]:
                raise ValueError("Select a workspace with an ONNX model using --model-from")
            manifest["index"] = prepare(root, settings)
        yield root, manifest


def _triage(graph, rows, inventory):
    counts = Counter()
    buckets = defaultdict(Counter)
    reasons = Counter()
    for q in rows:
        state = ChatState("check", str(graph.retrieval.workspace_root), "wiki", "offline", q["query"])
        graph.classify_query(state)
        hints = {}
        graph.hybrid_retrieve(state, hints=hints, inventory=inventory)
        _, excerpts, _ = graph.read_and_expand(state, inventory=inventory, hints=hints)
        decision = assess_evidence(q["query"], excerpts, intent=state.intent)
        counts[decision["status"]] += 1
        buckets[q["bucket"]][decision["status"]] += 1
        reasons[decision["reason"]] += 1
    return {"questions": len(rows), "counts": dict(counts), "byBucket": dict(buckets), "reasons": dict(reasons)}


def measure(root: Path, split: str, profiles: list[str], *, live: int = 0, negatives: bool = False):
    if split not in ("train", "holdout") or not profiles or not 0 <= live <= 48:
        raise ValueError("Invalid evaluation settings")
    train, held = (_questions(LABELS / f"{part}.jsonl") for part in ("train", "holdout"))
    validate_splits(train, held, UnifiedRetrieval(root).inventory())
    rows = train if split == "train" else held
    unseen = [json.loads(line) for line in (LABELS / "unanswerable.jsonl").read_text().splitlines()] if negatives else []
    audit = [json.loads(line) for line in (LABELS / "negative_audit.jsonl").read_text().splitlines()] if negatives else []
    queries = [q["query"] for q in rows + unseen + audit]
    start = perf_counter()
    # Retrieve 16 distinct pages once. Truncate to the live size for k=5
    # quality checks or k=8 chat checks. Never provide labels to the retriever.
    vectors = prepare_semantic(root, queries, 8)
    prepared_ms = round((perf_counter() - start) * 1000, 2)
    output = {"split": split, "questions": len(rows), "rerank": False, "topK": 5,
              "semanticPrepMs": prepared_ms, "profiles": {}}
    for name in profiles:
        retrieval = UnifiedRetrieval(root, profile=name, rerank=False,
                                     semantic_search_fn=lambda query, count: vectors[query][:count])
        graph = WikiChatGraph(retrieval, CallableLLMClient(no_model))
        inventory = retrieval.inventory()
        details = []
        metrics = _evaluate(graph, rows, 5, inventory=inventory, details=details)
        if metrics["onnxUsedQueries"] != len(rows):
            raise ValueError("Expected actual ONNX candidates on every labeled query")
        output["profiles"][name] = report = {"retrieval": metrics,
            "allQuoteMissIds": [s["id"] for s in details if s["quotes"] and s["found"] < s["quotes"]],
            "chatAnswerable": _triage(graph, rows, inventory)}
        if unseen:
            report["chatUnanswerable"] = _triage(graph, unseen, inventory)
            report["chatNegativeAudit"] = _triage(graph, audit, inventory)
        if live:
            # Include a fresh filesystem walk, model loading, inference, all
            # SQLite probes and excerpt reads. The batch scorer is not used.
            current = UnifiedRetrieval(root, profile=name, rerank=False)
            sample = rows[::max(1, len(rows)//live)][:live]
            actual = []
            live_metrics = _evaluate(WikiChatGraph(current, CallableLLMClient(no_model)), sample, 5, details=actual)
            expected = {x["id"]: x for x in details}
            if live_metrics["onnxUsedQueries"] != len(sample) or any(
                any(d[k] != expected[d["id"]][k] for k in ("top1", "recall", "mrr", "found"))
                for d in actual
            ):
                raise ValueError("Live and batched retrieval differ")
            times = sorted(x["ms"] for x in actual)
            report["live"] = {"queries": len(times), "p50Ms": round(statistics.median(times), 2),
                              "p95Ms": times[ceil(len(times)*.95)-1], "includesInference": True}
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-from", type=Path, default=ROOT)
    p.add_argument("--prepared", type=Path, help="Read an identical pre-indexed temporary benchmark folder")
    p.add_argument("--size", type=int, default=0, help="Total pages, 0 for the original 48 only")
    p.add_argument("--profile", action="append", choices=tuple(PROFILES))
    p.add_argument("--split", choices=("train", "holdout"), default="train")
    p.add_argument("--negative", action="store_true", help="Also measure unanswerable questions")
    p.add_argument("--live", type=int, default=0, help="Run a separate live latency sample of up to 48 questions")
    args = p.parse_args()
    try:
        with staged(args) as (root, manifest):
            result = measure(root, args.split, args.profile or ["ko_graph", "ko_technical"],
                             live=args.live, negatives=args.negative)
            print(json.dumps({"corpus": manifest, **result}, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    main()
