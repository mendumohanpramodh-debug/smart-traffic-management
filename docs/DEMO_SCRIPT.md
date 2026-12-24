# Smart Traffic Management — 10-Minute Live Demo Script & Walkthrough

**Audience:** Acquisition evaluators, municipal traffic engineering leads, CTOs, and enterprise buyers.  
**Duration:** 10 minutes (live walkthrough + structured Q&A).  
**Promise:** Every metric, bounding box, signal phase change, violation snapshot, and audit record shown in this demo is generated live by the codebase—nothing is mocked or pre-canned.

---

## Pre-Demo Setup Checklist

Complete these checks **15 minutes before** the presentation so the live feed, detector weights, and endpoints are verified and warm.

### 1. Choose a Runtime Mode (CPU-First Local or Docker Compose)

#### Option A — CPU-First Local Run (Recommended for Laptop Demos)

```bash
git clone <repo-url> smart-traffic-management
cd smart-traffic-management

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-cpu.txt

# Pre-download and SHA-256 verify weights (use yolo11n on low-power laptops)
python scripts/download_models.py --model yolo11m
python scripts/download_models.py --model yolo11n

# Configure environment without hardcoding credentials
cp .env.example .env
# Edit .env to set TRAFFIC_ADMIN_PASSWORD, TRAFFIC_SECRET_KEY, and TRAFFIC_API_KEY
# Example secret generation:
python3 -c 'import secrets; print("TRAFFIC_SECRET_KEY=" + secrets.token_hex(32)); print("TRAFFIC_API_KEY=" + secrets.token_urlsafe(32))'

# Start the server (single worker required for in-process signal state)
gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app
# Or for quick local launch:
# python dashboard/app.py
```

#### Option B — Docker Compose Demo Mode

```bash
cp .env.example .env
# Populate TRAFFIC_ADMIN_PASSWORD, TRAFFIC_SECRET_KEY, TRAFFIC_API_KEY in .env
python scripts/download_models.py --model yolo11m
docker compose up -d --build
docker compose ps
```

### 2. Verify Health & Readiness Endpoints

Confirm the application, SQLite database, YOLO11 detector, and live worker are all healthy before opening the browser:

```bash
# Liveness check (expected: HTTP 200 {"status":"ok",...})
curl -fsS http://127.0.0.1:5000/healthz

# Readiness check (expected: HTTP 200 {"status":"ready",...}; 503 if detector/DB/worker not ready)
curl -fsS http://127.0.0.1:5000/readyz
```

### 3. Prepare Sample Intersection Video & Browser Tabs

- [ ] Confirm the bundled sample clip `data/demo.mp4` is present (`camera_source: "data/demo.mp4"`, `loop_video: true` in `config/system_config.json`).
- [ ] Keep a second short clip (15–30 seconds, `.mp4` under 200 MB) ready on your desktop for the **Analyse video** upload segment (you can reuse a copy of `data/demo.mp4`).
- [ ] Optional: If demonstrating a customer-supplied intersection clip, pre-verify lane polygons with `python scripts/preview_lanes.py --at 5.0` and inspect `output/lane_preview.jpg`.
- [ ] Open `http://127.0.0.1:5000`, sign in with your demo `admin` account (never share the password on screen), and confirm the **LIVE** badge and bounding boxes are updating smoothly.
- [ ] Open a terminal window alongside the browser with `BASE=http://127.0.0.1:5000` exported (and `TRAFFIC_API_KEY` loaded from `.env` via `set -a; source .env; set +a`—never echoed to screen).

---

## Minute-by-Minute 10-Minute Walkthrough Script

| Time | Segment | Primary Focus |
| --- | --- | --- |
| **0:00–1:30** | Problem Statement & Command-Center Overview | Real-time lane counts, adaptive timing, zero-CDN offline UI |
| **1:30–3:30** | Live Computer-Vision Detection & Adaptive Signal Switching | YOLO11 + IoU tracking, lane polygons, phase state machine |
| **3:30–5:30** | Emergency Vehicle Preemption & Operator Manual Override | Bounded priority override, clearance phases, immutable audit trail |
| **5:30–7:30** | Video Upload Analysis & Automated Violation Evidence Review | Background job pipeline, annotated MP4, red-light/footpath evidence |
| **7:30–9:00** | Enterprise Security, Observability & Deployment Flexibility | RBAC/CSRF, Prometheus `/metrics`, SQLite WAL DR, Edge/Cloud |
| **9:00–10:00** | Q&A & Key Technical Proof Points | CTO & municipal buyer talking points |

---

### 0:00–1:30 — Problem Statement & Command-Center Overview

**Narrative (Say This):**
> "Most municipal intersections still run on fixed-time signal plans calibrated years ago. When an approach backs up—or an emergency vehicle arrives—the intersection cannot adapt without expensive inductive loops or proprietary cloud lock-in. Smart Traffic Management turns a standard intersection camera into a self-contained, adaptive command center that runs completely offline."

**On-Screen Actions:**
1. Point to the top status bar on `http://127.0.0.1:5000`: highlight **Detector** (`yolo11m.pt`), **Source** (`data/demo.mp4`), **FPS**, and the green live indicator.
2. Sweep across the four primary command-center panels:
   - **Live intersection** MJPEG feed (`/stream`) with annotated detections and lane overlays.
   - **Snapshot** KPI cards (**Vehicles now**, **Unique tracked**, **Violations 24h**, **Signal changes**).
   - **Adaptive signals** cards showing active phase, countdown, and per-lane demand.
   - **Lane density** bars mapping live vehicle counts across five density tiers (*Clear, Light, Moderate, Heavy, Congested*).
3. Call out the **zero-CDN offline UI**: open browser DevTools → Network tab (optional 5-second glance) to show every stylesheet and script is served locally—no external CDNs, no telemetry, and no internet connection required at runtime.
4. Note the architecture advantage: a single `LiveWorker` thread owns capture and inference, broadcasting the latest JPEG and state snapshot to all connected viewers so CPU usage stays flat regardless of how many operators watch the dashboard.

---

### 1:30–3:30 — Live Computer-Vision Detection & Adaptive Signal Switching

**Narrative (Say This):**
> "Under the hood, we run YOLO11 across COCO vehicle classes—cars, buses, trucks, motorcycles, and bicycles—paired with an IoU tracker so every vehicle receives a stable ID and is counted once instead of double-counted across frames."

**On-Screen Actions:**
1. Focus on the **Live intersection** panel and point out:
   - Stable bounding boxes and normalized polygon overlays for the four approaches (`north`, `east`, `south`, `west`). Explain that polygons use normalized `0..1` coordinates so they survive camera resolution changes, and vehicles are assigned by their ground point (bottom-center).
2. Watch the **Adaptive signals** and **Snapshot** panels as the signal cycles naturally:
   - Point out the real safety phase machine: `GREEN → YELLOW → ALL_RED → GREEN`.
   - Highlight the configurable guardrails from `config/system_config.json`: `min_green` (8s), `max_green` (45s), `yellow` (3s), and `all_red` (1s) clearance.
   - Explain how the controller selects the next green lane by live demand and extends green time for busy approaches without starving low-volume approaches.
3. Optional quick CLI proof of live JSON telemetry:
   ```bash
   curl -fsS -H "X-API-Key: $TRAFFIC_API_KEY" "$BASE/api/stats" | python3 -m json.tool | head -n 25
   ```

---

### 3:30–5:30 — Emergency Vehicle Preemption & Operator Manual Override with Audit Trail

**Narrative (Say This):**
> "In real operations, automation must always yield safely to emergency vehicles and human dispatchers—with full accountability. Every manual or emergency override respects yellow and all-red clearance intervals and writes an append-only audit entry."

**On-Screen Actions:**
1. In the **Adaptive signals** panel, click **Priority 30s** on a non-green approach (for example, `north` or `east`).
2. Point out three immediate responses:
   - The **Emergency priority active** alert banner appears at the top of the dashboard.
   - The signal controller transitions safely through `YELLOW` and `ALL_RED` before locking `GREEN` on the requested approach for the bounded duration (`POST /api/override`, clamped to 5–300 seconds).
   - Click **Clear priority** (or **Clear** on the banner) to trigger `POST /api/override/clear` and show immediate return to adaptive control.
3. Be transparent about automatic emergency-vehicle detection:
   - Explain that stock COCO weights do not include ambulance or fire-truck classes, so the system honestly reports automatic emergency detection as unavailable unless custom weights are configured via `models.emergency`—while operator/dispatch preemption via the UI or API (`POST /api/override`) is always active.
4. Scroll to the **Audit trail** panel (visible to `admin` role, backed by `GET /api/audit`):
   - Point to the new rows recording the exact **Time**, **User**, **Action** (`override` / `override_clear`), **Detail** (lane, duration, reason), and client **IP**.

---

### 5:30–7:30 — Video Upload Analysis & Automated Violation Evidence Review

**Narrative (Say This):**
> "Beyond live feeds, traffic engineers and incident investigators can upload recorded intersection clips for offline batch analysis using the exact same detector, tracker, and signal logic—and review red-light or footpath violations with timestamped JPEG evidence."

**On-Screen Actions:**
1. Click **Analyse video** in the navigation bar (`/upload`).
2. Drag-and-drop or choose the prepared sample MP4 clip and click **Start analysis**:
   - Note upload hardening while the progress bar runs: extension allow-list (`.mp4`, `.avi`, `.mov`, `.mkv`, `.webm`), OpenCV stream probing to reject renamed non-video files, 200 MB size cap, CSRF protection, and bounded background job queue (`GET /api/jobs/<id>`).
3. When **Analysis complete** renders, highlight the summary KPIs (**Frames**, **Processed**, **Vehicle detections**, **Violations**) and click **Open annotated video** to show the downloadable annotated MP4.
4. Return to the live dashboard and scroll to **Recent violations** (`GET /api/violations`):
   - Show the structured columns (**Time**, **Lane**, **Type**, **Vehicle**, **Confidence**).
   - Explain stop-line crossing (`stopline.y` / `stopline.y_by_lane`) while an approach is red, footpath encroachment polygons, per-track deduplication + cooldown (`cooldown_seconds: 8`) to prevent duplicate alerts, and JPEG evidence snapshots saved under `data/violations/`.
   - Emphasize governance honesty: geometric violation detection is an operational aid designed for human review before any enforcement citation.

---

### 7:30–9:00 — Enterprise Security, Observability (`/metrics`, SQLite WAL DR), and Edge/Cloud Deployment Flexibility

**Narrative (Say This):**
> "Municipal and enterprise buyers need more than a working CV model—they need security controls, observability, disaster recovery, and flexible deployment from roadside edge boxes to cloud VMs."

**On-Screen Actions (Terminal + Talking Points):**
1. **Prometheus Observability (`/metrics`):** Run in terminal (using `TRAFFIC_API_KEY` loaded from `.env`):
   ```bash
   curl -fsS -H "X-API-Key: $TRAFFIC_API_KEY" "$BASE/metrics" | head -n 20
   ```
   Point out live gauges and counters: current vehicles, unique vehicles, 24h violations, signal changes, FPS, worker health (`traffic_worker_up`), and uptime.
2. **Enterprise Security Controls:**
   - PBKDF2 password hashing, 3-role RBAC (`viewer`, `operator`, `admin`), CSRF tokens on every browser mutation, `X-API-Key` for machine integrations, login & upload rate limiting, path-traversal protection, and security headers.
   - Hardened container defaults in `docker-compose.yml`: non-root UID `10001`, `read_only: true` root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, bound to `127.0.0.1` behind a TLS reverse proxy (nginx/Caddy).
3. **SQLite WAL Disaster Recovery & Retention:**
   - All events, signal transitions, metrics, users, and audit logs live in SQLite with WAL mode (`data/traffic.db`).
   - Show the zero-downtime hot backup command (safe while the service is running):
     ```bash
     sqlite3 data/traffic.db ".backup '/tmp/traffic-backup-$(date +%F).db'"
     ```
   - Mention configurable retention (`retention.days: 90`, `purge_on_start: false` by default so restarts never drop evidence unexpectedly, plus admin `POST /api/purge`).
4. **Edge & Cloud Deployment Flexibility:**
   - Runs CPU-only on modest edge hardware (`yolo11n` at ~0.10 s/frame or `yolo11m` at ~0.50 s/frame), scales to GPU with `TRAFFIC_DEVICE=cuda:0`, and deploys via Docker Compose or bare-metal `systemd` + `gunicorn` with 12-factor environment overrides.

---

### 9:00–10:00 — Q&A & Key Technical Proof Points

Use this reference table to answer CTO, security, and municipal procurement questions directly and accurately.

| Stakeholder Question / Topic | Key Technical Proof Point | Reference in Repo |
| --- | --- | --- |
| **Can it run without internet / air-gapped?** | Yes. Zero CDN assets, all JS/CSS served locally, `allow_download: false` prevents implicit weight fetches, and `scripts/download_models.py --check` verifies SHA-256 digests offline. | `config/system_config.json`, `scripts/download_models.py` |
| **How does CPU vs. GPU performance scale?** | Single `LiveWorker` decouples inference from viewer count (flat CPU as operators join). Benchmarks: `yolo11n` ~0.098 s/frame, `yolo11m` ~0.497 s/frame on CPU; set `TRAFFIC_DEVICE=cuda:0` for GPU acceleration. | `README.md`, `docs/DEPLOYMENT.md` |
| **Why one Gunicorn worker?** | Capture loop, signal phase machine, and rate limiter are in-process; `--workers 1 --threads 8` gives HTTP concurrency without duplicating camera capture or splitting signal state. | `wsgi.py`, `docs/DEPLOYMENT.md` |
| **How is access controlled and audited?** | PBKDF2 password hashing, session cookies + `X-API-Key`, CSRF tokens on every mutation, 3-role RBAC (`viewer`, `operator`, `admin`), rate limits, and append-only audit trail (`GET /api/audit`). | `docs/API.md`, `dashboard/app.py` |
| **How do we handle backups & data retention?** | SQLite WAL supports live hot backups via `sqlite3 data/traffic.db ".backup ..."` without downtime; evidence snapshots live in `data/violations/`; retention purge is explicit (`POST /api/purge`). | `docs/DEPLOYMENT.md`, `docs/API.md` |
| **What about multi-intersection scaling?** | Current release is intentionally scoped to a single camera / single intersection. Multi-intersection coordination is a clean next step by separating the worker from a shared signal coordinator. | `README.md` |
| **Is red-light detection citation-ready?** | Geometric stop-line crossing is an operational aid with JPEG snapshots and cooldown deduplication—designed for human review before any enforcement citation. No fake ANPR/helmet stubs exist. | `README.md`, `config/system_config.json` |
| **What is the AI model licensing posture?** | Ultralytics YOLO11 weights/runtime are AGPL-3.0 (or commercial Ultralytics enterprise license). The detector interface is isolated in `detection/base_detector.py` for clean backend swapping if required. | `README.md`, `detection/base_detector.py` |

---

## Offline Fallback Plan

If venue Wi-Fi drops, an RTSP camera feed is unreachable, or a presenter laptop is CPU-constrained, follow this fallback sequence to deliver an uninterrupted demo:

1. **Zero-Network Guarantee:**
   - The dashboard loads 100% locally (`http://127.0.0.1:5000`) with no external fonts, scripts, or CDN calls.
   - Ensure `models.allow_download` remains `false` in `config/system_config.json` and that `models/yolo11m.pt` and `models/yolo11n.pt` were pre-cached before arrival (`python scripts/download_models.py --check`).
2. **Camera / RTSP Feed Unavailable → Automatic Local Clip Fallback:**
   - Set `TRAFFIC_CAMERA_SOURCE=data/demo.mp4` (the repository's default) with `loop_video: true` so the live MJPEG stream, adaptive signals, and violation pipeline run identically offline without any camera hardware.
3. **High CPU Load / Slow Laptop → Switch to `yolo11n`:**
   - Restart with `TRAFFIC_MODEL=models/yolo11n.pt` to drop inference time from ~0.50 s/frame to ~0.10 s/frame while keeping live boxes, tracking, and adaptive signal transitions smooth.
4. **Container Daemon Unavailable → Local Python Fallback:**
   - If Docker Desktop fails to start on the demo machine, activate `.venv` and run `python dashboard/app.py` directly against `data/demo.mp4`.
5. **Worst-Case Hardware Freeze → Pre-Generated Artifacts:**
   - Before the meeting, run one **Analyse video** job so an annotated MP4 already exists in `output/`, and keep `docs/screenshot.jpg` plus a saved copy of `GET /api/stats` and `GET /metrics` output on disk to walk through the architecture and proof points without losing momentum.
