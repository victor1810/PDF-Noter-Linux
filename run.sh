#!/usr/bin/env bash
# Run PDF Noter from the source checkout.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    ./install.sh
fi

exec .venv/bin/python src/main.py "$@"
