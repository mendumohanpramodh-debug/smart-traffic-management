$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) { python -m venv .venv }
. .\.venv\Scripts\Activate.ps1

# Install locked runtime dependencies only (for tests, also install requirements-dev.txt).
pip install -r requirements-cpu.txt
python scripts\download_models.py --model yolo11m

if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }

python dashboard\app.py
