#!/usr/bin/env python3
"""Unified launcher entrypoint for DocTology Studio v2.

Keeps legacy dashboard/ untouched while providing a direct CLI entrypoint:
  python3 scripts/run_studio.py --root . --open
  python3 scripts/run_studio.py --root . --lint
"""
from __future__ import annotations

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if __name__ == "__main__":
    try:
        from studio.__main__ import main
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] != "langgraph":
            raise
        sys.exit(f'Studio v2 requires LangGraph. Run "{sys.executable}" -m pip install -r '
                 f'"{_REPO_ROOT / "requirements-studio.txt"}"')
    sys.exit(main())
