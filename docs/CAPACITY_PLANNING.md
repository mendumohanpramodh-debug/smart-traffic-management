# Hardware Sizing, Bandwidth & Multi-Intersection Capacity Planning Guide

This guide provides sizing profiles, throughput formulas, network budgets, SQLite WAL storage calculators, and multi-intersection scaling patterns for production deployments of **Smart Traffic Management**.

All calculations are aligned with the runtime architecture in `config/system_config.json`, `core/db.py`, `dashboard/worker.py`, `dashboard/app.py`, and `main.py` (single in-process `LiveWorker`, YOLO11 detector, SQLite WAL persistence, MJPEG `/stream`, and Prometheus `/metrics`).

---

## 1. Hardware Profiles

### Single-Intersection Sizing Profiles

Choose a host tier based on target inference frame rate, model size (`yolo11n.pt` vs `yolo11m.pt`), and whether multiple intersection containers share the same machine.

| Profile | Reference Hardware | CPU / Accelerator | RAM | Storage (OS + 90d Data) | Recommended Model & `imgsz` | Target `processing.max_fps` | Max Isolated Intersections |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Edge Low-Power** | Raspberry Pi 5 (8 GB) / Intel N100 mini-PC | 4-core ARM Cortex-A76 or 4-core x86-64 N100 (CPU only) | 4–8 GB | 64 GB industrial NVMe / high-endurance microSD | `yolo11n.pt`, `imgsz=320` or `416` | `1.5–3.0` FPS | 1 |
| **Standard CPU Node** | Cloud VM / Edge Server (x86-64) | 4 vCPU (AVX2/AVX-512) | 4 GB min (8 GB recommended) | 100 GB SSD | `yolo11n.pt` (`imgsz=640`) or `yolo11m.pt` (`imgsz=416`) | `2.0–4.0` FPS | 1 |
| **GPU-Accelerated Multi-Stream Node** | NVIDIA Jetson Orin Nano (8 GB) | 6-core ARM + 1024-core Ampere GPU (`cuda:0`) | 8 GB unified | 256 GB NVMe | `yolo11n.pt` or `yolo11m.pt`, `imgsz=640` | `8.0–15.0` FPS | 2–4 |
| **GPU-Accelerated Multi-Stream Node (Data Center)** | x86-64 Server + NVIDIA T4 (16 GB VRAM) | 8–16 vCPU + T4 Tensor Core GPU (`cuda:0`) | 16–32 GB | 500 GB–1 TB NVMe RAID | `yolo11m.pt`, `imgsz=640` | `10.0–25.0` FPS | 6–10 |

### Profile Selection Guidance

- **Edge Low-Power (Raspberry Pi 5 / Intel N100)**: Best for remote cabinets with strict thermal and power envelopes (10–25 W). Use `TRAFFIC_MODEL=models/yolo11n.pt`, set `models.imgsz` to `320` or `416`, cap `processing.stream_fps` at `8.0–10.0`, and prefer NVMe over microSD to avoid wear from SQLite WAL writes.
- **Standard CPU Node (4 vCPU / 4 GB RAM)**: Baseline single-intersection deployment for municipal VMs or on-prem servers without GPUs. With 4 GB RAM, keep `uploads.max_workers=1`, `processing.max_stream_clients=4`, and use `yolo11n.pt` (or `yolo11m.pt` at `max_fps=2.0`) so PyTorch + OpenCV + Gunicorn stay safely under 3.2 GB RSS.
- **GPU-Accelerated Multi-Stream Node (Jetson Orin Nano / NVIDIA T4)**: Set `TRAFFIC_DEVICE=cuda:0` and install `requirements-gpu.txt`. Each isolated intersection worker consumes ~0.9–1.5 GB VRAM for `yolo11m.pt` at `imgsz=640`, allowing an NVIDIA T4 (16 GB VRAM) to host 6–10 isolated single-worker containers with headroom for CUDA context overhead.

```yaml
# Example Docker Compose resource reservation for a Standard CPU Node (1 intersection)
services:
  traffic-int-01:
    deploy:
      resources:
        reservations:
          cpus: "2.0"
          memory: 2g
        limits:
          cpus: "4.0"
          memory: 4g
```

---

## 2. Inference Throughput

### Resolution Scaling (`imgsz`: `640` vs `416` vs `320`)

YOLO11 inference latency scales roughly linearly with input pixel area (`imgsz^2`). Lowering `models.imgsz` in `config/system_config.json` is the highest-leverage lever on CPU-only nodes.

| `models.imgsz` | Input Pixels | Relative Pixel Area | Approx. CPU Inference (`yolo11n`, 4 vCPU) | Approx. CPU Inference (`yolo11m`, 4 vCPU) | Approx. GPU Inference (`yolo11m`, T4 FP16) | Detection Trade-off |
| --- | --- | --- | --- | --- | --- | --- |
| **`640`** (default) | 409,600 | `1.00x` | 110–160 ms (~6–9 FPS) | 380–550 ms (~1.8–2.6 FPS) | 8–14 ms (~70–120 FPS) | Best recall for distant motorcycles, bicycles, and narrow lanes |
| **`416`** | 173,056 | `0.42x` | 55–85 ms (~12–18 FPS) | 180–260 ms (~3.8–5.5 FPS) | 5–9 ms (~110–200 FPS) | Balanced CPU option; minor recall drop on far-field small vehicles |
| **`320`** | 102,400 | `0.25x` | 35–55 ms (~18–28 FPS) | 115–175 ms (~5.7–8.5 FPS) | 4–7 ms (~140–250 FPS) | Highest edge CPU throughput; best for close-range 720p camera mounts |

### Frame-Skip & `processing.max_fps` Impact on Effective FPS and Latency

In `dashboard/worker.py`, `LiveWorker` decouples camera capture (`fps`, default `25`) from YOLO inference (`processing.max_fps`, default `3.0`) and MJPEG encoding (`processing.stream_fps`, default `15.0`). Offline upload jobs use `uploads.detection_interval` (default `2`, meaning every 2nd frame is analyzed).

Use the following formulas to model effective throughput and worst-case event detection latency:

```text
effective_fps                  = min(source_fps / detection_interval, max_fps, 1000 / inference_ms)
frame_skip_ratio               = source_fps / effective_fps
inter_inference_gap_ms         = 1000 / effective_fps
worst_case_detection_latency   = inter_inference_gap_ms + inference_ms
cpu_inference_utilization_pct  = (inference_ms * effective_fps / 1000) * 100
```

| Source FPS | `detection_interval` | `processing.max_fps` | `inference_ms` | Effective FPS | Frames Skipped Between Detections | Worst-Case Detection Latency | Inference Duty Cycle |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 25 FPS | 1 | `1.0` | 450 ms (`yolo11m` CPU `640`) | `1.0` FPS | 24 frames | 1,450 ms | 45% |
| 25 FPS | 1 | `2.0` | 450 ms (`yolo11m` CPU `640`) | `2.0` FPS | 11.5 frames | 950 ms | 90% |
| 25 FPS | 1 | `3.0` (default) | 140 ms (`yolo11n` CPU `640`) | `3.0` FPS | 7.3 frames | 473 ms | 42% |
| 25 FPS | 1 | `5.0` | 70 ms (`yolo11n` CPU `416`) | `5.0` FPS | 4 frames | 270 ms | 35% |
| 25 FPS | 1 | `10.0` | 12 ms (`yolo11m` T4 `640`) | `10.0` FPS | 1.5 frames | 112 ms | 12% |

> **Operational Rule of Thumb**: Keep the inference duty cycle below **70%** on CPU nodes so OpenCV H.264 decoding, MJPEG encoding, SQLite WAL writes, and Flask HTTP request threads never starve. For red-light violation enforcement across a 4-lane intersection, maintain `effective_fps >= 2.0` (<= 950 ms worst-case latency) so a vehicle crossing at 50 km/h (13.9 m/s) is observed at least twice inside the stop-line zone.

### RAM Budget Breakdown (Single Worker Process)

| Memory Component | `yolo11n.pt` (CPU) | `yolo11m.pt` (CPU) | `yolo11m.pt` (CUDA) | Notes |
| --- | --- | --- | --- | --- |
| Python + Flask + Gunicorn (`1` worker, `8` threads) | 120–180 MB | 120–180 MB | 140–200 MB | Baseline WSGI runtime |
| PyTorch + Ultralytics + OpenCV libraries | 450–650 MB | 500–700 MB | 900–1,300 MB (Host) + 1.2 GB VRAM | Shared libraries and CUDA context |
| Model weights & activation tensors (`imgsz=640`) | 180–300 MB | 550–850 MB | 200 MB (Host) + 350 MB VRAM | Drops ~35% at `imgsz=416` |
| Frame buffers, tracker state, JPEG ring & SQLite cache | 80–150 MB | 80–150 MB | 100–180 MB | Scales slightly with `resolution` |
| **Total Steady-State RSS (Peak Headroom 1.3x)** | **0.9–1.3 GB (1.7 GB)** | **1.3–1.9 GB (2.5 GB)** | **1.4–1.9 GB Host (2.5 GB)** | Add 0.5–1.0 GB if offline `/upload` jobs run |

---

## 3. Network Bandwidth

### Camera Ingest (RTSP H.264 Substream vs Mainstream)

Always pull an H.264 **substream** at 720p (matching `config/system_config.json` default `resolution: [1280, 720]`) unless license-plate-grade crops are required. Decoding 1080p only to downscale to `imgsz=640` wastes both WAN/LAN bandwidth and CPU decode cycles.

| Stream Profile | Resolution | Codec & Profile | Frame Rate | Typical Bitrate (CBR/VBR) | Daily Ingest per Camera | Monthly (30d) Ingest per Camera |
| --- | --- | --- | --- | --- | --- | --- |
| **720p Substream (Recommended)** | 1280 × 720 | H.264 High, GOP=50 | 15–25 FPS | 1.5–2.5 Mbps | 16.2–27.0 GB/day | 486–810 GB/month |
| **720p Low-Bitrate Edge** | 1280 × 720 | H.264 Main, GOP=50 | 10–15 FPS | 0.8–1.2 Mbps | 8.6–13.0 GB/day | 259–389 GB/month |
| **1080p Mainstream (Standard)** | 1920 × 1080 | H.264 High, GOP=50 | 25–30 FPS | 4.0–6.0 Mbps | 43.2–64.8 GB/day | 1.30–1.94 TB/month |
| **1080p High-Motion Urban** | 1920 × 1080 | H.264 High, GOP=25 | 30 FPS | 6.0–8.0 Mbps | 64.8–86.4 GB/day | 1.94–2.59 TB/month |

```text
daily_ingest_gb = (bitrate_mbps * 86400) / (8 * 1024)   # ~10.55 GB/day per 1 Mbps
```

### MJPEG Dashboard Viewer Bandwidth Scaling (`/stream`)

`LiveWorker` encodes the annotated frame once at `processing.stream_fps` (default `15.0`) using JPEG quality `80` (`cv2.IMWRITE_JPEG_QUALITY = 80`), and `dashboard/app.py` serves that shared buffer to up to `processing.max_stream_clients` concurrent viewers (default `6`).

At 720p JPEG quality 80, an annotated urban traffic frame averages **75–110 KB** (use `90 KB` for planning).

```text
per_viewer_mbps  = (avg_jpeg_kb * 8 / 1000) * stream_fps
total_mjpeg_mbps = per_viewer_mbps * active_clients
```

| Concurrent Viewers (`active_clients`) | `stream_fps = 5` (720p, 90 KB) | `stream_fps = 10` (720p, 90 KB) | `stream_fps = 15` (Default, 90 KB) | Notes |
| --- | --- | --- | --- | --- |
| **1 viewer** | 3.6 Mbps | 7.2 Mbps | 10.8 Mbps | Single operator workstation |
| **3 viewers** | 10.8 Mbps | 21.6 Mbps | 32.4 Mbps | Control room + supervisor |
| **6 viewers** (`max_stream_clients` default) | 21.6 Mbps | 43.2 Mbps | 64.8 Mbps | Default semaphore ceiling (HTTP 503 above 6) |
| **12 viewers** (if raised) | 43.2 Mbps | 86.4 Mbps | 129.6 Mbps | Requires 1 GbE uplink; consider lowering `stream_fps` to `5–8` |

> **WAN Bandwidth Saving Tip**: Over cellular (LTE/5G) or constrained municipal backhaul links, set `processing.stream_fps` to `5.0` and `processing.max_stream_clients` to `2`, or have operators poll `/snapshot.jpg` every 2–5 seconds (~0.15–0.36 Mbps per viewer).

### SSE & Telemetry Overhead

Telemetry traffic is negligible compared to RTSP ingest and MJPEG egress, even across dozens of connected operator sessions and monitoring scrapers:

| Telemetry Channel | Endpoint / Pattern | Typical Payload Size | Update Cadence | Bandwidth per Client | 20 Concurrent Clients |
| --- | --- | --- | --- | --- | --- |
| **SSE Telemetry Stream** | `text/event-stream` (1 Hz JSON status + lane counts + signal phase) | 0.8–1.5 KB/event | 1 Hz | 6.4–12.0 kbps | 128–240 kbps (~0.24 Mbps) |
| **REST Stats / Status Polling** | `GET /api/stats`, `GET /api/status` | 1.2–2.5 KB/response | Every 2 s | 4.8–10.0 kbps | 96–200 kbps (~0.20 Mbps) |
| **Prometheus Metrics Scrape** | `GET /metrics` (8 core series) | 1.0–1.5 KB/scrape | Every 15 s | ~0.8 kbps | ~1.6 kbps (2 HA scrapers) |
| **Centralized Log Shipping** | `logs/traffic.log*` (JSON/text) | ~250 B/line | ~2–5 lines/s | 4.0–10.0 kbps | 10 kbps per intersection |

**Total Single-Intersection Link Budget Example** (720p substream @ 2.0 Mbps + 3 MJPEG viewers @ 10 FPS + SSE/API/Prometheus telemetry):
- **Ingress**: `2.0 Mbps` (camera RTSP) + `< 0.1 Mbps` (control API) = **~2.1 Mbps**
- **Egress**: `21.6 Mbps` (3 MJPEG viewers) + `0.05 Mbps` (telemetry/metrics) = **~21.7 Mbps** (recommend >= 50 Mbps symmetrical LAN or 10 Mbps WAN with `stream_fps=5` and 1–2 viewers).

---

## 4. Storage Growth

### SQLite WAL & Snapshot Storage Growth Calculator

`core/db.py` initializes `data/traffic.db` in **WAL mode** (`PRAGMA journal_mode=WAL`) with indexes on timestamp columns. `main.py` persists `lane_metrics` every **5 seconds** per configured lane, while `violations`, `signal_events`, and `audit_log` are event-driven. Evidence JPEGs are written to `data/violations/`.

#### Per-Table Row Size & Growth Formulas

Estimated row sizes below include SQLite B-tree page overhead and secondary indexes (`idx_lane_metrics_ts`, `idx_lane_metrics_ts_lane_count`, `idx_violations_ts`, `idx_violations_ts_type`, `idx_signal_events_ts`, `idx_audit_ts`):

| Storage Component | Table / Path | Write Cadence | Avg Size per Record (incl. Indexes) | Daily Formula (`bytes/day`) |
| --- | --- | --- | --- | --- |
| **Lane Metrics** | `lane_metrics` | Every 5 s × `N_lanes` (`17,280 * N_lanes` rows/day) | ~110 bytes/row | `17280 * N_lanes * 110` |
| **Violations (DB)** | `violations` | `V_day` events/day (cooldown 8 s) | ~360 bytes/row | `V_day * 360` |
| **Signal Events** | `signal_events` | `S_day` transitions/day (~3 transitions/cycle × 1,440–2,880 cycles/day) | ~130 bytes/row | `S_day * 130` |
| **Audit Log** | `audit_log` | `A_day` operator/auth events/day | ~180 bytes/row | `A_day * 180` |
| **Violation Snapshots** | `data/violations/*.jpg` | `V_day` images/day (1 JPEG per violation) | ~100 KB/image (720p, Q80) | `V_day * 102400` |
| **SQLite WAL Overhead** | `traffic.db-wal` + `traffic.db-shm` | Auto-checkpoint every 1,000 pages (~4 MB) | 4–32 MB transient | Add 50 MB fixed headroom |

#### Daily, Monthly (30-Day), and Yearly (365-Day) Formulas

```text
db_daily_mb       = (17280 * N_lanes * 110 + V_day * 360 + S_day * 130 + A_day * 180) / (1024 * 1024)
snapshot_daily_mb = (V_day * avg_snapshot_kb) / 1024
total_daily_mb    = db_daily_mb + snapshot_daily_mb

monthly_gb        = (total_daily_mb * 30) / 1024
yearly_gb         = (total_daily_mb * 365) / 1024
retained_gb       = (total_daily_mb * retention_days) / 1024
```

#### Worked Storage Growth Scenarios (4-Lane Intersection, 100 KB Avg Snapshot)

| Intersection Traffic Profile | `V_day` (Violations/day) | `S_day` (Signal Events/day) | `A_day` (Audit Rows/day) | SQLite DB / Day | Snapshots / Day | Total / Day | Monthly (30d) | 90-Day Default Retention | Yearly (365d) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Low-Traffic Suburban** | 50 | 4,000 | 100 | 7.8 MB | 4.9 MB | **12.7 MB** | **0.37 GB** | **1.12 GB** | **4.53 GB** |
| **Medium-Traffic Arterial** | 300 | 6,000 | 250 | 8.1 MB | 29.3 MB | **37.4 MB** | **1.10 GB** | **3.29 GB** | **13.33 GB** |
| **High-Traffic Urban Core** | 1,500 | 8,500 | 500 | 8.9 MB | 146.5 MB | **155.4 MB** | **4.55 GB** | **13.66 GB** | **55.39 GB** |

> **Key Takeaway**: At low-to-medium violation rates, `lane_metrics` (~7.25 MB/day for 4 lanes) dominates SQLite database size (~2.65 GB/year), whereas JPEG evidence snapshots dominate total disk usage in busy intersections (> 90% of disk consumption at 1,500 violations/day).

### Retention Policies & WAL Maintenance

- **Database & Snapshot Retention**: Configure `retention.days` (default `90`) in `config/system_config.json`. Enable `retention.purge_on_start: true` once legal/municipal retention windows are approved, or schedule periodic purges via `POST /api/purge` (which invokes `Database.purge_older_than(days)` across `violations`, `signal_events`, `lane_metrics`, `audit_log`, `uploads`, and expired `sessions`).
- **Upload Output Caps**: Offline analysis artifacts in `output/` are bounded by `uploads.output_retention_hours` (`24`), `uploads.max_output_files` (`50`), and `uploads.max_output_mb` (`500`).
- **WAL Checkpoint & Compaction**: SQLite `DELETE` frees pages internally without shrinking `traffic.db` on disk. Schedule a weekly low-traffic maintenance task to truncate the WAL and reclaim freed pages:

```bash
# Safe online WAL checkpoint (truncates traffic.db-wal back to 0 bytes)
sqlite3 data/traffic.db "PRAGMA wal_checkpoint(TRUNCATE);"

# Periodic logical backup (WAL-safe while service is running)
sqlite3 data/traffic.db ".backup '/var/backups/traffic-$(date +%F).db'"
```

---

## 5. Multi-Intersection Scaling

### 1-Worker-Per-Intersection Isolation Model

As documented in `docs/DEPLOYMENT.md` and enforced by `dashboard/worker.py`, **each intersection must run in its own isolated single-worker process** (`gunicorn --workers 1 --threads 8`):

1. **In-Process Ownership**: `LiveWorker` holds the RTSP `cv2.VideoCapture` handle, tracker state, adaptive `SignalController` phase machine, and rate-limiter state in memory. Running `--workers 2` inside a single container would open duplicate camera streams and produce conflicting signal-phase decisions.
2. **Fault & Storage Isolation**: Giving every intersection its own container/unit and its own `data/traffic.db` eliminates cross-intersection SQLite write-lock contention and ensures a camera stall or OOM restart on Intersection A never interrupts Intersection B.
3. **Predictable Resource Quotas**: Each container gets explicit `cpus`, `memory`, and (when applicable) `CUDA_VISIBLE_DEVICES` / MPS limits.

```text
+-------------------------------------------------------------------+
|                    Nginx TLS Reverse Proxy                        |
|   /int-01/ -> 127.0.0.1:5001    /int-02/ -> 127.0.0.1:5002  ...   |
+---------------------+-------------------------+-------------------+
                      |                         |
        +-------------v-----------+ +-----------v-------------+
        | Container: int-01       | | Container: int-02       |
        | gunicorn -w 1 --threads8| | gunicorn -w 1 --threads8|
        | LiveWorker (RTSP cam-1) | | LiveWorker (RTSP cam-2) |
        | SQLite WAL (int-01.db)  | | SQLite WAL (int-02.db)  |
        | /metrics, /readyz       | | /metrics, /readyz       |
        +-------------+-----------+ +-----------+-------------+
                      |                         |
                      +------------+------------+
                                   |
                   +---------------v---------------+
                   | Regional Prometheus Scraper   |
                   | (relabels intersection_id)    |
                   +---------------+---------------+
                                   | /federate or remote_write
                   +---------------v---------------+
                   | Central NOC Prometheus /      |
                   | Grafana & Alertmanager        |
                   +-------------------------------+
```

### Multi-Intersection Fleet Sizing Matrix

| Fleet Size | Recommended Topology | Compute Footprint | Aggregate RTSP Ingest (720p @ 2 Mbps) | Aggregate Storage (90d, Medium Traffic) |
| --- | --- | --- | --- | --- |
| **1 Intersection** | 1 × Edge Low-Power or Standard CPU Node | 4 vCPU, 4–8 GB RAM | 2 Mbps | ~3.3 GB |
| **4 Intersections** | 1 × GPU Node (Jetson Orin Nano / T4) or 4 × Edge Nodes | 8 vCPU + 1 GPU (or 4 × 4 vCPU) | 8 Mbps | ~13.2 GB |
| **10 Intersections** | 2 × NVIDIA T4 Nodes (5 containers/node, N+1 failover) | 2 × (12 vCPU, 24 GB RAM, 1 × T4) | 20 Mbps | ~33 GB |
| **25 Intersections** | 4 × NVIDIA T4 Nodes (6–7 containers/node) + Regional Prometheus | 4 × (16 vCPU, 32 GB RAM, 1 × T4) | 50 Mbps | ~82 GB |
| **50 Intersections** | 8 × NVIDIA T4 Nodes across 2 zones + Federated Prometheus + Central S3/NFS Archive | 8 × (16 vCPU, 32 GB RAM, 1 × T4) | 100 Mbps | ~165 GB |

### Centralized Aggregation & Prometheus Federation

Each intersection instance exposes `/metrics` (authenticated via `X-API-Key` or `Authorization: Bearer`) containing `traffic_vehicles_current`, `traffic_vehicles_unique`, `traffic_violations_total`, `traffic_signal_changes_total`, `traffic_fps`, `traffic_worker_up`, `traffic_violations_24h`, and `traffic_uptime_seconds`.

Use **two-tier Prometheus federation** (regional scrapers per corridor/district feeding a central NOC Prometheus) to keep scrape latency local and prevent WAN blips from causing data gaps:

```yaml
# Regional Prometheus (scrape local intersection workers)
scrape_configs:
  - job_name: "smart-traffic-intersections"
    scrape_interval: 15s
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/secrets/traffic_api_key
    static_configs:
      - targets: ["10.20.1.11:5001"]
        labels:
          intersection_id: "int-01-main-oak"
          corridor: "corridor-north"
      - targets: ["10.20.1.12:5002"]
        labels:
          intersection_id: "int-02-main-pine"
          corridor: "corridor-north"
```

```yaml
# Central NOC Prometheus (federate aggregated corridor metrics from regional servers)
scrape_configs:
  - job_name: "federate-corridors"
    scrape_interval: 30s
    honor_labels: true
    metrics_path: "/federate"
    params:
      "match[]":
        - '{job="smart-traffic-intersections"}'
    static_configs:
      - targets:
          - "prom-corridor-north.internal:9090"
          - "prom-corridor-south.internal:9090"
```

#### Centralized Alerting Thresholds for Fleet Operations

- **Worker Down**: `traffic_worker_up == 0` for `2m` (grouped by `corridor`, `intersection_id`).
- **Inference Degradation**: `traffic_fps < 1.0` for `10m` (indicates CPU saturation, thermal throttling, or RTSP frame drops).
- **Storage Pressure**: Host node filesystem usage `> 80%` (trigger `POST /api/purge` or archive `data/violations/` to object storage).
- **Readiness Failure**: `/readyz` returning HTTP `503` for `> 1m`.
