"""Optional, local-only kordoc adapter. Never resolve modules relative to a vault."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

AVAILABLE_EXTS = frozenset({".hwp", ".hwpx", ".hml", ".hwpml", ".xls", ".xlsx", ".png", ".jpg", ".jpeg", ".webp"})
_DEFAULT_PACKAGE = Path(__file__).resolve().parents[1] / "node_modules" / "kordoc"
_BRIDGE = Path(__file__).resolve().with_name("kordoc_bridge.mjs")
_TIMEOUT = 45
_MAX_INPUT = 25_000_000
_MAX_OUTPUT = 8_000_000


def _engine() -> tuple[str, str | None, Path | None]:
    configured = os.environ.get("STUDIO_KORDOC_DIR", "").strip()
    if configured.lower() == "off":
        return "kordoc-disabled", None, None
    package = Path(configured).expanduser() if configured else _DEFAULT_PACKAGE
    if getattr(sys, "frozen", False):
        bundled = Path(sys._MEIPASS) / "node" / ("node.exe" if os.name == "nt" else "node")
        node = str(bundled) if bundled.is_file() and not bundled.is_symlink() else None
        package = _DEFAULT_PACKAGE
    else:
        node = shutil.which("node")
    unavailable = ("kordoc-unavailable", None, None)
    entry = package / "dist" / "index.js"
    if not node or not package.is_absolute() or not entry.is_file():
        return unavailable
    try:
        metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return unavailable
    if not isinstance(metadata, dict) or metadata.get("name") != "kordoc":
        return unavailable
    version = metadata.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", version):
        return unavailable
    # Increment the bridge revision whenever parse options or rendering change.
    return f"kordoc-{version}-bridge2", str(Path(node).absolute()), entry


def engine_identity() -> str:
    return _engine()[0]


def extract_kordoc(path: Path, ext: str) -> dict[str, Any]:
    """Run a disposable worker on the submitted snapshot, with no model or API credentials."""
    identity, node, entry = _engine()
    if not node or entry is None:
        raise ValueError("kordoc unavailable. Install the optional Studio kordoc engine and Node.js 20+.")
    ext = ext.lower()
    if ext not in AVAILABLE_EXTS and ext != ".pdf":
        raise ValueError("Unsupported kordoc extension")
    if path.stat().st_size > _MAX_INPUT:
        raise ValueError("Document exceeds kordoc input limit")
    # Use stdin instead of handing the engine a path or the workspace. In particular,
    # parsing a byte buffer cannot implicitly open Hancom Office for DRM handling.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
    try:
        with tempfile.TemporaryDirectory() as sandbox, path.open("rb") as source:
            worker = subprocess.run(
                [node, "--max-old-space-size=384", str(_BRIDGE), str(entry), ext, str(_MAX_OUTPUT)],
                stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=sandbox,
                env={**env, "KORDOC_NO_HANCOM": "1"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=_TIMEOUT, check=True,
            )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("kordoc PARSE_TIMEOUT") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("kordoc worker failed. Check Node.js 20+ and the local engine.") from exc
    if len(worker.stdout) > _MAX_OUTPUT:
        raise ValueError("kordoc OUTPUT_TOO_LARGE")
    try:
        result = json.loads(worker.stdout)
    except ValueError as exc:
        raise ValueError("Invalid kordoc response") from exc
    if not isinstance(result, dict) or "error" in result:
        code = str(result.get("error")) if isinstance(result, dict) else ""
        raise ValueError(f"kordoc {code}" if re.fullmatch(r"[A-Z_]{1,64}", code) else "kordoc PARSE_ERROR")
    return {**result, "engine": identity}
