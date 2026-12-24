# Edge Deployment Guide

This guide covers deploying **Smart Traffic Management** on low-power,
resource-constrained edge hardware deployed in roadside cabinets, pole-mounted
enclosures, or local intersection closets.

For standard server/VM deployments, see [docs/DEPLOYMENT.md](DEPLOYMENT.md).

---

## 1. Supported Edge Hardware & Sizing

Edge deployments run a single-container CPU-first stack by default using the
lightweight `yolo11n.pt` detector (`imgsz=640`, `TRAFFIC_DETECTION_INTERVAL=2`)
to stay within tight power, memory, and thermal budgets.

| Target Device | CPU / Accelerator | RAM | Recommended Storage | Recommended Model & Input | Expected FPS (720p) | Typical Power |
| --- | --- | --- | --- | --- | --- | --- |
| **Raspberry Pi 5 (8 GB)** | Quad-core ARM Cortex-A76 @ 2.4 GHz (CPU) | 8 GB LPDDR4X | PCIe NVMe HAT (64 GB+) or High-Endurance microSD | `yolo11n.pt` (`imgsz=480`–`640`, CPU) | 2.5–4.5 FPS | 8–12 W |
| **NVIDIA Jetson Orin Nano (8 GB)** | 6-core ARM Cortex-A78AE + 1024-core Ampere GPU | 8 GB LPDDR5 | M.2 NVMe SSD (128 GB+) | `yolo11n.pt` or `yolo11m.pt` (`TRAFFIC_DEVICE=cuda:0`) | 12–25 FPS (GPU) / 3–5 FPS (CPU) | 7–15 W |
| **Intel N100 Mini-PC** | 4-core Intel N100 (Alder Lake-N, up to 3.4 GHz) | 8–16 GB DDR4/DDR5 | M.2 SATA / NVMe SSD (128 GB+) | `yolo11n.pt` (`imgsz=640`, CPU) | 4.0–7.0 FPS | 6–15 W |

### Sizing Guidelines

- **Memory budget**: The default edge Compose profile caps the container at
  `768M` RAM and `1.5` vCPUs to leave headroom for the host OS, Docker daemon,
  and `tmpfs` buffers. Keep `gunicorn --workers 1` — running multiple workers
  duplicates the in-process camera capture loop, signal state, and model weights.
- **Model selection**: Start with `models/yolo11n.pt` on Raspberry Pi 5 and
  Intel N100. Only upgrade to `models/yolo11m.pt` on GPU-accelerated Jetson Orin
  Nano nodes or when single-camera FPS headroom exceeds 2x your target
  `processing.max_fps` in `config/system_config.json`.
- **Camera streams per node**: Plan for **1 RTSP intersection feed per edge
  node** on Raspberry Pi 5 and Intel N100; up to **2 feeds** on Jetson Orin Nano
  when using TensorRT/CUDA acceleration.

---

## 2. Step-by-Step Docker Compose Edge Deployment

The hardened edge stack is defined in `deploy/edge/docker-compose.edge.yml`.

### Step 1: Prepare the Edge Host

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-plugin chrony sqlite3 curl
sudo usermod -aG docker "$USER"
# Log out and back in (or run `newgrp docker`) for group membership to take effect.
```

Verify Docker and time synchronization:

```bash
docker compose version
chronyc tracking
```

### Step 2: Clone and Stage Model Weights

```bash
git clone <your-repo-or-internal-mirror>/smart-traffic-management.git
cd smart-traffic-management

# Download and SHA-256 verify the edge-friendly nano model
python3 scripts/download_models.py --model yolo11n
python3 scripts/download_models.py --check
```

### Step 3: Create the Edge `.env` File

Never hardcode secrets in Compose files or commit `.env` to Git. Generate
high-entropy secrets locally and restrict file permissions to `0600`:

```bash
cp .env.example .env
chmod 600 .env

python3 - <<'PY'
import secrets
print("TRAFFIC_SECRET_KEY=" + secrets.token_hex(32))
print("TRAFFIC_API_KEY=" + secrets.token_urlsafe(32))
PY
```

Set the edge-tuned variables in `.env`:

```ini
TRAFFIC_ADMIN_USER=admin
TRAFFIC_ADMIN_PASSWORD=<strong-16+-char-password>
TRAFFIC_SECRET_KEY=<64-hex-char-secret>
TRAFFIC_API_KEY=<random-api-key>

TRAFFIC_DEVICE=cpu
TRAFFIC_MODEL=models/yolo11n.pt
TRAFFIC_CONFIDENCE=0.35
TRAFFIC_DETECTION_INTERVAL=2
TRAFFIC_CAMERA_SOURCE=rtsp://camera-user:camera-pass@10.20.30.10:554/stream1?rtsp_transport=tcp
TRAFFIC_LOG_LEVEL=INFO
OMP_NUM_THREADS=2
OPENBLAS_NUM_THREADS=2
```

> **Note (Jetson Orin Nano GPU)**: When running with the NVIDIA Container
> Toolkit on Jetson Orin Nano, set `TRAFFIC_DEVICE=cuda:0` and pass GPU runtime
> overrides via a local `docker-compose.jetson.override.yml`.

### Step 4: Start the Edge Stack

Run from the repository root so Docker Compose resolves `.env` and the build
context (`../..` relative to `deploy/edge/`):

```bash
docker compose --env-file .env -f deploy/edge/docker-compose.edge.yml up -d --build
```

### Step 5: Verify Health and Resource Usage

```bash
docker compose -f deploy/edge/docker-compose.edge.yml ps
curl -fsS http://127.0.0.1:5000/healthz
curl -fsS http://127.0.0.1:5000/readyz
docker stats --no-stream smart-traffic-edge
```

Confirm that:
1. Container status reports `healthy` (Docker executes the built-in healthcheck
   against `/healthz` every 30 seconds).
2. `/readyz` returns HTTP 200 with `"status": "ready"`.
3. Resident memory stays below the `768M` limit under steady-state traffic.

---

## 3. Storage & SD-Card Wear Mitigation

Flash media (especially microSD cards on Raspberry Pi 5) degrades rapidly under
continuous small random writes. Apply all three layers of wear mitigation below.

### 3.1 `tmpfs` for Transient Frames and Scratch I/O

`deploy/edge/docker-compose.edge.yml` mounts the root filesystem as
`read_only: true` and maps volatile paths to RAM-backed `tmpfs`:

- `/tmp` (`size=128m,noexec,nosuid,nodev`): OpenCV scratch buffers, temporary
  annotated frame exports, and Werkzeug upload staging.
- `/var/tmp` (`size=64m,noexec,nosuid,nodev`): Transient worker state and
  library caches.

On microSD-backed hosts, also disable disk swap to prevent swap thrashing:

```bash
sudo dphys-swapfile swapoff || true
sudo systemctl disable --now dphys-swapfile 2>/dev/null || true
```

### 3.2 SQLite WAL Tuning & Persistent Data Placement

`core/db.py` enables SQLite Write-Ahead Logging (`PRAGMA journal_mode=WAL`) so
dashboard reads do not block frame-processing writes. On edge nodes:

- **Prefer NVMe / USB 3.0 SSD** for Docker volumes (`/var/lib/docker/volumes` or
  bind-mounted `/app/data`). If microSD is unavoidable, use a rated
  **Industrial / High-Endurance (pSLC/MLC)** card (64 GB+ for wear-leveling
  spare blocks).
- **Tune WAL checkpointing & durability** when inspecting or maintaining
  `data/traffic.db`:
  - `PRAGMA journal_mode=WAL;` — sequential append writes instead of random
    page rewrites.
  - `PRAGMA synchronous=NORMAL;` — safe against application crashes in WAL mode
    while cutting `fsync()` calls dramatically compared to `FULL`.
  - `PRAGMA wal_autocheckpoint=1000;` — batches WAL flushes into fewer larger
    writes (approx. 4 MB per checkpoint at 4 KB page size).
  - `PRAGMA busy_timeout=10000;` — avoids transient lock errors during backups.
- **Online backups**: Always use SQLite's online backup API rather than `cp`:

```bash
sqlite3 /var/lib/docker/volumes/edge_edge-data/_data/traffic.db \
  ".backup '/mnt/backup/traffic-$(date +%F).db'"
```

### 3.3 Snapshot & Output Retention

Evidence snapshots (`data/violations/`) and processed video outputs (`output/`)
can fill edge storage if left unbounded. Configure tight retention limits in
`config/system_config.json`:

- `retention.days`: Set to `14`–`30` days on edge nodes (default `90`) and ship
  approved violation packages upstream daily.
- `retention.purge_on_start`: Set to `true` after records-retention sign-off so
  restarts reclaim expired records automatically, or trigger manually via
  `POST /api/purge`.
- `uploads.output_retention_hours`: Lower to `6`–`12` hours on edge nodes.
- `uploads.max_output_files` / `uploads.max_output_mb`: Cap to `20` files /
  `200` MB.
- **Container log rotation**: `deploy/edge/docker-compose.edge.yml` enforces
  Docker `json-file` rotation (`max-size: "10m"`, `max-file: "3"`), bounding
  container stdout/stderr logs to 30 MB total.

---

## 4. RTSP Camera Network Tuning

Unreliable RTSP streams cause frame drops, decoder stalls, and reconnect storms
on edge CPUs.

- **Force TCP transport**: Append `?rtsp_transport=tcp` (or set
  `OPENCV_FFMPEG_CAPTURE_OPTIONS=rtsp_transport;tcp`) to eliminate UDP packet
  loss and macroblocking on congested links.
- **Use the camera substream**: Configure the IP camera's secondary stream to
  **1280x720 (720p) @ 10–15 FPS, H.264 Main Profile, CBR 1.5–2.5 Mbps**,
  keyframe interval (GOP) every 1–2 seconds. Decoding 4K H.265 streams wastes
  edge CPU cycles before YOLO downscales frames to 640x640.
- **Isolate camera traffic**: Place cameras and the edge node on a dedicated
  non-routed camera VLAN or local PoE switch so RTSP traffic never traverses
  the WAN uplink.
- **Match detection cadence**: Set `TRAFFIC_DETECTION_INTERVAL=2` (or `3` on
  Raspberry Pi 5) and `processing.max_fps` to `2.0`–`3.0` in
  `config/system_config.json` so inference never starves the MJPEG dashboard or
  signal controller.
- **Clock accuracy**: Keep `chrony` synchronized with a local NTP server (or
  GPS/PTP source) so camera OSD timestamps and SQLite violation audit records
  align within milliseconds.

---

## 5. Thermal Management

Sustained neural inference inside sealed outdoor enclosures causes CPU/GPU
thermal throttling (reducing FPS by 30–60%) and accelerates component aging.

### Enclosure & Cooling Requirements

- **Raspberry Pi 5**: Mandatory active cooler (PWM heatsink + fan) or machined
  aluminum heatsink case coupled to the enclosure wall. Target SoC temperature
  below **75 °C** (throttling begins at 80 °C).
- **NVIDIA Jetson Orin Nano**: Use the official active fan heatsink and select
  the `7W` or `15W` power mode via `nvpmodel` based on ambient enclosure
  temperature:
  ```bash
  sudo nvpmodel -m 1   # 7W mode for high-ambient passive/sealed cabinets
  sudo nvpmodel -m 0   # 15W mode when active cabinet airflow is available
  ```
- **Intel N100 Mini-PC**: Ensure unobstructed intake/exhaust or use a fanless
  industrial chassis rated for the site's ambient temperature (typically
  -20 °C to +60 °C).

### Thermal & Throttle Monitoring Commands

```bash
# Raspberry Pi 5: temperature and throttle flags (0x0 = no throttling)
vcgencmd measure_temp
vcgencmd get_throttled

# NVIDIA Jetson Orin Nano: SoC thermals, clocks, and power draw
tegrastats --interval 2000

# Intel N100 / x86_64 Linux: package and core temperatures
sensors
```

### Software-Side Thermal Headroom

- Keep container CPU capped at `1.5` cores (`deploy.resources.limits.cpus`) and
  `OMP_NUM_THREADS=2` so at least 1–2 cores remain idle for OS scheduling and
  heat dissipation.
- If sustained temperatures exceed 78 °C, reduce `processing.max_fps` to `1.5`
  or `2.0` and increase `TRAFFIC_DETECTION_INTERVAL` to `3`.

---

## 6. Offline & Air-Gapped Operation

Roadside edge nodes frequently operate on private municipal networks with zero
outbound internet access.

1. **Disable runtime model downloads**: Ensure `models.allow_download` is
   `false` in `config/system_config.json` (this is the default).
2. **Pre-stage and verify weights**: Copy `models/yolo11n.pt` (and optionally
   `models/yolo11m.pt`) from your build artifact store onto the edge host and
   verify SHA-256 digests before starting the container:
   ```bash
   python3 scripts/download_models.py --check
   ```
3. **Transfer container images offline**: Build and export the image on a
   connected build host matching the target architecture (`linux/arm64` for
   Raspberry Pi 5 / Jetson Orin Nano, `linux/amd64` for Intel N100):
   ```bash
   # On build host
   docker buildx build --platform linux/arm64 -t smart-traffic:2.0.0 --load .
   docker save smart-traffic:2.0.0 | gzip > smart-traffic-2.0.0-arm64.tar.gz

   # On air-gapped edge host
   gunzip -c smart-traffic-2.0.0-arm64.tar.gz | docker load
   docker compose --env-file .env -f deploy/edge/docker-compose.edge.yml up -d --no-build
   ```
4. **Hardware RTC for power-loss resilience**: Raspberry Pi 5 includes a
   built-in RTC header (attach a rechargeable coin-cell battery); Jetson and
   Intel N100 include onboard RTCs. Without internet NTP, a battery-backed RTC
   prevents audit timestamps from resetting to epoch after a power outage.
5. **Local-only observability**: When central log/metrics shipping is
   unavailable, rely on bounded `json-file` log rotation (`3 x 10m`), local
   `/metrics` scraping from a maintenance laptop, and periodic encrypted SQLite
   backups pulled during site maintenance visits.
