# Smart Traffic Management

An end-to-end traffic control and analytics system for a single intersection:
vehicle detection and tracking, per-approach density, adaptive signal timing,
red-light and footpath violations, an audited operator console, and offline
video analysis.

![Annotated demo frame](docs/screenshot.jpg)

The default demo runs on a real intersection clip and a YOLO11 detector. Every
number shown below is produced by the code in this repository — nothing is
mocked.

## What works

- **Detection & tracking** — YOLO11 (`yolo11m` by default, `yolo11n` for CPU),
  COCO vehicle classes, IoU tracker so a vehicle is counted once.
- **Lane analytics** — normalized polygons per approach, bottom-centre (ground
  point) assignment, five density levels, live per-lane counts.
- **Adaptive signals** — real phase machine `GREEN → YELLOW → ALL_RED → GREEN`,
  min/max green, demand-based lane selection, busy-lane extension, bounded
  emergency/operator priority.
- **Violations** — stop-line crossing while the approach is red, footpath
  encroachment, cooldown and per-track de-duplication, JPEG evidence snapshots.
- **Persistence** — SQLite (WAL) for violations, signal transitions, lane
  metrics, uploads, users and an append-only audit trail.
- **Dashboard** — live MJPEG feed, KPIs, signal cards, density bars, violation
  table, admin audit view. No CDN or internet access required.
- **Video analysis** — upload a clip, process it in the background, download the
  annotated MP4; jobs are tracked through the API.
- **Operations** — `/healthz`, `/readyz`, Prometheus-style `/metrics`, structured
  rotating logs, retention purge, Docker image, CI.
- **Security** — hashed passwords (PBKDF2), session auth, three roles, CSRF on
  every mutation, login/upload rate limits, machine API key, security headers,
  upload validation, path-traversal protection.

## Quick start

```bash
git clone <this-repo> smart-traffic-management
cd smart-traffic-management

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-cpu.txt

python scripts/download_models.py --model yolo11m
cp .env.example .env            # then set TRAFFIC_ADMIN_PASSWORD and TRAFFIC_SECRET_KEY
```

Start the server:

```bash
python dashboard/app.py
# or, for a production-style server:
gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app
```

Open <http://127.0.0.1:5000> and sign in with the bootstrap admin. If
`TRAFFIC_ADMIN_PASSWORD` is empty, a random password is generated on first start
and printed once to the log (`docker compose logs` / the terminal). The demo
clip at `data/demo.mp4` starts playing automatically.

On Windows use `run.ps1` or `run.bat`; on Linux/macOS `./run.sh`.

### First five minutes

1. Sign in, confirm the live feed shows boxes and lane overlays.
2. Click **Priority 30s** on a lane and watch the signal card turn green.
3. Upload a clip under **Analyse video** and download the annotated result.
4. `curl -s localhost:5000/healthz` and `curl -s localhost:5000/readyz`.
5. Change the admin password (or recreate the database) before exposing the app.

## Configuration

`config/system_config.json` is the single source of truth. Every value can be
overridden with an environment variable for container/12-factor deployments
(see `.env.example`), so the image never needs to be edited.

```jsonc
{
  "camera_source": "data/demo.mp4",     // 0 = first camera, or a file path
  "resolution": [1280, 720],
  "models": {
    "detector": "models/yolo11m.pt",
    "fallback": "models/yolo11n.pt",
    "confidence": 0.35,
    "imgsz": 640,
    "device": "auto",                    // "cpu", "cuda:0", ...
    "allow_download": false              // never download weights implicitly
  },
  "lanes": { "north": { "region": [[x, y], ...] }, ... },
  "stopline": { "enabled": true, "y": 0.6, "y_by_lane": {} },
  "signal": { "min_green": 8, "max_green": 45, "yellow": 3, "all_red": 1, "adaptive": true },
  "violations": { "red_light": true, "footpath": true, "cooldown_seconds": 8 },
  "retention": { "days": 90, "purge_on_start": false }
}
```

Lane polygons are normalized `[x, y]` pairs in `0..1`, so they survive a
resolution change. Pixel coordinates are also accepted.

### Calibrate lanes for a new camera

A polygon drawn for the wrong camera silently produces zero counts. After
editing the lane regions, render them onto a real frame:

```bash
python scripts/preview_lanes.py                       # first frame of camera_source
python scripts/preview_lanes.py --at 12.5             # seconds into the video
python scripts/preview_lanes.py --image frame.jpg     # a still you captured
# -> output/lane_preview.jpg
```

Repeat until every approach polygon covers its road and nothing else. Then set
`stopline.y` (or per-approach `stopline.y_by_lane`) so the line sits at the
painted stop line. Both values are normalized fractions of frame height.

## API

Session cookie or `X-API-Key` (when `TRAFFIC_API_KEY` is set) is accepted.
Mutations through a browser session also require `X-CSRF-Token` (or the
`csrf_token` form field). Full examples: [`docs/API.md`](docs/API.md).

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| GET | `/healthz` | public | liveness |
| GET | `/readyz` | public | detector + DB + worker readiness |
| GET | `/metrics` | API key / session | Prometheus metrics |
| GET | `/api/status` | any | worker, detector, signals, stats |
| GET | `/api/stats` | any | current counts, density, phase |
| GET | `/api/violations` | any | current + recent violations |
| GET | `/api/signals` | any | current + recent signal transitions |
| POST | `/api/override` | operator | force a green (`lane`, `duration`) |
| POST | `/api/override/clear` | operator | end priority early |
| POST | `/account/password` | any | change your own password (form) |
| POST | `/upload` | operator | queue a video analysis job |
| GET | `/api/jobs/<id>` | operator | job status/result |
| GET | `/api/audit` | admin | audit trail |
| GET/POST | `/api/users` | admin | list/create users |
| POST | `/api/purge` | admin | delete rows older than N days |

Roles: `viewer` (read), `operator` (read + upload + signal priority), `admin`
(everything). The bootstrap admin is created from `TRAFFIC_ADMIN_USER` /
`TRAFFIC_ADMIN_PASSWORD` on first start and stored hashed.

## Architecture

```
camera / video file
        │
   LiveWorker (one thread, real-time paced)
        │  frame
        ▼
SmartTrafficManagementSystem
   ├── TrafficDensityDetector (YOLO11 + lane polygons)
   ├── SimpleTracker (IoU, stable IDs)
   ├── ViolationDetector (stop line, footpath, evidence JPEG)
   ├── EmergencyAccidentDetector (optional custom weights)
   ├── SmartSignalController (phase state machine)
   └── Database (SQLite WAL: events, metrics, audit, users)
        │
        ├── latest results snapshot ──► Flask JSON API ──► dashboard
        └── latest annotated JPEG  ──► /stream (MJPEG)
```

The web layer never runs inference per viewer. One worker owns the capture and
pipeline; browser tabs only read the latest JPEG and snapshot, so CPU usage is
flat as viewers are added. This is also why the container runs **one** gunicorn
worker (with threads): the signal state and the worker are in-process.

### Detector choice (CPU, this machine)

| Model | Seconds/frame | Vehicles (3 demo frames) |
| --- | --- | --- |
| yolo11n | 0.098 | 18 |
| yolo11m | 0.497 | 36 |
| yolo11x | 1.260 | 38 |
| yolov8x | 1.536 | 40 |

`yolo11m` is the default because it finds noticeably more vehicles at a workable
rate; `yolo11n` is the fallback for low-power hosts. On a GPU, set
`TRAFFIC_DEVICE=cuda:0`. Weights are downloaded from the pinned Ultralytics
release and verified against a SHA-256 digest in `scripts/download_models.py`.

## Deployment

The tested path is Docker Compose behind a TLS reverse proxy:

```bash
cp .env.example .env
# set TRAFFIC_ADMIN_PASSWORD, TRAFFIC_SECRET_KEY, TRAFFIC_API_KEY, TRAFFIC_COOKIE_SECURE=1
python scripts/download_models.py --model yolo11m
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:5000/readyz
```

- Ports bind to `127.0.0.1`; terminate TLS in nginx/Caddy and proxy to 5000.
- The service runs as UID 10001, read-only root filesystem, all capabilities
  dropped, `no-new-privileges`, with named volumes for data/logs/uploads/output.
- A single gunicorn worker is required (see architecture). Use threads for
  concurrency, or split the worker into its own service before scaling out.
- Health checks call `/readyz`, which returns 503 until detector, database and
  worker are ready.

Step-by-step host setup, nginx/TLS, systemd, backups, upgrades, retention and a
security checklist: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Tests

```bash
pytest -q
```

52 tests cover configuration and validation, password/role/CSRF/rate-limit
security, the SQLite schema, lane assignment, tracking, violation rules, the
full signal phase machine, the real-time worker pacing, the HTTP auth/CSRF/RBAC
surface, upload validation, job processing and the end-to-end frame pipeline.
Integration tests skip automatically when weights or the sample clip are
missing. CI runs the suite on Python 3.11 and 3.12 and smoke-tests the Docker
image.

## Operational notes

- **Data**: SQLite database at `data/traffic.db` (WAL). Back up with
  `sqlite3 data/traffic.db ".backup '/backup/traffic-$(date +%F).db'"`.
  Retention is configurable; `purge_on_start` is off by default so a restart
  never deletes evidence unexpectedly.
- **Logs**: rotating files under `logs/` plus stdout for the container runtime.
- **Metrics**: `/metrics` exposes current vehicles, unique vehicles, violations,
  signal changes, FPS, worker state, 24h violations and uptime.
- **Audit**: logins, failed logins, overrides, uploads, user changes and purges
  are recorded with user, role, IP and timestamp.
- **No internet required at runtime**: no CDN assets, no implicit model
  downloads, all JS/CSS served locally.

## Honest limitations

- This is a **single-camera, single-intersection** system. Multi-camera
  coordination would require splitting the worker and adding a shared signal
  coordinator.
- Red-light detection is geometric (stop-line crossing while the approach is
  red). It is an operational aid, **not** a certified enforcement device, and it
  needs per-camera calibration and a human review workflow before any citation
  is issued.
- Helmet detection and automatic number-plate recognition are **not** included.
  The original stubs produced fake data and were removed.
- Automatic emergency-vehicle detection needs a custom trained model
  (`models.emergency`). Stock COCO weights do not contain ambulance/fire-truck
  classes, so the system reports this as unavailable instead of pretending.
  Manual/operator priority always works.
- Demo footage is a public sample, not a government camera feed.

## Licensing

- Detector weights and the Ultralytics runtime are **AGPL-3.0** (or a paid
  Ultralytics enterprise licence). Confirm this is acceptable for your
  distribution model before deploying; the detector backend is isolated in
  `detection/base_detector.py` so it can be replaced.
- Demo clip: Wikimedia Commons, CC BY-SA 4.0 — see
  [`data/ATTRIBUTION.md`](data/ATTRIBUTION.md).
- The upstream repository did not include a licence file. Add one that matches
  your organisation's policy before redistributing.
