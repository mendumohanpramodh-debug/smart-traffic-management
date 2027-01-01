"""Authenticated CSV and JSON telemetry export routes for enterprise reporting."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Any

from flask import Blueprint, Response, current_app, jsonify, request

from core.security import api_auth

export_bp = Blueprint("export", __name__)

DATASETS: dict[str, tuple[str, tuple[str, ...]]] = {
    "violations": (
        "violations",
        (
            "id",
            "ts",
            "camera_id",
            "lane_id",
            "type",
            "vehicle_class",
            "confidence",
            "bbox",
            "details",
            "snapshot",
        ),
    ),
    "signals": (
        "signal_events",
        (
            "id",
            "ts",
            "lane_id",
            "previous_state",
            "new_state",
            "reason",
            "duration",
        ),
    ),
    "metrics": (
        "lane_metrics",
        (
            "id",
            "ts",
            "lane_id",
            "vehicle_count",
            "density_level",
        ),
    ),
}

ALLOWED_FORMATS = frozenset({"csv", "json"})
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

MIN_HOURS = 1
MAX_HOURS = 720
DEFAULT_HOURS = 24

MIN_LIMIT = 1
MAX_LIMIT = 10000
DEFAULT_LIMIT = 1000


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection by prefixing risky leading chars."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in FORMULA_PREFIXES:
        return "'" + text
    return text


def _parse_int_param(name: str, default: int, min_value: int, max_value: int) -> tuple[int | None, str | None]:
    raw = request.args.get(name)
    if raw is None or raw.strip() == "":
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, f"{name} must be an integer"
    if value < min_value or value > max_value:
        return None, f"{name} must be between {min_value} and {max_value}"
    return value, None


def _query_dataset(dataset: str, hours: int, limit: int) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    table, columns = DATASETS[dataset]
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    col_sql = ", ".join(columns)
    db = current_app.extensions["traffic"]["system"].db
    with db._connect() as conn:
        rows = conn.execute(
            f"SELECT {col_sql} FROM {table} WHERE ts >= ? ORDER BY id DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    return columns, [dict(r) for r in rows]


@export_bp.route("/api/export/<dataset>", methods=["GET"])
@api_auth
def export_dataset(dataset: str):
    if dataset not in DATASETS:
        return jsonify({"error": f"invalid dataset {dataset!r}", "datasets": sorted(DATASETS)}), 400

    fmt = (request.args.get("format") or "csv").strip().lower()
    if fmt not in ALLOWED_FORMATS:
        return jsonify({"error": f"invalid format {fmt!r}; expected 'csv' or 'json'"}), 400

    hours, err = _parse_int_param("hours", DEFAULT_HOURS, MIN_HOURS, MAX_HOURS)
    if err is not None:
        return jsonify({"error": err}), 400

    limit, err = _parse_int_param("limit", DEFAULT_LIMIT, MIN_LIMIT, MAX_LIMIT)
    if err is not None:
        return jsonify({"error": err}), 400

    columns, rows = _query_dataset(dataset, hours, limit)
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")
    filename = f"smart-traffic-{dataset}-{timestamp}.{fmt}"

    if fmt == "json":
        response = jsonify(
            {
                "dataset": dataset,
                "hours": hours,
                "limit": limit,
                "count": len(rows),
                "exported_at": now.isoformat(timespec="seconds"),
                "rows": rows,
            }
        )
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([sanitize_csv_cell(row.get(col)) for col in columns])

    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
