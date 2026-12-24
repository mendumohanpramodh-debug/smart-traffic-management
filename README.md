# Smart Traffic Management

**Production-grade real-time traffic analytics, adaptive signal control, violation evidence capture, and audited operator console for single-intersection deployments.**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](.github/workflows/ci.yml)
[![Flask 3](https://img.shields.io/badge/Flask-3.x-000000?logo=flask&logoColor=white)](requirements.txt)
[![YOLO11](https://img.shields.io/badge/YOLO11-Ultralytics%208.3-00FFFF?logo=yolo&logoColor=black)](scripts/download_models.py)
[![OpenCV](https://img.shields.io/badge/OpenCV-Headless-5C3EE8?logo=opencv&logoColor=white)](requirements.txt)
[![SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?logo=sqlite&logoColor=white)](core/db.py)
[![License](https://img.shields.io/badge/License-See%20Licensing-lightgrey)](#honest-limitations--licensing)

[Key Capabilities](#key-capabilities) · [60-Second Quickstart](#60-second-quickstart) · [Architecture](#architecture-at-a-glance) · [API & Security](#api--security-overview) · [Configuration & Deployment](#configuration--deployment) · [Documentation & Contributing](#documentation--contributing)

---

![Annotated live intersection demo frame](docs/screenshot.jpg)

> Runs out of the box on a real intersection video clip (`data/demo.mp4`) with SHA-256-verified YOLO11 weights (`yolo11m` default, `yolo11n` fallback). Zero mocked metrics, zero external CDN dependencies, and fully offline-capable at runtime.

---

## Key Capabilities

| Domain | Capabilities |
| :--- | :--- |
| **Real-Time Multi-Lane Detection & Tracking** | YOLO11 object detection (`yolo11m` default, `yolo11n` CPU fallback) across COCO vehicle classes (`bicycle`, `car`, `motorcycle`, `bus`, `truck`), IoU multi-object tracking (`SimpleTracker`) for deduplicated vehicle counts, normalized Shapely lane polygons with bottom-centre ground-point assignment, and five live congestion density levels per approach. |
| **Adaptive Traffic Signal Control** | Deterministic `GREEN → YELLOW → ALL_RED → GREEN` phase state machine (`SmartSignalController`) with configurable `min_green`/`max_green`/`yellow`/`all_red`, demand-driven approach selection, busy-lane green extension, bounded emergency vehicle preemption (optional custom weights via `models.emergency`), and audited manual operator overrides (`5–300s`). |
| **Red-Light & Footpath Violation Detection** | Geometric stop-line crossing detection while an approach is `RED` (global or per-approach `stopline.y_by_lane`), footpath polygon encroachment detection, per-track cooldown/de-duplication, and automatic JPEG evidence snapshot capture to `data/violations/`. |
| **Offline Video Analysis** | Authenticated background video analysis queue (`JobManager`) accepting `.mp4`, `.avi`, `.mov`, `.mkv`, `.webm` (probed with OpenCV to reject non-video payloads), generating downloadable annotated MP4s with detection and violation summaries. |
| **Enterprise Security** | PBKDF2-SHA256 (`600,000` iterations) password hashing, SQLite-backed revocable sessions, three-tier RBAC (`viewer` < `operator` < `admin`), timed signed CSRF tokens (`itsdangerous`) on every state-changing session request, sliding-window rate limiting on login & uploads, append-only `audit_log`, strict CSP (`default-src 'self'`, `script-src 'self'`, `frame-ancestors 'none'`) & hardening headers, path-traversal guards, and URL credential redaction. |
| **Production Observability** | Unauthenticated `/healthz` liveness and `/readyz` readiness probes (verifying detector, SQLite DB, and live worker), Prometheus-format `/metrics` exposition endpoint, rotating structured logs under `logs/`, and configurable data retention purge (`POST /api/purge` or `retention.purge_on_start`). |

---

## 60-Second Quickstart

### 1. Local Python Setup (CPU or GPU)

Requires **Python 3.11 or 3.12**.

```bash
git clone https://github.com/mendumohanpramodh-debug/smart-traffic-management.git
cd smart-traffic-management

python3 -m venv .venv
source .venv/bin/activate

# CPU installation (default — uses prebuilt PyTorch CPU wheels)
pip install -r requirements-cpu.txt

# OR GPU installation (CUDA 12.6 — then set TRAFFIC_DEVICE=cuda:0 in .env)
# pip install -r requirements-gpu.txt

# Download and SHA-256-verify YOLO11 detector weights
python scripts/download_models.py --model yolo11m

# Create local environment file and configure TRAFFIC_ADMIN_PASSWORD & TRAFFIC_SECRET_KEY
cp .env.example .env
```

Start the dashboard:

```bash
# Development server
python dashboard/app.py

# Production-style WSGI server (single worker + threads required)
gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app
```

Open **<http://127.0.0.1:5000>** and sign in as the bootstrap admin (`TRAFFIC_ADMIN_USER`, default `admin`). If `TRAFFIC_ADMIN_PASSWORD` is left blank on first start, a random one-time password is generated and logged once to stdout.

> **One-command launchers:** `./run.sh` on Linux/macOS, or `.\run.ps1` / `run.bat` on Windows (see [`how_to_run_windows.md`](how_to_run_windows.md)).

### 2. Run the Test Suite

```bash
# Byte-compile check (matches CI)
python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py

# Run full pytest suite (91 tests; integration tests auto-skip if weights/sample clip are absent)
pytest -q
```

### 3. Docker Compose Launch

```bash
cp .env.example .env
# Edit .env: set TRAFFIC_ADMIN_PASSWORD, TRAFFIC_SECRET_KEY, TRAFFIC_API_KEY, TRAFFIC_COOKIE_SECURE=1

python scripts/download_models.py --model yolo11m
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:5000/readyz
```

> To fetch weights inside the image build instead of on the host, pass `--build-arg DOWNLOAD_MODELS=1` to `docker build`.

---

## Architecture at a Glance

```mermaid
flowchart LR
    SRC["Camera / RTSP / Video File<br/>(data/demo.mp4)"] --> WORKER["LiveWorker Thread<br/>(real-time paced)"]
    WORKER --> SYS["SmartTrafficManagementSystem<br/>(main.py)"]

    subgraph PIPELINE["In-Process Vision & Control Pipeline"]
        direction TB
        DET["TrafficDensityDetector<br/>(YOLO11 + Shapely Lanes)"]
        TRK["SimpleTracker<br/>(IoU Matching)"]
        VIO["ViolationDetector<br/>(Stop-Line, Footpath, JPEG)"]
        EMG["EmergencyAccidentDetector<br/>(Optional Custom Weights)"]
        SIG["SmartSignalController<br/>(GREEN → YELLOW → ALL_RED)"]
        DET --> TRK --> VIO
        TRK --> SIG
        EMG --> SIG
    end

    SYS --> PIPELINE
    PIPELINE --> DB[("SQLite WAL<br/>data/traffic.db<br/>violations, signals, metrics,<br/>users, sessions, uploads, audit")]

    SYS -- "Latest Annotated JPEG<br/>(bounded semaphore)" --> STREAM["/stream (MJPEG)<br/>/snapshot.jpg"]
    SYS -- "Latest Snapshot & Stats" --> FLASK["Flask Dashboard & JSON API<br/>(Gunicorn: 1 worker, N threads)"]
    FLASK --> JOBS["JobManager<br/>(Async Video Upload Analysis)"]
    FLASK --> PROM["/healthz · /readyz · /metrics"]
```

**Why a single Gunicorn worker?** The web tier never runs inference per viewer. One `LiveWorker` thread owns camera capture, YOLO inference, signal state, and the rate limiter in-process; browser tabs only consume the latest JPEG and state snapshot, keeping CPU utilization flat as concurrent viewers scale. Use Gunicorn `--threads` (default `16` in `Dockerfile`) for HTTP concurrency.

### Repository Layout

```text
smart-traffic-management/
├── config/
│   └── system_config.json      # Single source of truth for lanes, signals, detector, retention & security
├── core/
│   ├── config.py               # JSON + env var loader, schema validation, URL credential redaction
│   ├── db.py                   # SQLite WAL persistence (violations, signal_events, lane_metrics, audit_log, users, sessions, uploads)
│   ├── logging_setup.py        # Rotating file + stdout structured logging
│   └── security.py             # PBKDF2-SHA256 auth, RBAC, signed CSRF, sliding-window RateLimiter
├── dashboard/
│   ├── app.py                  # Flask app factory, routes, CSP/security headers, Prometheus /metrics
│   ├── jobs.py                 # Background thread job manager for offline video uploads
│   ├── worker.py               # Real-time paced LiveWorker capture & pipeline thread
│   ├── static/                 # Self-hosted CSS & JS (zero external CDN dependencies)
│   └── templates/              # Jinja2 templates (dashboard, login, upload, error)
├── detection/
│   ├── base_detector.py        # Isolated YOLO11 Ultralytics wrapper (easy backend swap)
│   ├── emergency.py            # Optional custom-weight emergency vehicle / accident detector
│   ├── tracker.py              # IoU multi-object tracker for deduplicated counts
│   ├── traffic_density.py      # Normalized lane polygon assignment & 5-level density scoring
│   └── violations.py           # Red-light stop-line & footpath encroachment detector + JPEG snapshots
├── signal_control/
│   └── smart_signal.py         # Adaptive phase machine (GREEN → YELLOW → ALL_RED) & emergency override
├── scripts/
│   ├── download_models.py      # Pinned SHA-256 weight downloader & integrity checker
│   └── preview_lanes.py        # Visual lane polygon & stop-line calibration tool
├── docs/
│   ├── API.md                  # Full curl examples, response schemas, Prometheus scrape config
│   ├── DEPLOYMENT.md           # Production Docker, nginx TLS, systemd, backups & go-live checklist
│   └── screenshot.jpg          # Annotated demo screenshot
├── tests/                      # 91 pytest tests (unit, security, API, concurrency, a11y, pipeline)
├── main.py                     # SmartTrafficManagementSystem orchestrator & standalone OpenCV CLI
├── wsgi.py                     # Production WSGI entrypoint (wsgi:app)
├── Dockerfile                  # Hardened Python 3.12-slim image (non-root UID 10001)
└── docker-compose.yml          # Hardened Compose stack (read-only rootfs, cap_drop: ALL, /readyz healthcheck)
```

### Detector Benchmarks (CPU Reference)

| Model | Latency (s/frame) | Vehicles Detected (3 demo frames) | Recommended Use |
| :--- | :---: | :---: | :--- |
| `yolo11n` | `0.098` | `18` | Fallback for low-power CPU hosts / CI tests |
| `yolo11m` | `0.497` | `36` | **Default** — best accuracy/throughput balance on CPU |
| `yolo11x` | `1.260` | `38` | High-accuracy GPU hosts (`TRAFFIC_DEVICE=cuda:0`) |
| `yolov8x` | `1.536` | `40` | Legacy baseline comparison |

---

## API & Security Overview

### Authentication & Authorization Modes

1. **Browser Session Cookie + CSRF** — Authenticate via `POST /login` (rate-limited, PBKDF2-SHA256 verified, stored in SQLite `sessions` table with `HttpOnly`, `SameSite=Lax`, and optional `Secure` flags). Every state-changing request (`POST`) requires a valid timed CSRF token sent via the `X-CSRF-Token` header or `csrf_token` form field.
2. **Machine API Key (`X-API-Key`)** — When `TRAFFIC_API_KEY` is configured, read/telemetry endpoints decorated with `@api_auth` accept `X-API-Key: <key>` using constant-time `hmac.compare_digest` verification (CSRF-exempt because no cookie is used).
3. **RBAC Roles** — `viewer` (read dashboard, stream, stats) < `operator` (`viewer` + signal overrides + video upload/jobs) < `admin` (full access including user management, audit trail, and retention purge).

### Core Endpoints

| Category | Method | Endpoint | Auth / Role | CSRF | Purpose |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **Health & Ops** | `GET` | `/healthz` | Public | — | Liveness probe (`{"status":"ok","version":"2.0.0"}`) |
| **Health & Ops** | `GET` | `/readyz` | Public | — | Readiness probe (`200` / `503` for detector, DB, worker) |
| **Health & Ops** | `GET` | `/metrics` | Session or `X-API-Key` | — | Prometheus text exposition metrics |
| **Monitoring** | `GET` | `/`, `/stream`, `/snapshot.jpg` | Session (`viewer`) | — | Operator console, bounded MJPEG stream, latest JPEG |
| **Monitoring** | `GET` | `/api/status` | Session or `X-API-Key` | — | Worker, detector, signals, and runtime stats |
| **Monitoring** | `GET` | `/api/stats` | Session or `X-API-Key` | — | Live vehicle counts, lane density, phase (`?compact=1` supported) |
| **Monitoring** | `GET` | `/api/violations` | Session or `X-API-Key` | — | Current + recent 25 violations & totals (`?compact=1` supported) |
| **Monitoring** | `GET` | `/api/signals` | Session or `X-API-Key` | — | Active signal phase & recent 25 transitions |
| **Signal Control** | `POST` | `/api/override` | Session (`operator`) | Required | Force green on a lane (`lane`, `duration` clamped `5–300s`, `reason`) |
| **Signal Control** | `POST` | `/api/override/clear` | Session (`operator`) | Required | End active priority/emergency override early |
| **Video & Jobs** | `GET`, `POST` | `/upload` | Session (`operator`) | Required (`POST`) | Upload video (max 200 MB, 10/hr limit, OpenCV-probed) → `202` + `job_id` |
| **Video & Jobs** | `GET` | `/api/jobs/<job_id>` | Session (`operator`) | — | Poll background video analysis status & output URL |
| **Video & Jobs** | `GET` | `/output/<name>` | Session (`operator`) | — | Download annotated MP4 (path-traversal protected) |
| **Auth & Admin** | `GET`, `POST` | `/login`, `/logout`, `/account/password` | Public / Session | Required (`POST`) | Session lifecycle & self-service password change (revokes old sessions) |
| **Auth & Admin** | `GET` | `/api/audit` | Session (`admin`) | — | Query append-only audit trail (`?limit=1..100`) |
| **Auth & Admin** | `GET`, `POST` | `/api/users` | Session (`admin`) | Required (`POST`) | List users or create user (`password >= 10 chars`, valid role) |
| **Auth & Admin** | `POST` | `/api/purge` | Session (`admin`) | Required | Purge database records older than `days` (`1–3650`) |

Full `curl` workflows, JSON payloads, and Prometheus scrape examples: **[`docs/API.md`](docs/API.md)**.

---

## Configuration & Deployment

`config/system_config.json` is the single source of truth; every operational setting can be overridden via environment variables (see [`.env.example`](.env.example)) for 12-factor container deployments.

### Core Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TRAFFIC_ADMIN_USER` | `admin` | Bootstrap admin username created on first startup |
| `TRAFFIC_ADMIN_PASSWORD` | *(random once)* | Bootstrap admin password (16+ chars recommended; auto-generated & logged once if empty) |
| `TRAFFIC_SECRET_KEY` | *(ephemeral)* | Flask session & CSRF signing key (`64` hex chars; required for persistent sessions across restarts) |
| `TRAFFIC_API_KEY` | *(disabled)* | Optional machine API key for `X-API-Key` access to `/metrics` and read APIs |
| `TRAFFIC_COOKIE_SECURE` | `0` | Set to `1` when serving over HTTPS behind a TLS reverse proxy |
| `TRAFFIC_TRUST_PROXY` | `0` | Set to `1` only behind a trusted reverse proxy that overwrites `X-Forwarded-For` |
| `TRAFFIC_HOST` / `TRAFFIC_PORT` | `127.0.0.1` / `5000` | Bind address and port for `dashboard/app.py` |
| `TRAFFIC_CAMERA_SOURCE` | `data/demo.mp4` | Capture source (`0` for local camera, video path, or RTSP URL; credentials auto-redacted in logs) |
| `TRAFFIC_MODEL` | `models/yolo11m.pt` | Primary YOLO11 weights path (falls back to `models/yolo11n.pt`) |
| `TRAFFIC_CONFIDENCE` | `0.35` | Minimum detection confidence threshold |
| `TRAFFIC_DEVICE` | `auto` | Inference device (`auto`, `cpu`, `cuda:0`, etc.) |
| `TRAFFIC_DETECTION_INTERVAL` | `1` | Run detector every N frames |
| `TRAFFIC_DB_PATH` | `data/traffic.db` | Path to SQLite WAL database |
| `TRAFFIC_LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `TRAFFIC_CONFIG` | `config/system_config.json` | Custom JSON configuration file path |
| `TRAFFIC_DISABLE_WORKER` | *(unset)* | Set to `1` to disable the background `LiveWorker` capture thread |

### Lane & Stop-Line Calibration

Lane polygons in `config/system_config.json` use normalized `[x, y]` coordinates in `0..1` so they remain valid across resolution changes. After updating polygons for a new camera, verify alignment visually before going live:

```bash
python scripts/preview_lanes.py                   # First frame of camera_source
python scripts/preview_lanes.py --at 12.5         # Frame at 12.5 seconds
python scripts/preview_lanes.py --image frame.jpg # Captured still image
# Renders overlay to output/lane_preview.jpg
```

### Production Deployment Notes

- **Gunicorn Single-Worker + Threads**: Always run `--workers 1` (e.g., `gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 16 --timeout 120 wsgi:app` as configured in [`Dockerfile`](Dockerfile)). Multiple workers would duplicate camera capture and split in-process signal/rate-limit state.
- **Hardened Docker Compose**: [`docker-compose.yml`](docker-compose.yml) binds strictly to `127.0.0.1:5000`, runs as non-root UID `10001` (`traffic`), mounts a `read_only: true` root filesystem with `/tmp` tmpfs, drops all Linux capabilities (`cap_drop: [ALL]`), enables `no-new-privileges:true`, persists state via named volumes (`traffic-data`, `traffic-logs`, `traffic-uploads`, `traffic-output`), and monitors `/readyz`.
- **TLS Reverse Proxy**: Terminate TLS in nginx or Caddy, set `TRAFFIC_COOKIE_SECURE=1` and `TRAFFIC_TRUST_PROXY=1`, disable proxy buffering on `/stream` (`proxy_buffering off`), and match `client_max_body_size` to `uploads.max_mb` (default `200 MB`).
- **Online SQLite WAL Backups**: Safely snapshot the live database without downtime:
  ```bash
  sqlite3 data/traffic.db ".backup '/var/backups/traffic-$(date +%F).db'"
  ```

Complete host setup, nginx TLS config, `systemd` unit, monitoring alerts, and go-live security checklist: **[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)**.

---

## Honest Limitations & Licensing

- **Single-Camera, Single-Intersection Scope**: Multi-camera or corridor-wide coordination requires extracting the worker and adding a shared external signal coordinator.
- **Operational Aid, Not Certified Enforcement**: Red-light detection is geometric (stop-line crossing on `RED`). Per-camera calibration and human review are required before any enforcement action.
- **No Stubbed Detectors**: Helmet detection and ANPR are intentionally excluded; automatic emergency-vehicle detection requires custom-trained weights (`models.emergency`) because stock COCO weights do not include ambulance/fire-truck classes. Manual operator priority is always available.
- **Licensing**:
  - **Ultralytics YOLO11 runtime & weights**: **AGPL-3.0** (or a commercial Ultralytics enterprise license). The detector backend is isolated in [`detection/base_detector.py`](detection/base_detector.py) if you need to substitute another runtime.
  - **Demo video (`data/demo.mp4`)**: Wikimedia Commons, **CC BY-SA 4.0** — see [`data/ATTRIBUTION.md`](data/ATTRIBUTION.md).
  - **Repository code**: No root `LICENSE` file is currently included; add a license matching your organization's policy before redistributing.

---

## Documentation & Contributing

### Repository Documentation

| Document | Contents |
| :--- | :--- |
| [`docs/API.md`](docs/API.md) | Authenticated `curl` workflows, JSON schemas, error codes, and Prometheus scrape config |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Docker Compose, nginx TLS reverse proxy, `systemd` service, backups, upgrades, and security go-live checklist |
| [`how_to_run_windows.md`](how_to_run_windows.md) | Windows PowerShell (`run.ps1`) and Command Prompt (`run.bat`) setup guide |
| [`data/ATTRIBUTION.md`](data/ATTRIBUTION.md) | Demo clip source, modifications, and CC BY-SA 4.0 attribution |

### Contributing & Security Guidelines

1. **Develop on a feature branch** and keep pull requests focused and well-tested.
2. **Verify locally before opening a PR** (mirrors [`.github/workflows/ci.yml`](.github/workflows/ci.yml)):
   ```bash
   python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
   pytest -q
   ```
3. **Security hygiene**: Never commit `.env`, credentials, or model weights. Keep new routes protected with `@login_required` / `@api_auth` and `@require_csrf` on mutations, and review the pre-production checklist in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md#10-security-checklist-before-go-live) before exposing any instance.
