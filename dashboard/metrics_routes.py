"""Self-contained Prometheus metrics Blueprint for Smart Traffic Management.

Exposes ``GET /metrics`` in Prometheus text exposition format
(``text/plain; version=0.0.4; charset=utf-8``) using pure Python with no
external metric client dependencies.

Authentication / access gating (secure by default):
  1. ``TRAFFIC_METRICS_PUBLIC=1`` allows unauthenticated scraping.
  2. ``TRAFFIC_METRICS_TOKEN`` matches ``Authorization: Bearer <token>``.
  3. Existing authenticated callers (logged-in session or ``X-API-Key``).
"""

from __future__ import annotations

import hmac
import math
import os
import threading
import time
from typing import Any

from flask import Blueprint, Response, current_app, jsonify, request

from core.security import current_user

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

DENSITY_LEVEL_SCORES: dict[str, float] = {
    "CLEAR": 0.0,
    "LIGHT": 1.0,
    "MODERATE": 2.0,
    "HEAVY": 3.0,
    "CONGESTED": 4.0,
}

_PROCESS_START_TIME = time.time()

metrics_bp = Blueprint("metrics", __name__)


class _MetricsState:
    """Thread-safe per-app HTTP request counter and start timestamp."""

    def __init__(self) -> None:
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._http_requests: dict[tuple[str, str], int] = {}

    def record_request(self, method: str, status_code: int) -> None:
        key = (str(method or "UNKNOWN").upper(), str(int(status_code)))
        with self._lock:
            self._http_requests[key] = self._http_requests.get(key, 0) + 1

    def snapshot_http_requests(self) -> list[tuple[tuple[str, str], int]]:
        with self._lock:
            return sorted(self._http_requests.items())


def _get_metrics_state(app=None) -> _MetricsState:
    target = app if app is not None else current_app
    state = target.extensions.get("traffic_metrics")
    if state is None:
        state = _MetricsState()
        target.extensions["traffic_metrics"] = state
    return state


@metrics_bp.record_once
def _init_metrics_state(state) -> None:
    _get_metrics_state(state.app)


@metrics_bp.after_app_request
def _track_http_request(response):
    try:
        _get_metrics_state().record_request(request.method, response.status_code)
    except Exception:  # pragma: no cover - never interfere with responses
        pass
    return response


def _escape_label(value: Any) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: dict[str, Any] | None) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{_escape_label(v)}"' for k, v in labels.items()]
    return "{" + ",".join(parts) + "}"


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "0"
    if math.isnan(num) or math.isinf(num):
        return "0"
    if num.is_integer():
        return str(int(num))
    return f"{num:.6g}"


def _append_family(
    lines: list[str],
    name: str,
    help_text: str,
    metric_type: str,
    samples: list[tuple[dict[str, Any] | None, Any]],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")
    for labels, value in samples:
        lines.append(f"{name}{_format_labels(labels)} {_format_value(value)}")


def _extract_density_value(raw: Any) -> float:
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(float(raw)) else 0.0
    if isinstance(raw, dict):
        for key in ("density", "score", "value"):
            if key in raw and isinstance(raw[key], (int, float)) and not isinstance(raw[key], bool):
                val = float(raw[key])
                return val if math.isfinite(val) else 0.0
        level = raw.get("level")
        if isinstance(level, str):
            mapped = DENSITY_LEVEL_SCORES.get(level.strip().upper())
            if mapped is not None:
                return mapped
            try:
                return float(level)
            except ValueError:
                return 0.0
        if isinstance(level, (int, float)) and not isinstance(level, bool):
            return float(level)
        return 0.0
    if isinstance(raw, str):
        mapped = DENSITY_LEVEL_SCORES.get(raw.strip().upper())
        if mapped is not None:
            return mapped
        try:
            return float(raw)
        except ValueError:
            return 0.0
    return 0.0


def _is_metrics_authorized() -> bool:
    # 1. Explicit public opt-in
    if os.environ.get("TRAFFIC_METRICS_PUBLIC", "").strip() == "1":
        return True
    if current_app.config.get("METRICS_PUBLIC") is True:
        return True

    # 2. Dedicated Bearer token via TRAFFIC_METRICS_TOKEN
    expected_token = (
        os.environ.get("TRAFFIC_METRICS_TOKEN")
        or current_app.config.get("METRICS_TOKEN")
        or ""
    ).strip()
    if expected_token:
        auth_header = request.headers.get("Authorization", "")
        parts = auth_header.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            supplied_token = parts[1].strip()
            if supplied_token and hmac.compare_digest(supplied_token, expected_token):
                return True

    # 3. Existing machine API key (X-API-Key)
    api_key = (current_app.config.get("API_KEY") or "").strip()
    supplied_api_key = request.headers.get("X-API-Key", "")
    if api_key and supplied_api_key and hmac.compare_digest(supplied_api_key, api_key):
        return True

    # 4. Authenticated dashboard session
    try:
        if current_user():
            return True
    except Exception:
        pass

    return False


def _read_lane_metrics(system: Any) -> tuple[dict[str, float], dict[str, float]]:
    """Safely extract per-lane vehicle counts and density scores."""
    lane_vehicles: dict[str, float] = {}
    lane_density: dict[str, float] = {}

    if system is None:
        return lane_vehicles, lane_density

    # Seed known lanes from the signal controller if available.
    try:
        controller = getattr(system, "signal_controller", None)
        configured_lanes = getattr(controller, "lanes", None) or []
        for lane in configured_lanes:
            lane_key = str(lane)
            lane_vehicles[lane_key] = 0.0
            lane_density[lane_key] = 0.0
    except Exception:
        pass

    # Overlay latest snapshot measurements if available.
    try:
        snapshot_fn = getattr(system, "snapshot", None)
        snapshot = snapshot_fn() if callable(snapshot_fn) else {}
        if not isinstance(snapshot, dict):
            snapshot = {}
    except Exception:
        snapshot = {}

    density = snapshot.get("density")
    if not isinstance(density, dict):
        density = {}

    raw_counts = density.get("lane_counts")
    if isinstance(raw_counts, dict):
        for lane, count in raw_counts.items():
            lane_key = str(lane)
            try:
                lane_vehicles[lane_key] = float(count)
            except (TypeError, ValueError):
                lane_vehicles[lane_key] = 0.0
            lane_density.setdefault(lane_key, 0.0)

    raw_levels = density.get("density_levels")
    if isinstance(raw_levels, dict):
        for lane, info in raw_levels.items():
            lane_key = str(lane)
            lane_density[lane_key] = _extract_density_value(info)
            if lane_key not in lane_vehicles and isinstance(info, dict) and "vehicle_count" in info:
                try:
                    lane_vehicles[lane_key] = float(info["vehicle_count"])
                except (TypeError, ValueError):
                    lane_vehicles[lane_key] = 0.0
            else:
                lane_vehicles.setdefault(lane_key, 0.0)

    return lane_vehicles, lane_density


def _render_prometheus_metrics() -> str:
    traffic_ext = current_app.extensions.get("traffic") or {}
    metrics_state = _get_metrics_state()

    started_at = traffic_ext.get("started_at") or metrics_state.started_at or _PROCESS_START_TIME
    uptime_seconds = max(0.0, round(time.time() - float(started_at), 3))

    system = traffic_ext.get("system")
    worker = traffic_ext.get("worker")

    worker_running = 0
    if worker is not None:
        try:
            status = worker.status() if callable(getattr(worker, "status", None)) else {}
            if isinstance(status, dict) and "running" in status:
                worker_running = 1 if status.get("running") else 0
            else:
                worker_running = 1 if getattr(worker, "running", False) else 0
        except Exception:
            worker_running = 0

    lane_vehicles, lane_density = _read_lane_metrics(system)
    http_requests = metrics_state.snapshot_http_requests()

    lines: list[str] = []

    _append_family(
        lines,
        "smart_traffic_uptime_seconds",
        "Process uptime in seconds",
        "gauge",
        [(None, uptime_seconds)],
    )
    _append_family(
        lines,
        "smart_traffic_worker_running",
        "Whether the live traffic worker thread is running (1=running, 0=stopped)",
        "gauge",
        [(None, worker_running)],
    )
    _append_family(
        lines,
        "smart_traffic_http_requests_total",
        "Total HTTP requests served by method and status code",
        "counter",
        [
            ({"method": method, "status": status}, count)
            for (method, status), count in http_requests
        ],
    )
    _append_family(
        lines,
        "smart_traffic_lane_vehicles",
        "Latest detected vehicle count per lane",
        "gauge",
        [({"lane": lane}, lane_vehicles[lane]) for lane in sorted(lane_vehicles)],
    )
    _append_family(
        lines,
        "smart_traffic_lane_density",
        "Latest traffic density level per lane (0=CLEAR, 1=LIGHT, 2=MODERATE, 3=HEAVY, 4=CONGESTED)",
        "gauge",
        [({"lane": lane}, lane_density[lane]) for lane in sorted(lane_density)],
    )

    # Preserve legacy traffic_* metrics when the traffic extension is active.
    if system is not None:
        try:
            stats = system.stats() if callable(getattr(system, "stats", None)) else {}
            if not isinstance(stats, dict):
                stats = {}
        except Exception:
            stats = {}

        try:
            db = getattr(system, "db", None)
            summary = db.summary() if db is not None and callable(getattr(db, "summary", None)) else {}
            if not isinstance(summary, dict):
                summary = {}
        except Exception:
            summary = {}

        _append_family(
            lines,
            "traffic_vehicles_current",
            "Vehicles in the current frame",
            "gauge",
            [(None, stats.get("current_vehicles", 0))],
        )
        _append_family(
            lines,
            "traffic_vehicles_unique",
            "Unique tracked vehicles since start",
            "counter",
            [(None, stats.get("unique_vehicles", 0))],
        )
        _append_family(
            lines,
            "traffic_violations_total",
            "Violations since start",
            "counter",
            [(None, stats.get("total_violations", 0))],
        )
        _append_family(
            lines,
            "traffic_signal_changes_total",
            "Signal phase changes since start",
            "counter",
            [(None, stats.get("signal_changes", 0))],
        )
        _append_family(
            lines,
            "traffic_fps",
            "Processing throughput",
            "gauge",
            [(None, stats.get("fps", 0))],
        )
        _append_family(
            lines,
            "traffic_worker_up",
            "Live worker state",
            "gauge",
            [(None, worker_running)],
        )
        _append_family(
            lines,
            "traffic_violations_24h",
            "Violations recorded in the last 24h",
            "gauge",
            [(None, summary.get("violations", 0))],
        )
        _append_family(
            lines,
            "traffic_uptime_seconds",
            "Dashboard uptime",
            "gauge",
            [(None, round(uptime_seconds, 1))],
        )

    return "\n".join(lines) + "\n"


@metrics_bp.route("/metrics", methods=["GET"])
def metrics():
    if not _is_metrics_authorized():
        return jsonify({"error": "authentication required"}), 401
    body = _render_prometheus_metrics()
    response = Response(body, content_type=PROMETHEUS_CONTENT_TYPE)
    response.headers["Cache-Control"] = "no-store"
    return response
