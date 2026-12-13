#!/usr/bin/env python3
"""Measure retrieval and evidence checks over a disposable, pinned copy of real project docs."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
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
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding  # noqa: E402
from studio.core.passage_index import passage_blocks  # noqa: E402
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
    if args.work_root:
        root = args.work_root.resolve(strict=True)
        yield root, {"total": len(UnifiedRetrieval(root).inventory()), "source": "work"}
        return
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


class _RankDiagnostics:
    """Observe each labeled search once, after ranking. Never retain the candidate lists."""

    def __init__(self, rows):
        self.pending = {q["query"]: set(q["expected_paths"]) for q in rows}
        self.stage = {}
        self.vector_hits = {"rank1": 0, "within5": 0, "anyCandidate": 0}

    def observe(self, query, *, scanned, lexical, semantic):
        expected = self.pending.pop(query, None)
        if not expected:
            return
        rank = next((i for i, path in enumerate(semantic, 1) if path in expected), None)
        if rank is not None:
            self.vector_hits["rank1"] += rank == 1
            self.vector_hits["within5"] += rank <= 5
            self.vector_hits["anyCandidate"] += 1
        if rank is not None or not expected.isdisjoint(lexical):
            self.stage[query] = "candidateOutsideTop5"
        elif not expected.isdisjoint(scanned):
            self.stage[query] = "scannedNotCandidate"
        else:
            self.stage[query] = "outsideScan"

    def report(self, rows, details):
        # A graph bridge may reach the top five even without a lexical or vector hit.
        self.pending.clear()
        misses = {"rank2To5": 0, "candidateOutsideTop5": 0, "scannedNotCandidate": 0, "outsideScan": 0}
        for q, result in zip(rows, details, strict=True):
            if not result["top1"]:
                key = "rank2To5" if result["recall"] else self.stage.get(q["query"], "outsideScan")
                misses[key] += 1
        return {"top1Misses": misses, "vectorHits": self.vector_hits}


def _triage(graph, rows, inventory):
    counts = Counter()
    buckets = defaultdict(Counter)
    reasons = Counter()
    supported_checked = supported_complete = 0
    missing_doc = missing_excerpt = 0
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
        if decision["status"] == "supported" and q.get("expected_evidence"):
            supported_checked += 1
            # One outcome per question. A missing source takes precedence over a clipped quote.
            quotes = q["expected_evidence"]
            if any(item["path"] not in excerpts for item in quotes):
                missing_doc += 1
            elif any(item["text"] not in excerpts[item["path"]].excerpt for item in quotes):
                missing_excerpt += 1
            else:
                supported_complete += 1
    return {"questions": len(rows), "counts": dict(counts), "byBucket": dict(buckets), "reasons": dict(reasons),
            "supportedQuoteChecks": supported_checked, "supportedWithAllQuotes": supported_complete,
            "supportedMissingDocument": missing_doc, "supportedMissingExcerpt": missing_excerpt}


def _work_questions(file: Path, inventory) -> list[dict]:
    """Resolve only inventoried paths, and require a verbatim quote for each target."""
    rows = _questions(file)
    for n, row in enumerate(rows):
        row.setdefault("id", str(n))
        row.setdefault("family", "work")
        row.setdefault("bucket", "work")
    validate_splits([], rows, inventory)
    for row in rows:
        # Private labels may retain character ranges and checksums instead
        # of copying source passages outside their original repositories.
        if "evidence_ranges" in row:
            ranges = row["evidence_ranges"]
            if "expected_evidence" in row or not isinstance(ranges, list):
                raise ValueError("Choose one evidence format")
            quotes = []
            for span in ranges:
                if not isinstance(span, dict) or span.get("path") not in row["expected_paths"]:
                    raise ValueError("Unknown range target")
                text = inventory[span["path"]].read_text(encoding="utf-8")
                start, end = span.get("start"), span.get("end")
                if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
                    raise ValueError("Invalid evidence range")
                quote = text[start:end]
                if not quote.strip() or hashlib.sha256(quote.encode()).hexdigest() != span.get("sha256"):
                    raise ValueError("The original quote has changed")
                quotes.append({"path": span["path"], "text": quote})
            if {item["path"] for item in quotes} != set(row["expected_paths"]):
                raise ValueError("Missing range for a labeled document")
            row["expected_evidence"] = quotes
        if not row.get("expected_evidence") or any(
            item["text"] not in inventory[item["path"]].read_text(encoding="utf-8")
            for item in row["expected_evidence"]
        ):
            raise ValueError("Expected a literal supporting quote from every labeled document")
    return rows


def token_coverage(root: Path, rows: list[dict]) -> dict:
    """Count literal labels inside a single actual model input, independently of ranking."""
    wanted = defaultdict(set)
    for row in rows:
        for item in row.get("expected_evidence", []):
            wanted[item["path"]].add(item["text"])
    mod = WikiBootstrapBinding._load_module(root)
    if mod is None:
        raise ValueError("Missing ONNX binding")
    primary, overflow = set(), set()
    inventory = UnifiedRetrieval(root).inventory()

    def credit(path, text, found):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        found.update((path, quote) for quote in wanted[path] if quote in text)

    config = mod.resolve_onnx_config(root, argparse.Namespace())
    with closing(mod.open_current_index(root)) as conn, closing(mod.provider_from_config(config)) as provider:
        provider._load()
        tokenizer = provider._tokenizer
        prefix = provider.document_prefix
        conn.execute("BEGIN")
        dims = None
        for row in conn.execute("""
            SELECT p.path,c.content,e.dimensions FROM chunks c
            JOIN documents d ON d.id=c.document_id JOIN pages p ON p.id=d.page_id
            JOIN chunk_embeddings e ON e.chunk_id=c.id AND e.chunk_hash=c.content_hash
            WHERE e.model_identity=? AND e.tokenizer_identity=? AND e.preprocessing_identity=?
        """, (provider.model_identity, provider.tokenizer_identity, provider.preprocessing_identity)):
            dims = row["dimensions"]
            if row["path"] in wanted:
                encoded = tokenizer.encode(prefix + row["content"])
                limit = provider._fixed_width or provider.max_sequence_length
                end = max((b for _, b in encoded.offsets[:limit]), default=0) - len(prefix)
                credit(row["path"], row["content"][:max(0, end)], primary)
        if dims is None:
            raise ValueError("No matching primary vectors")
        pages = {}
        for block in passage_blocks(conn, provider, dims, 1024):
            for row in block:
                path = row["path"]
                if path not in wanted:
                    continue
                if path not in pages:
                    pages[path] = inventory[path].read_bytes()
                text = pages[path][row["byte_start"]:row["byte_end"]]
                if hashlib.sha256(text).hexdigest() != row["passage_hash"]:
                    raise ValueError("Stale passage reference")
                credit(path, text.decode(), overflow)
        provider.verify_artifacts(before_use=True)
    labels = [(q["path"], q["text"]) for row in rows for q in row.get("expected_evidence", [])]
    return {"quotes": len(labels), "primary": sum(x in primary for x in labels),
            "combined": sum(x in primary or x in overflow for x in labels)}


def measure(root: Path, split: str, profiles: list[str], *, live: int = 0, negatives: bool = False,
            questions: Path | None = None, private: bool = False, coverage: bool = False):
    if split not in ("train", "holdout") or not profiles or not 0 <= live <= 48:
        raise ValueError("Invalid evaluation settings")
    inventory = UnifiedRetrieval(root).inventory()
    if questions:
        private = True
        rows = _work_questions(questions, inventory)
        split = "work"
    else:
        train, held = (_questions(LABELS / f"{part}.jsonl") for part in ("train", "holdout"))
        validate_splits(train, held, inventory)
        rows = train if split == "train" else held
    audits = {}
    if negatives:
        for key, name in (("chatUnanswerable", "unanswerable"), ("chatNegativeAudit", "negative_audit"),
                          ("chatWarningAudit", "warning_audit")):
            audits[key] = [json.loads(line) for line in (LABELS / f"{name}.jsonl").read_text().splitlines()]
    queries = [q["query"] for group in (rows, *audits.values()) for q in group]
    start = perf_counter()
    # Share up to 40 distinct pages, then slice to each search's live candidate budget.
    vectors = prepare_semantic(root, queries, 20 if "ko_precision" in profiles and len(inventory) > 400 else 8)
    prepared_ms = round((perf_counter() - start) * 1000, 2)
    output = {"split": split, "questions": len(rows), "rerank": False, "topK": 5,
              "semanticPrepMs": prepared_ms, "profiles": {}}
    if coverage:
        output["tokenCoverage"] = token_coverage(root, rows)
    for name in profiles:
        diagnostics = _RankDiagnostics(rows)
        retrieval = UnifiedRetrieval(root, profile=name, rerank=False,
                                     candidate_observer=diagnostics.observe,
                                     semantic_search_fn=lambda query, count: vectors[query][:count])
        graph = WikiChatGraph(retrieval, CallableLLMClient(no_model))
        inventory = retrieval.inventory()
        details = []
        metrics = _evaluate(graph, rows, 5, inventory=inventory, details=details)
        if metrics["onnxUsedQueries"] != len(rows):
            raise ValueError("Expected actual ONNX candidates on every labeled query")
        output["profiles"][name] = report = {"retrieval": metrics, **diagnostics.report(rows, details)}
        misses = [s["id"] for s in details if s["quotes"] and s["found"] < s["quotes"]]
        if private:
            report["allQuoteMissCount"] = len(misses)
        else:
            report["allQuoteMissIds"] = misses
        for key, group in {"chatAnswerable": rows, **audits}.items():
            report[key] = _triage(graph, group, inventory)
            if private:
                report[key].pop("byBucket")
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
    p.add_argument("--work-root", type=Path, help="Read an indexed local corpus and report aggregates only")
    p.add_argument("--questions", type=Path, help="Use private JSONL questions with literal quotes in --work-root")
    p.add_argument("--prepared", type=Path, help="Read an identical pre-indexed temporary benchmark folder")
    p.add_argument("--size", type=int, help="Total pages, 0 for the original 48 only")
    p.add_argument("--profile", action="append", choices=tuple(PROFILES))
    p.add_argument("--split", choices=("train", "holdout"))
    p.add_argument("--token-coverage", action="store_true", help="Check full quotes in primary and overflow inputs")
    p.add_argument("--negative", action="store_true", help="Also measure unanswerable questions")
    p.add_argument("--live", type=int, default=0, help="Run a separate live latency sample of up to 48 questions")
    args = p.parse_args()
    if args.work_root and (args.prepared or args.size is not None):
        p.error("--work-root cannot be combined with --prepared or --size")
    if args.questions and (not args.work_root or args.split):
        p.error("--questions requires --work-root and replaces --split")
    args.size = args.size or 0
    defaults = ["ko_technical", "ko_precision"] if args.work_root else ["ko_graph", "ko_technical"]
    try:
        with staged(args) as (root, manifest):
            result = measure(root, args.split or "train", args.profile or defaults, live=args.live,
                             negatives=args.negative, questions=args.questions, private=bool(args.work_root),
                             coverage=args.token_coverage)
            print(json.dumps({"corpus": manifest, **result}, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        if args.work_root:
            p.error("Check the work corpus, ONNX index, and labels including their exact supporting quotes")
        p.error(str(exc))


if __name__ == "__main__":
    main()
