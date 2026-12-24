#!/usr/bin/env bash
# One-command local start for Linux/macOS.
set -euo pipefail
cd "$(dirname "$0")"

PYTHON=${PYTHON:-python3}

if [ ! -d .venv ]; then
  "$PYTHON" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

# Install locked runtime dependencies only (for tests, also install requirements-dev.txt).
pip install -r requirements-cpu.txt
python scripts/download_models.py --model yolo11m

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example - set TRAFFIC_ADMIN_PASSWORD and TRAFFIC_SECRET_KEY."
fi

exec python dashboard/app.py
