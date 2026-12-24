# Smart Traffic Management — Executive Product Overview & Municipal ROI Whitepaper

**Document Classification:** Executive Product Overview & Municipal Acquisition Brief  
**Platform Version:** `2.0.0`  
**Target Audience:** Municipal Chief Information Officers (CIOs), Departments of Transportation (DOTs), Smart-City Procurement Officers, and Traffic Engineering Directors

---

## 1. Executive Summary & Value Proposition

Urban intersections remain the single largest bottleneck in municipal mobility, emergency response, and public safety. Traditional adaptive traffic systems rely on in-pavement inductive loops, proprietary roadside cabinets, and vendor-locked cloud subscriptions that require road-cut trenching, multi-day lane closures, and recurring licensing fees.

**Smart Traffic Management (`smart-traffic-management`)** is a self-contained, **CPU-first computer-vision adaptive traffic control and analytics platform** engineered for single-intersection deployment at the edge or in private municipal clouds. Built around a modular Python and Flask architecture with SQLite WAL persistence, the platform turns any existing overhead IP/RTSP camera or recorded MP4 video feed into an auditable, real-time intersection controller and command center—with zero external CDN dependencies and zero mandatory cloud connectivity.

### Core Value Pillars

- **CPU-First Computer-Vision Adaptive Signal Control:** Runs YOLO11 object detection (`yolo11m` default at ~0.497 s/frame on CPU; `yolo11n` CPU fallback at ~0.098 s/frame; optional CUDA acceleration via `TRAFFIC_DEVICE=cuda:0`) coupled with an IoU multi-object tracker (`SimpleTracker`) and normalized per-approach lane polygons. Demand counts drive a deterministic `GREEN → YELLOW → ALL_RED → GREEN` phase state machine (`SmartSignalController`) with configurable `min_green`, `max_green`, `yellow`, and `all_red` bounds.
- **Bounded Emergency Vehicle & Operator Preemption:** Supports bounded priority green phases for emergency corridors. Operators can trigger immediate, time-bounded priority overrides (`POST /api/override` / **Priority 30s**) that safely transition phases and automatically return control to the adaptive scheduler, with every action recorded in an append-only audit trail. Optional custom-trained emergency detection weights (`models.emergency`) can be plugged into `EmergencyAccidentDetector` without modifying core logic.
- **Automated Violation Logging & Evidence Capture:** Performs geometric red-light stop-line crossing detection (per-approach normalized `stopline.y` / `stopline.y_by_lane`) and footpath encroachment detection with per-track de-duplication, configurable cooldowns (`violations.cooldown_seconds`), and timestamped JPEG evidence snapshots persisted to `data/violations/` and indexed in SQLite. Designed as an operational aid feeding a human-in-the-loop review workflow rather than an unverified automated citation issuer.
- **Zero-CDN Command-Center Dashboard:** Ships a responsive, accessible operator console served entirely from local static assets (no third-party CDNs, fonts, or external API calls). Provides a live MJPEG video stream (`/stream`), per-approach signal cards, five-tier density bars, KPI counters, violation review tables, offline MP4 clip analysis (`/upload`), and an administrator audit log viewer.

---

## 2. System Architecture Snapshot

The platform separates real-time video ingestion and inference from HTTP serving so that adding concurrent operator browser tabs introduces **flat CPU overhead**. A single background `LiveWorker` thread owns video capture and executes the `SmartTrafficManagementSystem` pipeline, publishing the latest annotated JPEG frame and JSON state snapshot to Flask request threads.

```text
+-----------------------------------------------------------------------------+
|  Camera / RTSP Stream / Local Device (0) / MP4 Video Clip                   |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|  dashboard/worker.py :: LiveWorker (single real-time paced thread)          |
|   - Wall-clock pacing & frame-drop (grab) to prevent playback lag           |
|   - Configurable max_process_fps (default 3.0) & stream_fps (default 15.0)  |
+--------------------------------------+--------------------------------------+
                                       |  frame
                                       v
+-----------------------------------------------------------------------------+
|  main.py :: SmartTrafficManagementSystem (shared CLI & Web orchestrator)    |
|   +-- detection/traffic_density.py  (YOLO11 + normalized lane polygons)     |
|   +-- detection/tracker.py          (SimpleTracker: IoU stable track IDs)   |
|   +-- detection/violations.py       (stop-line, footpath, JPEG snapshots)   |
|   +-- detection/emergency.py        (optional custom emergency weights)     |
|   +-- signal_control/smart_signal.py(GREEN -> YELLOW -> ALL_RED -> GREEN)   |
|   +-- core/db.py                    (SQLite WAL persistence & audit log)    |
+-------------------+-------------------------------------+-------------------+
                    | latest JSON snapshot                | latest annotated JPEG
                    v                                     v
+-----------------------------------------------------------------------------+
|  dashboard/app.py & wsgi.py (Gunicorn: 1 worker x 8-16 threads)             |
|   - Zero-CDN HTML/CSS/JS Operator Console (WCAG 2.2 AA)                     |
|   - JSON API (/api/status, /api/stats, /api/signals, /api/violations)       |
|   - Bounded MJPEG Stream (/stream, semaphore-capped max_stream_clients)     |
|   - Background Clip Analysis (dashboard/jobs.py :: JobManager)              |
|   - Observability (/healthz, /readyz, Prometheus /metrics)                  |
+-----------------------------------------------------------------------------+
```

### Repository Module Breakdown

| Package / Module | Primary Responsibilities | Key Implementation Highlights |
| --- | --- | --- |
| `core/` | Configuration, persistence, security, structured logging | `config.py` (12-factor env overrides over `config/system_config.json`, credential redaction); `db.py` (thread-local managed SQLite WAL connections); `security.py` (PBKDF2-SHA256 600k iterations, RBAC, timed CSRF, sliding-window rate limiter); `logging_setup.py` (rotating logs + container stdout). |
| `detection/` | Computer vision inference, tracking, and rule evaluation | `base_detector.py` (isolated detector interface enabling drop-in replacement of Ultralytics); `traffic_density.py` (COCO vehicle classes `bicycle`, `car`, `motorcycle`, `bus`, `truck` mapped via ground-point bottom-centre into normalized polygons); `tracker.py` (IoU matching); `violations.py` (red-light & footpath rules + JPEG evidence); `emergency.py` (optional custom weights). |
| `signal_control/` | Deterministic adaptive signal timing | `smart_signal.py` (`SmartSignalController`) enforces `min_green` (default 8s), `max_green` (default 45s), `yellow` (3s), `all_red` (1s), demand-based lane selection with round-robin tie-breaking, and bounded emergency preemption with thread-safe `RLock` event dispatch. |
| `dashboard/` | Command-center UI, REST API, live worker, batch jobs | `app.py` (Flask app factory, strict CSP/OWASP headers, RBAC endpoints, session revocation); `worker.py` (`LiveWorker` for RTSP/MP4/local camera ingestion); `jobs.py` (`JobManager` bounded queue for offline MP4 analysis with output TTL, file count, and disk-size caps); `templates/` & `static/` (zero-CDN UI). |
| `main.py` & `wsgi.py` | Orchestration & production WSGI entrypoint | `SmartTrafficManagementSystem` guarantees identical detection and signal behavior across CLI and web modes; `wsgi.py` exposes the Gunicorn entrypoint (`--workers 1 --threads 8..16`). |

### SQLite WAL Persistence & Ingestion Design

- **SQLite Write-Ahead Logging (`core/db.py`):** Configured in WAL mode with thread-local managed connections so concurrent Flask read requests never block the `LiveWorker` writer. Seven indexed tables cover the full municipal evidentiary lifecycle: `violations`, `signal_events`, `lane_metrics`, `audit_log`, `users`, `uploads`, and `sessions` (with SHA-256 hashed session IDs and server-side revocation on password change). Hot online backups execute safely via `sqlite3 data/traffic.db ".backup ..."` without service downtime.
- **RTSP & MP4 Ingestion (`dashboard/worker.py` & `dashboard/jobs.py`):** `TRAFFIC_CAMERA_SOURCE` accepts live RTSP streams, local USB/CSI cameras (`0`), or recorded MP4 clips (`data/demo.mp4`). File sources are paced against the wall clock with `cap.grab()` frame-skipping so playback stays synchronized to real time even on modest CPUs. Offline MP4/AVI/MOV/MKV/WebM uploads are processed asynchronously by `JobManager` with strict caps (`max_mb: 200`, `max_frames: 900`, `max_duration_seconds: 60`) and automatic output retention cleanup.

---

## 3. Key Differentiators

### 3.1 Offline & Air-Gapped Municipal Readiness
Municipal traffic networks frequently operate on isolated municipal VLANs or air-gapped fiber rings with no outbound internet access.
- **Zero Runtime Internet Calls:** All HTML templates, stylesheets, and JavaScript bundles are served locally from `dashboard/static/`—no external CDNs, analytics trackers, or remote font requests.
- **Deterministic Weight Provisioning:** `config/system_config.json` enforces `"allow_download": false` so the runtime never attempts implicit model downloads. Weights are pre-staged and verified against pinned SHA-256 digests using `python3 scripts/download_models.py --check`.

### 3.2 Single-Container Edge-to-Cloud Portability
The entire stack compiles into a single hardened `python:3.12-slim` container (`Dockerfile`, `docker-compose.yml`) or runs natively via `systemd` without containers:
- **Edge Compute Targets:** Deploys directly onto low-power roadside or cabinet hardware—including **Intel N100 mini-PCs**, **Raspberry Pi 5** (using `yolo11n`), and **NVIDIA Jetson** (enabling GPU acceleration via `TRAFFIC_DEVICE=cuda:0`).
- **Private & Public Cloud Targets:** Deployable as a single-replica stateful service on **AWS ECS**, **Google Cloud Run**, or **Kubernetes** (with persistent volume mounts for `data/`, `logs/`, `uploads/`, and `output/`), fronted by standard TLS termination (nginx, Caddy, or cloud ALB/Ingress).
- **Container Hardening Out of the Box:** Runs as non-root `UID 10001` (`traffic`), mounts a read-only root filesystem (`read_only: true`), drops all Linux capabilities (`cap_drop: [ALL]`), enables `no-new-privileges:true`, binds to loopback `127.0.0.1:5000`, and exposes Kubernetes/Docker health probes on `/healthz` (liveness) and `/readyz` (readiness).

### 3.3 WCAG 2.2 AA Accessibility Compliance
Public-sector procurement increasingly mandates conformance with WCAG 2.2 AA / Section 508 / EN 301 549 for operator tooling:
- **Assistive Technology & Live Regions:** Authenticated and error views mount dedicated screen-reader live regions (`#live-region-polite` with `role="status"` / `aria-live="polite"` and `#live-region-assertive` with `role="alert"` / `aria-live="assertive"`), paired with semantic `role="alert"` and `role="status"` banners for login errors, emergency overrides, and password feedback.
- **Automated Accessibility Regression Suite:** Verified continuously via `tests/test_a11y.py`, `tests/test_accessibility.py`, `tests/test_dashboard_accessibility.py`, and `tests/test_reflow.py` covering semantic roles, keyboard operability, focus visibility, and responsive reflow.

### 3.4 Strict CSP & OWASP Security Hardening
Built from the ground up for government security reviews (`core/security.py`, `dashboard/app.py`):
- **Authentication & RBAC:** Passwords hashed with `pbkdf2:sha256:600000`; three-tier role hierarchy (`viewer` < `operator` < `admin`); server-side session table with instant revocation upon password rotation; optional machine-to-machine `X-API-Key` header for Prometheus scraping and SIEM integrations.
- **CSRF, Rate Limiting & Safe Redirects:** Timed `itsdangerous` CSRF tokens (`X-CSRF-Token` / `csrf_token`) required on every state-changing browser request; in-process sliding-window rate limiting on login and upload routes; strict `_safe_next()` open-redirect validation; explicit `TRAFFIC_TRUST_PROXY` gate before honoring `X-Forwarded-For`.
- **Browser Defense-in-Depth Headers:** Every response sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy: geolocation=(), microphone=(), camera=()`, `Cache-Control: no-store` on sensitive endpoints, and a strict `Content-Security-Policy`:
  `default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`.
- **Supply-Chain Transparency:** Automated CI generates **CycloneDX** and **SPDX** SBOMs with GitHub **build provenance attestations** (`.github/workflows/sbom.yml`).

---

## 4. Municipal ROI & Total Cost of Ownership (TCO) Model

*Note: Financial figures and operational efficiency ranges below represent illustrative municipal planning benchmarks for a standard 4-approach signalized intersection, comparing a single-node edge vision deployment of `smart-traffic-management` against a legacy in-pavement inductive loop detection system with proprietary roadside telemetry.*

### 4.1 Capital & Operational Advantage vs. Legacy Inductive Loops

1. **Zero Pavement Trenching & Road-Closure Costs:** Inductive loops require saw-cutting asphalt across all four approaches, traffic control crews, lane closures, and periodic re-cutting whenever roads are milled or resurfaced. Edge computer vision mounts above grade on existing mast arms or reuses existing intersection CCTV feeds.
2. **Intersection Delay Reduction (Modeled 12%–22% Peak-Hour Improvement):** Replacing fixed-time plans with demand-driven `min_green`..`max_green` phase allocation reduces wasted green time on empty approaches and extends service for congested queues, cutting idle fuel consumption and queue spillback.
3. **Emergency Response Time Improvement (Modeled 15%–30% Corridor Clearance Gain):** Bounded operator preemption (`POST /api/override`) clears queued approaches ahead of responding fire, EMS, or police units while preserving mandatory yellow and all-red clearance intervals for cross-traffic safety.
4. **Reduced Engineering & Triage Overhead:** Normalized lane calibration (`scripts/preview_lanes.py`), automated JPEG violation snapshots, and asynchronous MP4 upload analysis eliminate manual field count surveys and accelerate incident review.

### 4.2 3-Year Per-Intersection TCO Breakdown

| Cost Category (Per Intersection, USD) | Legacy Inductive Loops & Proprietary SaaS | Smart Traffic Management (Edge Vision) | 3-Year Net Savings |
| --- | --- | --- | --- |
| **Year 1 Hardware** (Edge compute + overhead IP camera vs. 4-approach loops + detector rack) | $18,500 | $2,200 | $16,300 |
| **Year 1 Civil & Installation** (Saw-cutting, trenching, lane closures vs. mast-arm camera & cabinet mount) | $24,000 | $3,500 | $20,500 |
| **Software Licensing & Cloud Subscriptions** (3 years: proprietary VMS/ATC fees vs. self-hosted stack*) | $21,600 | $3,600 | $18,000 |
| **Preventive Maintenance & Re-Cuts** (3 years: asphalt resurfacing repairs vs. lens cleaning & OTA patching) | $10,500 | $2,400 | $8,100 |
| **Networking & Telemetry** (3 years: cloud egress bandwidth vs. local edge inference + lightweight metrics) | $5,400 | $1,800 | $3,600 |
| **Total 3-Year TCO** | **$80,000** | **$13,500** | **$66,500 (83% lower)** |

*\*Software allocation in the Edge Vision column budgets for optional commercial detector licensing (e.g., Ultralytics enterprise license if distributing modified binaries, or internal engineering allocation for an ONNX/Apache-2.0 detector backend via `detection/base_detector.py`) plus routine municipal IT support.*

### 4.3 Payback & Municipal Portfolio Impact

- **Capital Payback Period:** At **$5,700 Year-1 installed hardware/civil cost** versus **$42,500** for legacy inductive loops, capital avoidance is realized on **Day 1** of deployment.
- **25-Intersection Corridor Scale:** Across a mid-sized municipal corridor of 25 signalized intersections, the modeled 3-year TCO drops from **$2.00M** to **$337.5K**—freeing **$1.66M** in capital and operating budgets for corridor safety and transit priority upgrades.

---

## 5. Deployment & Enterprise Readiness Roadmap

To de-risk municipal adoption, the platform follows a structured three-phase rollout aligned with the operational controls in `docs/DEPLOYMENT.md` and `docs/API.md`.

### Phase 1: Single-Intersection Pilot & Calibration (Weeks 1–4)
- **Provisioning:** Deploy via `docker compose up -d --build` (or `systemd`) on a 4-vCPU / 8 GB RAM edge host or Intel N100 appliance behind an nginx TLS reverse proxy (`TRAFFIC_COOKIE_SECURE=1`, `TRAFFIC_TRUST_PROXY=1`).
- **Camera & Polygon Calibration:** Map approach polygons and stop lines against real intersection frames using `python3 scripts/preview_lanes.py --at 12.5` until every approach polygon cleanly bounds its travel lanes.
- **Shadow-Mode Validation:** Run adaptive timing in shadow/observation mode alongside existing signal plans; execute the 9-point handover acceptance test in `docs/DEPLOYMENT.md` (auth/RBAC, live detections, priority overrides, violation snapshots, backup/restore).

### Phase 2: Hardened Production & Municipal Operations Integration (Months 2–4)
- **Observability & SIEM Integration:** Scrape `/metrics` using `X-API-Key` into Prometheus/Grafana (alerting on `traffic_worker_up == 0`, `traffic_fps < 0.5`, and `/readyz` failures); forward `logs/traffic.log*` and SQLite `audit_log` entries to the municipal SIEM.
- **Governance & Data Protection:** Establish formal retention policies (`retention.days`, `POST /api/purge`), encrypt nightly SQLite WAL backups (`sqlite3 ... ".backup"`), complete a Data Protection Impact Assessment (DPIA) for camera evidence, and formalize the human-review workflow for red-light and footpath events.
- **Supply-Chain & Compliance Sign-Off:** Archive CI-generated CycloneDX and SPDX SBOM artifacts and provenance attestations per release tag (`smart-traffic:<version>`).

### Phase 3: Multi-Intersection Corridor Expansion & Enterprise Architecture (Months 5–12)
- **Decoupled Worker & Corridor Coordination:** Because the v2.0.0 architecture runs one in-process capture worker per container (`--workers 1`), scaling from single-intersection edge nodes to a centralized multi-intersection command center involves splitting `LiveWorker` into dedicated per-camera edge agents publishing telemetry to a shared coordinator and PostgreSQL/TimescaleDB aggregation tier.
- **Custom Model & Licensing Strategy:** Review detector licensing prior to wide distribution (Ultralytics YOLO11 weights/runtime are AGPL-3.0 or commercial enterprise license); leverage the isolated `detection/base_detector.py` abstraction to plug in permissively licensed ONNX/OpenVINO/TensorRT runtimes or municipal custom-trained emergency-vehicle models (`models.emergency`).
- **NTCIP / Hardware Controller Bridge:** Integrate `SmartSignalController` phase outputs with physical NEMA TS-2 / NTCIP 1202 roadside cabinet interfaces through a hardware-enforced conflict monitor (MMU/CMU) to transition from advisory/dashboard control to closed-loop field actuation.
