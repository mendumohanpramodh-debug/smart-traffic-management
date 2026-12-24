# Contributing to Smart Traffic Management

Thank you for your interest in contributing! This guide covers local development setup, running tests, code style, commit conventions, and the pull request checklist.

## Local Development Setup

### Prerequisites
- Python **3.11** or **3.12** (tested in CI)
- `git`
- Optional: Docker & Docker Compose for container smoke testing

### 1. Clone and create a virtual environment

```bash
git clone https://github.com/mendumohanpramodh-debug/smart-traffic-management.git
cd smart-traffic-management

python3.12 -m venv .venv
source .venv/bin/activate        # On Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-cpu.txt
```

For CUDA GPU hosts, install `requirements-gpu.txt` instead of `requirements-cpu.txt`.

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` and set at least `TRAFFIC_SECRET_KEY` (e.g. `python -c "import secrets; print(secrets.token_hex(32))"`) and `TRAFFIC_ADMIN_PASSWORD`. Never commit `.env`.

### 3. Download detector weights (optional for unit tests, required for live demo / ML tests)

```bash
python scripts/download_models.py --model yolo11n   # fast CPU model used in CI
# or for the default production model:
python scripts/download_models.py --model yolo11m
```

### 4. Run the application locally

```bash
python dashboard/app.py
# Or with Gunicorn (single worker required):
gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app
```

To run the Flask app without starting the background camera/inference worker (useful for UI, API, or template work):

```bash
TRAFFIC_DISABLE_WORKER=1 python dashboard/app.py
```

## Running Tests

The test suite uses `pytest` (configured in `pytest.ini`). Run unit and API tests with the background live worker disabled:

```bash
TRAFFIC_DISABLE_WORKER=1 pytest -q
```

Notes on testing:
- Setting `TRAFFIC_DISABLE_WORKER=1` prevents the live video capture/inference thread from starting unexpectedly during local test runs and development scripts.
- Tests marked with `@pytest.mark.ml` (or requiring model weights / `tests/sample_videos/demo.mp4`) skip automatically when weights are not present locally. Download `yolo11n` via `python scripts/download_models.py --model yolo11n` to run the full CI suite including integration tests.
- Run a specific test module while iterating:
  ```bash
  TRAFFIC_DISABLE_WORKER=1 pytest tests/test_api.py -q
  ```
- Run the same byte-compile check executed by CI (`.github/workflows/ci.yml`):
  ```bash
  python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
  ```

## Code Style & Architecture Guidelines

- **Python style**: Follow [PEP 8](https://peps.python.org/pep-0008/) with 4-space indentation, clear naming, and modern Python 3.11+ type annotations (`from __future__ import annotations`, built-in generic types like `dict[str, Any]`, `list[str]`, `X | None`).
- **Keep modules focused**:
  - `core/` — configuration loading/validation, SQLite persistence, logging, and security/auth helpers.
  - `detection/` — detector backend abstraction, YOLO11 traffic density/lane analytics, IoU tracker, and violation rules.
  - `signal_control/` — adaptive signal phase state machine.
  - `dashboard/` — Flask routes, background live worker, Jinja templates, and local static JS/CSS.
- **No per-request inference**: The web layer must only read atomic snapshots and the latest JPEG frame produced by `LiveWorker`. Do not run model inference inside Flask route handlers.
- **Single-worker invariant**: Signal state, live capture, and in-process rate limiting assume a single application worker process with threads. Keep shared state thread-safe and lock scopes narrow.
- **Zero external runtime assets**: Do not add CDN links for fonts, scripts, or stylesheets. All dashboard assets must be served locally from `dashboard/static/`.
- **Security hygiene**:
  - Protect every state-changing browser route with `@require_csrf` and appropriate `@login_required(...)` roles.
  - Always use parameterized SQLite queries in `core/db.py`.
  - Redact secrets/credentials before logging or returning configuration data (see `core/config.py`).
- **Accessibility**: Maintain keyboard navigability, `:focus-visible` outlines, semantic ARIA attributes (`role`, `aria-live`, `progressbar`, `meter`), and responsive reflow down to 320px viewports.

## Commit Conventions

We follow [Conventional Commits](https://www.conventionalcommits.org/) with optional scopes:

```text
<type>(<optional scope>): <short imperative summary>
```

Common types:
- `feat`: A new feature or capability
- `fix`: A bug fix
- `perf`: A performance improvement (e.g., `perf(detection): ...`, `perf(tracker): ...`)
- `security`: A security fix or hardening change
- `a11y`: An accessibility improvement
- `refactor`: Code restructuring without behavior change
- `docs`: Documentation-only changes
- `test`: Adding or updating tests
- `chore`: Build, CI, or maintenance tasks

Keep commit subjects concise (~72 characters), imperative ("Add ...", "Fix ..."), and focused on a single logical change.

## Pull Request Checklist

Before opening a pull request, please verify:

- [ ] **Scope**: Changes are focused on a single issue or feature with minimal blast radius.
- [ ] **Tests pass**: `TRAFFIC_DISABLE_WORKER=1 pytest -q` passes locally, and new tests are added for new behavior or bug fixes.
- [ ] **Byte-compile passes**: `python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py` succeeds without errors.
- [ ] **Security reviewed**: New endpoints enforce authentication, role checks, CSRF protection (for browser mutations), and input validation; no secrets or `.env` files are committed.
- [ ] **Accessibility preserved**: Any UI/template/CSS changes maintain contrast, focus states, ARIA semantics, and 320px reflow.
- [ ] **Documentation updated**: `README.md`, `docs/API.md`, `docs/DEPLOYMENT.md`, or `CHANGELOG.md` are updated when configuration, APIs, or user-visible behavior change.
- [ ] **Clear PR description**: Explain *what* changed, *why*, and *how it was tested* (include screenshots for UI changes).
