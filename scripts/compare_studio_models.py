#!/usr/bin/env python3
"""Compare two local embedding configurations on disposable copies of one wiki.

The baseline defaults to the active model. Both sides use the same retrieval
policy and question set. No LLM, reranker or profile promotion is involved.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, gettempdir
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bench_studio_scale import no_model  # noqa: E402
from scripts.bench_studio_v2 import _evaluate, _questions, resolve_ranges  # noqa: E402
from scripts.prepare_studio_index import prepare  # noqa: E402
from scripts.tune_studio_search import validate_splits  # noqa: E402
from studio.core.eval_vectors import prepare_semantic  # noqa: E402
from studio.core.extra_index import overflow_enabled  # noqa: E402
from studio.core.extractors import CONVERTIBLE_SOURCE_EXTS, MAX_BINARY_FILE_BYTES, extraction_issues  # noqa: E402
from studio.core.llm import CallableLLMClient  # noqa: E402
from studio.core.model_preferences import profile_name  # noqa: E402
from studio.core.onnx_config import _API_KEYS, load_onnx_config_state  # noqa: E402
from studio.core.retrieval import MAX_FILE_BYTES, UnifiedRetrieval  # noqa: E402
from studio.core.search_profiles import PROFILES, load_profile  # noqa: E402
from studio.graphs.chat_graph import WikiChatGraph  # noqa: E402


def _snapshot(root, destinations=()):
    """Read each admitted source once, preserving verified extraction pairs."""
    engine = UnifiedRetrieval(root)
    digests = {}

    def copy(relative, limit):
        path = root / relative
        if not engine._is_safe_regular_file(path, max_bytes=limit):
            raise ValueError("Unsafe or changed source")
        data = path.read_bytes()
        if len(data) > limit:
            raise ValueError("Source grew during comparison")
        digests[relative] = sha256(data).digest()
        for dest in destinations:
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)

    for rel in engine.inventory():
        copy(rel, MAX_FILE_BYTES)
        original = rel.removesuffix(".extracted.md")
        if (rel.startswith("raw/") and original != rel and Path(original).suffix.lower() in CONVERTIBLE_SOURCE_EXTS
                and not extraction_issues(root, rel)):
            # Studio rejects a companion if its original cannot be verified.
            copy(original, MAX_BINARY_FILE_BYTES)
    return digests


def _labels(file, inventory):
    rows = _questions(file)
    for i, row in enumerate(rows):
        row.setdefault("id", str(i))
        row.setdefault("family", "comparison")
        row.setdefault("bucket", "comparison")
    validate_splits([], rows, inventory)
    resolve_ranges(rows, inventory)
    for row in rows:
        for item in row.get("expected_evidence", ()):
            if item["text"] not in inventory[item["path"]].read_text(encoding="utf-8"):
                raise ValueError("Missing evidence")
    return rows


def _measure(root, config, rows, profile, passages):
    model = {key: config[key] for key in _API_KEYS.values() if key in config}
    index = prepare(root, model, passages=passages)
    start = perf_counter()
    vectors = prepare_semantic(root, [r["query"] for r in rows], 20)
    prep_ms = round((perf_counter() - start) * 1000, 2)
    engine = UnifiedRetrieval(root, profile=profile, rerank=False,
                              semantic_search_fn=lambda query, count: vectors[query][:count])
    graph = WikiChatGraph(engine, CallableLLMClient(no_model))
    metrics = _evaluate(graph, rows, 5, inventory=engine.inventory())
    if metrics["onnxUsedQueries"] != len(rows):
        raise ValueError("Expected real ONNX results for every question")
    return {"dimensions": index["dimensions"], "indexMs": index["durationMs"], "semanticPrepMs": prep_ms,
            "retrieval": metrics}


def compare(root: Path, questions: Path, candidate: str, *, baseline: str | None = None,
            profile: str | None = None, passages: bool | None = None) -> dict:
    root = root.resolve(strict=True)
    if not (root / "wiki").is_dir() or (root / "wiki").is_symlink():
        raise ValueError("Expected a wiki workspace")
    settings = load_onnx_config_state(root)
    if settings["envOverrides"]:
        raise ValueError("Unset embedding environment overrides before comparing profiles")
    baseline = profile_name(baseline) if baseline is not None else None
    candidate = profile_name(candidate)
    presets = {item["name"]: item for item in settings["profiles"]}
    if candidate not in presets or (baseline is not None and baseline not in presets):
        raise ValueError("Unknown embedding profile")
    if baseline is None and (not settings["configured"] or settings.get("disabled")):
        raise ValueError("Choose a baseline profile or enable the active model")
    if candidate == (baseline or settings.get("activeProfile")):
        raise ValueError("Choose two different profiles")
    policy = profile or load_profile(root)["id"]
    coverage = overflow_enabled(root) if passages is None else passages
    if Path(gettempdir()).resolve().is_relative_to(root):
        raise ValueError("Choose a temporary directory outside the wiki")
    with TemporaryDirectory(prefix="studio-models-") as temporary:
        dirs = [Path(temporary).resolve() / side for side in ("baseline", "candidate")]
        for dest in dirs:
            (dest / "wiki").mkdir(parents=True)
        snapshot = _snapshot(root, dirs)
        inventory = UnifiedRetrieval(dirs[0]).inventory()
        rows = _labels(questions, inventory)
        first = _measure(dirs[0], presets[baseline] if baseline else settings, rows, policy, coverage)
        second = _measure(dirs[1], presets[candidate], rows, policy, coverage)
        if snapshot != _snapshot(root):
            raise ValueError("Workspace changed during comparison")
    return {"questions": len(rows), "documents": len(inventory), "searchProfile": policy,
            "topK": 5, "passages": coverage, "rerank": False, "applied": False,
            "baseline": first, "candidate": second}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--questions", required=True, type=Path, help="Studio labeled JSONL")
    parser.add_argument("--candidate", required=True, help="Saved embedding profile")
    parser.add_argument("--baseline", help="Saved profile (defaults to current embedding model)")
    parser.add_argument("--profile", choices=tuple(PROFILES), help="Search policy for both runs")
    parser.add_argument("--passages", action=argparse.BooleanOptionalAction, default=None,
                        help="Use overflow windows (defaults to the current workspace setting)")
    args = parser.parse_args(argv)
    try:
        result = compare(**vars(args))
    except Exception:
        # The underlying loaders may include private paths and label IDs in errors.
        parser.error("Check the wiki, embedding profiles, model files, environment overrides and question labels")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
