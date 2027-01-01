"""Traffic telemetry and signal control routes."""

from __future__ import annotations

from flask import current_app, jsonify, request

from core.security import (
    api_auth,
    client_ip,
    current_user,
    login_required,
    require_csrf,
)
from dashboard import VERSION
from dashboard.routes._blueprint import UnprefixedBlueprint

bp = UnprefixedBlueprint("signals", __name__)


def _is_compact() -> bool:
    return request.args.get("compact", "").strip().lower() in ("1", "true", "yes")


@bp.route("/api/status")
@api_auth
def api_status():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    worker = ext["worker"]
    return jsonify(
        {
            "status": "running" if worker.running else "idle",
            "version": VERSION,
            "worker": worker.status(),
            "detector": system.density_detector.model_info(),
            "signals": system.signal_controller.get_signal_status(),
            "stats": system.stats(),
        }
    )


@bp.route("/api/stats")
@api_auth
def api_stats():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    worker = ext["worker"]

    results = system.snapshot()
    density = results.get("density", {})
    stats = system.stats()
    signals = results.get("signals", system.signal_controller.get_signal_status())
    db_info = (
        {"window_hours": 24, "violations": system.db.violation_count(24)}
        if _is_compact()
        else system.db.summary()
    )
    return jsonify(
        {
            "vehicles_current_frame": density.get("total_vehicles", 0),
            "vehicles_total": stats.get("unique_vehicles", 0),
            "vehicles_detected_total": stats.get("total_vehicles_detected", 0),
            "lane_counts": density.get("lane_counts", {}),
            "density_levels": density.get("density_levels", {}),
            "signal": signals.get("signals", {}),
            "phase": signals.get("phase"),
            "green_lane": signals.get("green_lane"),
            "emergency": signals.get("emergency", False),
            "fps": stats.get("fps", 0),
            "violations": stats.get("total_violations", 0),
            "signal_changes": stats.get("signal_changes", 0),
            "detector": system.density_detector.model_info(),
            "worker": worker.status(),
            "db": db_info,
            "updated_at": results.get("timestamp"),
        }
    )


@bp.route("/api/signals")
@api_auth
def api_signals():
    system = current_app.extensions["traffic"]["system"]
    return jsonify(
        {
            "signals": system.signal_controller.get_signal_status(),
            "recent": system.db.recent_signals(25),
        }
    )


@bp.route("/api/override", methods=["POST"])
@login_required("operator")
@require_csrf
def api_override():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]
    payload = request.get_json(silent=True) or request.form
    lane = payload.get("lane")
    try:
        duration = float(payload.get("duration", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "duration must be a number"}), 400
    if lane not in system.signal_controller.lanes:
        return jsonify({"error": f"unknown lane {lane!r}", "lanes": system.signal_controller.lanes}), 400
    duration = max(5.0, min(duration, 300.0))
    user = current_user()
    reason = str(payload.get("reason") or "").strip()
    system.signal_controller.force_green(lane, duration, reason=f"operator override ({user['username']})")
    system.db.audit(
        user["username"],
        user["role"],
        "signal_override",
        f"{lane}:{duration:.0f}s {reason}".strip(),
        client_ip(),
    )
    alerts.emit(
        "manual_override",
        {
            "action": "force_green",
            "lane_id": lane,
            "duration": duration,
            "operator": user["username"],
            "reason": reason,
        },
    )
    return jsonify({"status": "ok", "lane": lane, "duration": duration, "signals": system.signal_controller.get_signal_status()})


@bp.route("/api/override/clear", methods=["POST"])
@login_required("operator")
@require_csrf
def api_override_clear():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]
    user = current_user()
    system.signal_controller.clear_emergency()
    system.db.audit(user["username"], user["role"], "signal_override_clear", "", client_ip())
    alerts.emit(
        "manual_override",
        {
            "action": "clear",
            "operator": user["username"],
        },
        dedup_key="manual_override:clear",
    )
    return jsonify({"status": "ok", "signals": system.signal_controller.get_signal_status()})
