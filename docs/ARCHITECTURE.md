# System Architecture

This document describes the runtime architecture, processing pipeline, adaptive signal state machine, security model, SQLite persistence layer, concurrency design, and module layout of **Smart Traffic Management** (`v2.0.0`).

---

## 1. High-Level System Architecture

The application is designed as a **single-process, single-worker** intersection controller and command-center dashboard:

- One background thread (`LiveWorker` in `dashboard/worker.py`) owns camera/video capture and drives the ML/analytics pipeline in `SmartTrafficManagementSystem` (`main.py`).
- Flask/Gunicorn HTTP handler threads (`dashboard/app.py`, `wsgi.py`) never run inference per viewer; they read the latest thread-safe result snapshot and MJPEG frame published by the worker.
- Offline video uploads run in isolated background threads via `JobManager` (`dashboard/jobs.py`), each instantiating a separate `SmartTrafficManagementSystem(persist=False)` so uploaded clips never mutate live signal timing or live analytics.

```mermaid
flowchart LR
    subgraph Ingestion["Video & Camera Ingestion"]
        SRC["Camera / RTSP / Video File\n(cv2.VideoCapture)"]
        LW["LiveWorker\n(dashboard/worker.py)\nReal-time paced thread"]
        SRC --> LW
    end

    subgraph Orchestrator["SmartTrafficManagementSystem (main.py)"]
        direction TB
        BD["BaseDetector / YOLO11\n(detection/base_detector.py)\nCOCO vehicle classes"]
        TR["SimpleTracker\n(detection/tracker.py)\nVectorized IoU tracking"]
        TD["TrafficDensityDetector\n(detection/traffic_density.py)\nLane polygons & 5 density levels"]
        VD["ViolationDetector\n(detection/violations.py)\nStop-line & footpath + JPEG snapshots"]
        ED["EmergencyAccidentDetector\n(detection/emergency.py)\nOptional custom weights"]
        SC["SmartSignalController\n(signal_control/smart_signal.py)\nAdaptive phase state machine"]

        BD --> TR
        BD --> TD
        TR --> VD
        TD --> SC
        ED --> SC
        SC -. "signal states" .-> VD
    end

    subgraph Storage["Persistence & Evidence"]
        DB[("SQLite WAL Database\ncore/db.py\ndata/traffic.db")]
        SNAP["Violation Snapshots\ndata/violations/*.jpg"]
        LOGS["Rotating Logs\ncore/logging_setup.py\nlogs/traffic.log"]
    end

    subgraph Web["Flask / Gunicorn Command Center (wsgi.py -> dashboard/app.py)"]
        direction TB
        AUTH["Security Layer (core/security.py)\nPBKDF2 · Sessions · CSRF · X-API-Key · RBAC · RateLimiter"]
        API["JSON API & Health\n/api/* · /healthz · /readyz · /metrics"]
        MJPEG["MJPEG Stream (/stream)\nBoundedSemaphore(max_stream_clients)\n+ /snapshot.jpg"]
        JOBS["JobManager (dashboard/jobs.py)\n/upload -> /api/jobs/<id> -> /output/<name>"]
        UI["Local Dashboard UI\nJinja2 templates + static JS/CSS\n(No CDN, strict CSP)"]
    end

    LW -- "frame (max_process_fps)" --> BD
    LW -- "annotated JPEG (stream_fps)" --> MJPEG
    VD --> SNAP
    Orchestrator -- "violations, signal_events,\nlane_metrics" --> DB
    Orchestrator -- "latest_results snapshot" --> API
    Orchestrator --> LOGS
    AUTH --> API
    AUTH --> MJPEG
    AUTH --> JOBS
    AUTH --> UI
    API -- "audit_log, users,\nsessions, queries" --> DB
    JOBS -- "isolated SmartTrafficManagementSystem(persist=False)" --> DB
    UI --> API
    UI --> MJPEG
```

### Runtime Topology Constraint

`Dockerfile` runs Gunicorn with:

```text
gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 16 --timeout 120 --access-logfile - wsgi:app
```

A **single worker process (`--workers 1`)** is required because `LiveWorker`, `SmartSignalController`, `RateLimiter`, `JobManager`, and the MJPEG `BoundedSemaphore` live in-process. HTTP concurrency is scaled via threads (`--threads 16`).

---

## 2. Frame-Processing Pipeline Sequence

`LiveWorker._run()` paces file playback against the wall clock (dropping stale frames with `cap.grab()` when inference lags) and throttles inference to `processing.max_fps` (default `3.0`) and MJPEG encoding to `processing.stream_fps` (default `15.0`).

Inside `SmartTrafficManagementSystem.process_frame()`, heavy compute (YOLO inference, tracking, polygon containment, snapshot I/O) and SQLite writes execute **outside** `self._lock` so concurrent Flask API readers (`snapshot()`, `stats()`, `/api/override`) never stall behind inference or disk I/O.

```mermaid
sequenceDiagram
    autonumber
    participant LW as LiveWorker
    participant SYS as SmartTrafficManagementSystem
    participant TD as TrafficDensityDetector
    participant TR as SimpleTracker
    participant ED as EmergencyAccidentDetector
    participant VD as ViolationDetector
    participant SC as SmartSignalController
    participant DB as Database (SQLite WAL)
    participant STREAM as /stream Clients

    LW->>LW: cap.read() (wall-clock paced, cap.grab() frame drop if behind)
    LW->>SYS: process_frame(frame)
    activate SYS
    Note over SYS: Acquires _pipeline_lock (serializes detector/tracker; does NOT block readers)

    SYS->>TD: detect(frame)
    TD-->>SYS: detections (filtered COCO vehicle classes)

    SYS->>TR: update(detections)
    TR-->>SYS: tracks (stable track_id + centroid history)

    SYS->>TD: process_frame(frame, detections)
    TD-->>SYS: density (lane_counts, density_levels, recommendations)

    SYS->>ED: analyze_emergency_situation(frame)
    ED-->>SYS: emergency (emergency_vehicles if custom model loaded)

    SYS->>SC: get_signal_status()
    SC-->>SYS: current signal_states per lane

    SYS->>VD: analyze(frame, tracks, signal_states, lane_for_point)
    VD-->>SYS: violations (RED_LIGHT, FOOTPATH + saved JPEG snapshots)

    Note over SYS: Acquires _lock briefly (with _defer_signal_persistence = True)
    alt emergency_vehicles detected
        SYS->>SC: handle_emergency_vehicle(lane, emergency_type)
    else normal operation
        SYS->>SC: update(density, now=now)
    end
    SC-->>SYS: deferred signal transition events
    SYS->>SYS: Update system_stats, FPS window, and latest_results
    Note over SYS: Releases _lock

    opt pending_signal_events non-empty
        SYS->>DB: log_signal_event(...)
    end
    opt persist=True
        SYS->>DB: log_violation(...) for RED_LIGHT / FOOTPATH
        opt >= 5.0s since last metrics write
            SYS->>DB: log_lane_metrics(lane_counts, levels)
        end
    end

    SYS-->>LW: results dict
    Note over SYS: Releases _pipeline_lock
    deactivate SYS

    opt stream_interval elapsed
        LW->>SYS: draw_complete_analysis(frame, results)
        SYS-->>LW: annotated BGR frame
        LW->>LW: cv2.imencode(".jpg", annotated, quality=80)
        LW->>SYS: set_latest_jpeg(jpeg_bytes)
        SYS-->>STREAM: _frame_cond.notify_all() wakes waiting MJPEG generators
    end
```

### Key Pipeline Details

- **Vehicle detection (`detection/base_detector.py`)**: Wraps Ultralytics `YOLO` (`models/yolo11m.pt` primary, `models/yolo11n.pt` fallback, `allow_download: false` by default). Filters detections to `models.vehicle_classes` (`bicycle`, `car`, `motorcycle`, `bus`, `truck`).
- **Tracking (`detection/tracker.py`)**: `SimpleTracker` matches detections to active `Track` objects via vectorized NumPy IoU (`_iou_matrix`, with a pure-Python `_update_python` fallback), default `iou_threshold=0.3`, `max_age=15` frames, retaining a 30-entry centroid `deque` per track.
- **Lane density (`detection/traffic_density.py`)**: Assigns each detection to the first configured lane polygon containing its bottom-centre ground point `((x1 + x2) / 2, y2)`. Polygons support normalized `[0..1]` or pixel coordinates and are cached per `(lane, width, height)` using `shapely.prepared.prep`. Counts map to five levels via `categorize()`:
  - `0–3`: `CLEAR`
  - `4–8`: `LIGHT`
  - `9–15`: `MODERATE`
  - `16–25`: `HEAVY`
  - `26+`: `CONGESTED`
- **Violations (`detection/violations.py`)**:
  - **Red-light**: Flags a track when `prev[1] < line_y <= current[1]` while its mapped lane's signal state is `"RED"` (supports global `stopline.y` and per-lane `stopline.y_by_lane`). Unmapped vehicles cannot trigger red-light violations.
  - **Footpath**: Flags a track whose centroid falls inside any configured `footpath_regions` polygon (cached with `shapely.prepared.prep`).
  - **De-duplication**: Enforces `min_confidence` (default `0.4`), per-track `flagged` set (`red:<id>`, `foot:<id>:<region>`), and `cooldown_seconds` (default `8`). Saves evidence JPEGs to `data/violations/`.
- **Emergency detection (`detection/emergency.py`)**: Stock COCO weights lack ambulance/fire-truck classes, so `EmergencyAccidentDetector` explicitly reports `available: false` (`_status: "unavailable_v1"`) unless custom weights are configured in `models.emergency`.

---

## 3. Adaptive Signal Controller State Machine

`SmartSignalController` (`signal_control/smart_signal.py`) implements a deterministic, time-based phase machine driven by monotonic timestamps (or an explicit `now` argument for deterministic tests).

Default timing from `config/system_config.json`: `min_green=8s`, `max_green=45s`, `yellow=3s`, `all_red=1s`, `adaptive=true`.

```mermaid
stateDiagram-v2
    [*] --> ALL_RED : Initial state (_initialized = False)

    ALL_RED --> GREEN : First update() or all_red timer elapsed\n_pick_next() selects highest-demand lane\n(round-robin tie-break; pure round-robin if adaptive=False)

    GREEN --> GREEN : Busy-lane extension\n(adaptive=True & demand >= 6 &\nelapsed < max_green & remaining < 2.0s\n-> extend by min(max_green - elapsed, 5.0s))

    GREEN --> YELLOW : remaining <= 0\n_to_yellow()

    YELLOW --> ALL_RED : remaining <= 0\n_to_all_red() (all lanes RED)

    state "EMERGENCY / OVERRIDE GREEN" as OVERRIDE

    GREEN --> OVERRIDE : handle_emergency_vehicle() or\nforce_green(lane, duration)\n[POST /api/override: 5..300s]
    YELLOW --> OVERRIDE : handle_emergency_vehicle() or\nforce_green(lane, duration)
    ALL_RED --> OVERRIDE : handle_emergency_vehicle() or\nforce_green(lane, duration)

    OVERRIDE --> OVERRIDE : now < _emergency_until\n(holds target lane GREEN, others RED)

    OVERRIDE --> YELLOW : now >= _emergency_until (expired)\nOR clear_emergency() [POST /api/override/clear]
```

### State-Machine Guarantees

- **Safe clearance**: Normal phase changes and emergency/override exits always pass through `YELLOW` (`yellow >= 1s`) and `ALL_RED` (`all_red >= 0s`) before granting `GREEN` to another approach.
- **Demand-weighted selection**: `_pick_next()` excludes the previous `green_lane` (when multiple lanes exist), selects candidates with maximum `demand`, and tie-breaks round-robin via `_last_index` for fairness.
- **Bounded preemption**: Both automatic emergency preemption (`handle_emergency_vehicle`, default `30s`) and operator overrides (`POST /api/override`, clamped to `5..300s`) set `_emergency_lane` and `_emergency_until`, automatically expiring back into `YELLOW -> ALL_RED -> next GREEN`.
- **Event callbacks outside lock**: Transitions enqueue `(lane, previous, new, reason, duration)` tuples into `_pending_events` while holding `_lock` and dispatch `on_change` callbacks after releasing `_lock` (or defer them until after `_lock` in `process_frame()`).

---

## 4. Security & Authentication Architecture

Security controls live in `core/security.py`, `core/config.py`, and `dashboard/app.py`.

### 4.1 Password Hashing & User Store

- `hash_password()` uses `werkzeug.security.generate_password_hash(password, method="pbkdf2:sha256:600000")` (600,000 iterations of PBKDF2-HMAC-SHA256).
- `verify_password()` wraps `check_password_hash()` and returns `False` on malformed hashes.
- Passwords must be at least **10 characters** for user creation (`POST /api/users`) and self-service password rotation (`POST /account/password`).
- On first boot, `UserStore` seeds the bootstrap admin (`TRAFFIC_ADMIN_USER`, default `admin`) from `TRAFFIC_ADMIN_PASSWORD`; if no users exist and no password is set, `create_app()` generates a one-time random password (`secrets.token_urlsafe(15)`) and logs it once.

### 4.2 Server-Side Sessions & Cookies

- Sessions are stored in the SQLite `sessions` table with `session_id = sha256(raw_sid)` (`_hash_session_id()` in `core/db.py`).
- The signed Flask session cookie stores **only** `sid` and `csrf_token` (no `username` or `role` claims; legacy cookies without `sid` are cleared).
- Cookie flags set in `create_app()`:
  - `SESSION_COOKIE_HTTPONLY = True`
  - `SESSION_COOKIE_SAMESITE = "Lax"`
  - `SESSION_COOKIE_SECURE = (os.environ.get("TRAFFIC_COOKIE_SECURE") == "1")`
  - `PERMANENT_SESSION_LIFETIME = timedelta(hours=security.session_hours)` (default `8` hours)
- `current_user()` joins `sessions` with `users` on every request (`revoked_at IS NULL AND expires_at > now AND u.active = 1`), so:
  - Role changes in SQLite take effect immediately on the next request.
  - `POST /logout` revokes the current session immediately (blocking cookie replay).
  - `POST /account/password` (`UserStore.change_password()`) updates the hash and revokes all prior sessions in a single transaction, then issues a fresh session for the calling browser.
  - `Database.set_user_active(username, False)` revokes all active sessions for that user in the same transaction.

### 4.3 CSRF Protection

- `csrf_serializer()` uses `itsdangerous.URLSafeTimedSerializer(SECRET_KEY, salt="csrf")`.
- `generate_csrf()` creates a per-session secret (`secrets.token_urlsafe(32)`) and returns a signed token rendered in `<meta name="csrf-token">` (`base.html`) and hidden `<input name="csrf_token">` fields.
- `validate_csrf()` verifies the signature with a **12-hour max age** (`60 * 60 * 12`) and compares against `session["csrf_token"]` using `hmac.compare_digest()`.
- `@require_csrf` (and explicit `validate_csrf()` on `/login` and `/upload`) accepts the token from the `X-CSRF-Token` header or `csrf_token` form field, returning `403` on failure.

### 4.4 Machine API Key (`X-API-Key`)

- `@api_auth` protects read/telemetry endpoints (`/metrics`, `/api/status`, `/api/stats`, `/api/violations`, `/api/signals`).
- When `security.api_key` / `TRAFFIC_API_KEY` is configured, requests supplying a matching `X-API-Key` header (verified via `hmac.compare_digest`) are authenticated as `{"username": "api-client", "role": "operator"}` without requiring a session cookie or CSRF token.

### 4.5 Rate Limiting & Client IP Resolution

- `RateLimiter` (`core/security.py`) is an in-process sliding-window limiter (`collections.deque` of `time.monotonic()` timestamps):
  - **Login (`POST /login`)**: `security.max_login_attempts` (default `5`) per `security.login_window_seconds` (default `300`s) per IP (`login:<ip>`), reset on successful login; returns `429`.
  - **Uploads (`POST /upload`)**: `10` requests per `3600`s per IP (`upload:<ip>`); returns `429`.
- `client_ip()` uses `request.remote_addr` by default and only trusts the first entry of `X-Forwarded-For` when `TRAFFIC_TRUST_PROXY=1`.

### 4.6 RBAC Roles & Route Matrix

`ROLE_ORDER = {"viewer": 1, "operator": 2, "admin": 3}` — higher roles inherit all permissions of lower roles (`role_allows()`).

| Method & Route | Auth / Minimum Role | CSRF Required | Purpose |
| --- | --- | --- | --- |
| `GET /healthz` | Public | No | Liveness probe (`{"status": "ok", "version": "2.0.0"}`) |
| `GET /readyz` | Public | No | Readiness probe (`detector`, `worker`, `database`; `200` or `503`) |
| `GET /login`, `POST /login` | Public | Yes (`POST`) | Sign in; rate-limited; open-redirect guarded by `_safe_next()` |
| `POST /logout` | Any authenticated | Yes | Revoke active session and clear cookie |
| `POST /account/password` | Any authenticated | Yes | Self-service password change (>=10 chars), revokes other sessions |
| `GET /` | `viewer` | No | Command-center live dashboard |
| `GET /stream` | `viewer` | No | Live MJPEG stream (capped by `max_stream_clients`, `503` + `Retry-After: 5`) |
| `GET /snapshot.jpg` | `viewer` | No | Latest annotated JPEG frame (`404` if none yet) |
| `GET /metrics` | Session or `X-API-Key` | No | Prometheus exposition metrics (`text/plain; version=0.0.4`) |
| `GET /api/status` | Session or `X-API-Key` | No | Worker, detector, signal, and stats snapshot |
| `GET /api/stats` | Session or `X-API-Key` | No | Counts, density, signals, DB summary (`?compact=1` uses lightweight 24h count) |
| `GET /api/violations` | Session or `X-API-Key` | No | Current + recent 25 violations (`?compact=1` returns `recent` only) |
| `GET /api/signals` | Session or `X-API-Key` | No | Live signal status + recent 25 transitions |
| `POST /api/override` | `operator` | Yes | Force priority green on a lane (`5..300s`) |
| `POST /api/override/clear` | `operator` | Yes | End active priority early (`-> YELLOW`) |
| `GET /upload`, `POST /upload` | `operator` | Yes (`POST`) | Upload video for offline analysis (returns `202` + `job_id`) |
| `GET /api/jobs/<job_id>` | `operator` | No | Poll background video-analysis job status/result |
| `GET /output/<path:name>` | `operator` | No | Serve annotated output MP4 (path-traversal protected via `.resolve()`) |
| `GET /api/audit` | `admin` | No | Query audit trail (`?limit=1..100`, default `100`) |
| `GET /api/users` | `admin` | No | List user accounts (without password hashes) |
| `POST /api/users` | `admin` | Yes | Create user account (`409` on duplicate username) |
| `POST /api/purge` | `admin` | Yes | Delete historical rows older than `days` (`1..3650`) |

### 4.7 HTTP Security Headers, Strict CSP & Input Hardening

Every response passes through `@app.after_request def security_headers()` in `dashboard/app.py`:

- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `Referrer-Policy: no-referrer`
- `Permissions-Policy: geolocation=(), microphone=(), camera=()`
- `Content-Security-Policy`:
  ```text
  default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'
  ```
- `Cache-Control: no-store` on `/api/*`, `/`, and `/stream`.
- **Upload validation**: Extension allowlist (`ALLOWED_VIDEO = {".mp4", ".avi", ".mov", ".mkv", ".webm"}`), `MAX_CONTENT_LENGTH` (`uploads.max_mb`, default `200 MB`), `secure_filename()` + random UUID prefix, and OpenCV readability probe (`cv2.VideoCapture.isOpened()`) that deletes unreadable files immediately.
- **Path-traversal protection**: `/output/<path:name>` resolves the target path and verifies `output_dir.resolve() in target.parents` before serving.
- **Credential redaction**: `core.config.redact()` and `redact_source()` mask `security.secret_key`, `security.api_key`, and embedded URL userinfo passwords (e.g., `rtsp://user:***@host:554/live`, including IPv6 and passwords containing `/` or `@`) across logs, `/api/status`, `/api/stats`, and templates.

---

## 5. SQLite Database Schema & Concurrency Model

### 5.1 Database Configuration (`core/db.py`)

`Database._connect()` opens a short-lived `sqlite3.Connection` per operation with:

- `timeout=10` seconds (busy timeout to absorb brief writer contention)
- `row_factory = sqlite3.Row`
- `PRAGMA journal_mode=WAL` (Write-Ahead Logging allows concurrent readers alongside a single writer without blocking)
- `PRAGMA foreign_keys=ON` (enforces `sessions.username -> users.username ON DELETE CASCADE`)

### 5.2 Tables & Indexes

| Table | Columns | Indexes / Constraints | Writers / Retention |
| --- | --- | --- | --- |
| `violations` | `id` (PK), `ts`, `camera_id`, `lane_id`, `type`, `vehicle_class`, `confidence`, `bbox` (JSON), `details` (JSON), `snapshot` | `idx_violations_ts(ts)` | `SmartTrafficManagementSystem._persist()` · purged by `purge_older_than()` |
| `signal_events` | `id` (PK), `ts`, `lane_id`, `previous_state`, `new_state`, `reason`, `duration` | `idx_signal_events_ts(ts)` | `SmartTrafficManagementSystem._persist_signal_events()` · purged by `purge_older_than()` |
| `lane_metrics` | `id` (PK), `ts`, `lane_id`, `vehicle_count`, `density_level` | `idx_lane_metrics_ts(ts)` | `SmartTrafficManagementSystem._persist()` (every `>= 5.0s`) · purged by `purge_older_than()` |
| `audit_log` | `id` (PK), `ts`, `username`, `role`, `action`, `detail`, `ip` | `idx_audit_ts(ts)` | `dashboard/app.py` (login, login_failed, logout, password_change, user_create, signal_override, signal_override_clear, upload, purge) · purged by `purge_older_than()` |
| `users` | `id` (PK), `username` (UNIQUE), `password_hash`, `role`, `active` (DEFAULT 1), `created_at` | `UNIQUE(username)` | `UserStore`, `POST /api/users`, `POST /account/password` · never purged |
| `uploads` | `id` (PK), `ts`, `filename`, `original_name`, `frames`, `detections`, `violations`, `output_path`, `username` | PK only | `POST /upload` background job runner · never purged |
| `sessions` | `session_id` (PK, SHA-256 hex), `username` (FK -> `users.username ON DELETE CASCADE`), `created_at`, `expires_at`, `revoked_at` | `idx_sessions_username(username)`, `idx_sessions_expires_at(expires_at)` | `POST /login`, `POST /logout`, `POST /account/password`, `set_user_active()` · expired rows deleted by `purge_expired_sessions()` and `purge_older_than()` |

### 5.3 In-Process Thread Safety & Lock Hierarchy

| Primitive | Location | Protects | Design Notes |
| --- | --- | --- | --- |
| `self._pipeline_lock` (`threading.Lock`) | `SmartTrafficManagementSystem` (`main.py`) | Serializes `process_frame()` across detector, tracker, and violation state | Never acquired by Flask read endpoints (`snapshot()`, `stats()`, `/api/override`), keeping reader p95 wait `< 5 ms` even during 500 ms inference |
| `self._lock` (`threading.RLock`) | Shared between `SmartTrafficManagementSystem` and `SmartSignalController` | Signal phase state, `system_stats`, `latest_results`, `_deferred_signal_events` | Held only for fast in-memory updates; DB persistence is deferred until after release |
| `self._frame_cond` (`threading.Condition`) | `SmartTrafficManagementSystem` (`main.py`) | `latest_frame_jpeg` and monotonic `_frame_seq` counter | Wakes `/stream` generators immediately on new frames (`wait_for_frame(last_seq, timeout=1.0)`) without polling or yielding duplicate frames |
| `stream_semaphore` (`threading.BoundedSemaphore`) | `dashboard/app.py` | Caps concurrent `/stream` clients to `processing.max_stream_clients` (default `6`) | Non-blocking `acquire(blocking=False)`; returns `503` + `Retry-After: 5` when full so `/healthz` and API routes always have free Gunicorn threads; idempotent release via `finally` and `response.call_on_close()` |
| `JobManager._lock` (`threading.Lock`) | `dashboard/jobs.py` | In-memory `_jobs` dict (pruned to `max_jobs=50` terminal jobs) | Protects job state transitions (`queued -> running -> done|error`) across daemon threads |

---

## 6. Repository Module Map

```text
smart-traffic-management/
├── main.py                        # SmartTrafficManagementSystem orchestrator & CLI loop (SmartTrafficApp alias)
├── wsgi.py                        # Gunicorn WSGI entry point (app = create_app())
├── config/
│   └── system_config.json         # Single source of truth for camera, models, lanes, stopline, signal, security
├── core/
│   ├── config.py                  # load_config(), DEFAULTS, env overrides (TRAFFIC_*), validation, redact(), redact_source()
│   ├── db.py                      # Database class, SQLite WAL schema (7 tables), queries, sessions, retention purge
│   ├── logging_setup.py           # setup_logging() — console + 10 MB x 5 RotatingFileHandler (logs/traffic.log)
│   └── security.py                # PBKDF2 hashing, UserStore, RateLimiter, CSRF serializer, RBAC decorators, @api_auth
├── detection/
│   ├── base_detector.py           # BaseDetector & Detection dataclass (YOLO11 wrapper, explicit weight resolution)
│   ├── tracker.py                 # SimpleTracker & Track dataclass (vectorized NumPy IoU + Python fallback)
│   ├── traffic_density.py         # TrafficDensityDetector (normalized lane polygons, prepared geometry cache, categorize())
│   ├── violations.py              # ViolationDetector (red-light stop-line crossing, footpath regions, JPEG snapshots)
│   └── emergency.py               # EmergencyAccidentDetector (optional custom weights via models.emergency)
├── signal_control/
│   └── smart_signal.py            # SmartSignalController (GREEN -> YELLOW -> ALL_RED phase machine, adaptive & overrides)
├── dashboard/
│   ├── app.py                     # create_app() Flask factory, all web/API/health/metrics routes, CSP & security headers
│   ├── worker.py                  # LiveWorker background thread (real-time file pacing, frame drop, JPEG encoding)
│   ├── jobs.py                    # JobManager in-process background job registry for /upload analysis
│   ├── templates/                 # Jinja2 templates (base.html, index.html, login.html, upload.html, error.html, _alerts.html)
│   └── static/
│       ├── css/style.css          # Local dashboard stylesheet (responsive down to 320px)
│       └── js/                    # Local scripts (app.js, dashboard.js, upload.js) — zero CDN dependencies
├── scripts/
│   ├── download_models.py         # Pinned SHA-256 downloader & --check verifier for yolo11n / yolo11m weights
│   └── preview_lanes.py           # Renders configured lane polygons & stop lines onto a still frame for calibration
├── tests/                         # Pytest suite (11 modules, 91 test functions — see docs/TESTING.md)
├── docs/
│   ├── API.md                     # HTTP API curl examples and status code reference
│   ├── ARCHITECTURE.md            # This document
│   ├── DEPLOYMENT.md              # Production host, Docker Compose, nginx/TLS, systemd, backup guide
│   └── TESTING.md                 # Testing strategy, local commands, fixtures, CI gates, troubleshooting
├── Dockerfile                     # Python 3.12-slim non-root (UID 10001) image running Gunicorn (1 worker, 16 threads)
├── docker-compose.yml             # Hardened compose stack (read-only rootfs, cap_drop ALL, named volumes, /readyz healthcheck)
├── pytest.ini                     # Pytest configuration (testpaths = tests, addopts = -ra)
└── .github/workflows/ci.yml       # CI pipeline (Python 3.11/3.12 test matrix + Docker build & /healthz smoke test)
```
