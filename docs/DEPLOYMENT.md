# Deployment guide

This is the path we actually test: a Linux host, Docker Compose, a single
application container, and nginx terminating TLS. A systemd alternative is
included for environments where containers are not permitted.

## 1. Host preparation

- Ubuntu 22.04/24.04 or RHEL/Rocky 9, x86-64, 4 vCPU, 8 GB RAM minimum.
  CPU inference with `yolo11m` runs at roughly 2 fps per core-bound host; add a
  GPU and set `TRAFFIC_DEVICE=cuda:0` for busy multi-lane feeds.
- Disk: ~2 GB for images/models plus growth for evidence snapshots and uploads.
  Plan 1–5 GB/month per camera depending on violation volume.
- Time synchronisation (`chrony`/`systemd-timesyncd`) is required for an
  evidentiary audit trail.
- Restrict inbound access to 443 (proxy) and SSH from the management network.

## 2. Install

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-plugin git
sudo usermod -aG docker "$USER"   # log out/in, or use sudo
```

Get the code and weights onto the host (or an internal mirror):

```bash
git clone <internal-mirror>/smart-traffic-management.git
cd smart-traffic-management
python3 scripts/download_models.py --model yolo11m   # verifies SHA-256
```

For an air-gapped host, copy `models/yolo11m.pt` from the build pipeline and run
`python3 scripts/download_models.py --check` to verify the digest.

## 3. Configure

```bash
cp .env.example .env
python3 - <<'PY'
import secrets
print("TRAFFIC_SECRET_KEY=" + secrets.token_hex(32))
print("TRAFFIC_API_KEY=" + secrets.token_urlsafe(32))
PY
```

Edit `.env` and set at minimum:

| Variable | Required | Notes |
| --- | --- | --- |
| `TRAFFIC_ADMIN_PASSWORD` | recommended | 16+ characters; if empty, a random one is generated and logged once at first start |
| `TRAFFIC_SECRET_KEY` | yes | 64 hex chars; rotating it invalidates sessions |
| `TRAFFIC_API_KEY` | recommended | for metrics scraping / integrations |
| `TRAFFIC_CAMERA_SOURCE` | yes | `0` for a local camera, or a path/RTSP URL |
| `TRAFFIC_COOKIE_SECURE` | behind TLS | set to `1` |
| `TRAFFIC_TRUST_PROXY` | behind proxy | set to `1` only if the proxy overwrites `X-Forwarded-For` |

Keep `.env` mode `0600`, owned by the deployment user. Do not commit it.

## 4. Run

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:5000/readyz
docker compose logs -f --tail=100
```

Wait for `{"status":"ready", ...}`. The first start creates the SQLite schema
and the bootstrap admin. Change that password immediately by creating a new
admin and disabling the bootstrap account (or start with a strong password from
day one).

### Resource limits

Add to the service if the host is shared:

```yaml
deploy:
  resources:
    limits:
      cpus: "4"
      memory: 6g
```

Inference is the dominant cost. If the host cannot keep up, switch
`TRAFFIC_MODEL=models/yolo11n.pt` and/or lower `processing.max_fps` in
`config/system_config.json`.

## 5. TLS reverse proxy (nginx)

```nginx
server {
    listen 443 ssl http2;
    server_name traffic.example.gov;

    ssl_certificate     /etc/letsencrypt/live/traffic.example.gov/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/traffic.example.gov/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    # live MJPEG stream: disable buffering
    location /stream {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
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

Set `TRAFFIC_COOKIE_SECURE=1` and `TRAFFIC_TRUST_PROXY=1`. Add HSTS at the proxy
once TLS is confirmed. Restrict `/metrics` and `/api/` to the management network
at the proxy if they do not need public exposure.

## 6. systemd alternative (no container)

```ini
# /etc/systemd/system/smart-traffic.service
[Unit]
Description=Smart Traffic Management
After=network-online.target
Wants=network-online.target

[Service]
User=traffic
Group=traffic
WorkingDirectory=/opt/smart-traffic-management
EnvironmentFile=/opt/smart-traffic-management/.env
ExecStart=/opt/smart-traffic-management/.venv/bin/gunicorn \
  --workers 1 --threads 8 --timeout 120 \
  --bind 127.0.0.1:5000 wsgi:app
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/opt/smart-traffic-management/data \
  /opt/smart-traffic-management/logs \
  /opt/smart-traffic-management/uploads \
  /opt/smart-traffic-management/output

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now smart-traffic
sudo systemctl status smart-traffic
```

**One worker only.** The capture loop, signal state and rate limiter are
in-process. Threads give concurrency for HTTP; a second worker would duplicate
the camera and the signal controller.

## 7. Backups and retention

```bash
# nightly logical backup (safe while the service is running, WAL mode)
sqlite3 /opt/smart-traffic-management/data/traffic.db \
  ".backup '/var/backups/traffic-$(date +%F).db'"
gzip -9 /var/backups/traffic-$(date +%F).db
```

- Keep at least 30 daily backups off-host, encrypted at rest.
- Evidence snapshots live under `data/violations/`; include them in the backup
  policy or archive them per case.
- Set `retention.days` and enable `retention.purge_on_start` only after the
  records-retention policy is approved. Manual purge: `POST /api/purge`.
- Test a restore into a staging instance quarterly.

## 8. Monitoring

- Scrape `/metrics` with the API key; alert on:
  - `traffic_worker_up == 0` for 2 minutes,
  - `traffic_fps` below 0.5 for 10 minutes,
  - `/readyz` failing,
  - disk usage above 80%.
- Ship `logs/traffic.log*` and container stdout to the central log platform.
- Watch `docker stats` / systemd CPU for inference saturation.

## 9. Upgrade and rollback

Every tagged release (`vX.Y.Z`) publishes a versioned container image to GitHub
Container Registry (`ghcr.io/mendumohanpramodh-debug/smart-traffic:<version>`),
a SLSA build provenance attestation, an SPDX SBOM, and SHA-256 checksums on the
matching GitHub Release.

1. Read the GitHub Release notes for configuration or database schema changes,
   and take a SQLite backup (Section 7) before upgrading.
2. Verify the published image's build provenance before deploying:

   ```bash
   export TRAFFIC_VERSION=2.0.0
   gh attestation verify \
     "oci://ghcr.io/mendumohanpramodh-debug/smart-traffic:${TRAFFIC_VERSION}" \
     --owner mendumohanpramodh-debug
   ```

   For stricter pinning, verify and reference the immutable `@sha256:...` digest
   published in the GitHub Release (`image-digest.sha256`).

3. Set `TRAFFIC_VERSION=<version>` in `.env` (or pass it on the command line),
   pull the pinned GHCR image, and restart:

   ```bash
   docker compose pull            # or for local dev builds: git pull && docker compose build
   docker compose up -d
   curl -fsS http://127.0.0.1:5000/readyz
   ```

- Always pin an explicit semver tag (`TRAFFIC_VERSION=2.0.0`); never deploy
  `latest`.
- **Rollback**: keep the previous release tag and pre-upgrade database backup.
  Set `TRAFFIC_VERSION` in `.env` back to the previous tag (for example,
  `TRAFFIC_VERSION=1.9.0`), run `docker compose pull` if the previous image was
  pruned, stop the service with `docker compose down`, restore the matching
  SQLite backup if the schema changed, then start again:

  ```bash
  docker compose up -d
  curl -fsS http://127.0.0.1:5000/readyz
  ```

## 10. Security checklist before go-live

- [ ] Bootstrap admin password replaced; unique named accounts created.
- [ ] `TRAFFIC_SECRET_KEY` and `TRAFFIC_API_KEY` are random and stored in a
      secret manager, not in git or shell history.
- [ ] TLS enabled; HTTP redirects to HTTPS; `TRAFFIC_COOKIE_SECURE=1`.
- [ ] Port 5000 reachable only from the proxy/management network.
- [ ] Host patched; SSH key-only; firewall default-deny inbound.
- [ ] Container runs non-root, read-only rootfs, all capabilities dropped.
- [ ] Logs and audit trail shipped off-host and retained per policy.
- [ ] Backups encrypted, restore tested.
- [ ] Data-protection review completed for camera footage and plate/vehicle
      evidence (retention, access, signage, DPIA where required).
- [ ] Detector licence reviewed (Ultralytics AGPL-3.0 or enterprise licence).
- [ ] Operational acceptance: lanes calibrated with `scripts/preview_lanes.py`,
      stop lines verified, signal timings approved by traffic engineering,
      violation review workflow assigned to a human.

## 11. Troubleshooting

| Symptom | Check |
| --- | --- |
| `/readyz` returns 503 | `docker compose logs`; detector file present; DB writable; worker enabled |
| Feed is black / 404 on `/snapshot.jpg` | source wrong or unreadable; `TRAFFIC_CAMERA_SOURCE`; camera permissions |
| Zero vehicles in a lane | polygons mis-calibrated → `python scripts/preview_lanes.py` |
| Too many/few violations | `stopline` position, `violations.min_confidence`, cooldown |
| Low FPS | use `yolo11n`, lower `imgsz`, set `TRAFFIC_DEVICE`, lower `processing.max_fps` |
| Login loop | `TRAFFIC_SECRET_KEY` changed on restart; cookies blocked; reverse proxy host |
| 413 on upload | raise `uploads.max_mb` and nginx `client_max_body_size` |
| Sessions die on restart | set a persistent `TRAFFIC_SECRET_KEY` |

## 12. Handover acceptance test

1. `pytest -q` passes on the target image.
2. `/healthz` and `/readyz` return 200; `/metrics` requires the API key.
3. Live feed shows detections and lane overlays for each approach.
4. Each lane priority button changes the phase; the audit trail records it.
5. A red-light event produces a row, a snapshot and appears in the dashboard.
6. Upload a 30-second clip; the annotated MP4 downloads and plays.
7. Stop the container; it restarts and the audit/metrics history is intact.
8. A viewer account cannot upload or change signals; an operator cannot manage
   users; an admin can.
9. Backup and restore verified on a clean host.
