# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Governance & contributor documentation**: Added `SECURITY.md`, `CONTRIBUTING.md`, and `CHANGELOG.md`.
- **Accessibility**: Added a shared Jinja alert macro (`dashboard/templates/_alerts.html`) and a centralized live-region announcer for dynamic dashboard and upload status updates (`#21`).
- **Accessibility**: Added ARIA `progressbar` and `meter` attributes for upload/density indicators and hid decorative glyphs from assistive technology (`#14`).
- **Performance**: Added compact API polling modes and in-place dashboard DOM updates to reduce polling payload size and avoid full DOM rebuilds (`#27`).

### Changed
- **Performance**: Cached prepared Shapely polygons for lane assignment and violation checks (`#2`).
- **Performance**: Batched lane overlay rendering into a single blend pass and cached polygon arrays in `draw_detections` (`#15`).
- **Performance**: Vectorized pairwise IoU matching in `SimpleTracker` using NumPy (`#20`).
- **Performance**: Narrowed lock scope with atomic snapshot swaps in `SmartTrafficManagementSystem` and `SmartSignalController` to reduce contention between the inference worker and HTTP threads (`#11`).
- **Performance**: Switched `/stream` MJPEG delivery to event-driven push via `threading.Condition` and added a configurable cap on concurrent MJPEG streams (`#24`).
- **Accessibility**: Lightened the global `--line` CSS border token for improved visual contrast and added `:focus-visible` outlines for keyboard navigation (`#4`).

### Fixed
- **Accessibility**: Fixed 320px viewport dashboard reflow by adding `min-width: 0` to `.panel` grid items (`#10`).

### Security
- **Session revocation**: Tracked active sessions in SQLite (`sessions` table) with server-side session validation and revocation on logout and password change (`#5`).
- **Credential redaction**: Redacted embedded credentials from `camera_source` URLs before logging or displaying them in status responses (`#28`).

## [0.1.0] - 2026-12-04

### Added
- **Detection & tracking**: YOLO11 vehicle detection (`yolo11m` default, `yolo11n` CPU fallback) with COCO vehicle classes, SHA-256 verified weight downloads (`scripts/download_models.py`), and IoU-based vehicle tracking (`SimpleTracker`).
- **Lane analytics**: Normalized approach polygons with ground-point assignment, live per-lane vehicle counts, five density levels, and calibration preview tooling (`scripts/preview_lanes.py`).
- **Adaptive signal control**: Full phase state machine (`GREEN → YELLOW → ALL_RED → GREEN`) with min/max green bounds, demand-based lane selection, busy-lane extension, and bounded operator/emergency priority overrides.
- **Violation detection**: Geometric red-light stop-line crossing and footpath encroachment detection with cooldowns, per-track de-duplication, and JPEG evidence snapshots.
- **Persistence & auditing**: SQLite (WAL mode) storage for violations, signal transitions, lane metrics, upload jobs, users, and an append-only audit trail with configurable retention and manual purge.
- **Operator dashboard & video analysis**: Local-only Flask web dashboard (no external CDN dependencies) with live MJPEG stream, KPIs, signal cards, density meters, violation log, admin audit view, and background offline video upload/annotation jobs.
- **Security controls**: PBKDF2-SHA256 password hashing, session authentication, role-based access control (`viewer`, `operator`, `admin`), CSRF protection on mutations, login/upload rate limiting, optional machine API key (`X-API-Key`), security headers, upload validation, and path-traversal protection.
- **Operations & CI**: `/healthz`, `/readyz`, and Prometheus-style `/metrics` endpoints, structured rotating logs, hardened Dockerfile and Docker Compose setup, deployment and API documentation (`docs/DEPLOYMENT.md`, `docs/API.md`), pytest test suite, and GitHub Actions CI for Python 3.11/3.12 and Docker smoke testing.

[Unreleased]: https://github.com/mendumohanpramodh-debug/smart-traffic-management/compare/a07aff9...HEAD
[0.1.0]: https://github.com/mendumohanpramodh-debug/smart-traffic-management/commit/a07aff9
