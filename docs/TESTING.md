# Testing Guide

This document explains the testing philosophy, test suite structure, local execution commands, shared fixtures and conventions, CI/CD quality gates, and troubleshooting steps for **Smart Traffic Management**.

---

## 1. Testing Philosophy & Pyramid

The test suite (`tests/`, configured via `pytest.ini`) contains **91 test functions across 11 modules**. It is designed so that core domain logic, security invariants, concurrency guarantees, and HTTP contracts run **fast, deterministically, and without external network access**, while full YOLO11 inference and browser layout checks run automatically when their optional artifacts (`models/yolo11n.pt`, `tests/sample_videos/demo.mp4`, or Playwright Chromium) are present.

```text
                        ┌───────────────────────────────────────┐
                        │  E2E ML & Browser Reflow (5 tests)    │  test_pipeline.py, test_reflow.py (Playwright)
                       ┌┴───────────────────────────────────────┴┐
                       │  Concurrency & Perf Regression (6+)     │  test_concurrency.py, compact SQL & blend tests
                      ┌┴─────────────────────────────────────────┴┐
                      │  HTTP API, Worker & A11y / CSP (27 tests) │  test_api.py, test_worker.py, test_a11y.py
                     ┌┴───────────────────────────────────────────┴┐
                     │  Security & Auth Invariants (11+ tests)     │  test_security.py + auth/CSRF/RBAC in test_api.py
                    ┌┴─────────────────────────────────────────────┴┐
                    │  Fast Unit Tests (42 tests)                   │  test_config.py, test_db.py, test_signal.py,
                    └───────────────────────────────────────────────┘  test_detection.py
```

### Coverage by Module

| Module | Tests | Layer | What It Verifies |
| --- | ---: | --- | --- |
| `tests/test_config.py` | 8 | Unit | Default config completeness, `TRAFFIC_*` env overrides, invalid JSON/polygon/timing `ConfigError` checks, `redact()` & `redact_source()` URL credential masking (18 parametrized cases), `resolve_model_path()`. |
| `tests/test_db.py` | 7 | Unit | SQLite WAL schema initialization, `ping()`, CRUD for violations/signals/lane metrics/audit/uploads, user deactivation, `purge_older_than()`, cross-connection visibility, 24h `violation_count()`, full session lifecycle (SHA-256 hashing, revocation, deactivation cascade, expiry purge). |
| `tests/test_signal.py` | 8 | Unit | Demand-based initial phase, full `GREEN -> YELLOW -> ALL_RED -> next GREEN` cycle, busy-lane extension up to `max_green`, empty-lane yield at `min_green`, emergency priority preemption and expiry, `clear_emergency()`, invalid lane rejection, non-adaptive round-robin mode. |
| `tests/test_detection.py` | 19 | Unit / Perf | `categorize()` density thresholds, ground-point lane assignment, missing-model reporting (`allow_download=False`), scalar & vectorized `_iou_matrix` equivalence and degenerate boxes, `SimpleTracker` multi-vehicle tracking & NumPy-vs-Python fallback parity, red-light stop-line crossing & de-duplication, per-lane stop lines, footpath polygons, prepared-geometry caching on resize, single-pass `cv2.addWeighted` blending and cached polygon point arrays. |
| `tests/test_security.py` | 11 | Security | PBKDF2-SHA256 roundtrip, RBAC `ROLE_ORDER` hierarchy, `RateLimiter` sliding window, CSRF token roundtrip, `UserStore` active flag & password rotation, RTSP credential redaction across `/api/status`, `/api/stats`, HTML, `LiveWorker._open()`, and CLI logs, live DB role updates, minimal cookie contents (`sid` + `csrf_token` only), logout single-session revocation & replay blocking, password-change & deactivation session revocation. |
| `tests/test_api.py` | 22 | Integration / Security / Perf / CSP | `/healthz` & `/readyz`, unauthenticated redirect/401, login & login rate limit (`429`), dashboard HTML & JSON APIs, `/metrics` via `X-API-Key`, security headers & strict CSP (`default-src 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `HttpOnly`), CSRF enforcement & RBAC on `/api/override`, `/api/users`, `/account/password`, upload type/OpenCV validation, async upload -> `/api/jobs/<id>` -> `/output/<name>`, path-traversal blocking (`404`), `?compact=1` query-count reduction (6 -> 2 and 7 -> 2 SQL `SELECT`s), `/stream` unique-frame delivery, `max_stream_clients` cap (`503` + `Retry-After`) & `/healthz` `< 50 ms` responsiveness at max stream concurrency, template ARIA attributes. |
| `tests/test_concurrency.py` | 6 | Concurrency / Perf | Non-blocking `snapshot()`, `stats()`, `set_latest_jpeg()`, and overrides during slow `detect()`, violation I/O, and DB persistence; synchronous persistence before `process_frame()` returns; `_pipeline_lock` serialization; p50 & p95 reader wait `< 5 ms` under 500 ms simulated detector; concurrent Flask API reads + overrides during live inference. |
| `tests/test_worker.py` | 1 | Integration | `LiveWorker` wall-clock pacing on `tests/sample_videos/demo.mp4` (guards against busy-loop regressions: expects `10 <= frames_read <= 90` over ~2.2 s). Skips if sample video is absent. |
| `tests/test_pipeline.py` | 3 | E2E (ML) | Full YOLO11 `process_frame()` analytics & SQLite persistence on `demo.mp4`, `process_and_render()` frame shape preservation, offline `process_video_file()` MP4 output. Module-level `skipif` when `models/yolo11n.pt` or `tests/sample_videos/demo.mp4` is absent. |
| `tests/test_a11y.py` | 4 | Frontend A11y | Login `role="alert"`, polite/assertive live regions mounted before `js/app.js` on `/`, `/upload`, and 404 pages, semantic roles & password feedback alerts on `/`, upload status/error ARIA attributes. |
| `tests/test_reflow.py` | 2 | Frontend CSS / Browser E2E | Static CSS check that `.panel` sets `min-width: 0` and `.table-wrap` sets `overflow-x: auto`; live Playwright Chromium check that `/login`, `/`, and `/upload` reflow at `320x800` (WCAG 2.2 SC 1.4.10) with zero horizontal page overflow. Skips browser test if Playwright/Chromium is unavailable. |

---

## 2. How to Run Tests Locally

### Prerequisites

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-cpu.txt
```

### Weight-Free Fast Suite (No Model Download Required)

Most of the suite runs without any YOLO weights. Two tests explicitly verify weight presence (`test_resolve_model_path_prefers_existing_weights` in `tests/test_config.py` and `test_health_and_readiness` in `tests/test_api.py`), while `tests/test_pipeline.py` auto-skips when `models/yolo11n.pt` is absent.

To run the weight-free fast suite on a fresh clone:

```bash
pytest -q -k "not test_resolve_model_path_prefers_existing_weights and not test_health_and_readiness"
```

### Full Suite (With `yolo11n` Test Weights)

Fetch the pinned lightweight weights (~5.6 MB, SHA-256 verified) and run the entire suite:

```bash
python scripts/download_models.py --model yolo11n
pytest -q
```

### Targeted Test Files & Single Tests

```bash
# Single module with verbose output
pytest tests/test_signal.py -v

# Security and HTTP API contracts only
pytest tests/test_security.py tests/test_api.py -q

# Concurrency and reader-latency benchmarks
pytest tests/test_concurrency.py -v

# Single test function or keyword expression
pytest tests/test_detection.py -k "tracker" -v
```

### Coverage Reporting

`pytest-cov` is not pinned in `requirements-cpu.txt`; install it in your virtualenv when measuring coverage:

```bash
pip install pytest-cov
pytest --cov=core --cov=detection --cov=signal_control --cov=dashboard --cov=main --cov-report=term-missing
```

### Syntax & Byte-Compile Check

Matches the CI byte-compile gate:

```bash
python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
```

### Optional Browser Reflow Test (Playwright)

`tests/test_reflow.py::test_dashboard_reflow_at_320px` skips automatically unless Playwright and Chromium are installed:

```bash
pip install playwright
playwright install chromium
pytest tests/test_reflow.py -v
```

---

## 3. Fixtures & Conventions

All shared fixtures live in `tests/conftest.py`, and `pytest.ini` sets `testpaths = tests` and `addopts = -ra` (always show summary info for skipped/xfailed tests).

### Core Fixtures (`tests/conftest.py`)

| Fixture / Helper | Scope | Behavior |
| --- | --- | --- |
| `base_config(tmp_path)` | Helper | Loads `config/system_config.json` and redirects `database.path`, `logging.dir`, `uploads.dir`, and `uploads.output_dir` into pytest's isolated `tmp_path`. Sets deterministic test secrets (`test-secret-key`, `test-api-key`), `camera_source = tests/sample_videos/demo.mp4`, `models.detector = models/yolo11n.pt`, `models.fallback = ""`, `models.allow_download = False`, `models.device = "cpu"`, and `processing.max_fps = 5.0`. |
| `config_dict` / `config_file` | Function | Returns the isolated config dict or writes it to `tmp_path / "config.json"`. |
| `system` | Function | Builds `SmartTrafficManagementSystem(config=config_dict, setup_logs=False)` backed by an isolated `tmp_path / "test.db"` SQLite database. |
| `app` | Function | Sets `TRAFFIC_ADMIN_USER=admin` and `TRAFFIC_ADMIN_PASSWORD=ChangeMe!123` via `monkeypatch`, calls `create_app(config_path=..., start_worker=False)` with `TESTING=True`, and stops the worker on teardown. |
| `client` / `admin_client` | Function | Unauthenticated Flask `test_client()` and pre-authenticated admin `test_client()` using `login()`. |
| `login(client, username, password)` | Helper | Fetches `/login`, extracts the form `csrf_token` via `_csrf_from_login()`, submits the login form, and asserts a `302` redirect. |
| `page_csrf(client)` | Helper | Fetches `/` and extracts `<meta name="csrf-token" content="...">` for JSON `X-CSRF-Token` mutation requests. |
| `tiny_video` | Function | Synthesizes a valid `320x240`, 8-frame, 10 fps MP4 (`mp4v`) in `tmp_path / "tiny.mp4"` using OpenCV (`cv2.VideoWriter`) with a moving white rectangle to test `/upload -> JobManager -> /output/` end to end without external video assets. |

### Authoring Conventions

- **Isolated SQLite databases**: Never write to `data/traffic.db` in tests. Always construct `Database(tmp_path / "traffic.db")` or use the `system`/`app` fixtures so tests remain parallel-safe and leave the working tree clean.
- **Deterministic clocks**: Avoid `time.sleep()` in logic tests. Pass explicit `now=<float>` timestamps to `SmartSignalController.update()`, `force_green()`, `clear_emergency()`, `get_signal_status()`, `ViolationDetector.analyze()`, and `SmartTrafficManagementSystem.process_frame()`.
- **No implicit network or weight downloads**: Keep `models.allow_download = False` in test configs. For unit and concurrency tests, pass synthetic detections (`det([x1, y1, x2, y2])`) or monkeypatch `system.density_detector.detect` so tests execute in milliseconds without YOLO weights.
- **CSRF & session realism**: HTTP mutation tests should obtain tokens via `page_csrf(client)` or `_csrf_from_login(client)` rather than disabling CSRF checks.
- **Markers**: `conftest.py` registers the `ml` marker (`requires model weights and sample video`) via `pytest_configure`.

---

## 4. CI/CD Quality Gates

`.github/workflows/ci.yml` runs on every `push` (all branches) and `pull_request` with `permissions: { contents: read }`.

### Job 1: `test` (Python 3.11 & 3.12 Matrix)

1. Checks out the repository and sets up Python `3.11` and `3.12` (`fail-fast: false`) with pip caching keyed on `requirements.txt` and `requirements-cpu.txt`.
2. Installs CPU dependencies (`pip install -r requirements-cpu.txt`).
3. Downloads and SHA-256 verifies `yolo11n` test weights (`python scripts/download_models.py --model yolo11n`).
4. Runs byte-compilation across all source packages:
   ```bash
   python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
   ```
5. Executes the full pytest suite (`pytest -q`).

### Job 2: `docker` (Container Build & Smoke Test)

1. Downloads and verifies production `yolo11m` weights (`python scripts/download_models.py --model yolo11m`).
2. Builds the container image (`docker build -t smart-traffic:ci .`), which also runs `python scripts/download_models.py --check` inside the image build.
3. Starts the container with an ephemeral `TRAFFIC_SECRET_KEY` and bootstrap `TRAFFIC_ADMIN_PASSWORD`, polls `http://127.0.0.1:5000/healthz` up to 120 seconds, prints container logs, and tears down the container.

---

## 5. Troubleshooting Flaky or Environment-Specific Tests

| Symptom | Root Cause | Resolution |
| --- | --- | --- |
| `test_resolve_model_path_prefers_existing_weights` or `test_health_and_readiness` fails; `test_pipeline.py` shows `3 skipped` | No `.pt` weights exist in `models/`. `base_config()` points `models.detector` at `models/yolo11n.pt` with `allow_download=False`. | Run `python scripts/download_models.py --model yolo11n`, or run the weight-free `-k` command from Section 2. |
| `test_live_worker_paces_file_playback` (`test_worker.py`) fails `10 <= worker.frames_read <= 90` | Heavy CPU contention during the 2.2 s real-time sleep window (e.g., slow first YOLO inference or overloaded host) causes fewer than 10 frames to be read. | Re-run isolated (`pytest tests/test_worker.py -v`) on an idle host or verify `models/yolo11n.pt` is being used rather than a heavier model. |
| `test_reader_wait_benchmark_under_5ms_p95` (`test_concurrency.py`) or `test_healthz_stays_responsive_at_max_stream_concurrency` (`test_api.py`) exceeds latency budget (`5 ms` / `50 ms`) | Host CPU starvation or background processes preempting Python threads during the timing window. | Re-run the specific module without parallel load (`pytest tests/test_concurrency.py -v`). If it fails consistently on an idle machine, inspect lock acquisitions inside `SmartTrafficManagementSystem.process_frame()` or `dashboard/app.py`. |
| `test_dashboard_reflow_at_320px` (`test_reflow.py`) is skipped | `playwright` Python package or Chromium browser binary is not installed in the environment. | Install with `pip install playwright && playwright install chromium`. The companion CSS unit test (`test_panel_css_allows_grid_shrinking`) still runs without Playwright. |
| `ImportError: libGL.so.1` or `tiny_video` assertion `"video writer unavailable"` on Linux | Minimal Linux container missing OpenCV runtime shared libraries or `mp4v` support. | Install `libgl1` and `libglib2.0-0` (as in `Dockerfile`) and use `opencv-python-headless` from `requirements.txt`. |
| `test_config.py` fails unexpectedly locally | Shell has `TRAFFIC_*` environment variables exported (e.g., from sourcing `.env`) that override `DEFAULTS`. | Unset `TRAFFIC_*` variables in your test shell (`env -u TRAFFIC_MODEL -u TRAFFIC_PORT pytest -q`) or run inside a clean subshell. |
