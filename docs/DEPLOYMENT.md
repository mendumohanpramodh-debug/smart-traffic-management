# Deployment Guide

This guide covers sizing, installation, configuration, and production hardening for the **Smart Traffic Management** system (`version 2.0.0`). Every file path, route, and environment variable below is verified against the codebase (`core/config.py`, `core/security.py`, `core/db.py`, `dashboard/app.py`, `wsgi.py`, `Dockerfile`, and `docker-compose.yml`).

For Day-2 operations, backups, metrics alerting, and incident playbooks, see [`docs/RUNBOOK.md`](RUNBOOK.md). For HTTP API usage and examples, see [`docs/API.md`](API.md).

---

## 1. Prerequisites & Hardware Sizing

### Software & OS Prerequisites

- **Operating System**: Ubuntu 22.04/24.04 LTS or RHEL/Rocky Linux 9 (x86-64). Windows (`run.ps1`, `run.bat`) and macOS (`run.sh`) are supported for local development and demo evaluation.
- **Containerized deployment (recommended)**: Docker Engine + Docker Compose plugin (`docker compose`).
- **Bare-metal / VM deployment**:
  - Python **3.11** or **3.12** (tested in `.github/workflows/ci.yml`) with `venv` and `pip`.
  - Native libraries required by OpenCV and PyTorch (matching `Dockerfile`): `libgl1`, `libglib2.0-0`, `libgomp1`.
  - `sqlite3` CLI for online backups and integrity checks.
- **Time Synchronization**: Enable `chrony` or `systemd-timesyncd`. All database timestamps (`violations`, `signal_events`, `lane_metrics`, `audit_log`, `sessions`) are recorded in UTC ISO-8601 (`core/db.py:utc_now`) and require accurate clocks for an evidentiary audit trail.
- **Runtime Network**: No internet access or external CDN is required at runtime. All dashboard CSS/JS is served locally from `dashboard/static/`, and `models.allow_download` defaults to `false`.

### Hardware Sizing

Inference throughput is the dominant compute cost. The repository runs **one** live camera / single-intersection pipeline (`dashboard/worker.py`) plus optional offline video uploads (`dashboard/jobs.py` -> `main.py:process_video_file`).

| Profile | Compute | RAM | Expected Inference Throughput | Recommended Model & Settings |
| --- | --- | --- | --- | --- |
| **Low-power / Edge CPU** | 4 vCPU (x86-64) | 8 GB min | ~10 fps (`yolo11n` ~0.098 s/frame) | `TRAFFIC_MODEL=models/yolo11n.pt`, `processing.max_fps: 3.0`, `requirements-cpu.txt` |
| **Standard CPU Production** | 4–8 vCPU (x86-64) | 8–16 GB | ~2 fps (`yolo11m` ~0.497 s/frame) | `TRAFFIC_MODEL=models/yolo11m.pt`, `processing.max_fps: 2.0–3.0`, `requirements-cpu.txt` |
| **NVIDIA GPU Production** | 4 vCPU + NVIDIA GPU (4+ GB VRAM, e.g. T4/RTX/L4) | 16 GB | 15–30+ fps (`yolo11m` / `yolo11x`) | `TRAFFIC_DEVICE=cuda:0`, `requirements-gpu.txt` (CUDA 12.6 index by default; match host driver) |

> **RAM headroom for video uploads**: Each offline upload job (`POST /upload`) runs `SmartTrafficManagementSystem.process_video_file()`, which instantiates an isolated `SmartTrafficManagementSystem` and loads a detector instance so offline processing does not disturb live signal state. Provision **16 GB RAM** if operators routinely upload clips while live inference is active.

### Disk Sizing

| Path | Purpose | Sizing Guidance |
| --- | --- | --- |
| Application + Docker image + YOLO weights (`models/`) | Runtime + `yolo11m.pt` (38.8 MB) / `yolo11n.pt` (5.4 MB) | ~2–3 GB (CPU image) or ~6–8 GB (CUDA GPU image) |
| `data/traffic.db` (+ `-wal`, `-shm`) | SQLite WAL database (`violations`, `signal_events`, `lane_metrics`, `audit_log`, `users`, `uploads`, `sessions`) | ~100–500 MB/year depending on lane metrics interval (5 s) and signal/violation volume |
| `data/violations/` | JPEG evidence snapshots (`violation_YYYYMMDD_HHMMSS_<track_id>.jpg`) | 1–5 GB/month per camera depending on violation rate |
| `uploads/` and `output/` | Uploaded clips (capped at `uploads.max_mb`, default `200` MB each) and annotated MP4 outputs | 10–50 GB depending on upload frequency and cleanup cadence |
| `logs/traffic.log*` | Rotating application logs (`10 MB` × 5 backups, `core/logging_setup.py`) | Bounded at ~60 MB |

Plan at least **20–50 GB** of dedicated persistent storage for `/app/data`, `/app/uploads`, and `/app/output`, with disk-usage alerts at 80%.

### Camera RTSP & Dashboard Stream Bandwidth

- **Inbound RTSP feed**: At the default `resolution` of `[1280, 720]` and `25` fps, an H.264 RTSP stream typically consumes **2–4 Mbps** (up to 6–8 Mbps for high-motion 1080p streams). Place the capture host on the same VLAN or low-latency link as the camera/NVR (TCP port `554` for RTSP).
- **Outbound MJPEG `/stream`**: `LiveWorker` encodes annotated frames at JPEG quality `80` up to `processing.stream_fps` (default `15.0` fps). Each viewer tab consumes roughly **1.5–4 Mbps**. Concurrent streams are capped by `processing.max_stream_clients` (default `6`, returning HTTP `503` with `Retry-After: 5` when saturated), bounding total outbound MJPEG bandwidth to ~10–25 Mbps by default.

---

## 2. Deployment Options

### Option A: Local / Dev & Instant Demo Mode

The repository ships with a bundled sample intersection clip at `data/demo.mp4` (`camera_source: "data/demo.mp4"`, `loop_video: true` in `config/system_config.json`) so you can run a full end-to-end demo immediately with no camera hardware.

#### One-command launchers

- **Linux / macOS**:
  ```bash
  ./run.sh
  ```
- **Windows (PowerShell / Command Prompt)**:
  ```powershell
  .\run.ps1
  # or
  run.bat
  ```

Each launcher creates `.venv`, installs `requirements-cpu.txt`, downloads and SHA-256-verifies `models/yolo11m.pt` via `scripts/download_models.py`, copies `.env.example` to `.env` if absent, and starts `python dashboard/app.py`.

#### Manual setup

```bash
git clone <repo-url> smart-traffic-management
cd smart-traffic-management

python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements-cpu.txt        # or requirements-gpu.txt for CUDA GPUs

python scripts/download_models.py --model yolo11m
cp .env.example .env
# Edit .env and set TRAFFIC_SECRET_KEY and TRAFFIC_ADMIN_PASSWORD

python dashboard/app.py
```

Open `http://127.0.0.1:5000` and sign in with `TRAFFIC_ADMIN_USER` (default `admin`). If `TRAFFIC_ADMIN_PASSWORD` is left empty on a fresh database, a random password is generated and logged **once** at startup (`logger.warning` in `dashboard/app.py`).

#### Useful development variants

- **UI / API development without live capture**: Set `TRAFFIC_DISABLE_WORKER=1` so `LiveWorker` does not start while testing routes or templates.
- **Standalone CLI loop**: Run `python main.py` (uses `DISPLAY` / `WAYLAND_DISPLAY` for an OpenCV window, or runs headless if neither is set).

---

### Option B: Production Docker & Docker Compose (Recommended)

This is the tested production path (`Dockerfile` + `docker-compose.yml`), fronted by a TLS-terminating reverse proxy.

#### 1. Prepare weights (online or air-gapped)

Weights are intentionally excluded from git and verified against pinned SHA-256 digests in `scripts/download_models.py`:

```bash
# Option 1: download on the build host before docker compose build
python3 scripts/download_models.py --model yolo11m

# Option 2: fetch during docker build
docker compose build --build-arg DOWNLOAD_MODELS=1
```

For **air-gapped hosts**, copy `models/yolo11m.pt` (and optionally `models/yolo11n.pt`) from your CI artifact store into `models/` and verify:

```bash
python3 scripts/download_models.py --check
```

#### 2. Generate secrets and `.env`

```bash
cp .env.example .env
chmod 600 .env
python3 - <<'PY'
import secrets
print("TRAFFIC_SECRET_KEY=" + secrets.token_hex(32))
print("TRAFFIC_API_KEY=" + secrets.token_urlsafe(32))
PY
```

Populate `.env` with strong values for `TRAFFIC_ADMIN_PASSWORD`, `TRAFFIC_SECRET_KEY`, `TRAFFIC_API_KEY`, `TRAFFIC_CAMERA_SOURCE`, `TRAFFIC_COOKIE_SECURE=1`, and `TRAFFIC_TRUST_PROXY=1` (when behind a trusted proxy).

#### 3. Build and start

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:5000/readyz
docker compose logs -f --tail=100
```

Wait until `/readyz` returns HTTP `200` with `{"status":"ready","detector":true,"worker":true,"database":true}`.

#### Built-in container hardening (`Dockerfile` & `docker-compose.yml`)

- Runs as non-root user `traffic` (UID `10001`).
- `read_only: true` root filesystem with `tmpfs: [/tmp]`.
- `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]`.
- Publishes only to localhost (`127.0.0.1:5000:5000`) so the app is unreachable without the reverse proxy.
- Persists state in named volumes: `traffic-data` (`/app/data`), `traffic-logs` (`/app/logs`), `traffic-uploads` (`/app/uploads`), and `traffic-output` (`/app/output`).
- `Dockerfile` runs `gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 16 --timeout 120 --access-logfile - wsgi:app` with a `/healthz` `HEALTHCHECK`; `docker-compose.yml` overrides the healthcheck to `/readyz` (`start_period: 60s`).

#### Optional resource limits & NVIDIA GPU in Docker Compose

Add CPU/memory caps on shared hosts:

```yaml
services:
  traffic:
    deploy:
      resources:
        limits:
          cpus: "4"
          memory: 8g
```

For NVIDIA GPU inference, install the NVIDIA Container Toolkit, build using `requirements-gpu.txt` instead of `requirements-cpu.txt`, set `TRAFFIC_DEVICE=cuda:0` in `.env`, and expose the GPU to the container (`gpus: all` or `deploy.resources.reservations.devices` with `driver: nvidia`).

#### Reverse Proxy & TLS Termination (nginx)

Terminate TLS at nginx (or Caddy/HAProxy) on ports `80`/`443` and proxy to `http://127.0.0.1:5000`:

```nginx
server {
    listen 80;
    server_name traffic.example.gov;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name traffic.example.gov;

    ssl_certificate     /etc/letsencrypt/live/traffic.example.gov/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/traffic.example.gov/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    # Live MJPEG stream: buffering MUST be disabled and read timeout extended
    location /stream {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }

    # Restrict Prometheus scrape endpoint to management / monitoring subnet
    location /metrics {
        allow 10.0.0.0/8;
        allow 127.0.0.1;
        deny all;
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 210m;   # slightly above uploads.max_mb (200 MB)
        proxy_read_timeout 300s;
    }
}
```

Key proxy requirements:
- Use `proxy_set_header X-Forwarded-For $remote_addr;` (not `$proxy_add_x_forwarded_for`) when setting `TRAFFIC_TRUST_PROXY=1`, so untrusted clients cannot spoof `X-Forwarded-For` to bypass login/upload rate limits (`core/security.py:client_ip`).
- Set `TRAFFIC_COOKIE_SECURE=1` so session cookies carry the `Secure` attribute.
- Keep `client_max_body_size` slightly above `uploads.max_mb` (default `200` MB) so Flask's `413` handler or nginx behaves predictably.

---

### Option C: Bare-Metal / VM Linux with Gunicorn + `systemd`

Use this path where containers are not permitted.

#### 1. Install OS packages and application

```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv libgl1 libglib2.0-0 libgomp1 sqlite3 git

sudo useradd --system --create-home --home-dir /opt/smart-traffic-management --shell /usr/sbin/nologin traffic
sudo -u traffic git clone <repo-url> /opt/smart-traffic-management
cd /opt/smart-traffic-management

sudo -u traffic python3.12 -m venv .venv
sudo -u traffic .venv/bin/pip install --upgrade pip
sudo -u traffic .venv/bin/pip install -r requirements-cpu.txt   # or requirements-gpu.txt
sudo -u traffic .venv/bin/python scripts/download_models.py --model yolo11m

sudo -u traffic cp .env.example .env
sudo chmod 600 /opt/smart-traffic-management/.env
# Edit /opt/smart-traffic-management/.env with production secrets & camera source
```

#### 2. Why `--workers 1 --threads 8` is required

**Always run Gunicorn with `--workers 1`.** Do not increase `--workers` above `1`:

1. **Single camera & inference owner (`dashboard/worker.py`)**: `LiveWorker` opens the OpenCV `VideoCapture` device/RTSP stream and runs YOLO inference in a single background thread per process. Spawning multiple Gunicorn workers opens duplicate camera connections and runs duplicate YOLO inference on every worker, exhausting CPU/GPU and often failing on exclusive USB/V4L2 devices.
2. **In-process signal phase state machine (`signal_control/smart_signal.py`)**: `SmartSignalController` maintains the live `GREEN → YELLOW → ALL_RED → GREEN` phase timers and operator/emergency overrides in process memory. Multiple workers would diverge in phase state and apply overrides (`POST /api/override`) to only one worker.
3. **In-process jobs, rate limits, and stream cap (`dashboard/jobs.py`, `core/security.py`, `dashboard/app.py`)**: Upload job tracking (`JobManager` queried by `GET /api/jobs/<job_id>`), login/upload `RateLimiter` buckets, and the MJPEG `stream_semaphore` (`max_stream_clients`) all live in process memory. Multiple workers would cause `/api/jobs/<job_id>` to randomly `404` and fragment rate limiting.
4. **Safe HTTP concurrency via threads**: `--threads 8` (or `--threads 16` as in `Dockerfile`) handles concurrent browser tabs, API polling, and up to `max_stream_clients` (default `6`) MJPEG streams safely in one process, while `SmartTrafficManagementSystem` synchronizes state with locks/conditions and SQLite uses WAL mode.

#### 3. Create the `systemd` unit

Create `/etc/systemd/system/smart-traffic.service`:

```ini
[Unit]
Description=Smart Traffic Management
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=traffic
Group=traffic
WorkingDirectory=/opt/smart-traffic-management
EnvironmentFile=/opt/smart-traffic-management/.env
ExecStart=/opt/smart-traffic-management/.venv/bin/gunicorn \
  --workers 1 --threads 8 --timeout 120 \
  --bind 127.0.0.1:5000 \
  --access-logfile - \
  wsgi:app
Restart=on-failure
RestartSec=5
TimeoutStopSec=30

# Sandboxing
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/smart-traffic-management/data \
  /opt/smart-traffic-management/logs \
  /opt/smart-traffic-management/uploads \
  /opt/smart-traffic-management/output

[Install]
WantedBy=multi-user.target
```

Enable and verify:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now smart-traffic
sudo systemctl status smart-traffic
curl -fsS http://127.0.0.1:5000/readyz
```

---

### Option D: Kubernetes Deployment Overview

Because the application owns a live single-intersection pipeline and writes to an embedded SQLite WAL database, a Kubernetes deployment **must enforce a single active Pod** (`replicas: 1` and `strategy.type: Recreate`). Never use `RollingUpdate` with `maxSurge > 0` or `replicas > 1` against a shared SQLite `ReadWriteOnce` PVC.

#### Architecture & Resource Mapping

- **Workload**: `Deployment` with `replicas: 1` and `strategy: { type: Recreate }` (or a 1-replica `StatefulSet`).
- **Probes**:
  - `startupProbe`: `HTTP GET /readyz` on port `5000` (e.g., `initialDelaySeconds: 10`, `periodSeconds: 5`, `failureThreshold: 24` = 120 s budget for YOLO model load).
  - `readinessProbe`: `HTTP GET /readyz` on port `5000` (returns `200` only when `detector`, `worker`, and `database` are all healthy; `503` otherwise).
  - `livenessProbe`: `HTTP GET /healthz` on port `5000` (returns `200` with `{"status":"ok","version":"2.0.0"}` while the Gunicorn/Flask process is responsive).
- **Persistent Storage (`ReadWriteOnce` PVCs)**:
  - `/app/data` — SQLite database (`data/traffic.db`, `-wal`, `-shm`) and violation evidence snapshots (`data/violations/`).
  - `/app/uploads` — uploaded video files (`uploads/`).
  - `/app/output` — annotated output MP4 files (`output/`).
  - `/app/logs` — optional PVC or `emptyDir` (logs also write to stdout/stderr for cluster log shippers).
  - `/tmp` — `emptyDir` required when `readOnlyRootFilesystem: true`.
- **Configuration & Secrets**:
  - Store `TRAFFIC_SECRET_KEY`, `TRAFFIC_API_KEY`, `TRAFFIC_ADMIN_PASSWORD`, and any credentialed RTSP `TRAFFIC_CAMERA_SOURCE` in a Kubernetes `Secret` (managed via External Secrets Operator, Sealed Secrets, or KMS-encrypted etcd).
  - Mount custom `config/system_config.json` (calibrated lane polygons and stop lines) from a `ConfigMap` and point `TRAFFIC_CONFIG` to the mounted file path (e.g., `/etc/traffic/system_config.json`).

#### Reference Kubernetes Manifest Sketch

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: smart-traffic
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: smart-traffic
  template:
    metadata:
      labels:
        app: smart-traffic
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
      containers:
        - name: smart-traffic
          image: registry.example.gov/smart-traffic:2.0.0
          ports:
            - containerPort: 5000
              name: http
          env:
            - name: TRAFFIC_CONFIG
              value: /etc/traffic/system_config.json
            - name: TRAFFIC_DB_PATH
              value: /app/data/traffic.db
            - name: TRAFFIC_COOKIE_SECURE
              value: "1"
            - name: TRAFFIC_TRUST_PROXY
              value: "1"
            - name: TRAFFIC_LOG_LEVEL
              value: INFO
          envFrom:
            - secretRef:
                name: smart-traffic-secrets
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
          resources:
            requests:
              cpu: "2"
              memory: "4Gi"
            limits:
              cpu: "4"
              memory: "8Gi"
          startupProbe:
            httpGet: { path: /readyz, port: http }
            initialDelaySeconds: 10
            periodSeconds: 5
            failureThreshold: 24
          readinessProbe:
            httpGet: { path: /readyz, port: http }
            periodSeconds: 15
            timeoutSeconds: 5
            failureThreshold: 3
          livenessProbe:
            httpGet: { path: /healthz, port: http }
            periodSeconds: 30
            timeoutSeconds: 5
            failureThreshold: 3
          volumeMounts:
            - name: data
              mountPath: /app/data
            - name: uploads
              mountPath: /app/uploads
            - name: output
              mountPath: /app/output
            - name: logs
              mountPath: /app/logs
            - name: tmp
              mountPath: /tmp
            - name: config
              mountPath: /etc/traffic
              readOnly: true
      volumes:
        - name: data
          persistentVolumeClaim: { claimName: smart-traffic-data }
        - name: uploads
          persistentVolumeClaim: { claimName: smart-traffic-uploads }
        - name: output
          persistentVolumeClaim: { claimName: smart-traffic-output }
        - name: logs
          emptyDir: {}
        - name: tmp
          emptyDir: {}
        - name: config
          configMap: { name: smart-traffic-config }
```

For Ingress (e.g., `ingress-nginx`), configure TLS termination, `proxy-body-size: "210m"`, and disable proxy buffering (`proxy-buffering: "off"`, `proxy-read-timeout: "3600"`) on `/stream`.

---

## 3. Environment Variable Reference

`wsgi.py` calls `create_app()` with no arguments, so all production runtime overrides are driven by `config/system_config.json` (or `TRAFFIC_CONFIG`) plus the environment variables below. Every variable in this table is verified directly against `core/config.py`, `core/security.py`, `dashboard/app.py`, `wsgi.py`, and `main.py`.

| Variable | Source File | Config Key / Target | Type | Default | Description & Production Notes |
| --- | --- | --- | --- | --- | --- |
| `TRAFFIC_CONFIG` | `core/config.py` | Config file path | path | `config/system_config.json` | Path to JSON config file (relative to project root or absolute). |
| `TRAFFIC_CAMERA_SOURCE` | `core/config.py` | `camera_source` | string | `data/demo.mp4` | Capture source: `"0"` for local camera index 0, local video path, or `rtsp://...` URL. Embedded URL credentials are redacted in logs and `/api/status` via `redact_source()`. |
| `TRAFFIC_DETECTION_INTERVAL` | `core/config.py` | `detection_interval` | int (`>= 1`) | `1` | Run detection every Nth frame in CLI mode (`main.py:run_system`). |
| `TRAFFIC_MODEL` | `core/config.py` | `models.detector` | path/string | `models/yolo11m.pt` | Primary YOLO weights file. Falls back to `models.fallback` (`models/yolo11n.pt`) if missing. |
| `TRAFFIC_CONFIDENCE` | `core/config.py` | `models.confidence` | float | `0.35` | Detector confidence threshold (`0.0–1.0`). |
| `TRAFFIC_DEVICE` | `core/config.py` | `models.device` | string | `auto` | Inference device: `auto` (`cuda:0` if `torch.cuda.is_available()` else `cpu`), `cpu`, `cuda:0`, etc. |
| `TRAFFIC_HOST` | `core/config.py` | `security.host` | string | `127.0.0.1` | Bind host when running `python dashboard/app.py` directly (Gunicorn uses `--bind`). |
| `TRAFFIC_PORT` | `core/config.py` | `security.port` | int | `5000` | Bind port when running `python dashboard/app.py` directly (Gunicorn uses `--bind`). |
| `TRAFFIC_SECRET_KEY` | `core/config.py`, `dashboard/app.py` | `security.secret_key` / `SECRET_KEY` | string | `""` (ephemeral random) | Flask session & CSRF signing key. **Required in production** (64 hex chars). If unset, an ephemeral key is generated on every start and all browser sessions invalidate on restart. |
| `TRAFFIC_API_KEY` | `core/config.py`, `dashboard/app.py` | `security.api_key` / `API_KEY` | string | `""` (disabled) | Machine API key accepted via `X-API-Key` header on `@api_auth` routes (`/metrics`, `/api/status`, `/api/stats`, `/api/violations`, `/api/signals`). |
| `TRAFFIC_DB_PATH` | `core/config.py` | `database.path` | path | `data/traffic.db` | SQLite database file path (WAL mode enabled automatically). |
| `TRAFFIC_LOG_LEVEL` | `core/config.py` | `logging.level` | string | `INFO` | Root log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `TRAFFIC_ADMIN_USER` | `dashboard/app.py` | Bootstrap admin username | string | `admin` | Username seeded as `admin` on first start if not already present in `users`. |
| `TRAFFIC_ADMIN_PASSWORD` | `dashboard/app.py` | Bootstrap admin password | string | `""` (one-time random) | Password for bootstrap admin on first start. If empty and `users` table is empty, a random password is generated and logged once. Ignored once the user already exists in SQLite. |
| `TRAFFIC_COOKIE_SECURE` | `dashboard/app.py` | `SESSION_COOKIE_SECURE` | `"1"` / unset | unset (`False`) | Set to `1` behind HTTPS/TLS so session cookies are only transmitted over TLS. |
| `TRAFFIC_TRUST_PROXY` | `core/security.py` | `client_ip()` | `"1"` / unset | unset (`False`) | Set to `1` **only** behind a trusted reverse proxy that overwrites `X-Forwarded-For`. Enables accurate client IP for rate limiting and audit logs. |
| `TRAFFIC_DISABLE_WORKER` | `dashboard/app.py` | `worker_enabled` | `"1"` / unset | unset (`False`) | Set to `1` to disable the background `LiveWorker` capture thread (useful for tests or maintenance). `/readyz` still returns `200` when intentionally disabled. |
| `DISPLAY` / `WAYLAND_DISPLAY` | `main.py` | CLI GUI mode | string | unset | Used only by `python main.py` to decide whether to open an OpenCV window or run headless. |

> **Configuration precedence**: `core/config.py:load_config()` merges `DEFAULTS` -> JSON file (`TRAFFIC_CONFIG` or `config/system_config.json`) -> `TRAFFIC_*` environment variables, then validates structure before startup.

---

## 4. Lane Calibration Before Go-Live

Lane polygons in `config/system_config.json` are normalized `[x, y]` coordinates in `0..1`. Polygons drawn for the demo video will silently report zero vehicles on a real intersection camera.

After pointing `TRAFFIC_CAMERA_SOURCE` to the real camera (or capturing a still frame), render and verify the polygons and stop lines:

```bash
python scripts/preview_lanes.py                       # first frame of camera_source
python scripts/preview_lanes.py --at 12.5             # seek to 12.5s in a video
python scripts/preview_lanes.py --image frame.jpg     # inspect against a captured still
# Writes output/lane_preview.jpg and prints resolved pixel coordinates
```

Repeat until every lane polygon covers its approach cleanly and `stopline.y` (or per-approach `stopline.y_by_lane`) aligns with the painted stop line.

---

## 5. Production Security Hardening Checklist

Verify every item before exposing the deployment to operators:

- [ ] **Persistent `TRAFFIC_SECRET_KEY`**: Set a 64-character random hex secret (`secrets.token_hex(32)`) stored in a secret manager or `0600` `.env` file, never committed to git.
- [ ] **Dedicated `TRAFFIC_API_KEY`**: Set a strong random key (`secrets.token_urlsafe(32)`) for `/metrics` scraping and machine integrations; rotate periodically.
- [ ] **Bootstrap Admin Hardening**: Set a strong `TRAFFIC_ADMIN_PASSWORD` (16+ characters) for initial provisioning, create named `admin`/`operator`/`viewer` accounts via `/api/users`, and rotate or disable the bootstrap account.
- [ ] **TLS Termination & Cookie Security**: Enforce HTTPS (TLS 1.2/1.3) with HTTP→HTTPS redirect, HSTS at the reverse proxy, and `TRAFFIC_COOKIE_SECURE=1`.
- [ ] **Trusted Proxy Configuration**: Set `TRAFFIC_TRUST_PROXY=1` **only** when the reverse proxy overwrites `X-Forwarded-For` with `$remote_addr`; leave `0` if accessed directly.
- [ ] **Non-Root & Least Privilege**: Run as non-root (`traffic`, UID `10001`), read-only root filesystem (`read_only: true` in Docker / `ProtectSystem=strict` in `systemd`), `no-new-privileges`, and `cap_drop: [ALL]`.
- [ ] **Network Firewalling**: Bind Gunicorn to `127.0.0.1:5000` (never `0.0.0.0` on a public host interface). Allow inbound `443/tcp` (proxy) and SSH from management CIDRs only; restrict `/metrics` to the monitoring subnet; restrict outbound traffic to camera RTSP (`554/tcp`) and NTP (`123/udp`).
- [ ] **Model Supply-Chain Integrity**: Keep `models.allow_download: false` in `config/system_config.json` and verify weights with `python scripts/download_models.py --check`.
- [ ] **Audit Trail & Backups**: Ship `logs/traffic.log*` and container/systemd stdout to central logging; schedule encrypted off-host SQLite `.backup` jobs and test quarterly restores (see [`docs/RUNBOOK.md`](RUNBOOK.md)).
- [ ] **Governance & Compliance**: Confirm Ultralytics AGPL-3.0 or enterprise licensing, complete privacy/data-protection review for camera footage and violation snapshots, and ensure human review before any enforcement action.

---

## 6. Handover Acceptance Verification

Before signing off on a deployment:

1. `python -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py` and `pytest -q` pass.
2. `GET /healthz` and `GET /readyz` return HTTP `200`; `GET /metrics` returns `401` without credentials and `200` with `X-API-Key`.
3. Live MJPEG feed (`/stream`) renders detections, lane polygons, and stop lines for all configured approaches.
4. Operator signal priority (`POST /api/override`) changes the live phase and writes a `signal_override` row to `audit_log`.
5. Video upload (`POST /upload`) processes a clip and produces a downloadable annotated MP4 at `/output/<file>`.
6. RBAC enforced: `viewer` receives `403` on `/upload` and `/api/override`; `operator` receives `403` on `/api/users` and `/api/audit`; `admin` succeeds on all.
7. Restarting the service preserves users, sessions (with persistent `TRAFFIC_SECRET_KEY`), violations, signal events, and audit history.
8. SQLite online backup and restore verified on a clean instance.
