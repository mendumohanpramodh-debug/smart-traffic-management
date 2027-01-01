"""Violation query, review, snapshot, and export routes."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path

from flask import Response, abort, current_app, g, jsonify, request, send_file

from core.config import project_path
from core.db import VALID_VIOLATION_STATUSES, utc_now
from core.security import (
    api_auth,
    client_ip,
    current_user,
    login_required,
    require_csrf,
)
from dashboard.routes._blueprint import UnprefixedBlueprint

bp = UnprefixedBlueprint("violations", __name__)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_VIOLATION_FILTER_KEYS = ("type", "lane", "status", "from", "to", "min_confidence", "limit", "offset")


def _is_compact() -> bool:
    return request.args.get("compact", "").strip().lower() in ("1", "true", "yes")


def _neutralize_csv_cell(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text[0] in _CSV_FORMULA_PREFIXES or text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _parse_iso_bound(raw: str, *, end_of_day: bool = False) -> str:
    cleaned = raw.strip()
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        dt = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=UTC)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.isoformat(timespec="seconds")
    dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.isoformat(timespec="seconds")


def _parse_violation_filters(args, *, include_pagination: bool = True) -> tuple[dict, str | None]:
    violation_type = (args.get("type") or "").strip() or None
    lane_id = (args.get("lane") or "").strip() or None
    status = (args.get("status") or "").strip().lower() or None
    if status is not None and status not in VALID_VIOLATION_STATUSES:
        return {}, f"invalid status {status!r}; expected one of {', '.join(VALID_VIOLATION_STATUSES)}"

    date_from = None
    raw_from = (args.get("from") or "").strip()
    if raw_from:
        try:
            date_from = _parse_iso_bound(raw_from, end_of_day=False)
        except ValueError:
            return {}, "invalid 'from' date/time parameter"

    date_to = None
    raw_to = (args.get("to") or "").strip()
    if raw_to:
        try:
            date_to = _parse_iso_bound(raw_to, end_of_day=True)
        except ValueError:
            return {}, "invalid 'to' date/time parameter"

    min_confidence = None
    raw_conf = (args.get("min_confidence") or "").strip()
    if raw_conf:
        try:
            min_confidence = float(raw_conf)
        except ValueError:
            return {}, "min_confidence must be a number"
        if not (0.0 <= min_confidence <= 1.0):
            return {}, "min_confidence must be between 0 and 1"

    parsed: dict = {
        "violation_type": violation_type,
        "lane_id": lane_id,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "min_confidence": min_confidence,
    }

    if include_pagination:
        raw_limit = (args.get("limit") or "").strip()
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                return {}, "limit must be an integer"
            limit = max(1, min(limit, 200))
        else:
            limit = 25

        raw_offset = (args.get("offset") or "").strip()
        if raw_offset:
            try:
                offset = int(raw_offset)
            except ValueError:
                return {}, "offset must be an integer"
            offset = max(0, offset)
        else:
            offset = 0

        parsed["limit"] = limit
        parsed["offset"] = offset

    return parsed, None


def _decorate_violation(row: dict) -> dict:
    item = dict(row)
    item["snapshot_url"] = f"/api/violations/{item['id']}/snapshot" if item.get("snapshot") else None
    return item


def _resolve_violation_snapshot(system, raw_snapshot: str | None) -> Path | None:
    if not raw_snapshot or not isinstance(raw_snapshot, str):
        return None
    snapshot_root = Path(
        getattr(getattr(system, "violation_detector", None), "snapshot_dir", project_path("data/violations"))
    ).resolve()
    raw_path = Path(raw_snapshot)
    candidates = [raw_path] if raw_path.is_absolute() else [snapshot_root / raw_path, project_path(raw_path)]
    for candidate in candidates:
        try:
            target = candidate.resolve()
        except OSError:
            continue
        if snapshot_root in target.parents and target.is_file():
            return target
    return None


def _format_filter_summary(filters: dict) -> str:
    parts = [
        f"{k}={v}"
        for k, v in (
            ("type", filters.get("violation_type")),
            ("lane", filters.get("lane_id")),
            ("status", filters.get("status")),
            ("from", filters.get("date_from")),
            ("to", filters.get("date_to")),
            ("min_confidence", filters.get("min_confidence")),
        )
        if v is not None
    ]
    return " ".join(parts) if parts else "none"


@bp.route("/api/violations")
@api_auth
def api_violations():
    system = current_app.extensions["traffic"]["system"]
    has_query_params = any((request.args.get(k) or "").strip() != "" for k in _VIOLATION_FILTER_KEYS)
    if _is_compact() and not has_query_params:
        recent = [_decorate_violation(r) for r in system.db.recent_violations(25)]
        return jsonify({"recent": recent})

    filters, error = _parse_violation_filters(request.args, include_pagination=True)
    if error:
        return jsonify({"error": error}), 400

    rows, total = system.db.query_violations(**filters)
    recent = [_decorate_violation(r) for r in rows]
    if _is_compact():
        return jsonify(
            {
                "recent": recent,
                "total": total,
                "limit": filters["limit"],
                "offset": filters["offset"],
            }
        )
    results = system.snapshot()
    violations = results.get("violations", {})
    emergencies = results.get("emergencies", {})
    return jsonify(
        {
            "helmet": len(violations.get("helmet_violations", [])),
            "red_light": len(violations.get("red_light_violations", [])),
            "footpath": len(violations.get("footpath_violations", [])),
            "emergency": 1 if emergencies.get("emergency_vehicles") else 0,
            "emergency_status": emergencies.get("_status", "active"),
            "current": violations,
            "recent": recent,
            "total": total,
            "limit": filters["limit"],
            "offset": filters["offset"],
            "totals": system.db.summary(),
        }
    )


@bp.route("/api/violations/<int:violation_id>/snapshot")
@api_auth
def api_violation_snapshot(violation_id: int):
    system = current_app.extensions["traffic"]["system"]
    violation = system.db.get_violation(violation_id)
    if not violation:
        abort(404)
    target = _resolve_violation_snapshot(system, violation.get("snapshot"))
    if target is None:
        abort(404)
    return send_file(target, mimetype="image/jpeg", as_attachment=False)


@bp.route("/api/violations/<int:violation_id>/review", methods=["PATCH"])
@login_required("operator")
@require_csrf
def api_violation_review(violation_id: int):
    system = current_app.extensions["traffic"]["system"]
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form
    status = (payload.get("status") or "").strip().lower()
    if status not in VALID_VIOLATION_STATUSES:
        return jsonify({"error": f"status must be one of {', '.join(VALID_VIOLATION_STATUSES)}"}), 400
    notes = None
    if "notes" in payload:
        raw_notes = payload.get("notes")
        if raw_notes is not None and not isinstance(raw_notes, str):
            return jsonify({"error": "notes must be a string"}), 400
        notes = (raw_notes or "")[:1000]

    user = current_user()
    updated = system.db.review_violation(
        violation_id,
        status=status,
        reviewed_by=user["username"],
        notes=notes,
    )
    if updated is None:
        return jsonify({"error": "violation not found"}), 404
    detail = f"ids=[{violation_id}] status={status}"
    if notes and notes.strip():
        detail += f" notes={notes.strip()[:120]}"
    system.db.audit(user["username"], user["role"], "violation_review", detail, client_ip())
    return jsonify({"status": "ok", "violation": _decorate_violation(updated)})


@bp.route("/api/violations/bulk-review", methods=["POST"])
@login_required("operator")
@require_csrf
def api_violations_bulk_review():
    system = current_app.extensions["traffic"]["system"]
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON object payload required"}), 400
    raw_ids = payload.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 200:
        return jsonify({"error": "ids must be a non-empty list of up to 200 violation IDs"}), 400
    ids: list[int] = []
    for item in raw_ids:
        if isinstance(item, bool):
            return jsonify({"error": "ids must contain integers"}), 400
        try:
            vid = int(item)
        except (TypeError, ValueError):
            return jsonify({"error": "ids must contain integers"}), 400
        if vid <= 0:
            return jsonify({"error": "ids must be positive integers"}), 400
        ids.append(vid)

    status = (payload.get("status") or "").strip().lower()
    if status not in VALID_VIOLATION_STATUSES:
        return jsonify({"error": f"status must be one of {', '.join(VALID_VIOLATION_STATUSES)}"}), 400
    notes = None
    if "notes" in payload:
        raw_notes = payload.get("notes")
        if raw_notes is not None and not isinstance(raw_notes, str):
            return jsonify({"error": "notes must be a string"}), 400
        notes = (raw_notes or "")[:1000]

    user = current_user()
    updated_ids = system.db.bulk_review_violations(
        ids,
        status=status,
        reviewed_by=user["username"],
        notes=notes,
    )
    detail = f"ids={updated_ids} status={status} count={len(updated_ids)}"
    if notes and notes.strip():
        detail += f" notes={notes.strip()[:120]}"
    system.db.audit(user["username"], user["role"], "violation_bulk_review", detail, client_ip())
    return jsonify(
        {
            "status": "ok",
            "updated": len(updated_ids),
            "ids": updated_ids,
            "review_status": status,
        }
    )


@bp.route("/api/violations/export.csv")
@api_auth
def api_violations_export_csv():
    system = current_app.extensions["traffic"]["system"]
    filters, error = _parse_violation_filters(request.args, include_pagination=False)
    if error:
        return jsonify({"error": error}), 400
    rows, total = system.db.query_violations(**filters, limit=None, offset=0)
    user = current_user() or getattr(g, "user", None) or {"username": "unknown", "role": None}
    system.db.audit(
        user["username"],
        user.get("role"),
        "violation_export",
        f"format=csv count={total} filters={_format_filter_summary(filters)}",
        client_ip(),
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    columns = (
        "id",
        "ts",
        "camera_id",
        "lane_id",
        "type",
        "vehicle_class",
        "confidence",
        "status",
        "reviewed_by",
        "reviewed_at",
        "notes",
        "snapshot",
    )
    text_columns = {"camera_id", "lane_id", "type", "vehicle_class", "status", "reviewed_by", "notes", "snapshot"}

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(columns)
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)
        for row in rows:
            writer.writerow(
                [
                    _neutralize_csv_cell(row.get(col))
                    if col in text_columns
                    else ("" if row.get(col) is None else row.get(col))
                    for col in columns
                ]
            )
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return Response(
        generate(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="violations_{stamp}.csv"'},
    )


@bp.route("/api/violations/export.json")
@api_auth
def api_violations_export_json():
    system = current_app.extensions["traffic"]["system"]
    filters, error = _parse_violation_filters(request.args, include_pagination=False)
    if error:
        return jsonify({"error": error}), 400
    rows, total = system.db.query_violations(**filters, limit=None, offset=0)
    user = current_user() or getattr(g, "user", None) or {"username": "unknown", "role": None}
    system.db.audit(
        user["username"],
        user.get("role"),
        "violation_export",
        f"format=json count={total} filters={_format_filter_summary(filters)}",
        client_ip(),
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    payload = {
        "exported_at": utc_now(),
        "total": total,
        "filters": {
            "type": filters.get("violation_type"),
            "lane": filters.get("lane_id"),
            "status": filters.get("status"),
            "from": filters.get("date_from"),
            "to": filters.get("date_to"),
            "min_confidence": filters.get("min_confidence"),
        },
        "violations": [_decorate_violation(r) for r in rows],
    }
    return Response(
        json.dumps(payload, indent=2),
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="violations_{stamp}.json"'},
    )
