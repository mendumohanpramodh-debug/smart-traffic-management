# Repository Guidelines for Coding Agents and Contributors

This repository enforces automated linting, formatting, static type checking,
byte-compilation, and unit/integration tests in CI (`.github/workflows/ci.yml`).
Run all verification commands below locally before pushing changes or opening a
pull request.

## Environment Setup

Install the pinned development tooling (Ruff, Mypy, pre-commit) and CPU runtime
dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
pip install -r requirements-cpu.txt
```

Optionally install the git pre-commit hooks so checks run automatically on
commit:

```bash
pre-commit install
```

Fetch the lightweight YOLO test weights if they are not already present in
`models/`:

```bash
python scripts/download_models.py --model yolo11n
```

## Verification Commands (Matching CI)

Run every check below from the repository root and confirm all commands exit
with status `0`:

1. **Ruff lint** (configured in `pyproject.toml`):
   ```bash
   ruff check .
   ```
2. **Ruff format check**:
   ```bash
   ruff format --check .
   ```
3. **Mypy static type check** (configured in `pyproject.toml`):
   ```bash
   mypy core detection signal_control dashboard scripts main.py wsgi.py
   ```
4. **Pre-commit hooks across all files**:
   ```bash
   pre-commit run --all-files
   ```
5. **Python byte-compilation**:
   ```bash
   python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
   ```
6. **Test suite** (`pytest.ini` sets `testpaths = tests`):
   ```bash
   pytest -q
   ```

## Quality Guardrails

- Do not disable Ruff or Mypy rules globally or add blanket `# type: ignore`
  comments to suppress diagnostics; fix the underlying code or types instead.
- Auto-fix safe lint issues and reformat with:
  ```bash
  ruff check --fix .
  ruff format .
  ```
