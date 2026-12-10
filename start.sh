#!/usr/bin/env bash
# Double-click (or run ./start.sh): opens the PDF Parts Extractor menu.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY="$(command -v python3 || command -v python || true)"
[ -z "$PY" ] && [ -x .venv/bin/python ] && PY=.venv/bin/python
if [ -z "$PY" ]; then
    echo "Python 3 was not found. Install it (e.g. sudo apt install python3 python3-venv)."
    read -r -p "Press Enter to close..."; exit 1
fi
exec "$PY" start.py
