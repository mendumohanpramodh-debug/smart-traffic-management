# AGENTS.md

## Dependency Management

Top-level Python dependencies are declared in `.in` input files and compiled into deterministic lockfiles with `uv pip compile`:

- `requirements.in` — shared core runtime dependencies.
- `requirements-cpu.in` → `requirements-cpu.txt` — locked runtime dependencies with CPU PyTorch wheels (`https://download.pytorch.org/whl/cpu`).
- `requirements-gpu.in` → `requirements-gpu.txt` — locked runtime dependencies with CUDA 12.6 PyTorch wheels (`https://download.pytorch.org/whl/cu126`).
- `requirements-dev.in` → `requirements-dev.txt` — locked test-only dependencies (`pytest`), kept out of production runtime and Docker images.

### Local Runtime Installation

Install locked runtime dependencies only (matching `run.sh`, `run.ps1`, `run.bat`, and `Dockerfile`):

```bash
# CPU runtime
pip install -r requirements-cpu.txt

# GPU runtime (CUDA 12.6)
pip install -r requirements-gpu.txt
```

### Local Test Setup

Install the locked runtime dependencies together with `requirements-dev.txt`:

```bash
pip install -r requirements-cpu.txt -r requirements-dev.txt
python scripts/download_models.py --model yolo11n
python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
pytest -q
```

### Recompiling Lockfiles

After editing `requirements.in`, `requirements-cpu.in`, `requirements-gpu.in`, or `requirements-dev.in`, recompile the lockfiles with `uv` (preserving Python 3.11 and 3.12 compatibility):

```bash
uv pip compile --universal --python-version 3.11 --torch-backend cpu --emit-index-url --index-strategy unsafe-best-match requirements-cpu.in -o requirements-cpu.txt
uv pip compile --universal --python-version 3.11 --torch-backend cu126 --emit-index-url --index-strategy unsafe-best-match requirements-gpu.in -o requirements-gpu.txt
uv pip compile --universal --python-version 3.11 --index-strategy unsafe-best-match -c requirements-cpu.txt requirements-dev.in -o requirements-dev.txt
```

Always commit updated `.in` files together with their compiled `.txt` lockfiles.
