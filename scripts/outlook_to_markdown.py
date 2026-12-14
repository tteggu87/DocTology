#!/usr/bin/env python3
"""CLI wrapper for Windows Classic Outlook -> Markdown exporter.

The canonical implementation lives in `studio.core.outlook_mail` so both the
standalone CLI and Studio v2's 이메일 tab (including packaged Windows desktop
builds) share the exact same module object, COM lifecycle, and helpers.
"""
from __future__ import annotations

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import studio.core.outlook_mail as _core  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_core.main())
else:
    sys.modules[__name__] = _core
