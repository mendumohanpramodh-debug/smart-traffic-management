"""Operations routes (/healthz, /readyz, /metrics, /api/purge)."""

from __future__ import annotations

import time

from flask import Response, current_app, jsonify, request

from core.config import project_path
from core.security import api_auth, client_ip, current_user, login_required, require_csrf
from dashboard import VERSION
from dashboard.routes._blueprint import UnprefixedBlueprint
from dashboard.routes.uploads import _cleanup_output_dir, _cleanup_stale_files

bp = UnprefixedBlueprint("ops", __name__)


@bp.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "version": VERSION})


@bp.route("/readyz")
def readyz():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    worker = ext["worker"]
    worker_enabled = ext["worker_enabled"]

    detector_ok = system.density_detector.available
    worker_ok = worker.running or not worker_enabled
    db_ok = system.db.ping()
    ready = detector_ok and worker_ok and db_ok
    return (
        jsonify(
            {
                "status": "ready" if ready else "not_ready",
                "detector": detector_ok,
                "worker": worker_ok,
                "database": db_ok,
            }
        ),
        200 if ready else 503,
    )


@bp.route("/metrics")
@api_auth
def metrics():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    worker = ext["worker"]
    started_at = ext["started_at"]

    stats = system.stats()
    worker_status = worker.status()
    summary = system.db.summary()
    lines = [
        "# HELP traffic_vehicles_current Vehicles in the current frame",
        "# TYPE traffic_vehicles_current gauge",
        f"traffic_vehicles_current {stats.get('current_vehicles', 0)}",
        "# HELP traffic_vehicles_unique Unique tracked vehicles since start",
        "# TYPE traffic_vehicles_unique counter",
        f"traffic_vehicles_unique {stats.get('unique_vehicles', 0)}",
        "# HELP traffic_violations_total Violations since start",
        "# TYPE traffic_violations_total counter",
        f"traffic_violations_total {stats.get('total_violations', 0)}",
        "# HELP traffic_signal_changes_total Signal phase changes since start",
        "# TYPE traffic_signal_changes_total counter",
        f"traffic_signal_changes_total {stats.get('signal_changes', 0)}",
        "# HELP traffic_fps Processing throughput",
        "# TYPE traffic_fps gauge",
        f"traffic_fps {stats.get('fps', 0)}",
        "# HELP traffic_worker_up Live worker state",
        "# TYPE traffic_worker_up gauge",
        f"traffic_worker_up {1 if worker_status.get('running') else 0}",
        "# HELP traffic_violations_24h Violations recorded in the last 24h",
        "# TYPE traffic_violations_24h gauge",
        f"traffic_violations_24h {summary.get('violations', 0)}",
        "# HELP traffic_uptime_seconds Dashboard uptime",
        "# TYPE traffic_uptime_seconds gauge",
        f"traffic_uptime_seconds {round(time.time() - started_at, 1)}",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain; version=0.0.4")


@bp.route("/api/purge", methods=["POST"])
@login_required("admin")
@require_csrf
def api_purge():
    ext = current_app.extensions["traffic"]
    config = ext["config"]
    system = ext["system"]
    payload = request.get_json(silent=True) or request.form
    try:
        days = int(payload.get("days", 90))
    except (TypeError, ValueError):
        return jsonify({"error": "days must be an integer"}), 400
    days = max(1, min(days, 3650))
    removed = system.db.purge_older_than(days)
    uploads_cfg = config.get("uploads", {})
    output_dir = project_path(uploads_cfg.get("output_dir", "output"))
    uploads_dir = project_path(uploads_cfg.get("dir", "uploads"))
    removed_files = _cleanup_output_dir(output_dir, uploads_cfg, max_age_seconds=days * 86400)
    removed_files += _cleanup_stale_files(uploads_dir, days * 86400)
    system.db.audit(
        current_user()["username"],
        current_user()["role"],
        "purge",
        f"{days}d removed={removed} files={removed_files}",
        client_ip(),
    )
    return jsonify({"status": "ok", "days": days, "removed": removed, "removed_files": removed_files})
