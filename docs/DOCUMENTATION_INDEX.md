# Smart Traffic Management — Master Documentation Index

Welcome to the central navigation hub for **Smart Traffic Management** (`smart-traffic-management`), an end-to-end single-intersection traffic control, computer-vision analytics, adaptive signal timing, and audited operator console platform.

Use the audience sections below to jump directly to the relevant guides, operational references, configuration files, and source modules currently in this repository.

## Quick Navigation

- [Executives & Stakeholders](#executives--stakeholders)
- [Operators & Traffic Engineers](#operators--traffic-engineers)
- [DevOps & SRE](#devops--sre)
- [Security & Compliance](#security--compliance)
- [Developers & Contributors](#developers--contributors)
- [Repository Documentation & Reference Map](#repository-documentation--reference-map)
- [Planned & Optional Enterprise Companion Guides](#planned--optional-enterprise-companion-guides)

---

## Executives & Stakeholders

High-level overview of system capabilities, operational scope, licensing considerations, and demonstration data provenance.

- **System Overview & Capabilities** — [README](../README.md): End-to-end feature summary (YOLO11 detection & IoU tracking, per-lane density analytics, adaptive signal state machine, red-light/footpath violations, SQLite WAL persistence, offline video analysis, and audited dashboard).
- **Honest Limitations & Operational Scope** — [README — Honest limitations](../README.md#honest-limitations): Clear boundaries covering single-camera/single-intersection scope, human-review requirements for violation enforcement, and optional custom weights for emergency vehicle detection.
- **Licensing & Third-Party Notices** — [README — Licensing](../README.md#licensing): Ultralytics AGPL-3.0 / enterprise licensing considerations and detector abstraction.
- **Demo Footage Attribution** — [Demo Footage Attribution](../data/ATTRIBUTION.md): Provenance and CC BY-SA 4.0 licensing for the bundled demonstration clip.

---

## Operators & Traffic Engineers

Guides for launching the operator console, calibrating intersection approaches and stop lines, managing adaptive signals, and reviewing video analysis jobs.

- **Quick Start & First Five Minutes** — [README — Quick start](../README.md#quick-start): Step-by-step bootstrap, signing in to the live dashboard, exercising lane priority overrides, and uploading clips for offline analysis.
- **Windows Workstation Setup** — [Running on Windows](../how_to_run_windows.md): Fast-path PowerShell ([`run.ps1`](../run.ps1)) and Command Prompt ([`run.bat`](../run.bat)) startup guide.
- **Linux / macOS Launcher** — [`run.sh`](../run.sh): Local environment bootstrap script for Unix-like hosts.
- **Configuration Reference** — [`config/system_config.json`](../config/system_config.json) & [README — Configuration](../README.md#configuration): Single source of truth for camera sources, resolution, detector thresholds, normalized lane polygons, stop-line fractions, adaptive signal timings (`min_green`, `max_green`, `yellow`, `all_red`), violation cooldowns, and retention settings.
- **Lane & Stop-Line Calibration Tool** — [`scripts/preview_lanes.py`](../scripts/preview_lanes.py) & [README — Calibrate lanes](../README.md#calibrate-lanes-for-a-new-camera): Render configured approach polygons onto real camera frames before going live.
- **Operator & Machine API Guide** — [API Guide](API.md): Examples for reading `/api/stats`, `/api/violations`, `/api/signals`, triggering bounded `/api/override` priority, clearing overrides, uploading clips, and changing account passwords.
- **Handover Acceptance Checklist** — [Deployment Guide — Handover acceptance test](DEPLOYMENT.md#12-handover-acceptance-test): End-to-end operational validation checklist prior to production handover.

---

## DevOps & SRE

Deployment architectures, container hardening, model weight verification, health/readiness probes, Prometheus metrics, backups, and CI/CD pipelines.

- **Production Deployment Guide** — [Deployment Guide](DEPLOYMENT.md): Host sizing, Docker Compose setup, nginx TLS reverse proxy with unbuffered MJPEG streaming, `systemd` unit configuration, nightly WAL-safe SQLite backups, monitoring alerts, upgrade/rollback procedures, and troubleshooting.
- **Container & Compose Definitions** — [`Dockerfile`](../Dockerfile) & [`docker-compose.yml`](../docker-compose.yml): Non-root container build (UID 10001), read-only root filesystem, dropped capabilities, and persistent volume layout.
- **Environment Variable Template** — [`.env.example`](../.env.example): 12-factor overrides for secrets, camera source, device selection, proxy trust, and cookie flags.
- **Model Weight Download & SHA-256 Verification** — [`scripts/download_models.py`](../scripts/download_models.py): Deterministic model fetch and `--check` integrity verification for air-gapped or online deployments.
- **Observability & Probes** — [API Guide — Operations](API.md#operations): `/healthz` liveness probe, `/readyz` readiness probe, and Prometheus-compatible `/metrics` scrape configuration.
- **Continuous Integration Workflow** — [`.github/workflows/ci.yml`](../.github/workflows/ci.yml): Automated byte-compilation, Python 3.11/3.12 test matrix, and Docker image smoke testing.
- **SBOM & Build Provenance Workflow** — [`.github/workflows/sbom.yml`](../.github/workflows/sbom.yml): Scheduled and release-triggered CycloneDX/SPDX SBOM generation and build provenance attestation.

---

## Security & Compliance

Authentication, authorization, secret hygiene, audit logging, supply-chain attestation, and pre-go-live security verification.

- **Pre-Go-Live Security Checklist** — [Deployment Guide — Security checklist](DEPLOYMENT.md#10-security-checklist-before-go-live): Mandatory controls for credential rotation, secret management, TLS termination, network segmentation, non-root container isolation, off-host audit shipping, encrypted backups, and data-protection review.
- **Security Primitives Implementation** — [`core/security.py`](../core/security.py): PBKDF2 password hashing, session and API-key authentication, role-based access control (`viewer`, `operator`, `admin`), CSRF protection, login/upload rate limiting, security headers, and path-traversal safeguards.
- **Audit Trail & Retention Operations** — [API Guide — Admin](API.md#admin) & [Deployment Guide — Backups and retention](DEPLOYMENT.md#7-backups-and-retention): Querying `/api/audit`, managing user accounts via `/api/users`, and executing policy-approved retention purges via `/api/purge`.
- **Supply-Chain SBOM & Attestation** — [`.github/workflows/sbom.yml`](../.github/workflows/sbom.yml): Automated CycloneDX and SPDX Software Bill of Materials generation.
- **Media Licensing & Attribution Compliance** — [Demo Footage Attribution](../data/ATTRIBUTION.md): Attribution requirements and reminder to replace demonstration media before production deployment.

---

## Developers & Contributors

Architecture blueprints, module entrypoints, dependency manifests, and automated test suites.

- **System Architecture** — [README — Architecture](../README.md#architecture): Single-worker real-time capture loop (`LiveWorker`), `SmartTrafficManagementSystem` pipeline, in-process signal state machine, and Flask MJPEG/JSON fan-out.
- **Application Entrypoints**:
  - [`wsgi.py`](../wsgi.py): Production WSGI entrypoint (`gunicorn --workers 1 --threads 8 ... wsgi:app`).
  - [`main.py`](../main.py): Standalone pipeline and OpenCV viewer entrypoint.
- **Core Platform Modules**:
  - [`core/config.py`](../core/config.py): Configuration loading, validation, and environment overrides.
  - [`core/db.py`](../core/db.py): SQLite (WAL) schema, events, metrics, users, and append-only audit persistence.
  - [`core/logging_setup.py`](../core/logging_setup.py): Structured rotating file and stdout logging.
  - [`core/security.py`](../core/security.py): Auth, RBAC, CSRF, rate limiting, and upload/path safety.
- **Detection & Signal Control Modules**:
  - [`detection/base_detector.py`](../detection/base_detector.py): Abstracted YOLO11 detector backend.
  - [`detection/traffic_density.py`](../detection/traffic_density.py): Normalized lane polygon assignment and density classification.
  - [`detection/tracker.py`](../detection/tracker.py): IoU multi-object tracker for stable vehicle IDs.
  - [`detection/violations.py`](../detection/violations.py): Stop-line red-light and footpath encroachment rules with JPEG evidence capture.
  - [`detection/emergency.py`](../detection/emergency.py): Optional custom-weight emergency/accident detector hook.
  - [`signal_control/smart_signal.py`](../signal_control/smart_signal.py): `GREEN -> YELLOW -> ALL_RED -> GREEN` adaptive phase state machine.
- **Dashboard & Background Worker Modules**:
  - [`dashboard/app.py`](../dashboard/app.py): Flask application factory, HTTP API, MJPEG stream, and server-rendered operator UI.
  - [`dashboard/worker.py`](../dashboard/worker.py): Real-time paced `LiveWorker` background thread.
  - [`dashboard/jobs.py`](../dashboard/jobs.py): Asynchronous video upload analysis job manager.
- **Dependencies & Testing**:
  - Dependency manifests: [`requirements.txt`](../requirements.txt), [`requirements-cpu.txt`](../requirements-cpu.txt), [`requirements-gpu.txt`](../requirements-gpu.txt).
  - Test configuration: [`pytest.ini`](../pytest.ini) & [README — Tests](../README.md#tests).
  - Documentation integrity suite: [`tests/test_docs_integrity.py`](../tests/test_docs_integrity.py).

---

## Repository Documentation & Reference Map

| Document / Artifact | Primary Audience | Purpose |
| --- | --- | --- |
| [README.md](../README.md) | All Audiences | System overview, quick start, configuration, architecture, and licensing |
| [docs/DOCUMENTATION_INDEX.md](DOCUMENTATION_INDEX.md) | All Audiences | Master documentation index and audience navigation hub (this document) |
| [docs/API.md](API.md) | Operators, DevOps, Developers | HTTP API reference, authentication, CSRF, curl examples, and error codes |
| [docs/DEPLOYMENT.md](DEPLOYMENT.md) | DevOps & SRE, Security | Production Docker/systemd deployment, TLS proxy, backups, monitoring, and security checklist |
| [how_to_run_windows.md](../how_to_run_windows.md) | Operators, Developers | Windows PowerShell and Command Prompt quick-start guide |
| [data/ATTRIBUTION.md](../data/ATTRIBUTION.md) | Executives, Security & Compliance | Demo video source attribution and CC BY-SA 4.0 licence terms |

---

## Planned & Optional Enterprise Companion Guides

The following companion documents are **planned or optional** for larger enterprise rollouts and are **not yet present** on `main` (listed here for roadmap visibility without creating broken links):

- `SECURITY.md` — Vulnerability disclosure policy, supported versions, and security contact workflow.
- `CONTRIBUTING.md` — Pull request guidelines, coding conventions, and local development workflow.
- `CHANGELOG.md` — Semantic release history and upgrade migration notes.
- `docs/ARCHITECTURE_DECISIONS.md` — Architecture Decision Records (ADRs) covering single-worker design, SQLite WAL trade-offs, and detector abstraction.
- `docs/INCIDENT_RESPONSE.md` — On-call runbook for camera feed loss, detector degradation, and database recovery.
- `docs/CALIBRATION_PLAYBOOK.md` — Field engineering procedures for multi-approach polygon calibration and stop-line verification.
- `docs/COMPLIANCE_DPIA_TEMPLATE.md` — Template Data Protection Impact Assessment (DPIA) for municipal camera deployments.
