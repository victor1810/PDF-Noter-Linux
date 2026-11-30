#!/usr/bin/env bash
# Prepare a local virtual environment for running PDF Noter from sources.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 not found. Install it: sudo apt install python3 python3-venv" >&2
    exit 1
fi

python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

echo
echo "Ready. Run: ./run.sh [file.pdf ...]"
echo "For OCR:   sudo apt install tesseract-ocr tesseract-ocr-rus"
echo "For scan:  sudo apt install sane-utils"
