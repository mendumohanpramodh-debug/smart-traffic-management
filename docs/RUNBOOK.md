# Operations Runbook

This runbook covers Day-2 operations, SQLite WAL maintenance, and incident response playbooks for the **Smart Traffic Management** system (`version 2.0.0`). All paths, endpoints, metrics, and database tables are grounded in the repository implementation (`core/db.py`, `core/security.py`, `core/logging_setup.py`, `dashboard/app.py`, `dashboard/worker.py`, `detection/base_detector.py`, `detection/violations.py`, and `scripts/download_models.py`).

For initial installation, sizing, and environment variable definitions, see [`docs/DEPLOYMENT.md`](DEPLOYMENT.md).

---

## 1. Day-2 Operations

### Health & Readiness Verification

| Endpoint | Auth | Expected Healthy Response | What It Checks |
| --- | --- | --- | --- |
| `GET /healthz` | Public | `200` `{"status":"ok","version":"2.0.0"}` | Gunicorn/Flask process is alive and serving HTTP. |
| `GET /readyz` | Public | `200` `{"status":"ready","detector":true,"worker":true,"database":true}` | YOLO detector loaded (`density_detector.available`), `LiveWorker` running (or intentionally disabled via `TRAFFIC_DISABLE_WORKER=1`), and SQLite `Database.ping()` (`SELECT 1`) succeeds. Returns `503` if any check is `false`. |
| `GET /api/status` | `X-API-Key` or session | `200` JSON with `worker`, `detector`, `signals`, `stats` | Detailed live worker telemetry: `frames_read`, `frames_processed`, `last_frame_age_seconds`, `last_error`, `uptime_seconds`, and redacted `source`. |
| `GET /snapshot.jpg` | Session (`viewer`+) | `200` `image/jpeg` (`404` if no frame encoded yet) | Confirms `LiveWorker` has produced at least one annotated JPEG frame. |

Quick health check commands:

```bash
# Liveness & readiness
curl -fsS http://127.0.0.1:5000/healthz
curl -fsS http://127.0.0.1:5000/readyz

# Detailed worker and detector status
curl -fsS -H "X-API-Key: ${TRAFFIC_API_KEY}" http://127.0.0.1:5000/api/status | jq '{status, worker, detector}'
```

### Log Inspection

`core/logging_setup.py` writes logs to **both** console (stdout/stderr) and a rotating file:

- **File path**: `logs/traffic.log` (configured by `logging.dir` in `config/system_config.json`), rotated at **10 MB** with **5 backups** (`traffic.log.1` through `traffic.log.5`, ~60 MB max).
- **Format**: `%(asctime)s | %(levelname)-7s | %(name)s | %(message)s`
- **Logger namespaces**:
  - `traffic` — initialization and logging bootstrap
  - `traffic.web` — Flask app lifecycle, login rate limits, unhandled 500s
  - `traffic.worker` — `LiveWorker` open/close, capture errors, crash tracebacks
  - `traffic.main` — `SmartTrafficManagementSystem` pipeline, DB persistence warnings, offline video processing
  - `traffic.detector` — YOLO model resolution, load errors, inference errors
  - `traffic.violations` — snapshot write failures
- **Noisy libraries**: `ultralytics`, `urllib3`, and `werkzeug` are set to `WARNING` by default.
- **Credential safety**: RTSP URL credentials in `camera_source` are masked (`user:***@host`) by `core/config.py:redact_source()` before logging.

Common inspection commands:

```bash
# Docker Compose
docker compose logs -f --tail=200 traffic

# systemd
sudo journalctl -u smart-traffic -f -n 200

# Rotating file directly
tail -n 200 -f logs/traffic.log
grep -E "ERROR|WARNING" logs/traffic.log | tail -n 50
```

#### Audit Trail Inspection

Authentication events (`login`, `login_failed`, `logout`, `password_change`), operator actions (`signal_override`, `signal_override_clear`, `upload`), and admin actions (`user_create`, `purge`) are stored in the SQLite `audit_log` table:

```bash
# Via API (admin session cookie required)
curl -fsS -b /tmp/traffic.cookies "http://127.0.0.1:5000/api/audit?limit=100" | jq

# Directly via sqlite3 (read-only query)
sqlite3 -header -column data/traffic.db \
  "SELECT id, ts, username, role, action, detail, ip FROM audit_log ORDER BY id DESC LIMIT 30;"
```

### Prometheus Metrics & Alerting Signals

`GET /metrics` exposes Prometheus text exposition format (`text/plain; version=0.0.4`) and requires `@api_auth` (`X-API-Key` header matching `TRAFFIC_API_KEY`, or an authenticated session cookie):

```bash
curl -fsS -H "X-API-Key: ${TRAFFIC_API_KEY}" http://127.0.0.1:5000/metrics
```

> **Prometheus scrape authentication note**: `core/security.py:api_auth` validates the **`X-API-Key`** request header (not `Authorization: Bearer`). When scraping with Prometheus, inject `X-API-Key` via a reverse proxy / sidecar (for example, an internal nginx `/metrics` location restricted to the Prometheus server IP that sets `proxy_set_header X-API-Key "<key>";`) or a collector that supports custom HTTP headers (such as OpenTelemetry Collector `prometheus` receiver or Grafana Alloy).

#### Exported Metrics Reference (`dashboard/app.py`)

| Metric | Type | Meaning |
| --- | --- | --- |
| `traffic_vehicles_current` | `gauge` | Vehicles detected in the most recent processed frame. |
| `traffic_vehicles_unique` | `counter` | Unique tracked vehicle IDs (`SimpleTracker`) since process start. |
| `traffic_violations_total` | `counter` | Violations detected since process start. |
| `traffic_signal_changes_total` | `counter` | Signal phase transitions since process start. |
| `traffic_fps` | `gauge` | Rolling 30-frame pipeline processing throughput (frames/sec). |
| `traffic_worker_up` | `gauge` | `1` when `LiveWorker` is running, `0` when stopped or failed. |
| `traffic_violations_24h` | `gauge` | Violations recorded in SQLite over the last 24 hours. |
| `traffic_uptime_seconds` | `gauge` | Seconds since the Flask application initialized. |

#### Recommended Alerting Rules

| Alert | Condition | Severity | Action |
| --- | --- | --- | --- |
| **WorkerDown** | `traffic_worker_up == 0` for `2m` | Critical | Run [Playbook 3.1 (Camera/RTSP Disconnect)](#31-camera--rtsp-disconnect) and inspect `/readyz`. |
| **ReadinessFailing** | Blackbox probe `GET /readyz != 200` for `2m` | Critical | Inspect JSON payload (`detector`, `worker`, `database`) and logs. |
| **LowInferenceFPS** | `traffic_fps < 0.5` for `10m` (while `traffic_worker_up == 1`) | Warning | Run [Playbook 3.3 (High CPU / Frame Lag)](#33-high-cpu--frame-lag). |
| **StaleFrame** | `/api/status` `worker.last_frame_age_seconds > 30` | Warning | Camera stream stalled or worker wedged; run [Playbook 3.1](#31-camera--rtsp-disconnect). |
| **FrequentRestarts** | `changes(traffic_uptime_seconds[15m])` drops repeatedly (`traffic_uptime_seconds < 120`) | Critical | Check OOM kills (`dmesg`, `docker inspect`), unhandled exceptions in `logs/traffic.log`. |
| **DiskUsageHigh** | Host/PVC usage `> 80%` (Warning) / `> 90%` (Critical) | Warning / Critical | Run [Playbook 3.5 (Disk Full from Snapshots / Uploads)](#35-disk-full-from-snapshots--uploads). |
| **LoginBruteForce** | Spike in `login_failed` rows in `audit_log` or `login rate limit hit` in `logs/traffic.log` | Warning | Verify proxy headers (`TRAFFIC_TRUST_PROXY`), block offending source IPs at firewall/proxy. |

---

## 2. SQLite WAL Backup, Restore, Integrity & Data Retention

`core/db.py` opens SQLite with `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON`. Because active writes live in `traffic.db-wal` and `traffic.db-shm`, **never back up a running database with plain `cp`**.

### Online Backup (Safe While Running)

Use SQLite's online backup API (`.backup`), which produces a transactionally consistent snapshot without stopping the service. Include `data/violations/` evidence snapshots in the same backup cycle.

#### Bare-metal / `systemd`

```bash
BACKUP_DIR="/var/backups/smart-traffic/$(date -u +%F)"
mkdir -p "$BACKUP_DIR"

# 1. Consistent SQLite online backup
sqlite3 /opt/smart-traffic-management/data/traffic.db \
  ".backup '${BACKUP_DIR}/traffic.db'"

# 2. Verify backup integrity immediately
sqlite3 "${BACKUP_DIR}/traffic.db" "PRAGMA integrity_check;"

# 3. Compress DB and archive evidence snapshots
gzip -9 "${BACKUP_DIR}/traffic.db"
tar -czf "${BACKUP_DIR}/violations.tar.gz" -C /opt/smart-traffic-management/data violations
```

#### Docker Compose (named volume `traffic-data`)

```bash
BACKUP_DIR="/var/backups/smart-traffic/$(date -u +%F)"
mkdir -p "$BACKUP_DIR"

# Use python's sqlite3.backup() inside the running container (no sqlite3 binary required)
docker compose exec -T traffic python -c "
import sqlite3
src = sqlite3.connect('/app/data/traffic.db', timeout=10)
dst = sqlite3.connect('/tmp/traffic-backup.db')
with dst:
    src.backup(dst)
dst.close()
src.close()
"
docker compose cp traffic:/tmp/traffic-backup.db "${BACKUP_DIR}/traffic.db"
docker compose exec -T traffic rm -f /tmp/traffic-backup.db
gzip -9 "${BACKUP_DIR}/traffic.db"

# Archive violation snapshots from the container
docker compose exec -T traffic tar -czf - -C /app/data violations > "${BACKUP_DIR}/violations.tar.gz"
```

Store backups off-host, encrypted at rest, for at least 30 days (or per your organization's retention policy).

### Integrity Check & WAL Checkpoint

Run periodically or after an unclean power loss:

```bash
# Quick check (fast) and full integrity check (thorough)
sqlite3 data/traffic.db "PRAGMA quick_check;"
sqlite3 data/traffic.db "PRAGMA integrity_check;"

# Inspect WAL size and checkpoint frames back into main DB file
ls -lh data/traffic.db*
sqlite3 data/traffic.db "PRAGMA wal_checkpoint(PASSIVE);"
```

Expected output from `PRAGMA integrity_check;` is a single line: `ok`. During a maintenance window with the service stopped, you can run `PRAGMA wal_checkpoint(TRUNCATE);` to shrink `traffic.db-wal` to 0 bytes.

### Controlled Restore Procedure

Restoring replaces the live database file. Always stop the application first so no active thread holds open WAL/SHM descriptors:

```bash
# 1. Decompress and verify the backup BEFORE touching production
gunzip -c /var/backups/smart-traffic/2026-01-15/traffic.db.gz > /tmp/restore-traffic.db
sqlite3 /tmp/restore-traffic.db "PRAGMA integrity_check;"

# 2. Stop the service cleanly
#    Docker:  docker compose stop traffic
#    systemd: sudo systemctl stop smart-traffic
sudo systemctl stop smart-traffic

# 3. Preserve the current DB and remove stale WAL/SHM sidecars
TS=$(date -u +%Y%m%dT%H%M%SZ)
mv /opt/smart-traffic-management/data/traffic.db "/tmp/pre-restore-traffic-${TS}.db"
rm -f /opt/smart-traffic-management/data/traffic.db-wal \
      /opt/smart-traffic-management/data/traffic.db-shm

# 4. Install the verified backup with correct ownership
install -o traffic -g traffic -m 0640 /tmp/restore-traffic.db \
  /opt/smart-traffic-management/data/traffic.db

# (Optional) Restore evidence snapshots
tar -xzf /var/backups/smart-traffic/2026-01-15/violations.tar.gz \
  -C /opt/smart-traffic-management/data
chown -R traffic:traffic /opt/smart-traffic-management/data/violations

# 5. Start the service and verify readiness + recent rows
sudo systemctl start smart-traffic
curl -fsS http://127.0.0.1:5000/readyz
sqlite3 /opt/smart-traffic-management/data/traffic.db \
  "SELECT COUNT(*) AS users FROM users; SELECT MAX(ts) AS last_audit FROM audit_log;"
```

For Docker Compose, copy `/tmp/restore-traffic.db` into the `traffic-data` volume via a temporary container mounted with `-v <project>_traffic-data:/app/data` while `traffic` is stopped, remove `/app/data/traffic.db-wal` and `/app/data/traffic.db-shm`, ensure UID/GID `10001:10001` ownership, and run `docker compose start traffic`.

### Data Retention & Purge Procedures

#### Automated retention on startup

In `config/system_config.json`:

```json
"retention": {
  "days": 90,
  "purge_on_start": false
}
```

`purge_on_start` is `false` by default so restarts never delete evidence unexpectedly. When enabled, `create_app()` calls `Database.purge_older_than(days)` at startup. When disabled, startup still runs `Database.purge_expired_sessions()`.

#### Manual API purge (admin only)

```bash
# Assumes authenticated admin cookie jar /tmp/traffic.cookies and CSRF token $CSRF
curl -fsS -b /tmp/traffic.cookies -X POST http://127.0.0.1:5000/api/purge \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: ${CSRF}" \
  -d '{"days": 90}' | jq
# -> {"status": "ok", "days": 90, "removed": 1420}
```

`days` is clamped to `1..3650`, and the purge is recorded in `audit_log`.

#### Important scope note & disk reclamation

`Database.purge_older_than()` (`core/db.py`) deletes aged rows from `violations`, `signal_events`, `lane_metrics`, `audit_log`, and expired rows from `sessions`. It does **not**:
- Delete JPEG evidence files from `data/violations/`.
- Delete uploaded/annotated video files from `uploads/` or `output/` (or rows from `uploads`).
- Automatically shrink the SQLite file on disk.

Pair database purges with filesystem retention and periodic offline `VACUUM`:

```bash
# Example: delete violation snapshots and upload artifacts older than 90 days
# (only after backups/archival per legal retention policy)
find data/violations/ -type f -name 'violation_*.jpg' -mtime +90 -delete
find uploads/ output/ -type f -mtime +30 -delete

# Reclaim SQLite free pages during a maintenance window (service stopped)
sqlite3 data/traffic.db "VACUUM;"
```

---

## 3. Incident Playbooks

### 3.1 Camera / RTSP Disconnect

#### Symptoms
- `/readyz` returns HTTP `503` with `{"worker": false}` and `traffic_worker_up == 0` (initial open failure), **or**
- Live feed freezes, `/api/status` shows `worker.last_frame_age_seconds` climbing and `worker.last_error: "end of stream"`.
- Logs show `traffic.worker | ERROR | could not open video source: ...`

> **Code behavior note (`dashboard/worker.py`)**: If `_open()` fails at startup, `LiveWorker._run()` exits and sets `running = False` (`/readyz` becomes `503`). If an active RTSP stream drops mid-session, `cap.read()` returns `False`, sets `last_error = "end of stream"`, and retries `cap.read()` every `0.2s` without automatically recreating the `VideoCapture` object. A service restart is required to reopen a dropped RTSP handle.

#### Diagnosis
1. Check worker telemetry:
   ```bash
   curl -fsS -H "X-API-Key: ${TRAFFIC_API_KEY}" http://127.0.0.1:5000/api/status | jq '.worker'
   ```
2. Verify network reachability and RTSP port from the host:
   ```bash
   nc -vz <camera-ip> 554
   ```
3. Test OpenCV capture directly without modifying the running service (remember to quote the RTSP URL and avoid leaking credentials in shared shell history):
   ```bash
   python3 -c "import cv2, os; cap = cv2.VideoCapture(os.environ['TRAFFIC_CAMERA_SOURCE']); print('opened:', cap.isOpened()); print('read:', cap.read()[0]); cap.release()"
   ```
4. Check for local camera permission issues (if using `TRAFFIC_CAMERA_SOURCE=0`, ensure the container/user has access to `/dev/video0` and the `video` group).

#### Mitigation & Resolution
1. Restore camera power, NVR stream, firewall rule (`554/tcp`), or rotated RTSP credentials in `.env` / Kubernetes `Secret`.
2. Restart the service so `LiveWorker._open()` establishes a fresh `VideoCapture` session:
   ```bash
   # Docker Compose
   docker compose restart traffic
   # systemd
   sudo systemctl restart smart-traffic
   ```
3. If the primary camera is down for extended maintenance and operators need the dashboard up for offline video analysis, temporarily set `TRAFFIC_DISABLE_WORKER=1` (or point to a test clip) and restart.

#### Verification
- `curl -fsS http://127.0.0.1:5000/readyz` returns `200` (`"worker": true`).
- `/api/status` shows `worker.last_error: ""`, `worker.frames_processed` incrementing, and `worker.last_frame_age_seconds < 5`.
- `traffic_worker_up` returns to `1`.

---

### 3.2 YOLO Model Download Failure / Missing Weights

#### Symptoms
- Docker build fails at `RUN ... python scripts/download_models.py --check`.
- `/readyz` returns HTTP `503` with `{"detector": false}`.
- `/api/status` reports `detector.available: false` and `detector.error: "no model file found (looked for ...)"` or `"failed to load ..."`.
- `scripts/download_models.py` exits with `checksum/size mismatch; refusing to install the file` or a network timeout.

#### Diagnosis
1. Run the built-in integrity check:
   ```bash
   python3 scripts/download_models.py --check
   ```
2. Inspect `models/` and `TRAFFIC_MODEL` / `config/system_config.json`:
   ```bash
   ls -lh models/
   sha256sum models/*.pt
   ```
3. Compare against pinned digests in `scripts/download_models.py`:
   - `yolo11m.pt`: `40684120` bytes, SHA-256 `d5ffc1a674953a08e11a8d21e022781b1b23a19b730afc309290bd9fb5305b95`
   - `yolo11n.pt`: `5613764` bytes, SHA-256 `0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1`

#### Mitigation & Resolution
- **Online host (transient GitHub/network error)**: Re-run the downloader (writes to a `.part` temp file and atomically replaces only after SHA-256 verification):
  ```bash
  python3 scripts/download_models.py --model yolo11m
  ```
- **Air-gapped / restricted egress host**: Fetch the weights on a connected build machine or internal artifact mirror, copy `yolo11m.pt` (or `yolo11n.pt`) into `models/`, and verify:
  ```bash
  python3 scripts/download_models.py --check
  ```
- **Corrupted file**: Delete the corrupted `.pt` file (and any leftover `*.part` files in `models/`), re-transfer or re-download, then restart the service.
- **Emergency fallback**: If `models/yolo11n.pt` is already present and verified, set `TRAFFIC_MODEL=models/yolo11n.pt` and restart while restoring `yolo11m.pt`.
- Keep `models.allow_download: false` in production so the detector never attempts unverified runtime downloads.

#### Verification
- `python3 scripts/download_models.py --check` exits `0` (`detector ready: ...`).
- `GET /readyz` returns `200` with `"detector": true`.
- `GET /api/status` shows `detector.available: true` and `detector.error: ""`.

---

### 3.3 High CPU / Frame Lag

#### Symptoms
- `traffic_fps` drops below `0.5` or well below `processing.max_fps`.
- Host CPU pinned at 100% (`docker stats` / `top`), slow dashboard responses, or Gunicorn worker timeouts (`--timeout 120`).
- `/stream` returns HTTP `503` (`Too many active streams`).

#### Diagnosis
1. Check resource usage and active threads:
   ```bash
   docker stats --no-stream
   curl -fsS -H "X-API-Key: ${TRAFFIC_API_KEY}" http://127.0.0.1:5000/api/status | jq '{fps: .stats.fps, detector: .detector, worker: .worker}'
   ```
2. Check if offline video upload jobs (`POST /upload`) are running concurrently — each upload job creates a second `SmartTrafficManagementSystem` + YOLO inference loop (`main.py:process_video_file`).
3. Check whether inference fell back to CPU on a GPU host (`detector.device` / `torch.cuda.is_available()`):
   ```bash
   docker compose exec -T traffic python -c "import torch; print('cuda:', torch.cuda.is_available())"
   ```
4. Check active `/stream` connections (capped at `processing.max_stream_clients`, default `6`).

#### Mitigation & Resolution
Apply in order of least disruption:
1. **Switch to the lighter model** on CPU hosts: set `TRAFFIC_MODEL=models/yolo11n.pt` (~5× faster on CPU: `0.098 s/frame` vs `0.497 s/frame` for `yolo11m`) and restart.
2. **Throttle processing & stream rates** in `config/system_config.json`:
   - Lower `processing.max_fps` (e.g., from `3.0` to `1.5` or `2.0`).
   - Lower `processing.stream_fps` (e.g., from `15.0` to `8.0` or `10.0`).
   - Lower `models.imgsz` (e.g., from `640` to `480` or `512`).
   - Raise `uploads.detection_interval` (e.g., from `2` to `4` or `5`) to reduce CPU contention during offline uploads.
3. **Enable GPU acceleration** if an NVIDIA GPU is available: install `requirements-gpu.txt`, pass GPU to container, and set `TRAFFIC_DEVICE=cuda:0`.
4. **Limit concurrent viewers**: Lower `processing.max_stream_clients` if MJPEG encoding saturates CPU or network.

#### Verification
- `traffic_fps` stabilizes near `processing.max_fps`.
- CPU utilization drops below 80% steady-state and `/api/status` latency returns to `< 200 ms`.

---

### 3.4 Auth Lockout / Admin Password Reset

#### Symptoms
- Users receive HTTP `429` (`Too many attempts. Try again later.`) on `POST /login`.
- Logs show `traffic.web | WARNING | login rate limit hit for <ip>`.
- All admins are locked out due to a forgotten password or lost bootstrap password, or all users behind a proxy lock each other out simultaneously.

#### Diagnosis
1. **Check for proxy IP collapse**: If `logs/traffic.log` shows `login rate limit hit for 127.0.0.1` (or the nginx proxy IP), `TRAFFIC_TRUST_PROXY` is `0`/unset behind a reverse proxy. Every user shares one rate-limit bucket (`security.max_login_attempts: 5` per `security.login_window_seconds: 300`).
2. **Check account status in SQLite**:
   ```bash
   sqlite3 -header -column data/traffic.db "SELECT id, username, role, active, created_at FROM users;"
   ```
3. **Check `audit_log` for failed attempts**:
   ```bash
   sqlite3 -header -column data/traffic.db \
     "SELECT ts, username, action, ip FROM audit_log WHERE action='login_failed' ORDER BY id DESC LIMIT 20;"
   ```

#### Mitigation & Resolution

##### Case A: Rate-limit lockout (HTTP 429)
- Wait `security.login_window_seconds` (default **300 seconds / 5 minutes**) for the sliding window to expire, **or** restart the service (the in-process `RateLimiter` resets on restart).
- If all users were colliding on `127.0.0.1`, configure nginx with `proxy_set_header X-Forwarded-For $remote_addr;`, set `TRAFFIC_TRUST_PROXY=1` in `.env`, and restart.

##### Case B: Emergency admin password reset (without wiping the database)
Use the application's own `core.security.UserStore.change_password()` (which hashes with `pbkdf2:sha256:600000` and revokes all active sessions for that user in SQLite):

```bash
# Run on the host (activate .venv) or inside the container via `docker compose exec -T traffic ...`
# Prompts safely so the password is not saved in shell history
python3 - <<'PY'
import getpass
from core.config import load_config, project_path
from core.db import Database
from core.security import UserStore

username = input("Admin username to reset [admin]: ").strip() or "admin"
new_pw = getpass.getpass("New password (>= 12 chars): ")
assert len(new_pw) >= 12, "Password too short"

cfg = load_config()
db = Database(project_path(cfg["database"]["path"]))
db.set_user_active(username, True)  # re-enable if deactivated
store = UserStore(db, bootstrap_user="", bootstrap_password="")
assert store.change_password(username, new_pw), f"User {username!r} not found"
db.audit("breakglass-cli", "admin", "password_reset", f"reset {username}", "local")
print(f"Password updated and active sessions revoked for {username!r}.")
PY
```

If account compromise is suspected, also rotate `TRAFFIC_SECRET_KEY` and `TRAFFIC_API_KEY` and restart the service so every browser session cookie and machine token is immediately invalidated.

#### Verification
- Sign in at `/login` with the reset admin account; verify HTTP `302` redirect to `/`.
- Confirm `login` and `password_reset` entries appear in `GET /api/audit`.

---

### 3.5 Disk Full from Snapshots / Uploads

#### Symptoms
- Host or PVC disk usage reaches 95–100%.
- `/readyz` returns `503` (`{"database": false}`) or logs show `persistence failed: database or disk is full`.
- `traffic.violations | WARNING | could not save violation snapshot: ...`
- `POST /upload` fails with `500` during `file.save()` or `cv2.VideoWriter`.

#### Diagnosis
Identify which directory is consuming space:

```bash
df -h
du -sh data/ data/violations/ uploads/ output/ logs/
ls -lh data/traffic.db*
```

*(In Docker, run `docker compose exec -T traffic sh -c 'df -h /app/data /app/uploads /app/output /app/logs && du -sh /app/data /app/data/violations /app/uploads /app/output /app/logs'`.)*

#### Mitigation & Resolution
1. **Free space in `uploads/` and `output/` first** (usually the largest non-evidentiary files, up to `200 MB` per upload plus annotated MP4):
   ```bash
   # Remove uploaded inputs and annotated outputs older than 7 days
   find uploads/ output/ -type f -mtime +7 -delete
   ```
2. **Archive and prune `data/violations/` snapshots** (follow your records-retention approval before deleting evidence):
   ```bash
   # Archive snapshots older than 30 days to off-host storage, then remove locally
   find data/violations/ -type f -name 'violation_*.jpg' -mtime +30 -print0 \
     | tar --null -czf /var/backups/smart-traffic/violations-archive-$(date -u +%F).tar.gz --files-from -
   # Verify archive before deleting
   tar -tzf /var/backups/smart-traffic/violations-archive-$(date -u +%F).tar.gz | head
   find data/violations/ -type f -name 'violation_*.jpg' -mtime +30 -delete
   ```
3. **Checkpoint a large SQLite WAL file** if `data/traffic.db-wal` grew unbounded:
   ```bash
   sqlite3 data/traffic.db "PRAGMA wal_checkpoint(TRUNCATE);"
   ```
4. **Purge aged database rows** via `POST /api/purge` (see [Data Retention & Purge Procedures](#data-retention--purge-procedures)).
5. If SQLite entered an error state during disk exhaustion, restart the service after freeing space and run `PRAGMA integrity_check;`.

#### Verification
- `df -h` shows `< 80%` disk utilization.
- `GET /readyz` returns `200` with `"database": true`.
- `sqlite3 data/traffic.db "PRAGMA integrity_check;"` returns `ok`.

---

### 3.6 Graceful Restart & Rollback

#### What Happens on Restart
- **Persisted across restart**: SQLite tables (`users`, `sessions`, `violations`, `signal_events`, `lane_metrics`, `uploads`, `audit_log`), violation snapshots (`data/violations/`), and uploaded/output files. Browser sessions remain valid **only if** `TRAFFIC_SECRET_KEY` is unchanged.
- **Reset on restart**: `SmartSignalController` returns to its initial phase state, `LiveWorker` counters (`frames_read`, `frames_processed`, `traffic_vehicles_unique`) reset to `0`, in-memory `RateLimiter` buckets clear, and in-progress/completed `JobManager` upload job status (`/api/jobs/<job_id>`) is cleared from memory (already-finished uploads remain in the SQLite `uploads` table and `output/` directory).

#### Graceful Restart Procedure

1. Confirm no critical upload job is mid-processing (check operator activity or `docker compose logs --tail=50`).
2. Take a quick pre-change SQLite `.backup` (see [Online Backup](#online-backup-safe-while-running)).
3. Restart cleanly:
   - **Docker Compose**:
     ```bash
     docker compose restart traffic
     ```
   - **`systemd`**:
     ```bash
     sudo systemctl restart smart-traffic
     ```
   - **Kubernetes**:
     ```bash
     kubectl rollout restart deployment/smart-traffic
     kubectl rollout status deployment/smart-traffic
     ```
4. Verify `/healthz`, `/readyz`, `/api/status`, and the live feed in the browser.

#### Upgrade & Rollback Procedure

Always deploy version-tagged images (e.g., `smart-traffic:2.0.0`), never an untagged `latest`.

##### Upgrade
```bash
# 1. Back up SQLite DB + config before upgrading
#    (see Section 2: Online Backup)

# 2. Update image tag in docker-compose.yml (or git checkout <release-tag> on bare-metal)
docker compose pull             # or: docker compose build
docker compose up -d
curl -fsS http://127.0.0.1:5000/readyz
```

##### Rollback (Docker Compose)
```bash
# 1. Revert image tag in docker-compose.yml to the previous known-good version
docker compose down
# 2. If the failed release modified the SQLite schema, restore the pre-upgrade DB backup
#    (see Section 2: Controlled Restore Procedure)
docker compose up -d
curl -fsS http://127.0.0.1:5000/readyz
```

##### Rollback (`systemd` / bare-metal)
```bash
sudo systemctl stop smart-traffic
cd /opt/smart-traffic-management
sudo -u traffic git checkout <previous-release-tag>
sudo -u traffic .venv/bin/pip install -r requirements-cpu.txt
# Restore pre-upgrade DB backup if schema changed
sudo systemctl start smart-traffic
curl -fsS http://127.0.0.1:5000/readyz
```

##### Rollback (Kubernetes)
```bash
kubectl rollout undo deployment/smart-traffic
kubectl rollout status deployment/smart-traffic
```

#### Post-Restart / Post-Rollback Verification
- `GET /healthz` returns `200` with the expected `version`.
- `GET /readyz` returns `200` (`detector: true`, `worker: true`, `database: true`).
- `GET /api/status` confirms `worker.running: true`, `worker.last_error: ""`, and active detections.
- Existing admin/operator sessions still authenticate (confirming `TRAFFIC_SECRET_KEY` was preserved) and historical rows in `/api/violations` and `/api/audit` are intact.
