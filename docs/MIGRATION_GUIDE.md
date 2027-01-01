# Version Upgrade, Schema Migration & Zero-Downtime Rollback Guide

This guide defines the standard operating procedures for upgrading **Smart Traffic Management** safely across releases, migrating configuration and SQLite schemas without data loss, draining in-flight requests cleanly, and executing a verified rollback if post-deploy checks fail.

> **Architectural constraint:** Smart Traffic Management runs a **single** Gunicorn worker (`--workers 1 --threads 16`) because the live capture loop (`LiveWorker`), adaptive signal state machine (`SmartSignalController`), and in-process rate limiter share process memory and write to a single SQLite WAL database (`data/traffic.db`). Never run multiple active replicas against the same camera feed or SQLite volume during an upgrade.

---

## 1. Pre-Upgrade Checklist

Complete every check below before pulling a new release or modifying production state.

- [ ] **Review release notes & diffs:** Identify new or deprecated keys in `config/system_config.json`, `TRAFFIC_*` environment variables, and SQLite schema changes in `core/db.py`.
- [ ] **Verify disk headroom:** Ensure at least `3x` the current size of `data/traffic.db` (plus evidence snapshots under `data/violations/`) is free on both the data volume and the backup destination.
- [ ] **Take a verified online SQLite backup:** Use SQLite's online backup API (safe while the service is running in WAL mode) rather than raw `cp` of a live database file.
- [ ] **Run `PRAGMA integrity_check`:** Confirm both the live database and the backup artifact report `ok` with zero foreign-key violations.
- [ ] **Verify configuration compatibility:** Dry-run `core.config.load_config()` against the target release's config validator and verify model weight checksums.
- [ ] **Validate in staging:** Restore the production backup into an isolated staging environment, execute the full upgrade procedure, and verify `/healthz`, `/readyz`, `/metrics`, and dashboard flows before touching production.

### 1.1 Taking a Verified Online SQLite Backup

```bash
set -euo pipefail
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="/var/backups/smart-traffic/${STAMP}"
mkdir -p "${BACKUP_DIR}"
chmod 0700 "${BACKUP_DIR}"

# 1. Online consistent snapshot via SQLite backup API (safe in WAL mode)
sqlite3 /opt/smart-traffic-management/data/traffic.db \
  ".timeout 10000" \
  ".backup '${BACKUP_DIR}/traffic.db'"

# 2. Verify backup integrity and foreign-key consistency
sqlite3 "${BACKUP_DIR}/traffic.db" "PRAGMA integrity_check;" | grep -qx "ok"
sqlite3 "${BACKUP_DIR}/traffic.db" "PRAGMA foreign_key_check;" | test -z "$(cat)"

# 3. Record baseline row counts and SHA-256 digest for rollback verification
sqlite3 "${BACKUP_DIR}/traffic.db" "
SELECT 'violations',    COUNT(*) FROM violations    UNION ALL
SELECT 'signal_events', COUNT(*) FROM signal_events UNION ALL
SELECT 'lane_metrics',  COUNT(*) FROM lane_metrics  UNION ALL
SELECT 'audit_log',     COUNT(*) FROM audit_log     UNION ALL
SELECT 'users',         COUNT(*) FROM users         UNION ALL
SELECT 'uploads',       COUNT(*) FROM uploads       UNION ALL
SELECT 'sessions',      COUNT(*) FROM sessions;
" > "${BACKUP_DIR}/row_counts.txt"

sha256sum "${BACKUP_DIR}/traffic.db" > "${BACKUP_DIR}/traffic.db.sha256"

# 4. Snapshot configuration (redacted copy or encrypted archive) and evidence images
cp /opt/smart-traffic-management/config/system_config.json "${BACKUP_DIR}/system_config.json"
tar -czf "${BACKUP_DIR}/violations-snapshots.tar.gz" -C /opt/smart-traffic-management/data violations
```

For Docker Compose deployments using the `traffic-data` named volume, run the online backup inside the running container and copy the verified file out:

```bash
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
docker compose exec -T traffic \
  python3 -c "import sqlite3; src=sqlite3.connect('/app/data/traffic.db'); dst=sqlite3.connect('/tmp/traffic-backup.db'); src.backup(dst); dst.close(); src.close()"
docker compose cp traffic:/tmp/traffic-backup.db "/var/backups/smart-traffic/traffic-${STAMP}.db"
docker compose exec -T traffic rm -f /tmp/traffic-backup.db
sqlite3 "/var/backups/smart-traffic/traffic-${STAMP}.db" "PRAGMA integrity_check;"
```

### 1.2 Checking Live Database Integrity

```bash
# Confirm WAL mode is active and database pages pass structural checks
sqlite3 /opt/smart-traffic-management/data/traffic.db "PRAGMA journal_mode;"
sqlite3 /opt/smart-traffic-management/data/traffic.db "PRAGMA integrity_check;"
sqlite3 /opt/smart-traffic-management/data/traffic.db "PRAGMA foreign_key_check;"
```

Expected output: `wal`, `ok`, and empty output from `PRAGMA foreign_key_check;`. Do **not** proceed with an upgrade if `PRAGMA integrity_check;` returns anything other than `ok`.

### 1.3 Verifying Configuration Compatibility & Model Weights

```bash
# Validate config/system_config.json and current TRAFFIC_* env overrides against core/config.py
python3 -c "from core.config import load_config, redact; import json; cfg = load_config(); print(json.dumps(redact(cfg), indent=2))"

# Verify local YOLO model weights match pinned SHA-256 digests (no implicit downloads)
python3 scripts/download_models.py --check
```

If `load_config()` raises `ConfigError`, fix the offending JSON field or `TRAFFIC_*` variable before deploying.

### 1.4 Staging Validation Gate

Before upgrading production:

1. Restore `${BACKUP_DIR}/traffic.db` and `system_config.json` into a staging host or staging container with `TRAFFIC_CAMERA_SOURCE=data/demo.mp4`.
2. Deploy the target pinned release tag in staging.
3. Confirm `GET /healthz` returns HTTP `200` (`{"status": "ok", ...}`) and `GET /readyz` returns HTTP `200` (`{"status": "ready", "detector": true, "worker": true, "database": true}`).
4. Verify historical violations, signal events, users, and audit entries remain queryable through `/api/status`, `/api/violations`, `/api/signals`, and `/api/audit`.
5. Run the release test suite (`pytest -q`) against the target build artifact.

---

## 2. Configuration & Environment Variable Migration Notes

### 2.1 `config/system_config.json` Evolution

`core/config.py` loads configuration in three deterministic layers:

1. Built-in `DEFAULTS` in `core/config.py`
2. Deep-merged overrides from `config/system_config.json` (or the path in `TRAFFIC_CONFIG`)
3. Environment variable overrides (`TRAFFIC_*`) applied last

Because `_deep_merge()` preserves unspecified nested keys from `DEFAULTS`, newly introduced optional keys (for example under `processing`, `uploads`, `retention`, or `security`) automatically inherit safe defaults on upgrade. However, strict validation in `_validate()` rejects:

- `resolution` without two positive integers (`[width, height]`)
- `fps <= 0` or `detection_interval < 1`
- Empty `lanes` or any lane polygon with fewer than 3 `[x, y]` points
- `signal.min_green < 1`, `signal.min_green > signal.max_green`, `signal.yellow < 1`, or `signal.all_red < 0`
- Empty `models.detector`

Always keep `retention.purge_on_start` set to `false` during upgrades so a restart never triggers an unexpected bulk deletion before backups are confirmed.

### 2.2 `TRAFFIC_*` Environment Variable Reference

Every deployment-specific override can be supplied via `.env` (mode `0600`, never committed to Git) or orchestrator secrets:

| Environment Variable | Config Path / Purpose | Migration & Compatibility Notes |
| --- | --- | --- |
| `TRAFFIC_CONFIG` | Path to JSON config (`config/system_config.json`) | Mount read-only in containers; validate before restart |
| `TRAFFIC_CAMERA_SOURCE` | `camera_source` | `0`, local file path, or RTSP URL; credentials are redacted by `redact_source()` |
| `TRAFFIC_DETECTION_INTERVAL` | `detection_interval` (int >= 1) | Must parse as integer; invalid values raise `ConfigError` |
| `TRAFFIC_MODEL` | `models.detector` | Pin local weight path (`models/yolo11m.pt` or `models/yolo11n.pt`) |
| `TRAFFIC_CONFIDENCE` | `models.confidence` (float) | Detection confidence threshold (default `0.35`) |
| `TRAFFIC_DEVICE` | `models.device` | `auto`, `cpu`, or `cuda:0` |
| `TRAFFIC_HOST` | `security.host` | Keep `127.0.0.1` behind a reverse proxy |
| `TRAFFIC_PORT` | `security.port` (int) | Default `5000` |
| `TRAFFIC_SECRET_KEY` | `security.secret_key` | 64-character hex string; omitting falls back to ephemeral key (breaks sessions on restart) |
| `TRAFFIC_API_KEY` | `security.api_key` | Machine API key (`X-API-Key`) for `/metrics` and automation |
| `TRAFFIC_DB_PATH` | `database.path` | Default `data/traffic.db` (`/app/data/traffic.db` in Docker) |
| `TRAFFIC_LOG_LEVEL` | `logging.level` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TRAFFIC_ADMIN_USER` | Bootstrap admin username | Default `admin`; only used if the user does not already exist in `users` |
| `TRAFFIC_ADMIN_PASSWORD` | Bootstrap admin password | Only applied on first bootstrap; existing PBKDF2 hashes in SQLite are preserved across upgrades |
| `TRAFFIC_COOKIE_SECURE` | `SESSION_COOKIE_SECURE` | Set to `1` whenever TLS terminates at the proxy |
| `TRAFFIC_TRUST_PROXY` | Proxy `X-Forwarded-For` trust | Set to `1` only behind a trusted proxy that overwrites `X-Forwarded-For` |
| `TRAFFIC_DISABLE_WORKER` | Disable `LiveWorker` thread | Set to `1` only for read-only maintenance/migration verification |

### 2.3 Secret Rotation Procedure

Never store production secrets in `config/system_config.json`, Git, container images, or shell history. Generate replacement secrets with Python's CSPRNG:

```bash
python3 -c 'import secrets; print("TRAFFIC_SECRET_KEY=" + secrets.token_hex(32)); print("TRAFFIC_API_KEY=" + secrets.token_urlsafe(32))'
```

- **Rotating `TRAFFIC_SECRET_KEY`:**
  1. Schedule rotation during a maintenance window because rotating the signing key immediately invalidates active Flask session cookies (operators must sign in again).
  2. Update the secret in your secret manager or `.env` (verify `chmod 0600 .env`), restart the service, and confirm operators can authenticate cleanly.
- **Rotating `TRAFFIC_API_KEY`:**
  1. Generate a new key and update the server secret alongside Prometheus scrapers and any CI/monitoring clients that pass `X-API-Key`.
  2. Restart the service and verify `curl -fsS -H "X-API-Key: ${NEW_API_KEY}" http://127.0.0.1:5000/metrics | head -n 5` succeeds while the old key returns HTTP `401`/`403`.
- **Rotating admin / operator passwords:**
  1. Changing `TRAFFIC_ADMIN_PASSWORD` in `.env` does **not** overwrite an existing user's PBKDF2 hash in SQLite (`INSERT OR IGNORE`).
  2. Rotate passwords through `POST /account/password` (for self-service) or create a new named admin via `POST /api/users` and deactivate the old account (which automatically revokes active rows in `sessions`).

---

## 3. SQLite Schema Migration Workflow

Smart Traffic Management persists seven tables in `data/traffic.db` (`core/db.py`): `violations`, `signal_events`, `lane_metrics`, `audit_log`, `users`, `uploads`, and `sessions`, with `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON`.

### 3.1 Forward-Only Migration Policy

All schema migrations follow a **forward-only, expand-and-contract** discipline:

1. **Additive first:** Prefer `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, and `ALTER TABLE ... ADD COLUMN ... DEFAULT ...` so both the outgoing and incoming application versions can read the database safely.
2. **No destructive in-place drops during an upgrade:** Never drop or rename live columns in the same release that stops reading them; defer column removal to a subsequent release after rollback risk has passed.
3. **Version tracking via `PRAGMA user_version`:** Record each applied migration revision atomically inside a transaction (`BEGIN IMMEDIATE; ... PRAGMA user_version = <N>; COMMIT;`) so migrations never partially apply.
4. **Preserve foreign keys and audit integrity:** Keep `PRAGMA foreign_keys=ON` enabled and never mutate historical rows in `audit_log`.

### 3.2 WAL Checkpoint Before Snapshot & Schema Changes

Before taking a cold filesystem snapshot or running an offline schema migration script, stop writes (or drain the single worker) and flush the Write-Ahead Log into the main database file:

```bash
# Flush all WAL frames into traffic.db and truncate the -wal file to zero bytes
sqlite3 /opt/smart-traffic-management/data/traffic.db "PRAGMA wal_checkpoint(TRUNCATE);"
```

`PRAGMA wal_checkpoint(TRUNCATE);` returns `busy|log|checkpointed` (e.g., `0|0|0`). Confirm the first column (`busy`) is `0` before copying or mutating `traffic.db`. If `busy` is `1`, a reader or writer is still attached — verify the application process has fully exited before continuing.

### 3.3 Executing & Verifying Idempotent Migrations

Every migration must be **idempotent**: running it once or running it twice must yield the exact same schema and row state without errors.

```bash
# Inspect current schema version and table list before migration
sqlite3 /opt/smart-traffic-management/data/traffic.db "PRAGMA user_version;"
sqlite3 /opt/smart-traffic-management/data/traffic.db ".tables"

# Example idempotent migration check (run in staging first, then production)
python3 - <<'PY'
import sqlite3
from pathlib import Path

db_path = Path("/opt/smart-traffic-management/data/traffic.db")
conn = sqlite3.connect(db_path, timeout=10)
conn.execute("PRAGMA foreign_keys=ON")
conn.execute("PRAGMA journal_mode=WAL")

# Verify expected core tables exist after Database._init() / migration
tables = {
    row[0]
    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
}
required = {"violations", "signal_events", "lane_metrics", "audit_log", "users", "uploads", "sessions"}
missing = required - tables
assert not missing, f"Missing required tables: {sorted(missing)}"

# Confirm structural and FK integrity
assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
conn.close()
print("Schema and integrity verification passed.")
PY
```

To verify idempotency explicitly in staging:

1. Apply the target release's schema initialization (`Database(path)`) or migration script once.
2. Dump the schema with `sqlite3 staging.db ".schema" > /tmp/schema_run1.sql`.
3. Re-run the exact same initialization/migration step a second time.
4. Dump again with `sqlite3 staging.db ".schema" > /tmp/schema_run2.sql` and confirm `diff -u /tmp/schema_run1.sql /tmp/schema_run2.sql` produces zero differences.

---

## 4. Docker Compose, systemd & Kubernetes Upgrade Procedures

All three deployment targets follow the same core lifecycle: **pin the target image/version -> gracefully drain with `SIGTERM` -> switch to the new release -> verify `/healthz` and `/readyz`**.

### 4.1 Docker Compose Upgrade Procedure

Never deploy a floating `:latest` tag. Pin an immutable semantic version tag (e.g. `smart-traffic:2.1.0`) or image digest in `docker-compose.yml` or an override file.

```bash
set -euo pipefail
TARGET_TAG="smart-traffic:2.1.0"

# 1. Pre-pull the pinned image while the current version continues serving traffic
docker pull "${TARGET_TAG}"

# 2. Take a verified online SQLite backup (see Section 1.1) before stopping the container

# 3. Update image tag in docker-compose.yml (or export TRAFFIC_IMAGE=${TARGET_TAG})
#    then send SIGTERM and wait up to 30s for Gunicorn threads and SQLite WAL to drain
docker compose stop -t 30 traffic

# 4. Start the new container without touching unrelated services
docker compose up -d --no-deps traffic

# 5. Post-deploy health and readiness verification (retry up to 60s for YOLO model load)
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:5000/healthz >/dev/null \
     && curl -fsS http://127.0.0.1:5000/readyz | grep -q '"status":"ready"'; then
    echo "Upgrade healthy and ready."
    break
  fi
  sleep 2
done

curl -fsS http://127.0.0.1:5000/healthz && echo ""
curl -fsS http://127.0.0.1:5000/readyz && echo ""
docker compose ps
```

### 4.2 systemd Upgrade Procedure (Bare Metal / VM)

Ensure the unit file (`/etc/systemd/system/smart-traffic.service`) configures `KillSignal=SIGTERM` (systemd default) and `TimeoutStopSec=30` so Gunicorn finishes active HTTP requests and closes SQLite connections cleanly.

```bash
set -euo pipefail
APP_DIR="/opt/smart-traffic-management"
TARGET_REF="v2.1.0"

# 1. Complete Section 1.1 online backup and verify integrity_check == ok

# 2. Fetch the pinned release tag and install dependencies into a staging/updated venv
cd "${APP_DIR}"
git fetch --tags origin
git checkout "${TARGET_REF}"
"${APP_DIR}/.venv/bin/pip" install --no-cache-dir -r requirements-cpu.txt

# 3. Verify model weights and configuration before restarting the service
"${APP_DIR}/.venv/bin/python" scripts/download_models.py --check
"${APP_DIR}/.venv/bin/python" -c "from core.config import load_config; load_config()"

# 4. Graceful SIGTERM drain and restart
sudo systemctl daemon-reload
sudo systemctl stop smart-traffic
sqlite3 "${APP_DIR}/data/traffic.db" "PRAGMA wal_checkpoint(TRUNCATE);"
sudo systemctl start smart-traffic

# 5. Verify systemd status and HTTP health/readiness endpoints
sudo systemctl is-active --quiet smart-traffic
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:5000/healthz >/dev/null \
     && curl -fsS http://127.0.0.1:5000/readyz | grep -q '"status":"ready"'; then
    echo "systemd upgrade verified."
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:5000/healthz && echo ""
curl -fsS http://127.0.0.1:5000/readyz && echo ""
```

### 4.3 Kubernetes Upgrade Procedure

Because `data/traffic.db` resides on a `ReadWriteOnce` (RWO) PersistentVolumeClaim and only one `LiveWorker` may own the intersection camera and signal state machine at a time, configure the `Deployment` with `replicas: 1` and `strategy.type: Recreate` along with graceful `SIGTERM` drain hooks:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: smart-traffic
  namespace: traffic-ops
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
      terminationGracePeriodSeconds: 45
      securityContext:
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
        runAsNonRoot: true
      containers:
        - name: traffic
          image: registry.example.internal/smart-traffic:2.1.0
          imagePullPolicy: IfNotPresent
          ports:
            - containerPort: 5000
          lifecycle:
            preStop:
              exec:
                command: ["/bin/sh", "-c", "sleep 5"]
          livenessProbe:
            httpGet:
              path: /healthz
              port: 5000
            initialDelaySeconds: 15
            periodSeconds: 30
            timeoutSeconds: 5
          readinessProbe:
            httpGet:
              path: /readyz
              port: 5000
            initialDelaySeconds: 20
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 6
```

Execute the Kubernetes upgrade with pinned tags and verify probes:

```bash
set -euo pipefail
NAMESPACE="traffic-ops"
TARGET_IMAGE="registry.example.internal/smart-traffic:2.1.0"

# 1. Confirm online SQLite backup completed from the running pod before rollout
# 2. Update the Deployment to the pinned image tag (triggers Recreate + SIGTERM drain)
kubectl -n "${NAMESPACE}" set image deployment/smart-traffic traffic="${TARGET_IMAGE}"
kubectl -n "${NAMESPACE}" rollout status deployment/smart-traffic --timeout=180s

# 3. Verify /healthz and /readyz inside the newly scheduled pod
POD="$(kubectl -n "${NAMESPACE}" get pod -l app=smart-traffic -o jsonpath='{.items[0].metadata.name}')"
kubectl -n "${NAMESPACE}" exec "${POD}" -- \
  python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=5).read().decode())"
kubectl -n "${NAMESPACE}" exec "${POD}" -- \
  python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5000/readyz', timeout=5).read().decode())"
```

---

## 5. Rollback Procedure

Trigger an immediate rollback if any of the following occur after an upgrade:

- `/readyz` fails to return HTTP `200` within the startup grace period (`60s`–`120s`).
- `PRAGMA integrity_check` fails or SQLite reports schema/lock errors.
- Live frame inference, signal phase transitions, or authentication/RBAC regressions appear in logs or smoke checks.

### 5.1 Step 1 — Halt Traffic & Drain the Failing Release

Stop the failing version cleanly with `SIGTERM` so no additional writes land in `traffic.db`:

- **Docker Compose:** `docker compose stop -t 30 traffic`
- **systemd:** `sudo systemctl stop smart-traffic`
- **Kubernetes:** `kubectl -n traffic-ops scale deployment/smart-traffic --replicas=0` (wait until the pod terminates so the RWO PVC is released)

### 5.2 Step 2 — Restore the Pre-Upgrade SQLite Backup

If the upgrade included a schema change or corrupted state, restore the verified pre-upgrade backup and **remove stale `-wal` and `-shm` sidecar files** so SQLite does not replay post-upgrade WAL frames onto the restored database:

```bash
set -euo pipefail
BACKUP_DIR="/var/backups/smart-traffic/<STAMP>"
DB_DIR="/opt/smart-traffic-management/data"

# 1. Verify backup checksum before restoring
(cd "${BACKUP_DIR}" && sha256sum -c traffic.db.sha256)

# 2. Preserve the failed database for post-mortem analysis
mv "${DB_DIR}/traffic.db" "${DB_DIR}/traffic.db.failed.$(date -u +%Y%m%dT%H%M%SZ)"
rm -f "${DB_DIR}/traffic.db-wal" "${DB_DIR}/traffic.db-shm"

# 3. Restore verified backup and ownership (UID/GID 10001 for container or 'traffic' user for systemd)
cp "${BACKUP_DIR}/traffic.db" "${DB_DIR}/traffic.db"
chmod 0640 "${DB_DIR}/traffic.db"
# chown 10001:10001 "${DB_DIR}/traffic.db"   # uncomment for containerized volume ownership

# 4. Restore previous config/system_config.json if it was modified
cp "${BACKUP_DIR}/system_config.json" /opt/smart-traffic-management/config/system_config.json
```

### 5.3 Step 3 — Restore the Previous Pinned Image Tag / Release

- **Docker Compose:** Revert the `image:` tag in `docker-compose.yml` to the previous known-good pinned tag (e.g., `smart-traffic:2.0.0`) and run:
  ```bash
  docker compose up -d --no-deps traffic
  ```
- **systemd:** Check out the previous Git tag (e.g., `git checkout v2.0.0`), verify `.venv` dependencies, and start the service:
  ```bash
  sudo systemctl start smart-traffic
  ```
- **Kubernetes:** Roll back to the previous revision (or pin the previous image tag explicitly) and scale back to `1`:
  ```bash
  kubectl -n traffic-ops rollout undo deployment/smart-traffic
  kubectl -n traffic-ops scale deployment/smart-traffic --replicas=1
  kubectl -n traffic-ops rollout status deployment/smart-traffic --timeout=180s
  ```

### 5.4 Step 4 — Post-Rollback Verification (Integrity, Row Counts & Audit Logs)

Confirm the restored service is healthy and that no historical records or audit trail entries were lost:

```bash
set -euo pipefail
DB_PATH="/opt/smart-traffic-management/data/traffic.db"
BACKUP_DIR="/var/backups/smart-traffic/<STAMP>"

# 1. Verify /healthz and /readyz return HTTP 200
curl -fsS http://127.0.0.1:5000/healthz && echo ""
curl -fsS http://127.0.0.1:5000/readyz && echo ""

# 2. Verify SQLite integrity and WAL mode
sqlite3 "${DB_PATH}" "PRAGMA integrity_check;"
sqlite3 "${DB_PATH}" "PRAGMA foreign_key_check;"

# 3. Compare restored table row counts against pre-upgrade baseline
sqlite3 "${DB_PATH}" "
SELECT 'violations',    COUNT(*) FROM violations    UNION ALL
SELECT 'signal_events', COUNT(*) FROM signal_events UNION ALL
SELECT 'lane_metrics',  COUNT(*) FROM lane_metrics  UNION ALL
SELECT 'audit_log',     COUNT(*) FROM audit_log     UNION ALL
SELECT 'users',         COUNT(*) FROM users         UNION ALL
SELECT 'uploads',       COUNT(*) FROM uploads       UNION ALL
SELECT 'sessions',      COUNT(*) FROM sessions;
" > /tmp/post_rollback_counts.txt
diff -u "${BACKUP_DIR}/row_counts.txt" /tmp/post_rollback_counts.txt || true

# 4. Inspect latest audit_log entries to confirm audit trail continuity
sqlite3 "${DB_PATH}" \
  "SELECT id, ts, username, role, action, detail FROM audit_log ORDER BY id DESC LIMIT 10;"
```

Once `/healthz`, `/readyz`, `PRAGMA integrity_check`, table row counts, and `audit_log` continuity are confirmed, document the incident, retain the `.failed.*` database copy for root-cause analysis, and sign in to the dashboard to record an operator verification event in the audit trail.
