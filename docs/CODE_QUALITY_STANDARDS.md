# Code Quality Standards

This handbook defines the engineering, architecture, typing, web-layer, security,
testing, and review standards for **Smart Traffic Management**. Every pull
request must adhere to these conventions to keep the codebase maintainable,
auditable, and safe for single-node and production deployments.

---

## 1. Architecture & Layer Boundaries

The repository is organized into strict, unidirectional layers so domain logic
can be tested and reused without importing the web framework or ML runtime.

### Package Responsibilities

| Layer | Purpose | Allowed Internal Dependencies |
| --- | --- | --- |
| `core/` | Configuration loading & redaction (`config.py`), thread-safe WAL SQLite persistence (`db.py`), structured logging (`logging_setup.py`), and authentication/CSRF/RBAC/rate-limiting primitives (`security.py`). | Standard library, lightweight runtime deps (Flask auth helpers scoped to `security.py`). Must **never** import `detection/`, `signal_control/`, or `dashboard/`. |
| `signal_control/` | Adaptive phase state machine (`SmartSignalController` in `smart_signal.py`), clearance timing (`GREEN -> YELLOW -> ALL_RED`), emergency preemption, and manual override scheduling. | Standard library only (plus optional callbacks injected at construction). Must **never** import `flask`, `cv2`, `dashboard/`, or `core.db`. |
| `detection/` | Computer-vision pipeline (`base_detector.py`, `traffic_density.py`, `tracker.py`, `violations.py`, `emergency.py`) for vehicle detection, lane polygon attribution, IoU tracking, violation detection, and emergency vehicle recognition. | `core/` utilities and CV/ML libraries (lazily guarded where possible). Must **never** import `dashboard/` or `flask`. |
| `dashboard/` | Flask web application factory (`create_app` in `app.py`), modular blueprints, background live-feed worker (`worker.py`), offline video upload job manager (`jobs.py`), Jinja2 templates, and self-hosted static assets. | `core/`, `signal_control/`, `detection/`, and `main.py` orchestration entry points. |
| `scripts/` | Standalone operational and developer CLI utilities (`download_models.py`, `preview_lanes.py`, preflight/maintenance scripts). | `core/` and explicit stdlib CLI tooling (`argparse`). Must **never** start the Flask server or mutate production state silently. |
| `sdk/` | Typed client and integration helpers for external consumers communicating over the HTTP/JSON API (`X-API-Key` or session-authenticated endpoints). | Standard library / HTTP client contracts only. Must **never** import server internals (`dashboard/`, `core.db`, or `detection/`). |

### Boundary Rules

1. **No circular imports**: Dependency arrows flow strictly downward:
   `dashboard/` -> `main.py` -> (`detection/`, `signal_control/`, `core/`).
2. **No SQL in handlers or controllers**: All SQLite reads and writes go through
   `core.db.Database` methods rather than ad-hoc SQL strings in `dashboard/` or
   `signal_control/`.
3. **Callback inversion for side effects**: Domain controllers such as
   `SmartSignalController` emit events via injected `on_change` callbacks rather
   than importing `Database` directly.
4. **Thread-safety ownership**: Locks (`threading.RLock`) protect in-memory state
   transitions and are never held across blocking I/O or external callbacks
   (drain pending events inside the lock, then dispatch outside it).

---

## 2. Python Typing & Static Analysis

Static typing catches contract drift across the detection, signal, persistence,
and API layers before runtime.

### Mandatory Typing Conventions

- **Postponed evaluation**: Start every new or updated Python module with:

```python
from __future__ import annotations
```

- **Modern built-in generics (Python 3.11+)**: Use `list[str]`, `dict[str, Any]`,
  `tuple[int, int]`, and `X | None` instead of `typing.List`, `typing.Dict`,
  `typing.Tuple`, or `typing.Optional`. Import abstract protocols (`Callable`,
  `Iterable`, `Mapping`, `Sequence`, `Iterator`) from `collections.abc`.
- **Explicit public signatures**: Every public function, method, and class
  attribute must declare parameter and return annotations. Avoid bare `Any`
  unless interfacing with untyped third-party libraries (e.g., OpenCV arrays).

### Incremental `mypy.ini` Strictness

Static type checking is rolled out incrementally via `mypy.ini` so legacy code
can be tightened package-by-package without blocking unrelated work:

```ini
[mypy]
python_version = 3.11
warn_unused_configs = True
warn_redundant_casts = True
warn_unused_ignores = True
check_untyped_defs = True
no_implicit_optional = True
ignore_missing_imports = True

[mypy-signal_control.*]
disallow_untyped_defs = True
disallow_incomplete_defs = True
strict_equality = True

[mypy-core.*]
disallow_untyped_defs = True
strict_equality = True

[mypy-sdk.*]
strict = True
```

New modules in `core/`, `signal_control/`, and `sdk/` must pass strict checks
from day one; existing modules should be tightened opportunistically when
touched in dedicated cleanup PRs.

### Dataclass Payload Schemas

Prefer `@dataclass(frozen=True, slots=True)` over raw nested dictionaries for
structured payloads passed between layers (e.g., detection results, signal phase
snapshots, override requests, and RFC-7807 error objects):

```python
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SignalOverrideRequest:
    lane: str
    duration_seconds: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
```

Using immutable dataclasses makes field names self-documenting, prevents
accidental mutation across worker/request threads, and gives static analyzers
verifiable contracts.

---

## 3. Flask Blueprint Modularization Guidelines

Keep `dashboard/app.py` focused on application factory wiring (`create_app`),
extension registration, middleware, and error handlers. Feature endpoints belong
in domain-scoped Flask Blueprints (e.g., `auth`, `telemetry`, `overrides`,
`uploads`, `admin`).

### Route Scoping & Naming

- Give every blueprint an explicit name and `url_prefix` (for example,
  `Blueprint("overrides", __name__, url_prefix="/api/override")`).
- Keep route paths RESTful, pluralized for collections (`/api/violations`,
  `/api/jobs/<job_id>`), and backwards-compatible with documented endpoints in
  `docs/API.md`.
- Access shared dependencies via `current_app.extensions["traffic"]` rather than
  module-level globals so multiple isolated `create_app()` instances work
  concurrently in tests.

### Auth & CSRF Decorators

Every route must declare its access policy explicitly using decorators from
`core.security`:

- Browser views: `@login_required()` or `@login_required("operator")` /
  `@login_required("admin")`.
- Machine/JSON API routes: `@api_auth()` (viewer), `@api_auth("operator")`, or
  `@api_auth("admin")`.
- State-changing endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) accessible via
  browser sessions: apply `@require_csrf` alongside the auth decorator.
  (`X-API-Key` requests are exempt because they are not cookie-authenticated.)
- Public health endpoints (`/healthz`, `/readyz`) must never leak secrets,
  stack traces, or internal filesystem paths.

### RFC-7807 Error Responses

API error responses should follow **RFC 7807** (`application/problem+json`) with
consistent fields (`type`, `title`, `status`, `detail`, and optional `instance`
or domain-specific extensions) while preserving backwards-compatible `error`
keys where existing clients expect them:

```python
from __future__ import annotations

from flask import Response, jsonify, request


def problem_response(
    status: int,
    title: str,
    detail: str,
    *,
    problem_type: str = "about:blank",
) -> tuple[Response, int]:
    payload = {
        "type": problem_type,
        "title": title,
        "status": status,
        "detail": detail,
        "instance": request.path,
        "error": detail,
    }
    resp = jsonify(payload)
    resp.mimetype = "application/problem+json"
    return resp, status
```

### No Business Logic in Route Handlers

Route handlers are thin HTTP adapters:

1. Parse and validate request parameters, headers, and JSON/form payloads.
2. Enforce authentication, authorization, CSRF, and rate limiting.
3. Delegate domain operations to `SmartSignalController`, `Database`,
   `JobManager`, or dedicated service helpers.
4. Serialize the result or return a structured error response.

Never embed phase-timing math, video decoding loops, or raw SQL inside Flask
view functions.

---

## 4. Security, CSP & Secrets Hygiene

Smart Traffic Management is designed to run on air-gapped and municipal networks
with strict browser and operational security guarantees.

### Zero External CDN Links

- All CSS, JavaScript, fonts, icons, and chart libraries **must** be self-hosted
  under `dashboard/static/`.
- Never reference third-party CDNs (`cdnjs`, `unpkg`, `jsdelivr`, Google Fonts,
  etc.) in Jinja2 templates, stylesheets, or scripts.

### Content-Security-Policy (CSP) & Safe DOM Manipulation

- Maintain a strict `Content-Security-Policy` header in `after_request`:
  - `default-src 'self'`
  - `script-src 'self'` (no `'unsafe-inline'` and no `'unsafe-eval'`)
  - `img-src 'self' data:`
  - `connect-src 'self'`
  - `frame-ancestors 'none'`
  - `base-uri 'self'`
  - `form-action 'self'`
- Pair CSP with `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` on `/api/*` and
  authenticated views.
- **No `eval` or `innerHTML` on untrusted data**:
  - Never call `eval()`, `new Function()`, or string-based `setTimeout()` /
    `setInterval()`.
  - Never assign API payloads, filenames, usernames, or error messages to
    `element.innerHTML` or `document.write()`. Always use `textContent`,
    `document.createElement()`, and explicit attribute setters.

### Parameterized SQLite Queries

- Every SQL statement in `core/db.py` **must** use DB-API `?` parameter
  placeholders:

```python
# Good: parameterized query
conn.execute(
    "SELECT id, lane_id, type, ts FROM violations WHERE lane_id = ? ORDER BY ts DESC LIMIT ?",
    (lane_id, limit),
)
```

- Never construct SQL with f-strings, `%` formatting, or `+` concatenation for
  user-controlled values. When dynamic column or sort directions are required,
  validate against a strict static allowlist dictionary before formatting.

### Placeholder-Only `.env.example` & Secrets Hygiene

- `.env.example` may contain **only** empty values or obvious non-secret
  placeholders (e.g., `TRAFFIC_SECRET_KEY=replace-with-64-hex-characters`,
  `TRAFFIC_ADMIN_PASSWORD=`).
- Generate real secrets at deployment time using Python's `secrets` module:
  `python3 -c "import secrets; print(secrets.token_hex(32))"`.
- Never commit `.env`, private keys, API tokens, database dumps, or credentials
  in source files, tests, or documentation.
- Redact credentials embedded in camera URLs (such as RTSP basic auth) before
  logging or exposing configuration via `core.config.redact()`.

---

## 5. Testing & Determinism Standards

Tests must be fast, repeatable, offline-capable, and free of wall-clock races.

### Injectable Clocks & Deterministic State

- Time-dependent logic must accept an optional monotonic clock value or callable
  (e.g., `now: float | None = None` defaulting to `time.monotonic()`, following
  `SmartSignalController._now()`).
- Unit tests should pass explicit synthetic timestamps (`now=100.0`, `now=108.0`)
  rather than calling `time.sleep()`, eliminating flakiness on slow CI runners.
- Avoid asserting on wall-clock formatting unless the clock or timestamp is
  explicitly injected or frozen.

### CPU-First Unit Tests Without YOLO Weight Downloads

- Default unit tests must run purely on CPU (`models.device = "cpu"`) with
  `models.allow_download = False` so CI and offline developer machines never
  attempt network downloads of `.pt` weights.
- Tests that genuinely require model inference or sample videos must be marked
  with `@pytest.mark.ml` and skip cleanly when weights are absent.
- Isolate filesystem and SQLite state with pytest's `tmp_path` fixture so tests
  never write to `data/`, `logs/`, `uploads/`, or `output/`.

### `pytest --noconftest` Compatibility

`tests/conftest.py` imports `cv2` and `numpy` to provide integration fixtures
such as `tiny_video`. Pure-Python unit tests (documentation checks, config
validators, signal state-machine tests, security helpers, SDK contract tests)
must be runnable in minimal environments without OpenCV, PyYAML, or YOLO weights:

```bash
pytest --noconftest tests/test_code_quality_docs.py -v
```

To guarantee `--noconftest` compatibility:

1. Compute repository paths relative to `Path(__file__).resolve().parent.parent`
   instead of importing `ROOT` from `tests.conftest`.
2. Avoid top-level imports of heavy optional packages (`cv2`, `yaml`, `torch`,
   `ultralytics`) in pure-Python test modules.
3. Keep each pure-Python test file self-contained with stdlib + `pytest` imports.

---

## 6. PR Review Checklist

Every pull request author and reviewer should verify the following items before
merging:

- [ ] **Change Isolation**: Diff is tightly scoped to the task; no unrelated
      refactors, formatting churn, or accidental edits to existing files.
- [ ] **Byte-Compilation**: `python3 -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py` exits with status `0`.
- [ ] **Automated Tests**: Targeted unit tests pass locally (including
      `pytest --noconftest <test_file> -v` for pure-Python suites) and no
      existing assertions were weakened to mask regressions.
- [ ] **Typing & Contracts**: New Python modules include
      `from __future__ import annotations`, complete type annotations, and
      immutable dataclass schemas where structured payloads cross boundaries.
- [ ] **Security & CSP**: Zero external CDN links, no `eval`/`innerHTML` with
      untrusted data, parameterized SQLite queries only, auth + CSRF decorators
      applied to new endpoints, and no hardcoded secrets or developer machine
      paths.
- [ ] **Documentation**: Relevant docs (`docs/API.md`, `docs/DEPLOYMENT.md`,
      `docs/CODE_QUALITY_STANDARDS.md`, or `.env.example`) are updated when
      endpoints, configuration keys, or workflows change.
- [ ] **Backwards Compatibility**: Existing API routes, JSON response fields,
      SQLite schema migrations, and environment variable names remain compatible
      with prior releases unless a breaking change is explicitly documented.
