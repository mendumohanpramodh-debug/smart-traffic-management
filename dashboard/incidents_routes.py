"""Standalone Flask Blueprint for the unified chronological incident timeline API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from flask import Blueprint, Flask, Response, current_app, jsonify, request

from core.db import Database
from core.security import api_auth

ALLOWED_KINDS = frozenset({"violation", "signal", "emergency", "audit"})
KIND_ORDER = ("violation", "signal", "emergency", "audit")

MIN_HOURS = 1
MAX_HOURS = 720
DEFAULT_HOURS = 24

MIN_LIMIT = 1
MAX_LIMIT = 500
DEFAULT_LIMIT = 100

MAX_LANE_LENGTH = 64

_WARNING_AUDIT_ACTIONS = frozenset(
    {
        "login_failed",
        "purge",
        "signal_override",
        "signal_override_clear",
        "user_create",
        "password_change",
    }
)

incidents_bp = Blueprint("incidents", __name__, url_prefix="/api/v1/incidents")


@incidents_bp.after_request
def _add_no_store_header(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def register_incidents_routes(app: Flask, *, db: Database | None = None) -> None:
    """Register the incidents timeline blueprint on a Flask application."""
    if db is not None:
        app.extensions["incidents_db"] = db
    if incidents_bp.name not in app.blueprints:
        app.register_blueprint(incidents_bp)


def _get_db() -> Database | None:
    db = current_app.extensions.get("incidents_db")
    if db is not None:
        return db
    traffic_ext = current_app.extensions.get("traffic")
    if isinstance(traffic_ext, dict):
        if traffic_ext.get("db") is not None:
            return traffic_ext["db"]
        system = traffic_ext.get("system")
        if system is not None and getattr(system, "db", None) is not None:
            return system.db
    return None


def _parse_int_param(name: str, default: int, min_val: int, max_val: int) -> tuple[int | None, str | None]:
    raw = request.args.get(name)
    if raw is None:
        return default, None
    stripped = raw.strip()
    if not stripped:
        return None, f"invalid '{name}': must be an integer between {min_val} and {max_val}"
    try:
        value = int(stripped)
    except ValueError:
        return None, f"invalid '{name}': must be an integer between {min_val} and {max_val}"
    if value < min_val or value > max_val:
        return None, f"invalid '{name}': must be between {min_val} and {max_val}"
    return value, None


def _parse_kind_param() -> tuple[set[str] | None, str | None]:
    raw_values = request.args.getlist("kind")
    if not raw_values:
        return set(ALLOWED_KINDS), None

    selected: set[str] = set()
    for raw in raw_values:
        parts = raw.split(",")
        for part in parts:
            token = part.strip().lower()
            if not token:
                return None, f"invalid 'kind': must be a comma-separated subset of {sorted(ALLOWED_KINDS)}"
            if token not in ALLOWED_KINDS:
                return None, f"invalid 'kind': unsupported value '{token}'"
            selected.add(token)

    if not selected:
        return None, f"invalid 'kind': must be a comma-separated subset of {sorted(ALLOWED_KINDS)}"
    return selected, None


def _parse_lane_param() -> tuple[str | None, str | None]:
    if "lane" not in request.args:
        return None, None
    raw = request.args.get("lane", "")
    lane = raw.strip()
    if not lane:
        return None, "invalid 'lane': must be a non-empty string"
    if len(lane) > MAX_LANE_LENGTH or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in lane):
        return None, "invalid 'lane': contains invalid characters or exceeds maximum length"
    return lane, None


def _parse_json_field(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _parse_timestamp_sort_key(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _is_emergency_signal(reason: str | None) -> bool:
    return "emergency" in (reason or "").lower()


def _normalize_violation(row: Any) -> dict[str, Any]:
    vtype = row["type"] or "UNKNOWN"
    lane = row["lane_id"]
    vehicle_class = row["vehicle_class"]
    severity = "high" if vtype.upper() == "RED_LIGHT" else "medium"

    summary_parts = [f"{vtype} violation"]
    if vehicle_class:
        summary_parts.append(f"({vehicle_class})")
    if lane:
        summary_parts.append(f"on {lane}")

    return {
        "id": f"violation:{row['id']}",
        "kind": "violation",
        "severity": severity,
        "timestamp": row["ts"],
        "lane": lane,
        "summary": " ".join(summary_parts),
        "details": {
            "source_id": row["id"],
            "type": vtype,
            "camera_id": row["camera_id"],
            "vehicle_class": vehicle_class,
            "confidence": row["confidence"],
            "bbox": _parse_json_field(row["bbox"], None),
            "details": _parse_json_field(row["details"], {}),
            "snapshot": row["snapshot"],
        },
    }


def _normalize_signal_event(row: Any) -> dict[str, Any]:
    reason = row["reason"] or ""
    is_emergency = _is_emergency_signal(reason)
    kind = "emergency" if is_emergency else "signal"
    if is_emergency:
        severity = "critical"
    elif "override" in reason.lower():
        severity = "warning"
    else:
        severity = "info"

    lane = row["lane_id"]
    prev_state = row["previous_state"]
    new_state = row["new_state"]
    transition = f"{prev_state} -> {new_state}" if prev_state else new_state
    prefix = "Emergency signal" if is_emergency else "Signal"
    summary = f"{prefix} {lane}: {transition}"
    if reason:
        summary = f"{summary} ({reason})"

    return {
        "id": f"{kind}:{row['id']}",
        "kind": kind,
        "severity": severity,
        "timestamp": row["ts"],
        "lane": lane,
        "summary": summary,
        "details": {
            "source_id": row["id"],
            "previous_state": prev_state,
            "new_state": new_state,
            "reason": row["reason"],
            "duration": row["duration"],
        },
    }


def _normalize_audit(row: Any) -> dict[str, Any]:
    action = row["action"] or "unknown"
    username = row["username"] or "unknown"
    detail = row["detail"] or ""
    severity = "warning" if action in _WARNING_AUDIT_ACTIONS else "info"

    summary = f"Audit {action} by {username}"
    if detail:
        summary = f"{summary}: {detail}"

    return {
        "id": f"audit:{row['id']}",
        "kind": "audit",
        "severity": severity,
        "timestamp": row["ts"],
        "lane": None,
        "summary": summary,
        "details": {
            "source_id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "action": action,
            "detail": row["detail"],
            "ip": row["ip"],
        },
    }


@incidents_bp.get("/timeline")
@api_auth
def get_incidents_timeline():
    """Return a unified reverse-chronological incident timeline across DB event tables."""
    hours, err = _parse_int_param("hours", DEFAULT_HOURS, MIN_HOURS, MAX_HOURS)
    if err:
        return jsonify({"error": err}), 400

    limit, err = _parse_int_param("limit", DEFAULT_LIMIT, MIN_LIMIT, MAX_LIMIT)
    if err:
        return jsonify({"error": err}), 400

    kinds, err = _parse_kind_param()
    if err:
        return jsonify({"error": err}), 400

    lane, err = _parse_lane_param()
    if err:
        return jsonify({"error": err}), 400

    db = _get_db()
    if db is None:
        return jsonify({"error": "database unavailable"}), 503

    assert hours is not None and limit is not None and kinds is not None
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")

    counts_by_kind: dict[str, int] = {k: 0 for k in KIND_ORDER}
    items: list[dict[str, Any]] = []

    with db._connect() as conn:
        if "violation" in kinds:
            if lane is not None:
                counts_by_kind["violation"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM violations WHERE ts >= ? AND lane_id = ?",
                        (since, lane),
                    ).fetchone()[0]
                )
                v_rows = conn.execute(
                    "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot "
                    "FROM violations WHERE ts >= ? AND lane_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
                    (since, lane, limit),
                ).fetchall()
            else:
                counts_by_kind["violation"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM violations WHERE ts >= ?",
                        (since,),
                    ).fetchone()[0]
                )
                v_rows = conn.execute(
                    "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot "
                    "FROM violations WHERE ts >= ? ORDER BY ts DESC, id DESC LIMIT ?",
                    (since, limit),
                ).fetchall()
            items.extend(_normalize_violation(row) for row in v_rows)

        want_signal = "signal" in kinds
        want_emergency = "emergency" in kinds
        if want_signal or want_emergency:
            base_where = "ts >= ?"
            base_params: list[Any] = [since]
            if lane is not None:
                base_where += " AND lane_id = ?"
                base_params.append(lane)

            count_rows = conn.execute(
                "SELECT CASE WHEN LOWER(COALESCE(reason, '')) LIKE '%emergency%' "
                "THEN 'emergency' ELSE 'signal' END AS kind, COUNT(*) AS n "
                f"FROM signal_events WHERE {base_where} GROUP BY kind",
                base_params,
            ).fetchall()
            for crow in count_rows:
                ckind = crow["kind"]
                if ckind in kinds:
                    counts_by_kind[ckind] = int(crow["n"])

            row_where = base_where
            if want_emergency and not want_signal:
                row_where += " AND LOWER(COALESCE(reason, '')) LIKE '%emergency%'"
            elif want_signal and not want_emergency:
                row_where += " AND LOWER(COALESCE(reason, '')) NOT LIKE '%emergency%'"

            s_rows = conn.execute(
                "SELECT id, ts, lane_id, previous_state, new_state, reason, duration "
                f"FROM signal_events WHERE {row_where} ORDER BY ts DESC, id DESC LIMIT ?",
                [*base_params, limit],
            ).fetchall()
            items.extend(_normalize_signal_event(row) for row in s_rows)

        if "audit" in kinds and lane is None:
            counts_by_kind["audit"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE ts >= ?",
                    (since,),
                ).fetchone()[0]
            )
            a_rows = conn.execute(
                "SELECT id, ts, username, role, action, detail, ip "
                "FROM audit_log WHERE ts >= ? ORDER BY ts DESC, id DESC LIMIT ?",
                (since, limit),
            ).fetchall()
            items.extend(_normalize_audit(row) for row in a_rows)

    items.sort(
        key=lambda item: (
            _parse_timestamp_sort_key(item["timestamp"]),
            item["timestamp"] or "",
            int(item["details"].get("source_id") or 0),
            item["id"],
        ),
        reverse=True,
    )
    items = items[:limit]
    total = sum(counts_by_kind.values())

    return jsonify(
        {
            "window_hours": hours,
            "limit": limit,
            "filters": {
                "kinds": sorted(kinds),
                "lane": lane,
            },
            "total": total,
            "counts_by_kind": counts_by_kind,
            "items": items,
        }
    )
