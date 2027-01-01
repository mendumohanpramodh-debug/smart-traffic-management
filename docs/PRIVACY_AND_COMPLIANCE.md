# Privacy and GDPR Compliance Guide

This guide documents the data inventory, privacy controls, retention schedules,
GDPR data-subject procedures (Articles 15, 17, and 20), encryption controls, and
Data Protection Impact Assessment (DPIA) checklist for deploying
**Smart Traffic Management** in municipal and enterprise environments.

## 1. Data Inventory

All relational records are stored in SQLite (`data/traffic.db` by default,
schema defined in `core/db.py`). Media artifacts and operational logs reside on
the local filesystem.

### 1.1 SQLite Tables (`data/traffic.db`)

| Table | Key Columns | Personal Data / PII | Purpose |
| --- | --- | --- | --- |
| `users` | `id`, `username`, `password_hash`, `role`, `active`, `created_at` | **Yes** (`username`, PBKDF2-SHA256 `password_hash`) | Operator RBAC (`viewer`, `operator`, `admin`) |
| `sessions` | `session_id` (SHA-256 hash), `username`, `created_at`, `expires_at`, `revoked_at` | **Yes** (`username`, hashed session token) | Authenticated web session lifecycle |
| `audit_log` | `id`, `ts`, `username`, `role`, `action`, `detail`, `ip` | **Yes** (`username`, client `ip`) | Evidentiary log of logins, signal overrides, user changes, uploads, and purges |
| `uploads` | `id`, `ts`, `filename`, `original_name`, `frames`, `detections`, `violations`, `output_path`, `username` | **Limited** (`username`, `original_name`) | Operator-submitted offline video analysis jobs |
| `violations` | `id`, `ts`, `camera_id`, `lane_id`, `type`, `vehicle_class`, `confidence`, `bbox`, `details`, `snapshot` | **Indirect** (linked `snapshot` image may depict vehicles/bystanders) | Automated red-light and footpath violation events |
| `signal_events` | `id`, `ts`, `lane_id`, `previous_state`, `new_state`, `reason`, `duration` | **No** | Traffic signal phase transition telemetry |
| `lane_metrics` | `id`, `ts`, `lane_id`, `vehicle_count`, `density_level` | **No** | Aggregate per-lane vehicle counts and density levels |

### 1.2 Filesystem Artifacts & Session Tokens

- **Violation snapshots (`data/violations/`):** Still JPEG frames captured when
  a violation triggers. May incidentally contain license plates, vehicle
  occupants, or pedestrians.
- **Uploaded clips and annotated outputs (`uploads/`, `output/`):** Operator
  video uploads and processed MP4 outputs.
- **Session tokens:** Raw session IDs are issued only inside signed `HttpOnly`
  Flask cookies (with `Secure` enabled via `TRAFFIC_COOKIE_SECURE=1`). Only the
  SHA-256 digest (`_hash_session_id`) is persisted in `sessions.session_id`.
- **Application logs (`logs/traffic.log*`):** Structured operational logs.
  Camera URL credentials, `TRAFFIC_SECRET_KEY`, and `TRAFFIC_API_KEY` are
  masked via `core/config.py:redact()`.

## 2. Lawful Basis & Data Minimization

### 2.1 Lawful Basis (GDPR Article 6)

- **Public Task — Article 6(1)(e):** Municipal traffic flow optimization,
  adaptive signal timing, and road-safety violation monitoring performed under
  statutory traffic-management authority.
- **Contract / Legitimate Interests — Article 6(1)(b) & 6(1)(f):** Operator
  authentication, role-based access control, and security audit logging for
  authorized municipal personnel.

### 2.2 Data Minimization Controls

- **No PII in traffic telemetry:** `lane_metrics` and `signal_events` store
  only aggregate counts, lane identifiers, and phase timings—never vehicle
  identifiers, faces, or operator identities.
- **No automatic ANPR or biometric recognition:** The default YOLO detector
  classifies generic vehicle types (`bicycle`, `car`, `motorcycle`, `bus`,
  `truck`) without license-plate OCR or facial recognition.
- **Optional license-plate & face redaction:** For deployments that retain
  violation snapshots (`data/violations/`) or export annotated clips
  (`output/`), enable an upstream or post-processing blur pass over license
  plates and pedestrian faces before sharing evidence externally or retaining
  frames beyond the initial human-review window.
- **Privacy masking at camera source:** Configure camera-level privacy zones to
  black out private residential windows, yards, and non-roadway areas before
  frames enter the pipeline.

## 3. Retention Schedules

Configure retention in `config/system_config.json` (`retention.days`,
`uploads.output_retention_hours`, `security.session_hours`) and enforce via
scheduled `Database.purge_older_than()` / `POST /api/purge` jobs.

| Data Category | Default Config / Mechanism | Recommended Retention | Purge Behavior |
| --- | --- | --- | --- |
| Live video stream | In-memory frame buffer only | **0 seconds** (not persisted) | Discarded immediately after inference |
| Active & expired sessions | `security.session_hours: 8` | 8 hours active; purge expired daily | `Database.purge_expired_sessions()` |
| Uploaded videos & annotated outputs | `uploads.output_retention_hours: 24` | 24 hours (max 7 days for review) | Automatic retention pruning |
| Violation snapshots (`data/violations/`) | Operational policy / case export | 14–30 days unless escalated to a legal case | Case archive or scheduled filesystem purge |
| Relational telemetry (`violations`, `signal_events`, `lane_metrics`, `uploads`) | `retention.days: 90` | 30–90 days (per municipal records policy) | `Database.purge_older_than(days)` / `POST /api/purge` |
| Operator audit logs (`audit_log`) | `retention.days: 90` (ship off-host to SIEM) | 90 days local; 1–3 years in immutable SIEM | Local purge after off-host archival |
| Operator accounts (`users`) | Active employment lifecycle | Duration of authorization | Disable immediately via RBAC; erase upon Article 17 request |

> Set `retention.purge_on_start: true` only after the municipal records-retention
> schedule has been formally approved.

## 4. GDPR Article 15 (Right of Access & Portability) Procedure

Data subjects (operators or administrators) may request a copy of all personal
data held about them in a structured, machine-readable format (Articles 15 & 20).

1. **Verify identity & log request:** Confirm the requester's identity through
   the organization's Data Protection Officer (DPO) workflow. Statutory SLA is
   **30 calendar days**.
2. **Generate portability bundle:** Run the standalone export helper against
   `data/traffic.db`:

   ```bash
   python3 -m core.gdpr_export export \
     --db data/traffic.db \
     --username <username> \
     --output /tmp/gdpr-export-<username>.json
   ```

   Or programmatically:

   ```python
   from core.gdpr_export import export_user_data

   bundle = export_user_data("data/traffic.db", "alice")
   ```

3. **Verify redaction guarantees:** The bundle includes profile metadata (`id`,
   `username`, `role`, `active`, `created_at`), session summary counts and
   timestamps (`created_at`, `expires_at`, `revoked_at`, `status`), and
   user-attributed `audit_log` and `uploads` records. It **strictly excludes**
   `password_hash` and all raw or hashed `session_id` tokens.
4. **Deliver securely:** Transmit the JSON bundle over an encrypted channel to
   the verified requester and delete the temporary export file afterward.

## 5. GDPR Article 17 (Right to Erasure) Procedure

When a valid erasure request is approved (and no overriding legal hold applies
to the operator account):

1. **Preview impact with dry-run (zero DB mutation):**

   ```bash
   python3 -m core.gdpr_export erase \
     --db data/traffic.db \
     --username <username> \
     --dry-run
   ```

2. **Execute transactional erasure:**

   ```bash
   python3 -m core.gdpr_export erase \
     --db data/traffic.db \
     --username <username> \
     --anonymize-as deleted-user \
     --output /tmp/gdpr-erasure-receipt-<username>.json
   ```

   Or programmatically:

   ```python
   from core.gdpr_export import erase_user_data

   receipt = erase_user_data(
       "data/traffic.db",
       "alice",
       anonymize_audit_as="deleted-user",
       dry_run=False,
   )
   ```

3. **What the transaction performs:**
   - Revokes and deletes all rows in `sessions` for the user.
   - Anonymizes `audit_log` rows (`username` replaced with `anonymize_audit_as`,
     `ip` cleared) while preserving timestamps, actions, and signal-override
     details required for road-safety accountability.
   - Anonymizes `uploads.username` while keeping aggregate upload metrics.
   - Deletes the user row from `users`.
   - Leaves non-PII traffic safety tables (`violations`, `signal_events`,
     `lane_metrics`) completely intact.
4. **Backups & off-host logs:** Encrypted database backups age out per the
   30-day backup rotation schedule. Record the erasure receipt in the DPO
   register so that if a historical backup is ever restored, the erasure is
   re-applied before returning the system to service.

## 6. Encryption at Rest and in Transit

### 6.1 In Transit

- Terminate **TLS 1.2 / TLS 1.3** at the reverse proxy (nginx) and redirect all
  HTTP traffic to HTTPS with HSTS enabled (`docs/DEPLOYMENT.md`).
- Set `TRAFFIC_COOKIE_SECURE=1` and `TRAFFIC_TRUST_PROXY=1` behind TLS.
- Restrict application port `5000` and `/metrics` to loopback or an isolated
  management network.
- Isolate RTSP camera feeds on a dedicated traffic VLAN or wrap them in
  RTSP-over-TLS / IPsec VPN tunnels.

### 6.2 At Rest

- Store `data/traffic.db`, `data/violations/`, `uploads/`, `output/`, and
  `logs/` on an encrypted volume (Linux LUKS / `dm-crypt` or cloud KMS-backed
  encrypted storage).
- Encrypt all nightly SQLite logical backups (`sqlite3 .backup` + `gzip`) with
  GPG or KMS before transferring off-host.
- Keep `.env` at mode `0600` (or inject `TRAFFIC_SECRET_KEY`,
  `TRAFFIC_API_KEY`, and `TRAFFIC_ADMIN_PASSWORD` from a secrets manager).
- Operator passwords are stored only as salted `pbkdf2:sha256:600000` hashes
  (`core/security.py`), and session IDs are stored only as SHA-256 digests.

## 7. DPIA Checklist for Municipal Traffic Deployments

Complete this GDPR Article 35 Data Protection Impact Assessment checklist prior
to production go-live:

- [ ] **Necessity & proportionality:** Document why camera-based traffic
      monitoring is necessary at each intersection and confirm non-intrusive
      alternatives (e.g., inductive loops) were evaluated.
- [ ] **Public transparency & signage:** Install visible roadway signage
      notifying road users of camera operation, controller contact details,
      purpose, and privacy notice URL.
- [ ] **Field-of-view privacy masking:** Verify camera framing and static
      privacy masks exclude private dwellings, windows, and non-public areas.
- [ ] **Plate & face redaction policy:** Define whether violation snapshots
      require automated plate/face blurring before export and verify retention
      cutoffs.
- [ ] **Human-in-the-loop review:** Confirm automated violation flags are
      reviewed by a qualified human before any enforcement notice is issued
      (GDPR Article 22).
- [ ] **Access control & least privilege:** Replace the bootstrap admin
      account, issue unique named accounts (`viewer` / `operator` / `admin`),
      and schedule quarterly access reviews.
- [ ] **Retention & purge automation:** Align `retention.days` and snapshot
      cleanup with municipal records schedules and test `POST /api/purge`.
- [ ] **DSAR & erasure readiness:** Verify DPO staff can execute
      `core.gdpr_export.export_user_data` and `erase_user_data` and handle
      backup-restore re-erasure.
- [ ] **Encryption & incident response:** Confirm TLS 1.2+, disk encryption,
      encrypted backups, SIEM log forwarding, and a 72-hour breach notification
      runbook (GDPR Article 33).
- [ ] **DPO sign-off:** Record formal Data Protection Officer approval and
      schedule an annual DPIA review (or earlier upon camera/model changes).
