"""Standalone Flask Blueprint for multi-intersection telemetry and comparison APIs.

Provides read-only endpoints under ``/api/v1/intersections``:
- ``GET /api/v1/intersections`` — list intersections with optional ``region`` / ``status`` filters and fleet totals.
- ``GET /api/v1/intersections/<intersection_id>`` — single intersection telemetry record (or 404).
- ``GET /api/v1/intersections/compare?ids=a,b,c&sort_by=health_score`` — side-by-side comparison of 2–20 intersections.
"""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from flask import Blueprint, Flask, Response, current_app, jsonify, request

from core.security import api_auth

intersections_bp = Blueprint(
    "intersections",
    __name__,
    url_prefix="/api/v1/intersections",
)

EXTENSION_KEY = "intersections_provider"

MIN_COMPARE_IDS = 2
MAX_COMPARE_IDS = 20

# Maps each supported sort_by metric to whether higher values represent better performance.
COMPARE_METRIC_HIGHER_IS_BETTER: dict[str, bool] = {
    "health_score": True,
    "total_vehicles": True,
    "violations": False,
    "avg_wait_s": False,
}
ALLOWED_SORT_FIELDS: frozenset[str] = frozenset(COMPARE_METRIC_HIGHER_IS_BETTER)
ALLOWED_ORDERS: frozenset[str] = frozenset({"asc", "desc"})


@intersections_bp.after_request
def _set_no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def register_intersections_routes(
    app: Flask,
    *,
    provider: Callable[[], Any] | Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
) -> Blueprint:
    """Attach a telemetry provider and register ``intersections_bp`` on ``app``.

    ``provider`` may be:
    - a zero-argument callable returning a mapping (``id -> record``) or iterable of records,
    - a mapping of ``intersection_id -> record``,
    - an iterable of record mappings, or
    - ``None`` (treated as an empty fleet).
    """
    app.extensions[EXTENSION_KEY] = provider
    if intersections_bp.name not in app.blueprints:
        app.register_blueprint(intersections_bp)
    return intersections_bp


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_record(raw: Mapping[str, Any], fallback_id: str | None = None) -> dict[str, Any]:
    record = dict(raw)
    intersection_id = str(record.get("intersection_id") or fallback_id or "").strip()
    name = str(record.get("name") or intersection_id)
    region = str(record.get("region") or "")
    status = str(record.get("status") or "unknown")
    lanes = copy.deepcopy(record.get("lanes")) if record.get("lanes") is not None else {}

    record.update(
        {
            "intersection_id": intersection_id,
            "name": name,
            "region": region,
            "total_vehicles": _safe_int(record.get("total_vehicles"), 0),
            "violations": _safe_int(record.get("violations"), 0),
            "avg_wait_s": round(_safe_float(record.get("avg_wait_s"), 0.0), 2),
            "health_score": round(_safe_float(record.get("health_score"), 0.0), 2),
            "status": status,
            "lanes": lanes,
        }
    )
    return record


def _load_records() -> dict[str, dict[str, Any]]:
    provider = current_app.extensions.get(EXTENSION_KEY)
    if provider is None:
        return {}

    raw = provider() if callable(provider) else provider
    if raw is None:
        return {}

    records: dict[str, dict[str, Any]] = {}
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            if not isinstance(item, Mapping):
                continue
            normalized = _normalize_record(item, fallback_id=str(key))
            if normalized["intersection_id"]:
                records[normalized["intersection_id"]] = normalized
    elif isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            normalized = _normalize_record(item)
            if normalized["intersection_id"]:
                records[normalized["intersection_id"]] = normalized

    return records


def _compute_fleet_totals(items: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(items)
    if count == 0:
        return {
            "intersection_count": 0,
            "total_vehicles": 0,
            "total_violations": 0,
            "avg_wait_s": 0.0,
            "avg_health_score": 0.0,
            "status_counts": {},
        }

    total_vehicles = sum(item["total_vehicles"] for item in items)
    total_violations = sum(item["violations"] for item in items)
    avg_wait_s = round(sum(item["avg_wait_s"] for item in items) / count, 2)
    avg_health_score = round(sum(item["health_score"] for item in items) / count, 2)
    status_counts = dict(sorted(Counter(item["status"] for item in items).items()))

    return {
        "intersection_count": count,
        "total_vehicles": total_vehicles,
        "total_violations": total_violations,
        "avg_wait_s": avg_wait_s,
        "avg_health_score": avg_health_score,
        "status_counts": status_counts,
    }


def _performer_summary(record: dict[str, Any], metric: str) -> dict[str, Any]:
    return {
        "intersection_id": record["intersection_id"],
        "name": record["name"],
        "metric": metric,
        "value": record[metric],
    }


@intersections_bp.route("", methods=["GET"], strict_slashes=False)
@api_auth
def list_intersections():
    region_filter = (request.args.get("region") or "").strip()
    status_filter = (request.args.get("status") or "").strip()

    records = list(_load_records().values())
    if region_filter:
        region_lower = region_filter.lower()
        records = [r for r in records if r["region"].lower() == region_lower]
    if status_filter:
        status_lower = status_filter.lower()
        records = [r for r in records if r["status"].lower() == status_lower]

    records.sort(key=lambda r: r["intersection_id"])

    return (
        jsonify(
            {
                "count": len(records),
                "filters": {
                    "region": region_filter or None,
                    "status": status_filter or None,
                },
                "fleet_totals": _compute_fleet_totals(records),
                "intersections": records,
            }
        ),
        200,
    )


@intersections_bp.route("/compare", methods=["GET"])
@api_auth
def compare_intersections():
    raw_ids = request.args.get("ids") or ""
    requested_ids = list(dict.fromkeys(part.strip() for part in raw_ids.split(",") if part.strip()))

    if len(requested_ids) < MIN_COMPARE_IDS:
        return (
            jsonify(
                {
                    "error": f"at least {MIN_COMPARE_IDS} unique intersection IDs are required",
                }
            ),
            400,
        )
    if len(requested_ids) > MAX_COMPARE_IDS:
        return (
            jsonify(
                {
                    "error": f"at most {MAX_COMPARE_IDS} unique intersection IDs can be compared",
                }
            ),
            400,
        )

    sort_by = (request.args.get("sort_by") or "health_score").strip()
    if sort_by not in ALLOWED_SORT_FIELDS:
        return (
            jsonify(
                {
                    "error": f"invalid sort_by: {sort_by}",
                    "allowed": sorted(ALLOWED_SORT_FIELDS),
                }
            ),
            400,
        )

    higher_is_better = COMPARE_METRIC_HIGHER_IS_BETTER[sort_by]
    default_order = "desc" if higher_is_better else "asc"
    order = (request.args.get("order") or default_order).strip().lower()
    if order not in ALLOWED_ORDERS:
        return (
            jsonify(
                {
                    "error": f"invalid order: {order}",
                    "allowed": sorted(ALLOWED_ORDERS),
                }
            ),
            400,
        )

    all_records = _load_records()
    missing_ids = [item_id for item_id in requested_ids if item_id not in all_records]
    if missing_ids:
        return (
            jsonify(
                {
                    "error": "unknown intersection ID(s)",
                    "missing_ids": missing_ids,
                }
            ),
            404,
        )

    selected = [all_records[item_id] for item_id in requested_ids]
    count = len(selected)

    raw_avg_vehicles = sum(r["total_vehicles"] for r in selected) / count
    raw_avg_violations = sum(r["violations"] for r in selected) / count
    raw_avg_wait = sum(r["avg_wait_s"] for r in selected) / count
    raw_avg_health = sum(r["health_score"] for r in selected) / count

    fleet_averages = {
        "total_vehicles": round(raw_avg_vehicles, 2),
        "violations": round(raw_avg_violations, 2),
        "avg_wait_s": round(raw_avg_wait, 2),
        "health_score": round(raw_avg_health, 2),
    }

    # Best and worst performers are always defined semantically by the chosen metric.
    ranked_for_extremes = sorted(
        selected,
        key=lambda r: (-r[sort_by] if higher_is_better else r[sort_by], r["intersection_id"]),
    )
    best_performer = _performer_summary(ranked_for_extremes[0], sort_by)
    worst_performer = _performer_summary(ranked_for_extremes[-1], sort_by)

    reverse_metric = order == "desc"
    sorted_rows = sorted(
        selected,
        key=lambda r: (-r[sort_by] if reverse_metric else r[sort_by], r["intersection_id"]),
    )

    comparisons = []
    for idx, record in enumerate(sorted_rows, start=1):
        row = copy.deepcopy(record)
        row["rank"] = idx
        row["deltas_from_average"] = {
            "total_vehicles": round(record["total_vehicles"] - raw_avg_vehicles, 2),
            "violations": round(record["violations"] - raw_avg_violations, 2),
            "avg_wait_s": round(record["avg_wait_s"] - raw_avg_wait, 2),
            "health_score": round(record["health_score"] - raw_avg_health, 2),
        }
        comparisons.append(row)

    return (
        jsonify(
            {
                "count": count,
                "requested_ids": requested_ids,
                "sort_by": sort_by,
                "order": order,
                "fleet_averages": fleet_averages,
                "best_performer": best_performer,
                "worst_performer": worst_performer,
                "comparisons": comparisons,
            }
        ),
        200,
    )


@intersections_bp.route("/<intersection_id>", methods=["GET"])
@api_auth
def get_intersection(intersection_id: str):
    record = _load_records().get(intersection_id)
    if record is None:
        return (
            jsonify(
                {
                    "error": "intersection not found",
                    "intersection_id": intersection_id,
                }
            ),
            404,
        )
    return jsonify(record), 200
