$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) { python -m venv .venv }
. .\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -r requirements-cpu.txt
python scripts\download_models.py --model yolo11m

if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }

python dashboard\app.py
