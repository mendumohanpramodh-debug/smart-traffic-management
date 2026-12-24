"""Paginated and filterable v1 query endpoints for violations and signal events."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from flask import Blueprint, current_app, jsonify, request

from core.security import api_auth

query_bp = Blueprint("query", __name__)

DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 200
MIN_HOURS = 1
MAX_HOURS = 720


def _parse_int_param(
    name: str,
    *,
    default: int | None,
    min_value: int | None = None,
    max_value: int | None = None,
) -> tuple[int | None, str | None]:
    raw = request.args.get(name)
    if raw is None or raw.strip() == "":
        return default, None
    try:
        value = int(raw.strip())
    except ValueError:
        return None, f"{name} must be an integer"
    if min_value is not None and value < min_value:
        if max_value is not None:
            return None, f"{name} must be between {min_value} and {max_value}"
        return None, f"{name} must be >= {min_value}"
    if max_value is not None and value > max_value:
        if min_value is not None:
            return None, f"{name} must be between {min_value} and {max_value}"
        return None, f"{name} must be <= {max_value}"
    return value, None


def _parse_common_params() -> tuple[dict[str, Any] | None, str | None]:
    limit, err = _parse_int_param("limit", default=DEFAULT_LIMIT, min_value=MIN_LIMIT, max_value=MAX_LIMIT)
    if err:
        return None, err
    offset, err = _parse_int_param("offset", default=0, min_value=0)
    if err:
        return None, err
    hours, err = _parse_int_param("hours", default=None, min_value=MIN_HOURS, max_value=MAX_HOURS)
    if err:
        return None, err
    lane = (request.args.get("lane") or "").strip() or None
    return {"limit": limit, "offset": offset, "hours": hours, "lane": lane}, None


def _hours_cutoff(hours: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _get_db():
    return current_app.extensions["traffic"]["system"].db


@query_bp.route("/api/v1/violations", methods=["GET"])
@api_auth
def query_violations():
    common, err = _parse_common_params()
    if err:
        return jsonify({"error": err}), 400

    limit: int = common["limit"]
    offset: int = common["offset"]
    hours: int | None = common["hours"]
    lane: str | None = common["lane"]
    violation_type = (request.args.get("type") or "").strip() or None

    clauses: list[str] = []
    params: list[Any] = []
    if lane is not None:
        clauses.append("lane_id = ?")
        params.append(lane)
    if violation_type is not None:
        clauses.append("type = ?")
        params.append(violation_type)
    if hours is not None:
        clauses.append("ts >= ?")
        params.append(_hours_cutoff(hours))

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""

    db = _get_db()
    with db._connect() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM violations{where_sql}", params).fetchone()[0])
        rows = conn.execute(
            "SELECT id, ts, camera_id, lane_id, type, vehicle_class, confidence, snapshot "
            f"FROM violations{where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

    items = [dict(row) for row in rows]
    return jsonify(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@query_bp.route("/api/v1/signal-events", methods=["GET"])
@api_auth
def query_signal_events():
    common, err = _parse_common_params()
    if err:
        return jsonify({"error": err}), 400

    limit: int = common["limit"]
    offset: int = common["offset"]
    hours: int | None = common["hours"]
    lane: str | None = common["lane"]
    reason = (request.args.get("reason") or "").strip() or None

    clauses: list[str] = []
    params: list[Any] = []
    if lane is not None:
        clauses.append("lane_id = ?")
        params.append(lane)
    if reason is not None:
        clauses.append("reason = ?")
        params.append(reason)
    if hours is not None:
        clauses.append("ts >= ?")
        params.append(_hours_cutoff(hours))

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""

    db = _get_db()
    with db._connect() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM signal_events{where_sql}", params).fetchone()[0])
        rows = conn.execute(
            "SELECT id, ts, lane_id, previous_state, new_state, reason, duration "
            f"FROM signal_events{where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

    items = [dict(row) for row in rows]
    return jsonify(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )
