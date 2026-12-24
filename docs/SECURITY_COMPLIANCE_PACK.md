# Enterprise Security & Compliance Pack

**Product:** Smart Traffic Management (`smart-traffic-management`, v2.0.0)  
**Scope:** Single-intersection real-time vehicle analytics, adaptive traffic signal control, violation detection, offline video analysis, and audited operator dashboard.  
**Frameworks Mapped:** CSA CAIQ v4 · SOC 2 Trust Services Criteria (2017/2022) · ISO/IEC 27001:2022 Annex A · OWASP ASVS v4.0 · EU GDPR (Regulation 2016/679)

> **Shared-Responsibility Notice:** This pack documents security and privacy controls implemented directly in the `smart-traffic-management` codebase alongside deployment-level controls (TLS termination, host disk encryption, firewalling, NTP synchronization, and centralized SIEM ingestion) documented in `docs/DEPLOYMENT.md`.

---

## 1. Security Architecture Summary

The application is engineered as a self-contained, single-node Python/Flask + SQLite (WAL) service designed for municipal, enterprise, and air-gapped deployments with zero runtime internet dependencies.

### 1.1 Identity, Password Hashing & RBAC

- **Salted Password Hashing (PBKDF2-SHA256):** All user passwords are stored as salted PBKDF2-SHA256 digests with **600,000 iterations** via Werkzeug (`core/security.py:hash_password`, `verify_password`, using `pbkdf2:sha256:600000`). Plaintext passwords are never persisted or logged.
- **Bootstrap & Password Policy:** If `TRAFFIC_ADMIN_PASSWORD` is unset on first start and no users exist, `dashboard/app.py:create_app` generates a cryptographically random one-time password via `secrets.token_urlsafe(15)`. Password creation (`POST /api/users`) and self-service password rotation (`POST /account/password`) enforce a minimum length of 10 characters.
- **Three-Tier Role-Based Access Control (RBAC):** `core/security.py:ROLE_ORDER` enforces strict hierarchical roles:
  - `viewer` (level 1): read-only access to the dashboard, live stream (`/stream`, `/snapshot.jpg`), and telemetry endpoints (`/api/status`, `/api/stats`, `/api/violations`, `/api/signals`).
  - `operator` (level 2): `viewer` permissions plus bounded signal overrides (`POST /api/override`, `POST /api/override/clear`), offline video uploads (`POST /upload`), job polling (`/api/jobs/<job_id>`), and annotated output downloads (`/output/<name>`).
  - `admin` (level 3): full access including user management (`GET/POST /api/users`), audit log review (`GET /api/audit`), and data retention purges (`POST /api/purge`).
- **Live Role & Active-State Enforcement:** Every authenticated request resolves the user against SQLite (`core/security.py:current_user` → `core/db.py:get_active_session`), so role promotions/demotions and account deactivations (`core/db.py:set_user_active`) take effect immediately on the next request without waiting for cookie expiry.

### 1.2 Server-Side SHA-256 Session Tokens & Cookie Hardening

- **SHA-256 Hashed Session Identifiers:** On login, `core/db.py:create_session` mints a 256-bit random token (`secrets.token_urlsafe(32)`) and persists only its SHA-256 hex digest (`core/db.py:_hash_session_id`) in the `sessions` table with explicit `created_at`, `expires_at`, and `revoked_at` timestamps. Compromise of the database file alone does not yield reusable raw session tokens.
- **Minimal Cookie Surface:** The signed Flask session cookie stores only `sid` and the per-session CSRF secret—never `username` or `role`. Legacy or tampered cookies lacking a valid `sid` are rejected and cleared (`core/security.py:current_user`).
- **Cookie Security Flags:** `dashboard/app.py:create_app` enforces `SESSION_COOKIE_HTTPONLY=True`, `SESSION_COOKIE_SAMESITE="Lax"`, configurable `PERMANENT_SESSION_LIFETIME` (default 8 hours via `security.session_hours`), and `SESSION_COOKIE_SECURE=True` when `TRAFFIC_COOKIE_SECURE=1` is set behind TLS.
- **Immediate Revocation & Anti-Replay:**
  - `POST /logout` revokes the current session in SQLite (`core/db.py:revoke_session`), blocking cookie replay.
  - `POST /account/password` atomically updates the password hash and revokes all active sessions for the user (`core/security.py:UserStore.change_password`), then issues a fresh session for the acting browser.
  - `core/db.py:set_user_active(username, False)` revokes all active sessions for the deactivated user.
  - `POST /login` rotates any pre-existing session ID to prevent session fixation and purges expired rows (`core/db.py:purge_expired_sessions`).

### 1.3 CSRF Protection & Redirect Safety

- **Signed Timed CSRF Tokens:** `core/security.py:generate_csrf` and `validate_csrf` bind a per-session 256-bit secret (`secrets.token_urlsafe(32)`) using `itsdangerous.URLSafeTimedSerializer` with `salt="csrf"` and a 12-hour maximum age, verified in constant time via `hmac.compare_digest`.
- **Mandatory Coverage on Mutations:** Every browser state-changing route (`/login`, `/logout`, `/account/password`, `/api/override`, `/api/override/clear`, `/api/users`, `/api/purge`, `/upload`) requires a valid `X-CSRF-Token` header or `csrf_token` form field (`@require_csrf` / `validate_csrf`).
- **Open-Redirect Prevention:** `dashboard/app.py:_safe_next` rejects external schemes, protocol-relative URLs (`//`), backslashes, whitespace padding, and ASCII control characters before redirecting after login.

### 1.4 Strict Zero-CDN Content-Security-Policy & HTTP Security Headers

`dashboard/app.py:security_headers` attaches defense-in-depth HTTP headers to every response and serves all CSS/JS locally from `dashboard/static/` with zero external CDN dependencies:

```text
Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: no-referrer
Permissions-Policy: geolocation=(), microphone=(), camera=()
Cache-Control: no-store   (applied to /api/*, /, and /stream)
```

### 1.5 Non-Root Hardened Docker Containers & Network Isolation

- **Unprivileged Container User:** `Dockerfile` creates a dedicated non-root user `traffic` with UID `10001` (`USER traffic`) and owns only `/app` and its writable subdirectories.
- **Immutable Runtime Hardening:** `docker-compose.yml` enforces:
  - `read_only: true` root filesystem with `tmpfs: [/tmp]` and explicit named volumes (`traffic-data`, `traffic-logs`, `traffic-uploads`, `traffic-output`).
  - `security_opt: ["no-new-privileges:true"]`.
  - `cap_drop: ["ALL"]` (zero Linux capabilities retained).
  - Loopback-only port binding (`127.0.0.1:5000:5000`) so the container is only reachable via a TLS-terminating reverse proxy (`nginx`/Caddy).
- **Systemd Parity:** `docs/DEPLOYMENT.md` provides a non-container `systemd` unit with `User=traffic`, `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, and explicit `ReadWritePaths`.

### 1.6 Parameterized SQLite Queries & Input/Upload Hardening

- **Parameterized SQL Everywhere:** `core/db.py:Database` uses thread-local managed SQLite connections in WAL mode (`PRAGMA journal_mode=WAL`) with referential integrity enabled (`PRAGMA foreign_keys=ON`). All `SELECT`, `INSERT`, `UPDATE`, and `DELETE` statements bind user-supplied values via `?` placeholders—never string interpolation of untrusted inputs.
- **Upload & Resource Abuse Controls:**
  - Extension allowlist (`ALLOWED_VIDEO = {".mp4", ".avi", ".mov", ".mkv", ".webm"}`), Werkzeug `secure_filename`, and UUID-prefixed filenames.
  - Hard request size cap (`MAX_CONTENT_LENGTH`, default 200 MB via `uploads.max_mb`).
  - OpenCV header probe before queuing (`cv2.VideoCapture`) rejecting unreadable files and enforcing `uploads.max_frames` (900) and `uploads.max_duration_seconds` (60s).
  - Bounded background queue (`dashboard/jobs.py:JobManager`, default `max_workers=1`, `max_queue_size=4`) and automatic cleanup of raw input uploads in `finally`.
  - Path-traversal protection on `/output/<path:name>` verifying `output_dir.resolve() in target.parents` (`dashboard/app.py:output_file`).
- **Rate Limiting & Stream Concurrency:** Sliding-window `core/security.py:RateLimiter` throttles `/login` (default 5 attempts per 300s per client IP, respecting `X-Forwarded-For` only when `TRAFFIC_TRUST_PROXY=1`) and `/upload` (10 requests per 3600s). Live MJPEG `/stream` concurrency is bounded by `threading.BoundedSemaphore(max_stream_clients)` (default 6) so `/healthz` and control APIs remain responsive.

### 1.7 Audit Logging & Secret Redaction

- **Append-Only Audit Trail:** `core/db.py:audit` records `ts` (UTC ISO-8601), `username`, `role`, `action`, `detail`, and `ip` in the `audit_log` table for `login`, `login_failed`, `logout`, `password_change`, `user_create`, `signal_override`, `signal_override_clear`, `upload`, and `purge`.
- **Credential Redaction:** `core/config.py:redact` masks secret configuration values and RTSP camera URL credentials (`rtsp://user:***@host`) before rendering HTML templates, JSON API responses (`/api/status`, `/api/stats`), or log messages.

---

## 2. Control Mapping Matrix

The matrix below maps enterprise compliance criteria across **CSA CAIQ v4**, **SOC 2 Trust Services Criteria**, **ISO/IEC 27001:2022 Annex A**, **OWASP ASVS v4.0**, and **GDPR Articles** to concrete repository controls and automated verification tests.

| Control Domain | SOC 2 TSC | ISO 27001:2022 Annex A | OWASP ASVS v4.0 | CSA CAIQ v4 | GDPR Article | Concrete Repository Control | Verification Test(s) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Password Storage & Complexity | CC6.1, CC6.2 | A.5.17, A.8.5 | V2.1.1, V2.4.1 | IAM-09, IAM-14 | Art. 32(1)(a) | `core/security.py:hash_password` (PBKDF2-SHA256, 600,000 iterations); 10-char min in `dashboard/app.py:account_password`, `api_users_create` | `tests/test_security.py::test_password_hash_roundtrip`, `tests/test_api.py::test_user_can_change_own_password` |
| Session Lifecycle & Revocation | CC6.1, CC6.3 | A.8.5 | V3.2.1, V3.3.1, V3.3.2 | IAM-05, IAM-09 | Art. 32(1)(b) | `core/db.py:create_session` (256-bit token stored as SHA-256 via `_hash_session_id`); `revoke_session`, `revoke_user_sessions`, `set_user_active`; cookie holds only `sid` + CSRF | `tests/test_security.py::test_session_cookie_stores_only_sid_and_csrf`, `tests/test_security.py::test_logout_revokes_only_current_session_and_blocks_cookie_replay`, `tests/test_security.py::test_acceptance_password_change_logout_and_deactivation_revoke_sessions`, `tests/test_db.py::test_session_lifecycle_revocation_and_purge` |
| Role-Based Access Control (RBAC) | CC6.1, CC6.3 | A.5.15, A.8.2, A.8.3 | V4.1.1, V4.2.1 | IAM-02, IAM-04 | Art. 25(2), Art. 32 | `core/security.py:ROLE_ORDER`, `role_allows`, `login_required`, `current_user` (DB-backed live role check) | `tests/test_security.py::test_role_hierarchy`, `tests/test_security.py::test_role_change_takes_effect_immediately_on_next_request`, `tests/test_api.py::test_viewer_cannot_override`, `tests/test_api.py::test_admin_can_manage_users` |
| Machine API Key Scoping | CC6.1, CC6.6 | A.5.17, A.8.5 | V2.10.4, V4.1.3 | IAM-04, IAM-09 | Art. 32 | `core/security.py:api_auth` (`hmac.compare_digest` on `X-API-Key`; scoped to read/telemetry/metrics endpoints only, never admin or mutation routes) | `tests/test_api.py::test_metrics_supports_api_key`, `tests/test_api.py::test_unauthenticated_access_is_challenged` |
| CSRF & Open-Redirect Protection | CC6.1, CC6.6 | A.8.26, A.8.28 | V4.2.2, V5.1.5 | AIS-03, AIS-04 | Art. 32 | `core/security.py:generate_csrf`, `validate_csrf`, `require_csrf`; `dashboard/app.py:_safe_next` | `tests/test_security.py::test_csrf_token_roundtrip`, `tests/test_security.py::test_safe_next_rejects_unsafe_targets`, `tests/test_security.py::test_login_rejects_open_redirect_targets` |
| Zero-CDN CSP & HTTP Security Headers | CC6.6, CC6.7 | A.8.20, A.8.26 | V14.4.1, V14.4.3, V14.4.7 | AIS-04, IVS-06 | Art. 25, Art. 32 | `dashboard/app.py:security_headers` (strict `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`, `Cache-Control: no-store`) | `tests/test_api.py::test_security_headers_are_set` |
| Parameterized SQL & Path-Traversal Defense | CC6.1, CC6.6 | A.8.28 | V5.3.4, V5.3.5, V12.3.1 | AIS-03, AIS-04 | Art. 32(1)(b) | `core/db.py:Database` (`?` parameter binding across all queries, WAL mode, `PRAGMA foreign_keys=ON`); `dashboard/app.py:output_file` (`resolve()` containment check) | `tests/test_db.py::test_schema_and_ping`, `tests/test_db.py::test_violation_signal_metrics_audit_and_uploads`, `tests/test_api.py::test_output_path_traversal_is_blocked` |
| Brute-Force, Upload & Stream DoS Limits | CC6.6, A1.2 | A.8.6, A.8.20 | V2.2.1, V12.1.1, V12.2.1 | IVS-04, AIS-04 | Art. 32(1)(b) | `core/security.py:RateLimiter` on `/login` and `/upload`; `dashboard/jobs.py:JobManager`; `dashboard/app.py` (`MAX_CONTENT_LENGTH`, `max_frames`, `max_duration_seconds`, `stream_semaphore`) | `tests/test_security.py::test_rate_limiter_window`, `tests/test_api.py::test_login_rate_limit`, `tests/test_upload_limits.py::test_job_manager_bounds_concurrency_and_queue`, `tests/test_upload_limits.py::test_upload_enforces_max_frames_and_duration_at_probe_and_read_loop`, `tests/test_api.py::test_stream_caps_concurrent_clients_and_releases_slots` |
| Audit Logging & Credential Redaction | CC7.2, CC7.3 | A.8.15, A.8.17 | V7.1.1, V7.1.2, V7.2.2 | LOG-01, LOG-03, LOG-05 | Art. 5(2), Art. 32 | `core/db.py:audit`, `recent_audit`, `GET /api/audit`; `core/logging_setup.py`; `core/config.py:redact` (RTSP & secret masking) | `tests/test_api.py::test_audit_limit_parameter`, `tests/test_config.py::test_redact_hides_secrets`, `tests/test_security.py::test_camera_source_credentials_redacted_in_endpoints_and_logs` |
| Container Hardening & Least Privilege | CC6.1, CC6.6, CC6.8 | A.8.9, A.8.20 | V14.1.1, V14.2.1 | IVS-03, IVS-07 | Art. 25, Art. 32 | `Dockerfile` (`USER traffic`, UID 10001); `docker-compose.yml` (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `127.0.0.1:5000:5000`) | `.github/workflows/ci.yml` (`docker` job build & `/healthz` smoke test); `tests/test_security_compliance_pack.py` |
| Data Retention & Erasure Controls | C1.2, P4.2 | A.5.34, A.8.10 | V8.3.4 | DSP-05, DSP-16 | Art. 5(1)(e), Art. 17 | `core/db.py:purge_older_than`; `dashboard/app.py:api_purge`, `_cleanup_output_dir`, `_cleanup_stale_files`; `retention.days` / `purge_on_start` | `tests/test_db.py::test_purge_removes_only_old_rows`, `tests/test_upload_limits.py::test_output_retention_cleanup_and_api_purge`, `tests/test_upload_limits.py::test_upload_cleans_input_even_when_processing_fails` |
| Supply Chain, SBOM & Artifact Integrity | CC7.1, CC8.1 | A.8.8, A.8.25, A.8.30 | V14.2.1, V14.2.4 | TVM-02, AIS-07 | Art. 32 | `.github/workflows/sbom.yml` (CycloneDX & SPDX JSON SBOMs + build provenance attestation); `scripts/download_models.py` (pinned SHA-256 + size verification, `allow_download: false`) | `.github/workflows/sbom.yml`, `tests/test_detection.py::test_detector_reports_missing_model_instead_of_downloading`, `tests/test_config.py::test_default_config_is_valid_and_complete` |

---

## 3. Data Classification & Privacy Controls

### 3.1 Data Inventory & Classification

| Data Asset | Storage Location | Classification | Contains PII? | Default Retention |
| --- | --- | --- | --- | --- |
| Lane vehicle counts & density levels | SQLite `lane_metrics`, `/metrics`, `/api/stats` | Internal / Operational | **No** (aggregate counts & class labels only) | 90 days (`retention.days`) |
| Signal phase transitions | SQLite `signal_events`, `/api/signals` | Internal / Operational | **No** | 90 days (`retention.days`) |
| Violation metadata & JPEG snapshots | SQLite `violations`, `data/violations/*.jpg` | Restricted / Evidence | **Potential incidental PII** (vehicle silhouettes/plates if visible to camera optics; no ANPR/OCR performed) | 90 days (`retention.days`); manual review |
| Uploaded & annotated video clips | `uploads/` (ephemeral), `output/` | Restricted / Operational | **Potential incidental PII** (depends on uploaded footage) | Raw input deleted immediately after job completion; outputs capped at 24h / 50 files / 500 MB |
| Operator accounts & hashed sessions | SQLite `users`, `sessions` | Confidential / Auth | **Yes** (operator username, PBKDF2 hash, SHA-256 session digest) | Active account lifecycle; expired sessions purged on login/start/purge |
| Security audit trail | SQLite `audit_log`, `logs/traffic.log*` | Confidential / Audit | **Yes** (operator username, role, client IP) | 90 days (`retention.days`) or external SIEM policy |
| Runtime secrets & camera credentials | `.env` / secret manager (mode `0600`) | Secret / Restricted | **Yes** (credentials, signing keys) | Rotated per policy; never committed to git |

### 3.2 Privacy by Design (GDPR Art. 25) & No PII in Lane Telemetry

- **Zero PII in Telemetry:** `lane_metrics`, `signal_events`, `/metrics`, and `/api/stats` store only coarse vehicle counts, COCO class labels (`bicycle`, `car`, `motorcycle`, `bus`, `truck`), normalized lane IDs, and signal phase states.
- **No ANPR or Biometric Identification:** Automatic number-plate recognition (ANPR), facial recognition, and helmet-detection stubs are explicitly excluded from the repository (documented in `README.md` under *Honest limitations*).
- **Minimal Exposure:** `core/config.py:redact` prevents camera RTSP credentials and secret keys from leaking into UI templates, JSON APIs, or rotating logs.

### 3.3 Configurable Retention & Automated Cleanup

- **Database Retention:** `config/system_config.json` defines `retention.days` (default `90`) and `retention.purge_on_start` (default `false` to prevent unintended evidentiary deletion during restarts). Administrators trigger bounded purges (`1–3650` days) via `POST /api/purge` (`dashboard/app.py:api_purge`), which removes aged rows across `violations`, `signal_events`, `lane_metrics`, `audit_log`, `uploads`, and expired `sessions`, and records the purge in `audit_log`.
- **File Retention:** Raw uploaded videos in `uploads/` are deleted unconditionally in the `finally` block of `dashboard/app.py:upload` (even on processing failure). Annotated outputs in `output/` are bounded by TTL (`output_retention_hours: 24`), file count (`max_output_files: 50`), and total disk quota (`max_output_mb: 500`) via `_cleanup_output_dir`.

### 3.4 Optional Redaction & Blurring Controls

- Where municipal or GDPR DPIA requirements mandate anonymization of violation snapshots (`data/violations/`) or live/uploaded streams before external sharing or public-records release:
  1. Position cameras at elevated angles and moderate resolution (`resolution: [1280, 720]`) sufficient for vehicle class and stop-line geometry without capturing readable pedestrian faces or plates.
  2. Apply an upstream camera privacy mask (on-camera ROI masking for sidewalks/private property) or post-processing Gaussian blur over bounding-box regions prior to exporting snapshots outside the restricted operator console.
  3. Restrict `/stream`, `/snapshot.jpg`, and `/output/<name>` to authenticated roles over TLS and enforce human review before any enforcement action.

### 3.5 Data-Subject Access, Export & Erasure (GDPR Art. 15, 17, 20)

- **Operator Account Access & Export:** Administrators can export operator account records (`GET /api/users`) and operator action history (`GET /api/audit?limit=100` or via read-only SQLite query against `audit_log`) in machine-readable JSON or CSV format.
- **Account Deactivation & Session Erasure:** Deactivating an operator via `Database.set_user_active(username, False)` immediately revokes all active sessions. For formal erasure requests (subject to statutory audit-log retention exemptions under GDPR Art. 17(3)(b)/(e)), an administrator can delete or pseudonymize the `users` row (cascading to `sessions` via `ON DELETE CASCADE`) and pseudonymize historical `audit_log.username` / `uploads.username` entries.
- **Incident / Footage Erasure:** Specific violation rows (`violations` table) and their corresponding JPEG files in `data/violations/` can be deleted by `id` or timestamp window, and bulk time-based erasure is executed via `POST /api/purge`.

---

## 4. Vulnerability Management & Incident Response SLA

### 4.1 SBOM Generation & Build Provenance

- `.github/workflows/sbom.yml` runs on every push to `main`, release tag (`v*.*.*`), weekly schedule (`cron: "0 4 * * 1"`), and manual dispatch.
- It installs the CPU dependency set into a clean virtualenv and generates both **CycloneDX JSON** (`sbom-cyclonedx.json`) and **SPDX JSON** (`sbom-spdx.json`) using `anchore/sbom-action@v0`, retained as workflow artifacts for 90 days.
- On push events, `actions/attest-build-provenance@v2` signs SLSA build provenance attestations for both SBOM artifacts using minimal workflow permissions (`contents: read`, `id-token: write`, `attestations: write`).

### 4.2 Dependency Pinning & Model Artifact Integrity

- **Bounded Dependency Ranges:** Runtime dependencies in `requirements.txt`, `requirements-cpu.txt`, and `requirements-gpu.txt` are constrained to major/minor compatibility bounds (e.g., `flask>=3.0,<4`, `werkzeug>=3.0,<4`, `ultralytics>=8.3,<9`, `gunicorn>=22,<24`). Production deployments should additionally freeze lockfiles or build immutable version-tagged container images (`smart-traffic:<version>`).
- **Cryptographic Model Verification:** `scripts/download_models.py` pins exact **SHA-256 digests and byte sizes** for `yolo11n.pt` and `yolo11m.pt` and refuses installation on any mismatch. Runtime implicit downloads are disabled by default (`models.allow_download: false`).

### 4.3 Secret Scanning & Credential Hygiene

- `.gitignore` excludes `.env`, SQLite databases, logs, uploads, outputs, and model weights; `.env.example` contains placeholder values only.
- Deployment guidance (`docs/DEPLOYMENT.md`) mandates `.env` permissions `0600`, random 64-hex-char `TRAFFIC_SECRET_KEY` and `TRAFFIC_API_KEY`, and secret-manager storage in production.
- Organizations integrating this repository into enterprise CI should enforce GitHub Secret Scanning / Push Protection (or `gitleaks`/`trufflehog`) on pull requests and commits, complemented by `tests/test_security_compliance_pack.py` verifying zero hardcoded secrets in compliance documentation.

### 4.4 Vulnerability Remediation & Incident Response SLAs

| Severity (CVSS v3.1) | Initial Triage & Acknowledgement | Mitigation / Containment Target | Patch Release Target |
| --- | --- | --- | --- |
| **Critical (9.0–10.0)** | <= 4 hours | <= 24 hours | <= 72 hours |
| **High (7.0–8.9)** | <= 1 business day | <= 3 business days | <= 14 days |
| **Medium (4.0–6.9)** | <= 3 business days | <= 14 days | <= 30 days |
| **Low (0.1–3.9)** | <= 5 business days | Next planned maintenance | <= 90 days |

- **Coordinated Security Disclosure:** Report suspected vulnerabilities privately through GitHub Security Advisories for `mendumohanpramodh-debug/smart-traffic-management` (do not file public issues with exploit details). Include affected version/commit, reproduction steps, and impact assessment.
- **Incident Containment Runbook:**
  1. **Isolate:** Restrict ingress at the reverse proxy/firewall while preserving `data/traffic.db` and `logs/traffic.log*` for forensics.
  2. **Revoke Credentials:** Rotate `TRAFFIC_SECRET_KEY` (invalidates all signed cookies), `TRAFFIC_API_KEY`, and affected user passwords (`POST /account/password` or `Database.set_user_active(user, False)` to revoke SQLite sessions immediately).
  3. **Audit & Recover:** Inspect `audit_log` via `GET /api/audit` or offline SQLite backup; roll back to the previous known-good tagged container image (`smart-traffic:<version>`) and verified encrypted backup per `docs/DEPLOYMENT.md`.

---

## 5. Enterprise Procurement FAQ (CAIQ-Aligned)

### Q1: Can `smart-traffic-management` run in a fully air-gapped or disconnected network?
**Yes.** At runtime, the application requires zero outbound internet access:
- All dashboard HTML, CSS, and JavaScript assets are served locally from `dashboard/static/` and `dashboard/templates/` under a strict zero-CDN `Content-Security-Policy`.
- Implicit model downloads are disabled by default (`models.allow_download: false`).
- Pre-verified weights (`yolo11m.pt` / `yolo11n.pt`) and container images are mirrored internally; `python scripts/download_models.py --check` validates the pinned SHA-256 digest and file size offline before startup.

### Q2: How is data encrypted in transit and at rest?
- **In Transit:** The container binds exclusively to `127.0.0.1:5000` (`docker-compose.yml`). TLS 1.2/1.3 is terminated at the front-end reverse proxy (`nginx` or Caddy, sample configuration in `docs/DEPLOYMENT.md`), with `TRAFFIC_COOKIE_SECURE=1` and `TRAFFIC_TRUST_PROXY=1` enabled and HSTS configured at the proxy.
- **At Rest:** Passwords are stored as 600,000-iteration PBKDF2-SHA256 hashes and session IDs as SHA-256 digests inside SQLite. Full-disk or volume-level encryption (LUKS/`dm-crypt`, AWS EBS KMS, GCP CMEK, or Azure Disk Encryption) is recommended at the host/infrastructure layer for the `traffic-data`, `traffic-logs`, `traffic-uploads`, and `traffic-output` volumes as well as encrypted off-host `.backup` archives.

### Q3: How are RBAC and API keys scoped and governed?
- **Interactive Users:** Authenticated via username/password against SQLite (`users`) with three hierarchical roles (`viewer`, `operator`, `admin`). Every request re-validates session liveness, expiry, revocation status, user `active` flag, and current role in SQLite.
- **Machine Clients (`X-API-Key`):** When `TRAFFIC_API_KEY` is configured, `core/security.py:api_auth` validates the `X-API-Key` header in constant time (`hmac.compare_digest`) for telemetry and observability endpoints (`/metrics`, `/api/status`, `/api/stats`, `/api/violations`, `/api/signals`). Machine API keys cannot access admin endpoints (`/api/users`, `/api/audit`, `/api/purge`) or browser-only CSRF-protected mutation routes (`/api/override`, `/upload`, `/account/password`).

### Q4: How can security teams export audit logs and integrate with a SIEM?
- **API Export:** Admins can query structured JSON audit events via `GET /api/audit?limit=100` (clamped between 1 and 100 per call).
- **Database Snapshot Export:** Because SQLite runs in WAL mode, a read-only online backup (`sqlite3 data/traffic.db ".backup ..."` or read-only query of `audit_log`) safely exports complete historical audit records without blocking the live worker.
- **Log Forwarding:** Application and access logs write to rotating files under `logs/` (`core/logging_setup.py`) and container `stdout` (`gunicorn --access-logfile -`), ready for Fluent Bit, Vector, Filebeat, or Splunk/SIEM forwarders.

### Q5: What third-party licensing considerations apply for enterprise procurement?
- The default YOLO11 detector backend (`ultralytics`) is licensed under **AGPL-3.0** (with commercial enterprise licensing available from Ultralytics).
- The detector interface is isolated behind `detection/base_detector.py` so organizations requiring a permissive-only stack (e.g., ONNX Runtime / Apache-2.0 weights) can swap the backend without altering the security, signal-control, or persistence layers.
