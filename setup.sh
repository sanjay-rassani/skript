#!/usr/bin/env bash
# Double-click (or run ./setup.sh): creates .venv and installs the required packages.
# ./setup.sh --fresh   deletes .venv and rebuilds it from scratch.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
    echo "Python 3 was not found. Install it (e.g. sudo apt install python3 python3-venv)."
    read -r -p "Press Enter to close..."; exit 1
fi
# Create a double-clickable "PDF Extractor.desktop" launcher for this folder.
DIR="$(pwd)"
cat > "PDF Extractor.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=PDF Extractor
Comment=Extract drawings, tables and sections from a PDF
Exec=bash "$DIR/start.sh"
Path=$DIR
Terminal=true
Icon=x-office-document
DESKTOP
chmod +x "PDF Extractor.desktop" start.sh setup.sh 2>/dev/null
exec "$PY" setup_env.py "$@"
