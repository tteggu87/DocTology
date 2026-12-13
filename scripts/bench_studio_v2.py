#!/usr/bin/env python3
"""Evaluate Studio's live retrieval and citation checks without invoking an LLM.

JSONL fields: query, expected_paths, optional required_all, expected_pages
(["wiki/x.md#page-2"]), expected_evidence ([{"path":"wiki/x.md","text":"exact quote"}]),
expected_table_rows ([{"path":"wiki/x.md",
"cells":["Seoul","100"]}]), invalid_citations (["wiki/x.md#page-999"]).
The optional semantic_scores used by the separate ranking fixture are ignored.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from math import ceil
from pathlib import Path
import statistics
import sys
from time import perf_counter
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Support direct invocation from a checkout without installing the repository as a package.
from scripts.bench_wiki_query import DEFAULT_CORPUS, DEFAULT_QUERIES, _eval_query_metrics  # noqa: E402
from studio.core.llm import CallableLLMClient  # noqa: E402
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding  # noqa: E402
from studio.graphs.chat_graph import WikiChatGraph  # noqa: E402
from studio.graphs.state import ChatState  # noqa: E402


def resolve_ranges(rows, inventory):
    """Check private quote hashes against admitted sources without copying them into reports."""
    for row in rows:
        # Private labels may retain character ranges and checksums instead
        # of copying source passages outside their original repositories.
        if "evidence_ranges" in row:
            ranges = row["evidence_ranges"]
            if "expected_evidence" in row or not isinstance(ranges, list):
                raise ValueError("Choose one evidence format")
            quotes = []
            for span in ranges:
                if (not isinstance(span, dict) or span.get("path") not in row["expected_paths"]
                        or span["path"] not in inventory):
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


def _questions(file: Path) -> list[dict]:
    questions = []
    for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        q = json.loads(line)
        if not isinstance(q, dict) or not isinstance(q.get("query"), str) or not q["query"].strip():
            raise ValueError(f"Missing query on line {number}")
        for field in ("expected_paths", "required_all", "expected_pages", "invalid_citations"):
            entries = q.get(field, [])
            if (not isinstance(entries, list) or (field == "expected_paths" and not entries)
                    or not all(isinstance(e, str) and e.strip() for e in entries)):
                raise ValueError(f"Invalid {field} on line {number}")
            if field in {"expected_pages", "invalid_citations"}:
                if not all(e.count("#") == 1 and all(e.split("#")) for e in entries):
                    raise ValueError(f"Expected path#anchor in {field} on line {number}")
        rows = q.get("expected_table_rows", [])
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get("path"), str)
            and isinstance(row.get("cells"), list) and row["cells"]
            and all(isinstance(cell, str) for cell in row["cells"]) for row in rows
        ):
            raise ValueError(f"Invalid expected_table_rows on line {number}")
        if set(q.get("expected_pages", [])) & set(q.get("invalid_citations", [])):
            raise ValueError(f"Conflicting citation labels on line {number}")
        if "expected_evidence" in q:
            evidence = q["expected_evidence"]
            if (not isinstance(evidence, list) or not evidence
                    or not all(isinstance(e, dict) and isinstance(e.get("path"), str)
                               and isinstance(e.get("text"), str) and e["text"].strip() for e in evidence)
                    or {e["path"] for e in evidence} != set(q["expected_paths"])):
                raise ValueError(f"Each expected document needs a supporting quote on line {number}")
        questions.append(q)
    if not questions:
        raise ValueError("At least one labeled query is required")
    return questions


def _table_match(excerpt: str, cells: list[str]) -> bool:
    # Match a complete Markdown row, never a collection of unrelated numbers.
    return any(line.startswith("|") and line.endswith("|")
               and [value.strip() for value in line[1:-1].split("|")] == cells
               for line in map(str.strip, excerpt.splitlines()))


def _evaluate(graph: WikiChatGraph, questions: list[dict], limit: int, *, observations: list | None = None,
              details: list | None = None, inventory=None, assess=None) -> dict:
    ranks, times, sizes = [], [], []
    pages = page_hits = tables = table_hits = negatives = false_hits = 0
    onnx = limited = errors = 0
    coverage = []
    exact_checks = exact_hits = all_checks = all_hits = 0
    for q in questions:
        start = perf_counter()
        current = inventory if inventory is not None else graph.retrieval.inventory()
        result = graph.retrieval.search(q["query"], limit=limit, inventory=current)
        paths = [item.path for item in result.candidates]
        state = ChatState("benchmark", str(graph.retrieval.workspace_root), "wiki", "offline", q["query"])
        graph.classify_query(state)
        state.candidate_paths = paths
        state.retrieval_usage["candidateChars"] = result.metadata.get("candidateChars", {})
        # The evaluated read set is exactly the top K. Do not credit off-list link expansion.
        state.budget.max_docs = len(paths)
        _, excerpts, _ = graph.read_and_expand(
            state, hints={c.path: c.passage or c.snippet for c in result.candidates}, inventory=current,
        )
        times.append((perf_counter() - start) * 1000)
        sizes.append(state.budget.used_chars)
        ranks.append(_eval_query_metrics(paths, q["expected_paths"], required_all=q.get("required_all")))
        expected = set(q["expected_paths"])
        coverage.append(len(expected.intersection(excerpts)) / len(expected))
        quotes = q.get("expected_evidence", [])
        found = sum(e["path"] in excerpts and e["text"] in excerpts[e["path"]].excerpt for e in quotes)
        if quotes:
            exact_checks += len(quotes)
            exact_hits += found
            all_checks += 1
            all_hits += int(found == len(quotes))
        if details is not None:
            details.append({
                "id": q.get("id"), "bucket": q.get("bucket"), "top1": ranks[-1][0],
                "recall": ranks[-1][1], "mrr": ranks[-1][2],
                "quotes": len(quotes), "found": found, "ms": round(times[-1], 3),
                "evidence": assess(q["query"], excerpts, intent=state.intent)["status"] if assess else None,
            })
        onnx += bool(result.metadata.get("onnxUsed"))
        limited += bool(result.metadata.get("scanLimited"))
        errors += bool(result.warnings or state.warnings)
        for row in q.get("expected_table_rows", []):
            tables += 1
            source = excerpts.get(row["path"])
            table_hits += bool(source and _table_match(source.excerpt, row["cells"]))
        for positive, field in ((True, "expected_pages"), (False, "invalid_citations")):
            for link in q.get(field, []):
                path, anchor = link.split("#")
                if not positive and path not in excerpts:
                    # Not retrieving a file is not evidence its bad anchor would be caught.
                    continue
                state.draft_answer = f"[probe]({quote(path)}#{quote(anchor)})"
                graph.verify_citations(state, excerpts)
                valid = any(entry["path"] == path and entry.get("anchor") == anchor
                            for entry in state.verified_citations)
                if positive:
                    pages += 1
                    page_hits += valid
                else:
                    negatives += 1
                    false_hits += bool(state.verified_citations)
    if observations is not None:
        observations.extend(ranks)
    averages = [round(statistics.mean(column), 5) for column in zip(*ranks)]
    return {
        **dict(zip(("top1", "recallAtK", "mrr", "allEntityRecall"), averages)),
        "readCoverage": round(statistics.mean(coverage), 5),
        "evidenceChecks": exact_checks, "evidenceHits": exact_hits,
        "evidenceRecall": exact_hits / exact_checks if exact_checks else None,
        "allEvidenceRecall": all_hits / all_checks if all_checks else None,
        "pageChecks": pages, "pageRecall": page_hits / pages if pages else None,
        "tableChecks": tables, "tableRecall": table_hits / tables if tables else None,
        "negativeChecks": negatives, "falseVerifications": false_hits,
        "falseVerificationRate": false_hits / negatives if negatives else None,
        "meanReadChars": round(statistics.mean(sizes), 2), "maxReadChars": max(sizes),
        "p95Ms": round(sorted(times)[ceil(0.95 * len(times)) - 1], 2),
        "onnxUsedQueries": onnx, "scanLimitedQueries": limited, "warningQueries": errors,
    }


def run_benchmark(root: Path, queries: Path, *, limit: int = 5, require_onnx: bool = False) -> dict:
    root = root.resolve()
    if not root.is_dir() or not 1 <= limit <= 8:
        raise ValueError("A workspace directory and limit between 1 and 8 are required")
    questions = _questions(queries)
    ready = WikiBootstrapBinding.probe_onnx_status(root)["available"]
    if require_onnx and not ready:
        raise ValueError("ONNX is not ready. Check local packages, model configuration and index freshness.")
    profiles = {}
    for semantic in ([False, True] if ready else [False]):
        for rerank in (False, True):
            name = ("hybrid" if semantic else "lexical") + ("_rerank" if rerank else "")
            retrieval = UnifiedRetrieval(root, semantic_search_fn=None if semantic else lambda *_: [], rerank=rerank)
            graph = WikiChatGraph(retrieval, CallableLLMClient(lambda _: ""))
            profiles[name] = _evaluate(graph, questions, limit)

    if require_onnx and not profiles["hybrid"]["onnxUsedQueries"]:
        raise ValueError("The hybrid profile did not return any ONNX candidates")
    # Reject false approvals and ineffective semantic lanes. Prefer the simpler
    # profile on ties instead of changing configuration due to timing noise.
    has_negatives = any(q.get("invalid_citations") for q in questions)
    eligible = [name for name, m in profiles.items() if m["readCoverage"] and not m["falseVerifications"]
                and (not has_negatives or m["negativeChecks"])
                and (not name.startswith("hybrid") or m["onnxUsedQueries"])]

    def quality(name: str) -> tuple:
        return tuple(profiles[name][key] or 0 for key in
                     ("readCoverage", "allEntityRecall", "pageRecall", "tableRecall", "recallAtK", "mrr", "top1"))
    return {"totalQueries": len(questions), "limit": limit, "onnxReady": ready, "profiles": profiles,
            "recommendedProfile": max(eligible, key=quality, default=None)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--require-onnx", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = run_benchmark(args.root, args.queries, limit=args.limit, require_onnx=args.require_onnx)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Studio v2 · {result['totalQueries']} queries · k={args.limit} · ONNX ready {result['onnxReady']}")
        for name, item in result["profiles"].items():
            print(name, " ".join(f"{k}={v}" for k, v in item.items() if v is not None))
        print("Suggested profile (settings unchanged)", result["recommendedProfile"] or "none")


if __name__ == "__main__":
    main()
