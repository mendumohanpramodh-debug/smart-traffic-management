@echo off
setlocal
cd /d "%~dp0"

if not exist .venv (
  python -m venv .venv
)
call .venv\Scripts\activate

python -m pip install --upgrade pip
pip install -r requirements-cpu.txt
python scripts\download_models.py --model yolo11m

if not exist .env copy .env.example .env

python dashboard\app.py
pause
