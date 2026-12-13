#!/bin/bash
HERE="$(cd -- "$(dirname -- "$0")" && pwd)" || exit 1
LAUNCHER="$HERE/scripts/run_studio.py"
if [ ! -f "$LAUNCHER" ]; then
  printf '%s\n' 'DocTology Studio v2 launcher is missing: scripts/run_studio.py'
  if [ -t 0 ]; then read -r -p 'Press Enter to close...'; fi
  exit 1
fi
PYTHON=python3
if [ -x "$HERE/.venv/bin/python" ]; then PYTHON="$HERE/.venv/bin/python"; fi
exec "$PYTHON" "$LAUNCHER" --root "$HERE" --open "$@"
