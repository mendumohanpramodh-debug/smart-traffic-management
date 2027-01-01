"""Operational metadata and runtime diagnostics blueprint."""

from __future__ import annotations

import os
import platform
import time

from flask import Blueprint, current_app, jsonify

from core.config import redact_source
from core.security import api_auth

APP_NAME = "Smart Traffic Management"

ops_bp = Blueprint("ops", __name__)


def _app_version() -> str:
    configured = current_app.config.get("VERSION")
    if configured:
        return str(configured)
    from dashboard.app import VERSION

    return VERSION


def _uptime_seconds(traffic_ext: dict) -> float:
    started_at = traffic_ext.get("started_at")
    if started_at is None:
        return 0.0
    return round(max(0.0, time.time() - float(started_at)), 1)


def _check_database(db) -> dict[str, bool]:
    reachable = bool(db.ping())
    integrity_ok = False
    if reachable:
        try:
            with db._connect() as conn:
                row = conn.execute("PRAGMA integrity_check(1)").fetchone()
                integrity_ok = bool(row and str(row[0]).lower() == "ok")
        except Exception:
            integrity_ok = False
    return {
        "reachable": reachable,
        "integrity_ok": integrity_ok,
    }


@ops_bp.route("/api/version", methods=["GET"])
def api_version():
    """Return lightweight operational version and runtime metadata."""
    traffic_ext = current_app.extensions["traffic"]
    worker_enabled = bool(traffic_ext.get("worker_enabled", False))
    git_sha = os.environ.get("APP_GIT_SHA", "").strip() or None

    return jsonify(
        {
            "app": APP_NAME,
            "version": _app_version(),
            "python_version": platform.python_version(),
            "uptime_seconds": _uptime_seconds(traffic_ext),
            "worker_mode": "enabled" if worker_enabled else "disabled",
            "git_sha": git_sha,
        }
    )


@ops_bp.route("/api/system/status", methods=["GET"])
@api_auth
def api_system_status():
    """Return authenticated structured runtime diagnostics."""
    traffic_ext = current_app.extensions["traffic"]
    system = traffic_ext["system"]
    worker = traffic_ext["worker"]
    config = traffic_ext["config"]
    worker_enabled = bool(traffic_ext.get("worker_enabled", False))
    worker_running = bool(worker.running)

    db_status = _check_database(system.db)

    lanes = getattr(system.signal_controller, "lanes", None)
    if lanes is None:
        lanes = list(config.get("lanes", {}).keys())

    camera_source = redact_source(config.get("camera_source"))

    return jsonify(
        {
            "status": "ok" if (db_status["reachable"] and db_status["integrity_ok"]) else "degraded",
            "uptime_seconds": _uptime_seconds(traffic_ext),
            "database": db_status,
            "worker": {
                "state": "running" if worker_running else "stopped",
                "running": worker_running,
                "mode": "enabled" if worker_enabled else "disabled",
            },
            "active_lanes_count": len(lanes),
            "camera_source": camera_source,
        }
    )
