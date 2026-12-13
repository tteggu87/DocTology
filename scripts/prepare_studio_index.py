#!/usr/bin/env python3
"""Opt in to local Studio indexing for an existing wiki without re-scaffolding it."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio.core.onnx_config import (  # noqa: E402
    _SCHEMA, load_onnx_config_state, rebuild_onnx_vectors, save_onnx_config,
)
from studio.core.retrieval import UnifiedRetrieval  # noqa: E402


def prepare(root: Path, config: dict | None = None, *, replace: bool = False, passages: bool | None = None) -> dict:
    """Create only the missing schema, optional model settings and derived SQLite state."""
    root = root.resolve(strict=True)
    if not (root / "wiki").is_dir() or (root / "wiki").is_symlink():
        raise ValueError("Select an existing wiki workspace")
    for relative in (_SCHEMA, Path("state/wiki_index.sqlite"), Path("state/retrieval_config.json")):
        path = root
        for part in relative.parts:
            path /= part
            if path.is_symlink():
                raise ValueError(f"Symlinked index path: {relative}")
    if config and (root / "state/retrieval_config.json").exists() and not replace:
        raise ValueError("Saved settings already exist. Omit the new model or use --replace-config.")
    if not config and not load_onnx_config_state(root)["configured"]:
        raise ValueError("Configure an ONNX model and tokenizer before rebuilding.")
    if config:
        for key in ("modelPath", "tokenizerPath"):
            if not config.get(key) or not (root / config[key]).is_file():
                raise ValueError(f"Missing {key}")
    schema = root / _SCHEMA
    if not schema.exists():
        script = ROOT / ".agents/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py"
        sql = runpy.run_path(str(script))["sqlite_operational_schema_sql"]()
        schema.parent.mkdir(parents=True, exist_ok=True)
        with schema.open("x", encoding="utf-8") as out:
            out.write(sql)
    if config:
        save_onnx_config(root, config)
    info = rebuild_onnx_vectors(root) if passages is None else rebuild_onnx_vectors(root, passages=passages)
    if info.get("status") != "ready":
        raise ValueError(info.get("error", "Index unavailable"))
    summary = {k: info[k] for k in ("pages", "chunks", "vectors", "dimensions", "model", "durationMs")}
    if info.get("passages"):
        summary["passages"] = info["passages"]
    if (info.get("extra") or {}).get("documents"):
        summary["extra"] = info["extra"]
        summary["vectorCoverage"] = UnifiedRetrieval(root).get_retrieval_status()["vectorCoverage"]
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--tokenizer", type=Path)
    parser.add_argument("--e5", action="store_true", help="Use E5 query and passage prefixes")
    parser.add_argument("--replace-config", action="store_true")
    parser.add_argument("--passages", action=argparse.BooleanOptionalAction, default=None,
                        help="Index overlapping overflow passages, or disable them with --no-passages")
    parser.add_argument("--probe", help="Verify an actual semantic query after rebuilding")
    args = parser.parse_args()
    if bool(args.model) != bool(args.tokenizer) or (args.e5 and not args.model):
        parser.error("Specify both --model and --tokenizer for new settings")
    config = None
    if args.model:
        config = {"modelPath": str(args.model.absolute()), "tokenizerPath": str(args.tokenizer.absolute())}
        if args.e5:
            config.update(queryPrefix="query: ", documentPrefix="passage: ")
    try:
        info = prepare(args.root, config, replace=args.replace_config, passages=args.passages)
        if args.probe:
            result = UnifiedRetrieval(args.root).search(args.probe)
            info["onnxUsed"] = result.metadata.get("onnxUsed", False)
            if not info["onnxUsed"]:
                raise ValueError("No ONNX candidates for probe. " + " ".join(result.warnings))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(info, ensure_ascii=False))


if __name__ == "__main__":
    main()
