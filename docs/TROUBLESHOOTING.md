# Production Troubleshooting & FAQ Guide

This guide covers diagnosing and resolving production incidents for **Smart Traffic Management** across Docker Compose, systemd, reverse proxies, RTSP camera feeds, YOLO computer vision inference, SQLite WAL storage, and edge hardware (Raspberry Pi / NVIDIA Jetson).

> **Safety reminder:** Never commit `.env`, production SQLite databases, or raw RTSP URLs with credentials. The application automatically masks embedded URL credentials in logs and UI via `redact_source()`, and you should mask them in tickets as well.

---

## Table of Contents

1. [Quick Triage Decision Tree](#1-quick-triage-decision-tree)
2. [RTSP & Video Ingestion Issues](#2-rtsp--video-ingestion-issues)
3. [YOLO / Computer Vision & CPU Performance Issues](#3-yolo--computer-vision--cpu-performance-issues)
4. [SQLite WAL & Storage Issues](#4-sqlite-wal--storage-issues)
5. [Authentication, CSRF & Reverse Proxy Issues](#5-authentication-csrf--reverse-proxy-issues)
6. [Docker & Edge Deployment Issues](#6-docker--edge-deployment-issues)
7. [Frequently Asked Questions (FAQ)](#7-frequently-asked-questions-faq)

---

## 1. Quick Triage Decision Tree

Start every incident by running the four checks below in order. Each step narrows the failure domain in under two minutes.

```text
START
  |
  +--> 1. GET /healthz (HTTP 200 {"status":"ok","version":"2.0.0"}?)
  |       |-- NO  --> Process/container is down, OOM-killed, or port 5000 is unreachable.
  |       |           Check: `docker compose ps`, `docker compose logs --tail=200`,
  |       |                  or `systemctl status smart-traffic`.
  |       v
  +--> 2. GET /readyz (HTTP 200 {"status":"ready","detector":true,"worker":true,"database":true}?)
  |       |-- HTTP 503:
  |       |     |-- "detector": false --> Missing/corrupt weights or `allow_download: false` (Section 3)
  |       |     |-- "worker": false   --> Camera/RTSP/sample video failed to open (Section 2)
  |       |     |-- "database": false --> SQLite locked, read-only volume, or corrupt DB (Section 4 & 6)
  |       v
  +--> 3. Inspect container/app logs & /metrics (with X-API-Key)
  |       |-- `traffic_worker_up == 0`       --> LiveWorker stopped or source unreadable (Section 2)
  |       |-- `traffic_fps < 0.5`            --> CPU saturation, large imgsz, or thermal throttling (Section 3 & 6)
  |       |-- HTTP 401 / 403 / 429 in proxy  --> Cookie/CSRF/X-Forwarded-Proto mismatch (Section 5)
  |       v
  +--> 4. Verify SQLite integrity & disk space
          |-- `PRAGMA integrity_check;` != "ok" --> Restore from backup (Section 4)
          |-- Disk > 90% full                   --> Checkpoint WAL & purge old outputs/snapshots (Section 4)
```

### Step-by-Step Triage Commands

```bash
# 1. Liveness check (process & Gunicorn responding)
curl -fsS http://127.0.0.1:5000/healthz
# Expected: {"status":"ok","version":"2.0.0"}

# 2. Readiness check (detector + live worker + SQLite)
curl -i http://127.0.0.1:5000/readyz
# Expected HTTP 200: {"status":"ready","detector":true,"worker":true,"database":true}

# 3. Container status and recent logs
docker compose ps
docker compose logs --tail=150 --timestamps traffic

# 4. Prometheus metrics (requires TRAFFIC_API_KEY)
curl -fsS -H "X-API-Key: ${TRAFFIC_API_KEY}" http://127.0.0.1:5000/metrics

# 5. SQLite integrity check (safe read-only check in WAL mode)
docker compose exec traffic python3 -c "
import sqlite3
conn = sqlite3.connect('/app/data/traffic.db', timeout=10)
print('integrity:', conn.execute('PRAGMA integrity_check;').fetchall())
print('journal_mode:', conn.execute('PRAGMA journal_mode;').fetchone())
conn.close()
"
```

### Symptom-to-Section Quick Reference

| Symptom | First Check | Go To |
| --- | --- | --- |
| `/readyz` returns `503` with `"worker": false` | `docker compose logs` for `could not open video source` | [Section 2](#2-rtsp--video-ingestion-issues) |
| `/readyz` returns `503` with `"detector": false` | `scripts/download_models.py --check` | [Section 3](#3-yolo--computer-vision--cpu-performance-issues) |
| `/readyz` returns `503` with `"database": false` | Volume permissions, disk space, `PRAGMA integrity_check` | [Section 4](#4-sqlite-wal--storage-issues) & [Section 6](#6-docker--edge-deployment-issues) |
| Login loop, `401`, or `403 invalid or missing CSRF token` | `TRAFFIC_COOKIE_SECURE`, `X-Forwarded-Proto`, `TRAFFIC_SECRET_KEY` | [Section 5](#5-authentication-csrf--reverse-proxy-issues) |
| Live feed frozen, black, or `/snapshot.jpg` returns `404` | RTSP transport, codec, `proxy_buffering off` | [Section 2](#2-rtsp--video-ingestion-issues) |
| High CPU (>90%) or `traffic_fps` below 1.0 | Model size, `imgsz`, `max_fps`, `detection_interval`, throttling | [Section 3](#3-yolo--computer-vision--cpu-performance-issues) & [Section 6](#6-docker--edge-deployment-issues) |
| `PermissionError` or `Read-only file system` on startup | UID `10001` ownership, `read_only: true` tmpfs mounts | [Section 6](#6-docker--edge-deployment-issues) |

---

## 2. RTSP & Video Ingestion Issues

The background `LiveWorker` (`dashboard/worker.py`) opens `camera_source` (configured via `config/system_config.json` or `TRAFFIC_CAMERA_SOURCE`) using OpenCV `cv2.VideoCapture`.

### 2.1 Camera Disconnects & `end of stream`

**Symptoms:**
- `/api/status` shows `worker.last_error: "end of stream"` or `"could not open video source: rtsp://..."`.
- `worker.last_frame_age_seconds` climbs continuously while `frames_read` stops incrementing.
- `/readyz` returns `503` with `"worker": false` if the initial `_open()` failed.

**Root Causes & Fixes:**
1. **Network / firewall drop on port 554:** Verify reachability from inside the container:
   ```bash
   docker compose exec traffic python3 -c "
   import socket
   s = socket.create_connection(('<camera-ip>', 554), timeout=5)
   print('TCP 554 reachable')
   s.close()
   "
   ```
2. **Unencoded special characters in RTSP password:** Characters like `@`, `/`, `:`, or `#` inside the password can confuse URL parsers. Percent-encode them (for example, `@` -> `%40`, `/` -> `%2F`) in `TRAFFIC_CAMERA_SOURCE`:
   ```bash
   TRAFFIC_CAMERA_SOURCE="rtsp://<camera-user>:<url-encoded-password>@<camera-ip>:554/stream1"
   ```
3. **Camera idle timeout or reboot:** Configure the camera to keep the RTSP session alive and ensure the container restart policy (`restart: unless-stopped`) or a healthcheck-driven watchdog restarts the service if `last_frame_age_seconds` exceeds your SLA.

### 2.2 RTSP TCP vs UDP Transport

**Symptoms:**
- Smearing, macroblocking, green artifacts, frequent packet loss, or `RTP: missed packets` in FFmpeg/OpenCV stderr.
- Connection hangs behind NAT or strict firewalls where UDP ephemeral ports are blocked.

**Root Cause:**
OpenCV's FFmpeg backend defaults to UDP for RTSP unless overridden. UDP drops packets over congested VLANs or Wi-Fi and is often blocked by firewalls.

**Fix:**
Force RTSP over TCP via `OPENCV_FFMPEG_CAPTURE_OPTIONS` in `.env` or `docker-compose.yml`:

```yaml
environment:
  OPENCV_FFMPEG_CAPTURE_OPTIONS: "rtsp_transport;tcp|stimeout;5000000"
```

| Transport | Pros | Cons | Recommended For |
| --- | --- | --- | --- |
| **TCP** (`rtsp_transport;tcp`) | Reliable delivery, firewall-friendly (single port 554), eliminates grey/smeared frames | Slightly higher latency under congestion | Production deployments, routed VLANs, Docker |
| **UDP** (`rtsp_transport;udp`) | Lowest latency on clean L2 LAN | Drops packets, breaks across NAT/firewalls | Isolated, dedicated camera LAN with zero packet loss |

### 2.3 Codec Errors (H.265/HEVC, MJPEG, Missing System Libraries)

**Symptoms:**
- `cv2.VideoCapture` opens briefly then returns `ok=False`, or logs `Could not find codec parameters` / `Invalid data found when processing input`.
- Import errors mentioning `libGL.so.1` or `libglib-2.0.so.0` on bare-metal/systemd hosts.

**Fixes:**
1. **Prefer H.264 Main/Baseline profile on the camera:** Many IP cameras default to H.265/HEVC on the main stream, which increases CPU decode overhead and can fail on older FFmpeg builds. Point `TRAFFIC_CAMERA_SOURCE` at the camera's H.264 sub-stream (for example, 1280x720 at 15-25 FPS, CBR, keyframe interval 1-2 seconds).
2. **Verify OpenCV/FFmpeg runtime libraries on non-Docker hosts:**
   ```bash
   sudo apt install -y libgl1 libglib2.0-0 libgomp1 ffmpeg
   ```
3. **Test decoding outside the web server:**
   ```bash
   ffprobe -rtsp_transport tcp -v error -show_streams "rtsp://<camera-user>:<camera-password>@<camera-ip>:554/stream1"
   ```

### 2.4 Black / Frozen Frames & Stream 404 / 503

**Symptoms:**
- Dashboard feed stays black or `/snapshot.jpg` returns `404`.
- Browser stream freezes after a few seconds behind a reverse proxy.
- `/stream` returns `503 Too many active streams` with `Retry-After: 5`.

**Fixes:**
1. **`404` on `/snapshot.jpg`:** No frame has been encoded yet. Check `/api/status` -> `worker.running` and `worker.last_error`.
2. **Frozen MJPEG behind Nginx:** Ensure `proxy_buffering off;` and `proxy_read_timeout 3600s;` are set on `location /stream` (see [Section 5](#5-authentication-csrf--reverse-proxy-issues)).
3. **`503 Too many active streams`:** The app enforces `processing.max_stream_clients` (default `6` in `config/system_config.json`) via a bounded semaphore. Close unused browser tabs or raise `processing.max_stream_clients` if your network bandwidth allows.
4. **Slow inference starving frame updates:** `LiveWorker` paces file playback with `cap.grab()` to stay in real time, but on live RTSP streams, very slow inference causes OpenCV's internal buffer to lag. Lower `processing.max_fps` or switch to `yolo11n.pt` (see [Section 3](#3-yolo--computer-vision--cpu-performance-issues)).

### 2.5 Missing Sample Video (`data/demo.mp4`) or Local Camera Permissions

**Symptoms:**
- Fresh deployment logs `could not open video source: data/demo.mp4` and `/readyz` returns `503`.
- Local USB camera (`TRAFFIC_CAMERA_SOURCE=0`) fails inside Docker.

**Fixes:**
1. **Default sample video missing:** `config/system_config.json` defaults to `"camera_source": "data/demo.mp4"`. In production, either set `TRAFFIC_CAMERA_SOURCE` to your real RTSP URL or mount/copy a valid MP4 into `/app/data/demo.mp4` (relative paths are resolved against the project root `/app`).
2. **Looping test clips:** Keep `"loop_video": true` in `config/system_config.json` when using a recorded MP4; otherwise the worker stops with `"end of stream"` at EOF.
3. **USB / V4L2 camera in Docker:** Pass the device through and ensure the `video` group can read it:
   ```yaml
   devices:
     - /dev/video0:/dev/video0
   group_add:
     - video
   ```

---

## 3. YOLO / Computer Vision & CPU Performance Issues

The detector wrapper (`detection/base_detector.py`) intentionally disables implicit network downloads (`models.allow_download: false`) so production deployments run only audited, pinned weights.

### 3.1 Missing Local Weights When `allow_download: false`

**Symptoms:**
- `/readyz` returns `503` with `"detector": false`.
- Logs show:
  ```text
  no model file found (looked for 'models/yolo11m.pt' and 'models/yolo11n.pt'); place weights in models/ or set TRAFFIC_MODEL
  ```
- Docker build fails at `python scripts/download_models.py --check`.

**Root Cause:**
Model weights are excluded from git, and `config/system_config.json` sets `"allow_download": false`. Both `models.detector` (`models/yolo11m.pt`) and `models.fallback` (`models/yolo11n.pt`) are absent or fail SHA-256 verification.

**Fixes:**
1. **Download and verify pinned weights (SHA-256 checked):**
   ```bash
   python3 scripts/download_models.py --model yolo11m
   # Or lightweight model for CPU/edge hosts:
   python3 scripts/download_models.py --model yolo11n
   # Verify digest:
   python3 scripts/download_models.py --check
   ```
2. **Docker build-time download:**
   ```bash
   docker compose build --build-arg DOWNLOAD_MODELS=1
   ```
3. **Air-gapped deployments:** Copy the verified `.pt` artifact from your internal mirror into `models/`, set `TRAFFIC_MODEL=models/yolo11m.pt` (or `models/yolo11n.pt`), and verify with `python3 scripts/download_models.py --check`. Do **not** enable `models.allow_download: true` in production.

### 3.2 High CPU Usage & Single-Worker Architecture

**Symptoms:**
- Container pegs all CPU cores (`docker stats` shows 400%+ CPU).
- Dashboard UI becomes sluggish or Gunicorn workers time out (`WORKER TIMEOUT`).

**Root Causes & Fixes:**
1. **Never increase Gunicorn `--workers` above 1:** Both `Dockerfile` and `docs/DEPLOYMENT.md` mandate `--workers 1 --threads 16`. Running multiple Gunicorn workers spawns duplicate `LiveWorker` capture threads and duplicate YOLO models, multiplying CPU and RAM usage and corrupting signal state.
2. **Limit PyTorch / OpenMP thread contention:** On shared hosts, cap BLAS/OpenMP threads in `.env` or `docker-compose.yml`:
   ```yaml
   environment:
     OMP_NUM_THREADS: "2"
     MKL_NUM_THREADS: "2"
   ```
3. **Upload job contention:** Video uploads run in a background `JobManager` (`uploads.max_workers: 1`, `uploads.detection_interval: 2`, `uploads.max_frames: 900`). If live feed FPS drops during uploads, increase `uploads.detection_interval` (e.g., to `4`) or lower `uploads.max_frames`.
4. **Use GPU acceleration where available:** Install `requirements-gpu.txt`, expose the GPU to Docker, and set `TRAFFIC_DEVICE=cuda:0` (default `auto` selects `cuda:0` only when `torch.cuda.is_available()` is true).

### 3.3 Low FPS Tuning & `imgsz` / Frame-Skip Trade-Offs

**Symptoms:**
- `/metrics` reports `traffic_fps` below `1.0` (or alert fires for `< 0.5` for 10 minutes).
- Signal controller reacts slowly to queue buildup.

**Key Tuning Knobs:**
- `TRAFFIC_MODEL` (`models.detector`): `models/yolo11m.pt` (40.7 MB, higher accuracy) vs `models/yolo11n.pt` (5.6 MB, ~3-5x faster on CPU).
- `models.imgsz`: Input inference resolution (default `640`).
- `processing.max_fps`: Maximum frames per second sent to `system.process_frame()` (default `3.0`).
- `processing.stream_fps`: MJPEG output frame rate (default `15.0`); lowering to `8.0-10.0` reduces JPEG encoding CPU.
- `TRAFFIC_DETECTION_INTERVAL` (`detection_interval`): Run YOLO every *N*-th processed frame (default `1`).

#### Trade-Off Matrix (`imgsz`, Model, and Frame-Skip)

| Configuration | Relative CPU Cost | Typical CPU FPS (4 vCPU) | Detection Accuracy Trade-Off | Best Use Case |
| --- | --- | --- | --- | --- |
| `yolo11m.pt`, `imgsz: 640`, `detection_interval: 1` | High (1.0x) | ~1.5 - 2.5 FPS | Highest; detects distant/small motorcycles & bicycles | GPU host or dedicated 4-8 vCPU server |
| `yolo11n.pt`, `imgsz: 640`, `detection_interval: 1` | Medium (~0.3x) | ~5 - 10 FPS | Minor drop on small/occluded vehicles | Standard CPU-only production node |
| `yolo11n.pt`, `imgsz: 480`, `detection_interval: 1` | Low (~0.2x) | ~8 - 14 FPS | Noticeable drop on far-field small objects; fine for close lanes | Edge devices (Raspberry Pi 5, low-power NUC) |
| `yolo11n.pt`, `imgsz: 320`, `detection_interval: 2` | Very Low (~0.1x) | ~15+ FPS effective | Misses small bikes/distant plates; red-light timing less precise | Constrained SBCs (Raspberry Pi 4) or thermal-limited edge |

**Recommended CPU-Only Tuning Baseline:**
```json
{
  "detection_interval": 2,
  "processing": {
    "max_fps": 2.0,
    "stream_fps": 10.0,
    "max_stream_clients": 4
  },
  "models": {
    "detector": "models/yolo11n.pt",
    "imgsz": 480,
    "confidence": 0.35,
    "allow_download": false
  }
}
```

> **Calibration note:** If detections are accurate but lane counts are zero or violations misfire, verify lane polygons with `python3 scripts/preview_lanes.py` and tune `stopline.y`, `violations.min_confidence`, and `violations.cooldown_seconds`.

---

## 4. SQLite WAL & Storage Issues

`core/db.py` uses SQLite in Write-Ahead Logging (`PRAGMA journal_mode=WAL`) mode with thread-local connections, `PRAGMA foreign_keys=ON`, and a `timeout=10` second busy timeout.

### 4.1 `sqlite3.OperationalError: database is locked`

**Symptoms:**
- API requests or worker writes fail with `database is locked`.
- `/readyz` intermittently returns `503` with `"database": false`.

**Root Causes & Fixes:**
1. **Multiple Gunicorn workers or duplicate containers:** Verify only **one** process writes to `data/traffic.db`:
   ```bash
   docker compose exec traffic ps aux
   ```
   Ensure Gunicorn runs with `--workers 1`.
2. **Database placed on NFS / SMB / network filesystem:** SQLite WAL relies on POSIX shared-memory (`-shm`) locking that is unsafe or broken on NFS/CIFS. Always store `TRAFFIC_DB_PATH` on local block storage (Docker named volume or local SSD/NVMe).
3. **External CLI or backup tool holding a write lock:** Never run raw `cp` or interactive `BEGIN EXCLUSIVE` transactions against the live database. Use `.backup` (see Section 4.4) and check open handles:
   ```bash
   fuser /opt/smart-traffic-management/data/traffic.db
   ```

### 4.2 WAL File Growth & Checkpointing

**Symptoms:**
- `data/traffic.db-wal` grows to hundreds of megabytes or gigabytes while `data/traffic.db` stays small.
- Disk space shrinks unexpectedly despite low row counts.

**Root Cause:**
SQLite checkpoints the WAL automatically every 1000 pages, **unless** a long-running read transaction (for example, an unclosed `sqlite3` CLI session or a stuck query) pins an older WAL frame, preventing truncation.

**Fix:**
1. Close any external `sqlite3` sessions inspecting the database.
2. Run a manual WAL checkpoint (safe while the service is running; `TRUNCATE` resets the WAL file size to 0 once no readers hold old frames):
   ```bash
   docker compose exec traffic python3 -c "
   import sqlite3
   conn = sqlite3.connect('/app/data/traffic.db', timeout=10)
   # Returns (busy, log_frames, checkpointed_frames)
   print(conn.execute('PRAGMA wal_checkpoint(TRUNCATE);').fetchone())
   conn.close()
   "
   ```
   If the first tuple element (`busy`) is `1`, a reader is still active; retry with `PRAGMA wal_checkpoint(PASSIVE);` or schedule a brief maintenance restart.

### 4.3 Disk Full, Violation Snapshots & Output Cleanup

**Symptoms:**
- `OSError: [Errno 28] No space left on device` or `sqlite3.OperationalError: database or disk is full`.
- Upload jobs fail to write annotated MP4 files into `output/`.

**Storage Locations to Audit:**
```bash
docker compose exec traffic du -sh /app/data /app/data/violations /app/logs /app/uploads /app/output
df -h
```

**Built-In Cleanup & Retention Controls:**
1. **Annotated upload outputs (`output/`):** Automatically pruned by `_cleanup_output_dir()` using `config/system_config.json`:
   - `uploads.output_retention_hours` (default `24`)
   - `uploads.max_output_files` (default `50`)
   - `uploads.max_output_mb` (default `500`)
2. **Database rows (`violations`, `signal_events`, `lane_metrics`, `audit_log`, `uploads`, expired `sessions`):**
   - Trigger an on-demand retention purge as an **admin** (requires CSRF token or valid session):
     ```bash
     # Uses retention.days (default 90) or pass {"days": 30}
     curl -fsS -X POST https://traffic.example.gov/api/purge \
       -H "Content-Type: application/json" \
       -H "X-CSRF-Token: <csrf-token>" \
       -b cookies.txt \
       -d '{"days": 30}'
     ```
   - To purge automatically on every startup, set `"retention": {"days": 90, "purge_on_start": true}` once approved by your records-retention policy.
3. **Violation evidence snapshots (`data/violations/`):** Archive or remove old `.jpg` snapshots according to your retention policy after backing them up off-host.
4. **Reclaim SQLite free pages after a large purge:** During a maintenance window with the service stopped, run `sqlite3 data/traffic.db "VACUUM;"`.

### 4.4 Safe Online Backup & Restore

**Online Backup (safe while running in WAL mode):**
```bash
# Using sqlite3 CLI (or Python's sqlite3.Connection.backup())
sqlite3 /opt/smart-traffic-management/data/traffic.db \
  ".backup '/var/backups/traffic-$(date +%F).db'"
gzip -9 "/var/backups/traffic-$(date +%F).db"
```

> **Warning:** Never copy `traffic.db` with `cp` while the service is running without also quiescing writes; copying only `traffic.db` without `traffic.db-wal` produces a truncated or corrupted database.

**Restore Procedure:**
```bash
# 1. Stop the application container
docker compose stop traffic

# 2. Decompress backup and verify integrity before replacing live DB
gunzip -c /var/backups/traffic-YYYY-MM-DD.db.gz > /tmp/restore-traffic.db
sqlite3 /tmp/restore-traffic.db "PRAGMA integrity_check;"

# 3. Replace DB and remove stale WAL/SHM sidecar files
mv /tmp/restore-traffic.db /opt/smart-traffic-management/data/traffic.db
rm -f /opt/smart-traffic-management/data/traffic.db-wal \
      /opt/smart-traffic-management/data/traffic.db-shm

# 4. Fix ownership for container user (UID 10001) and restart
sudo chown 10001:10001 /opt/smart-traffic-management/data/traffic.db
docker compose start traffic
curl -fsS http://127.0.0.1:5000/readyz
```

---

## 5. Authentication, CSRF & Reverse Proxy Issues

`core/security.py` and `dashboard/app.py` enforce:
- Session cookies with `HttpOnly=True`, `SameSite="Lax"`, and `Secure` controlled by `TRAFFIC_COOKIE_SECURE=1`.
- Signed CSRF tokens (`URLSafeTimedSerializer`, 12-hour max age) validated via `X-CSRF-Token` header or `csrf_token` form field on all state-changing routes.
- Machine-to-machine auth via `X-API-Key` header (`TRAFFIC_API_KEY`).
- Sliding-window login rate limiting (`security.max_login_attempts: 5` per `security.login_window_seconds: 300`).

### 5.1 `401` and `403` CSRF Mismatches Behind Nginx / Caddy / Traefik

**Symptoms:**
- Login form returns `403` with `"Session expired. Try again."`.
- API POST/PUT/DELETE requests return `403 {"error": "invalid or missing CSRF token"}` or `401 {"error": "authentication required"}`.
- Users are repeatedly redirected back to `/login` after submitting valid credentials.

**Common Root Causes:**
1. **`TRAFFIC_SECRET_KEY` not set (ephemeral key):** If `TRAFFIC_SECRET_KEY` is empty, `create_app()` generates a random key on every restart, invalidating all existing session cookies and CSRF tokens. Generate and persist a 64-char hex key in `.env`:
   ```bash
   python3 -c "import secrets; print('TRAFFIC_SECRET_KEY=' + secrets.token_hex(32))"
   ```
2. **Proxy stripping or mangling custom headers:** Some proxies drop headers containing underscores or non-standard names unless forwarded cleanly. Ensure `X-CSRF-Token` and `X-API-Key` pass through untouched.
3. **Browser cache serving stale login HTML/CSRF token:** The app sets `Cache-Control: no-store` on `/`, `/stream`, and `/api/*`. Ensure your reverse proxy or CDN does **not** cache `/login` or strip `Set-Cookie`.
4. **CSRF token expired (>12 hours):** Leaving a dashboard tab open overnight expires the signed CSRF token (`max_age=43200`). Refresh the page to obtain a new token.

### 5.2 `Secure` Cookie Behind HTTP vs HTTPS

**Symptoms:**
- Submitting `/login` over plain `http://` redirects to `/login` again with no error, or fails with `403 Session expired. Try again.`.
- Browser DevTools -> Application -> Cookies shows **no** `session` cookie stored.

**Root Cause:**
`TRAFFIC_COOKIE_SECURE=1` sets the `Secure` attribute on Flask's session cookie. Browsers refuse to store or send `Secure` cookies over plain HTTP (except `localhost` in some browsers).

**Fix:**
- **Production (HTTPS via reverse proxy):** Keep `TRAFFIC_COOKIE_SECURE=1`, terminate TLS at the reverse proxy, and redirect all HTTP (port 80) traffic to HTTPS (port 443).
- **Local HTTP-only lab/dev testing:** Set `TRAFFIC_COOKIE_SECURE=0` in `.env` (never use `0` on an untrusted network).

### 5.3 `X-Forwarded-Proto`, `X-Forwarded-For`, and Login Rate-Limit Lockouts

**Symptoms:**
- Redirect URLs or generated links use `http://` instead of `https://`.
- One failed login locks out **all** users behind the reverse proxy (`429 Too many attempts. Try again later.`).

**Root Cause:**
When `TRAFFIC_TRUST_PROXY=0` (default), `client_ip()` uses `request.remote_addr`, which is the reverse proxy's IP (`127.0.0.1` or Docker bridge IP). Every user shares one rate-limit bucket.

**Fix:**
1. Configure the reverse proxy to **overwrite** (not append to) `X-Forwarded-For` with the true client IP, and always send `X-Forwarded-Proto` and `Host`.
2. Set `TRAFFIC_TRUST_PROXY=1` and `TRAFFIC_COOKIE_SECURE=1` in `.env`.

### 5.4 Verified Reverse Proxy Snippets

#### Nginx
```nginx
server {
    listen 443 ssl http2;
    server_name traffic.example.gov;

    ssl_certificate     /etc/letsencrypt/live/traffic.example.gov/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/traffic.example.gov/privkey.pem;

    location /stream {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 210m;
        proxy_read_timeout 300s;
    }
}
```

#### Caddy
```caddyfile
traffic.example.gov {
    reverse_proxy 127.0.0.1:5000 {
        flush_interval -1
        header_up Host {host}
        header_up X-Forwarded-For {remote_host}
        header_up X-Forwarded-Proto {scheme}
    }
}
```

#### Traefik (Docker Labels / Dynamic Config)
```yaml
labels:
  - "traefik.enable=true"
  - "traefik.http.routers.traffic.rule=Host(`traffic.example.gov`)"
  - "traefik.http.routers.traffic.entrypoints=websecure"
  - "traefik.http.routers.traffic.tls.certresolver=letsencrypt"
  - "traefik.http.services.traffic.loadbalancer.server.port=5000"
  - "traefik.http.services.traffic.loadbalancer.responseforwarding.flushinterval=100ms"
```

> **Note for Traefik:** Traefik sets `X-Forwarded-Proto: https` and `X-Forwarded-For` automatically on TLS entrypoints. Ensure `forwardedHeaders.trustedIPs` is restricted to your edge load balancer if Traefik sits behind another proxy.

---

## 6. Docker & Edge Deployment Issues

`Dockerfile` creates an unprivileged user `traffic` (`UID 10001`), and `docker-compose.yml` hardens the container with `read_only: true`, `tmpfs: [/tmp]`, `cap_drop: [ALL]`, and `no-new-privileges:true`.

### 6.1 Non-Root Volume Permissions (`UID 10001`)

**Symptoms:**
- Container exits immediately or logs:
  - `PermissionError: [Errno 13] Permission denied: '/app/logs/traffic.log'`
  - `sqlite3.OperationalError: unable to open database file`
  - `PermissionError: [Errno 13] Permission denied: '/app/uploads/...'`

**Root Cause:**
When replacing Docker named volumes (`traffic-data`, `traffic-logs`, `traffic-uploads`, `traffic-output`) with host bind mounts (e.g., `./data:/app/data`), host directories owned by `root:root` (`0:0`) or the host login user (`1000:1000`) are not writable by container user `traffic` (`UID 10001`).

**Fix:**
```bash
sudo mkdir -p data/violations logs uploads output
sudo chown -R 10001:10001 data logs uploads output
sudo chmod 750 data logs uploads output
```

Verify from inside the container:
```bash
docker compose exec traffic id
# Expected: uid=10001(traffic) gid=10001(traffic) groups=10001(traffic)
```

### 6.2 `read_only: true` Rootfs & `/tmp` `tmpfs` Sizing

**Symptoms:**
- `OSError: [Errno 30] Read-only file system` when Ultralytics/Matplotlib attempts to write cache/config files under `/home/traffic/.config` or `/app`.
- Large video uploads (up to `uploads.max_mb: 200`) fail with `No space left on device` while buffering temporary files in `/tmp`.

**Fixes:**
1. **Size `/tmp` tmpfs explicitly** in `docker-compose.yml` to accommodate concurrent uploads and OpenCV temporary buffers:
   ```yaml
   read_only: true
   tmpfs:
     - /tmp:size=512m,mode=1777
   ```
2. **Redirect ML library cache/config directories to `/tmp`:**
   ```yaml
   environment:
     TMPDIR: /tmp
     YOLO_CONFIG_DIR: /tmp/ultralytics
     MPLCONFIGDIR: /tmp/matplotlib
   ```
3. **Never disable `read_only: true` as a shortcut:** Keep the root filesystem read-only and grant write access strictly to the mounted volumes (`/app/data`, `/app/logs`, `/app/uploads`, `/app/output`) and `/tmp`.

### 6.3 Thermal Throttling & Edge Constraints (Raspberry Pi / NVIDIA Jetson)

**Symptoms:**
- FPS starts acceptable after boot, then drops by 40-70% after 5-15 minutes of continuous operation.
- Container is unexpectedly killed with exit code `137` (OOM killer).

**Diagnostics on Raspberry Pi:**
```bash
# Check CPU temperature (throttling begins at 80 C)
vcgencmd measure_temp

# Check throttling/under-voltage bitmask (0x0 = healthy)
vcgencmd get_throttled
# Bit 0 (0x1): Under-voltage detected
# Bit 1 (0x2): ARM frequency capped
# Bit 2 (0x4): Currently throttled
# Bit 3 (0x8): Soft temperature limit active
```

**Diagnostics on NVIDIA Jetson:**
```bash
# Monitor GPU/CPU clocks, RAM, and thermal zones in real time
sudo tegrastats --interval 2000

# Verify active power mode
sudo nvpmodel -q
```

**Mitigations for Edge Hardware:**
1. **Cooling & power:** Use active cooling (heatsink + PWM fan) and an official power supply rated for full sustained load (5V/5A USB-C PD on Raspberry Pi 5; barrel jack / rated PSU on Jetson).
2. **Right-size the detector:** On Raspberry Pi, use `TRAFFIC_MODEL=models/yolo11n.pt`, `models.imgsz: 480` (or `320`), `processing.max_fps: 2.0`, and `TRAFFIC_DETECTION_INTERVAL=2`. On Jetson, enable CUDA (`TRAFFIC_DEVICE=cuda:0`) and lock a sustainable `nvpmodel` thermal profile.
3. **Prevent OOM kills (`Exit 137`):** Set container memory limits and reduce `uploads.max_mb` / `uploads.max_frames` on 4 GB edge boards:
   ```yaml
   deploy:
     resources:
       limits:
         cpus: "3"
         memory: 3g
   ```

---

## 7. Frequently Asked Questions (FAQ)

### Q1: Why must Gunicorn run with `--workers 1`?
The `LiveWorker` capture loop, `SignalController` state machine, `RateLimiter`, and MJPEG frame cache live in-process. Starting multiple workers duplicates camera connections, runs redundant YOLO inference, splits rate-limit counters, and causes SQLite write contention. Scale HTTP concurrency with `--threads 16` instead.

### Q2: How do I recover if I lost the bootstrap admin password?
The bootstrap password is only logged once on first start when `TRAFFIC_ADMIN_PASSWORD` is empty and the `users` table has no rows. To reset an existing admin password, run a one-off Python snippet inside the container:
```bash
docker compose exec traffic python3 -c "
import os
from core.db import Database
from core.security import UserStore
db = Database(os.environ.get('TRAFFIC_DB_PATH', '/app/data/traffic.db'))
store = UserStore(db, bootstrap_user='admin', bootstrap_password='')
assert store.change_password('admin', '<new-strong-password>')
print('Password updated and previous sessions revoked.')
"
```

### Q3: Why does `/metrics` return `401` when Prometheus scrapes it?
`/metrics` is protected by `@api_auth`. Configure Prometheus to send the `X-API-Key` header matching `TRAFFIC_API_KEY`, or restrict `/metrics` to your internal management network at the reverse proxy.

### Q4: What should I attach when escalating an unresolved production issue?
Collect a redacted diagnostic bundle (never include `.env` or raw passwords):
1. Output of `curl -i http://127.0.0.1:5000/healthz` and `/readyz`.
2. Output of `docker compose ps`, `docker stats --no-stream`, and `df -h`.
3. Last 200 lines of `docker compose logs --timestamps traffic`.
4. Output of `python3 scripts/download_models.py --check`.
5. Output of `PRAGMA integrity_check;` and `PRAGMA journal_mode;` on `data/traffic.db`.
