#!/usr/bin/env python3
"""Standalone configuration validation CLI for Smart Traffic Management.

Validates ``config/system_config.json`` (or a custom path passed via
``--config``) before deployment or service startup, checking:

* JSON syntax and top-level object structure
* Required configuration sections
* Lane (and footpath) polygon geometry: >= 3 vertices, finite numeric
  coordinates, non-negative values, and non-degenerate (positive) area
* Signal timing invariants (``min_green <= max_green``, positive
  ``yellow``/``yellow_time`` and ``all_red``/``all_red_time``)
* Confidence and IoU thresholds in ``(0, 1]``
* Camera source format (device index, local path, or RTSP/HTTP/RTMP URL)
* Database, logging, security, processing, stopline, uploads, and retention fields

Usage::

    python3 scripts/validate_config.py
    python3 scripts/validate_config.py --config config/system_config.json --strict

Exit codes:
    0: Configuration is valid (and has no warnings under ``--strict``).
    1: Configuration has validation errors (or warnings under ``--strict``).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import project_path, redact_source  # noqa: E402

REQUIRED_SECTIONS: tuple[str, ...] = (
    "camera_source",
    "resolution",
    "models",
    "lanes",
    "signal",
    "violations",
    "database",
    "logging",
    "security",
)

KNOWN_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "camera_source",
        "resolution",
        "fps",
        "detection_interval",
        "loop_video",
        "processing",
        "models",
        "lanes",
        "stopline",
        "signal",
        "violations",
        "footpath_regions",
        "database",
        "retention",
        "logging",
        "uploads",
        "security",
    }
)

VALID_LOG_LEVELS: frozenset[str] = frozenset({"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL"})
SUPPORTED_STREAM_SCHEMES: frozenset[str] = frozenset({"rtsp", "rtsps", "http", "https", "rtmp", "rtmps"})


@dataclass
class ValidationIssue:
    """Single actionable validation error or warning tied to a config field."""

    field: str
    message: str
    severity: str = "ERROR"  # "ERROR" or "WARNING"

    def format(self) -> str:
        return f"{self.severity} [{self.field}]: {self.message}"


@dataclass
class ValidationResult:
    """Aggregated validation outcome."""

    errors: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)

    def add_error(self, field_path: str, message: str) -> None:
        self.errors.append(ValidationIssue(field=field_path, message=message, severity="ERROR"))

    def add_warning(self, field_path: str, message: str) -> None:
        self.warnings.append(ValidationIssue(field=field_path, message=message, severity="WARNING"))

    def is_valid(self, *, strict: bool = False) -> bool:
        if self.errors:
            return False
        if strict and self.warnings:
            return False
        return True


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _polygon_area(points: list[tuple[float, float]]) -> float:
    """Compute polygon area using the shoelace formula."""
    area_twice = 0.0
    count = len(points)
    for idx in range(count):
        x1, y1 = points[idx]
        x2, y2 = points[(idx + 1) % count]
        area_twice += (x1 * y2) - (x2 * y1)
    return abs(area_twice) * 0.5


def _validate_polygon(
    region: Any,
    field_path: str,
    result: ValidationResult,
    resolution: tuple[int, int] | None,
) -> None:
    if not isinstance(region, list) or len(region) < 3:
        result.add_error(field_path, "must be a list of at least 3 [x, y] vertices")
        return

    parsed_points: list[tuple[float, float]] = []
    for idx, vertex in enumerate(region):
        v_field = f"{field_path}[{idx}]"
        if not isinstance(vertex, (list, tuple)) or len(vertex) != 2:
            result.add_error(v_field, f"must be a 2-element [x, y] coordinate pair, got {vertex!r}")
            continue
        x, y = vertex[0], vertex[1]
        if not _is_finite_number(x) or not _is_finite_number(y):
            result.add_error(v_field, f"coordinates must be finite numbers (not bool/NaN/Inf), got {vertex!r}")
            continue
        fx, fy = float(x), float(y)
        if fx < 0.0 or fy < 0.0:
            result.add_error(v_field, f"coordinates must be non-negative, got [{fx}, {fy}]")
            continue
        parsed_points.append((fx, fy))

    if len(parsed_points) != len(region):
        return

    area = _polygon_area(parsed_points)
    if area <= 0.0:
        result.add_error(
            field_path,
            "polygon has degenerate (zero) area; ensure vertices are non-collinear and enclose positive area",
        )
        return

    # If coordinates appear to be in pixels (any coordinate > 1), check against resolution bounds.
    is_normalized = all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in parsed_points)
    if not is_normalized and resolution is not None:
        width, height = resolution
        out_of_bounds = [(x, y) for x, y in parsed_points if x > width or y > height]
        if out_of_bounds:
            result.add_warning(
                field_path,
                f"pixel coordinates {out_of_bounds} exceed configured resolution [{width}, {height}]",
            )


def _validate_camera_source(source: Any, result: ValidationResult) -> None:
    field_path = "camera_source"
    if isinstance(source, bool):
        result.add_error(field_path, "must be a camera index (>= 0), file path, or stream URL, not a boolean")
        return

    if isinstance(source, int):
        if source < 0:
            result.add_error(field_path, f"camera device index must be >= 0, got {source}")
        return

    if not isinstance(source, str):
        result.add_error(
            field_path,
            f"must be a non-negative integer camera index, file path, or stream URL, got {type(source).__name__}",
        )
        return

    stripped = source.strip()
    if not stripped:
        result.add_error(field_path, "must not be empty or whitespace")
        return

    if "\x00" in source:
        result.add_error(field_path, "must not contain null bytes")
        return

    # Numeric string device index (e.g. "0", "1", or invalid "-1").
    if stripped.lstrip("+-").isdigit():
        idx = int(stripped)
        if idx < 0:
            result.add_error(field_path, f"camera device index must be >= 0, got {stripped!r}")
        return

    # Stream URL check.
    if "://" in stripped:
        parsed = urlsplit(stripped)
        scheme = parsed.scheme.lower()
        safe_display = redact_source(stripped)
        if scheme not in SUPPORTED_STREAM_SCHEMES:
            allowed = ", ".join(sorted(SUPPORTED_STREAM_SCHEMES))
            result.add_error(
                field_path,
                f"unsupported URL scheme {scheme!r} in {safe_display!r}; expected one of: {allowed}",
            )
            return
        # Handle unencoded '/' in password (matches core.config.redact_source behavior).
        host = parsed.hostname
        if not host and ":" in parsed.netloc and "@" in parsed.path:
            combined = f"{parsed.netloc}{parsed.path}"
            _, rest = combined.rsplit("@", 1)
            hostport, _, _ = rest.partition("/")
            host = hostport.split(":")[0] if hostport else ""
        if not host:
            result.add_error(field_path, f"stream URL {safe_display!r} is missing a hostname")
        return

    # Local video file or device path.
    resolved = project_path(stripped)
    if not resolved.exists():
        result.add_warning(
            field_path,
            f"local source path {stripped!r} does not exist at {resolved}",
        )


def _validate_threshold(value: Any, field_path: str, result: ValidationResult) -> None:
    if not _is_finite_number(value):
        result.add_error(field_path, f"must be a finite number in (0, 1], got {value!r}")
        return
    num = float(value)
    if not (0.0 < num <= 1.0):
        result.add_error(field_path, f"must be in (0, 1] (greater than 0 and <= 1), got {num}")


def _validate_signal(signal: Any, result: ValidationResult) -> None:
    if not isinstance(signal, dict):
        result.add_error("signal", "must be a JSON object")
        return

    min_green = signal.get("min_green")
    max_green = signal.get("max_green")

    min_ok = _is_finite_number(min_green) and float(min_green) > 0
    max_ok = _is_finite_number(max_green) and float(max_green) > 0

    if not min_ok:
        result.add_error("signal.min_green", f"must be a positive finite number, got {min_green!r}")
    if not max_ok:
        result.add_error("signal.max_green", f"must be a positive finite number, got {max_green!r}")
    if min_ok and max_ok and float(min_green) > float(max_green):
        result.add_error(
            "signal.min_green",
            f"must be <= signal.max_green ({min_green} > {max_green})",
        )

    # Support canonical keys ("yellow", "all_red") and aliases ("yellow_time", "all_red_time").
    if "yellow" in signal:
        yellow_key, yellow_val = "yellow", signal["yellow"]
    elif "yellow_time" in signal:
        yellow_key, yellow_val = "yellow_time", signal["yellow_time"]
    else:
        yellow_key, yellow_val = "yellow", None

    if not _is_finite_number(yellow_val) or float(yellow_val) <= 0:
        result.add_error(
            f"signal.{yellow_key}",
            f"must be a positive finite number (> 0), got {yellow_val!r}",
        )

    if "all_red" in signal:
        all_red_key, all_red_val = "all_red", signal["all_red"]
    elif "all_red_time" in signal:
        all_red_key, all_red_val = "all_red_time", signal["all_red_time"]
    else:
        all_red_key, all_red_val = "all_red", None

    if not _is_finite_number(all_red_val) or float(all_red_val) <= 0:
        result.add_error(
            f"signal.{all_red_key}",
            f"must be a positive finite number (> 0), got {all_red_val!r}",
        )

    if "adaptive" in signal and not isinstance(signal["adaptive"], bool):
        result.add_error("signal.adaptive", f"must be a boolean, got {signal['adaptive']!r}")


def _validate_models(models: Any, result: ValidationResult) -> None:
    if not isinstance(models, dict):
        result.add_error("models", "must be a JSON object")
        return

    detector = models.get("detector")
    if not isinstance(detector, str) or not detector.strip():
        result.add_error("models.detector", "must be a non-empty model path or name")

    if "fallback" in models and models["fallback"] is not None:
        if not isinstance(models["fallback"], str):
            result.add_error("models.fallback", f"must be a string or null, got {models['fallback']!r}")

    if "emergency" in models and models["emergency"] is not None:
        if not isinstance(models["emergency"], str):
            result.add_error("models.emergency", f"must be a string or null, got {models['emergency']!r}")

    if "confidence" not in models:
        result.add_error("models.confidence", "is required and must be a number in (0, 1]")
    else:
        _validate_threshold(models["confidence"], "models.confidence", result)

    if "iou" in models:
        _validate_threshold(models["iou"], "models.iou", result)

    if "imgsz" in models:
        imgsz = models["imgsz"]
        if not _is_strict_int(imgsz) or imgsz <= 0:
            result.add_error("models.imgsz", f"must be a positive integer, got {imgsz!r}")

    if "device" in models:
        device = models["device"]
        if not isinstance(device, str) or not device.strip():
            result.add_error("models.device", f"must be a non-empty string (e.g. 'auto', 'cpu', 'cuda:0'), got {device!r}")

    if "allow_download" in models:
        if not isinstance(models["allow_download"], bool):
            result.add_error("models.allow_download", f"must be a boolean, got {models['allow_download']!r}")
        elif models["allow_download"]:
            result.add_warning(
                "models.allow_download",
                "is true; set to false in production and pre-fetch verified weights with scripts/download_models.py",
            )

    if "vehicle_classes" in models:
        classes = models["vehicle_classes"]
        if not isinstance(classes, list) or not classes or not all(isinstance(c, str) and c.strip() for c in classes):
            result.add_error("models.vehicle_classes", "must be a non-empty list of non-empty class name strings")


def _validate_violations(violations: Any, result: ValidationResult) -> None:
    if not isinstance(violations, dict):
        result.add_error("violations", "must be a JSON object")
        return

    for flag in ("red_light", "footpath"):
        if flag in violations and not isinstance(violations[flag], bool):
            result.add_error(f"violations.{flag}", f"must be a boolean, got {violations[flag]!r}")

    if "cooldown_seconds" in violations:
        cooldown = violations["cooldown_seconds"]
        if not _is_finite_number(cooldown) or float(cooldown) < 0:
            result.add_error("violations.cooldown_seconds", f"must be a non-negative number, got {cooldown!r}")

    if "min_confidence" in violations:
        _validate_threshold(violations["min_confidence"], "violations.min_confidence", result)


def _validate_security(security: Any, result: ValidationResult) -> None:
    if not isinstance(security, dict):
        result.add_error("security", "must be a JSON object")
        return

    host = security.get("host")
    if not isinstance(host, str) or not host.strip():
        result.add_error("security.host", "must be a non-empty bind host string")
    elif host.strip() == "0.0.0.0":
        result.add_warning(
            "security.host",
            "binds to 0.0.0.0; prefer 127.0.0.1 behind a TLS reverse proxy in production",
        )

    port = security.get("port")
    if not _is_strict_int(port) or not (1 <= port <= 65535):
        result.add_error("security.port", f"must be an integer between 1 and 65535, got {port!r}")

    for secret_field in ("secret_key", "api_key"):
        val = security.get(secret_field)
        if val is not None and not isinstance(val, str):
            result.add_error(f"security.{secret_field}", f"must be a string, got {type(val).__name__}")
        elif isinstance(val, str) and val.strip():
            result.add_warning(
                f"security.{secret_field}",
                "is set directly in JSON config; inject secrets via environment variables instead",
            )

    if "session_hours" in security:
        hours = security["session_hours"]
        if not _is_finite_number(hours) or float(hours) <= 0:
            result.add_error("security.session_hours", f"must be a positive number, got {hours!r}")

    if "max_login_attempts" in security:
        attempts = security["max_login_attempts"]
        if not _is_strict_int(attempts) or attempts < 1:
            result.add_error("security.max_login_attempts", f"must be an integer >= 1, got {attempts!r}")

    if "login_window_seconds" in security:
        window = security["login_window_seconds"]
        if not _is_finite_number(window) or float(window) <= 0:
            result.add_error("security.login_window_seconds", f"must be a positive number, got {window!r}")


def validate_config_dict(config: Any) -> ValidationResult:
    """Validate an already-parsed configuration dictionary."""
    result = ValidationResult()

    if not isinstance(config, dict):
        result.add_error("$", f"root configuration must be a JSON object, got {type(config).__name__}")
        return result

    # Warn on unknown top-level keys (helps catch typos in --strict mode).
    for key in sorted(config.keys()):
        if key not in KNOWN_TOP_LEVEL_KEYS:
            result.add_warning(key, f"unknown top-level configuration key {key!r}")

    # Check required top-level sections/keys.
    for section in REQUIRED_SECTIONS:
        if section not in config:
            result.add_error(section, f"missing required configuration section {section!r}")

    # Validate resolution first so polygon pixel bounds can reference it.
    parsed_resolution: tuple[int, int] | None = None
    if "resolution" in config:
        res = config["resolution"]
        if not isinstance(res, (list, tuple)) or len(res) != 2:
            result.add_error("resolution", "must be a 2-element [width, height] list of positive integers")
        else:
            w, h = res[0], res[1]
            if not _is_strict_int(w) or not _is_strict_int(h) or w <= 0 or h <= 0:
                result.add_error("resolution", f"width and height must be positive integers, got {res!r}")
            else:
                parsed_resolution = (w, h)

    if "camera_source" in config:
        _validate_camera_source(config["camera_source"], result)

    if "fps" in config:
        fps = config["fps"]
        if not _is_finite_number(fps) or float(fps) <= 0:
            result.add_error("fps", f"must be a positive finite number, got {fps!r}")

    if "detection_interval" in config:
        interval = config["detection_interval"]
        if not _is_strict_int(interval) or interval < 1:
            result.add_error("detection_interval", f"must be an integer >= 1, got {interval!r}")

    if "loop_video" in config and not isinstance(config["loop_video"], bool):
        result.add_error("loop_video", f"must be a boolean, got {config['loop_video']!r}")

    if "processing" in config:
        proc = config["processing"]
        if not isinstance(proc, dict):
            result.add_error("processing", "must be a JSON object")
        else:
            for rate_key in ("max_fps", "stream_fps"):
                if rate_key in proc:
                    val = proc[rate_key]
                    if not _is_finite_number(val) or float(val) <= 0:
                        result.add_error(f"processing.{rate_key}", f"must be a positive finite number, got {val!r}")
            if "max_stream_clients" in proc:
                clients = proc["max_stream_clients"]
                if not _is_strict_int(clients) or clients < 1:
                    result.add_error(
                        "processing.max_stream_clients",
                        f"must be an integer >= 1, got {clients!r}",
                    )

    if "models" in config:
        _validate_models(config["models"], result)

    lane_names: set[str] = set()
    if "lanes" in config:
        lanes = config["lanes"]
        if not isinstance(lanes, dict) or not lanes:
            result.add_error("lanes", "must be a non-empty JSON object mapping lane IDs to region definitions")
        else:
            for lane_id, info in lanes.items():
                lane_names.add(str(lane_id))
                if not isinstance(info, dict):
                    result.add_error(f"lanes.{lane_id}", "must be a JSON object containing a 'region' polygon")
                    continue
                if "region" not in info:
                    result.add_error(f"lanes.{lane_id}.region", "is required")
                    continue
                _validate_polygon(info["region"], f"lanes.{lane_id}.region", result, parsed_resolution)

    if "footpath_regions" in config:
        fp = config["footpath_regions"]
        if not isinstance(fp, dict):
            result.add_error("footpath_regions", "must be a JSON object mapping region names to polygons")
        else:
            for region_name, region in fp.items():
                _validate_polygon(region, f"footpath_regions.{region_name}", result, parsed_resolution)

    if "stopline" in config:
        stopline = config["stopline"]
        if not isinstance(stopline, dict):
            result.add_error("stopline", "must be a JSON object")
        else:
            if "enabled" in stopline and not isinstance(stopline["enabled"], bool):
                result.add_error("stopline.enabled", f"must be a boolean, got {stopline['enabled']!r}")
            if "y" in stopline:
                y_val = stopline["y"]
                if not _is_finite_number(y_val) or float(y_val) < 0:
                    result.add_error("stopline.y", f"must be a non-negative finite number, got {y_val!r}")
            if "lane" in stopline:
                sl_lane = stopline["lane"]
                if not isinstance(sl_lane, str) or not sl_lane.strip():
                    result.add_error("stopline.lane", f"must be a non-empty lane name string, got {sl_lane!r}")
                elif lane_names and sl_lane not in lane_names:
                    result.add_warning("stopline.lane", f"references unknown lane {sl_lane!r} (configured: {sorted(lane_names)})")
            if "y_by_lane" in stopline:
                y_map = stopline["y_by_lane"]
                if not isinstance(y_map, dict):
                    result.add_error("stopline.y_by_lane", "must be a JSON object mapping lane IDs to Y coordinates")
                else:
                    for sl_lane, y_val in y_map.items():
                        if not _is_finite_number(y_val) or float(y_val) < 0:
                            result.add_error(
                                f"stopline.y_by_lane.{sl_lane}",
                                f"must be a non-negative finite number, got {y_val!r}",
                            )
                        if lane_names and sl_lane not in lane_names:
                            result.add_warning(
                                f"stopline.y_by_lane.{sl_lane}",
                                f"references unknown lane {sl_lane!r} (configured: {sorted(lane_names)})",
                            )

    if "signal" in config:
        _validate_signal(config["signal"], result)

    if "violations" in config:
        _validate_violations(config["violations"], result)

    if "database" in config:
        db = config["database"]
        if not isinstance(db, dict):
            result.add_error("database", "must be a JSON object")
        else:
            db_path = db.get("path")
            if not isinstance(db_path, str) or not db_path.strip():
                result.add_error("database.path", "must be a non-empty file path string")

    if "logging" in config:
        log_cfg = config["logging"]
        if not isinstance(log_cfg, dict):
            result.add_error("logging", "must be a JSON object")
        else:
            level = log_cfg.get("level")
            if not isinstance(level, str) or level.upper() not in VALID_LOG_LEVELS:
                allowed = ", ".join(sorted(VALID_LOG_LEVELS))
                result.add_error("logging.level", f"must be one of {allowed}, got {level!r}")
            log_dir = log_cfg.get("dir")
            if not isinstance(log_dir, str) or not log_dir.strip():
                result.add_error("logging.dir", "must be a non-empty directory path string")

    if "retention" in config:
        ret = config["retention"]
        if not isinstance(ret, dict):
            result.add_error("retention", "must be a JSON object")
        else:
            if "days" in ret:
                days = ret["days"]
                if not _is_strict_int(days) or days < 1:
                    result.add_error("retention.days", f"must be an integer >= 1, got {days!r}")
            if "purge_on_start" in ret and not isinstance(ret["purge_on_start"], bool):
                result.add_error("retention.purge_on_start", f"must be a boolean, got {ret['purge_on_start']!r}")

    if "uploads" in config:
        uploads = config["uploads"]
        if not isinstance(uploads, dict):
            result.add_error("uploads", "must be a JSON object")
        else:
            for dir_key in ("dir", "output_dir"):
                if dir_key in uploads:
                    val = uploads[dir_key]
                    if not isinstance(val, str) or not val.strip():
                        result.add_error(f"uploads.{dir_key}", "must be a non-empty directory path string")
            if "max_mb" in uploads:
                max_mb = uploads["max_mb"]
                if not _is_finite_number(max_mb) or float(max_mb) <= 0:
                    result.add_error("uploads.max_mb", f"must be a positive number, got {max_mb!r}")
            if "detection_interval" in uploads:
                interval = uploads["detection_interval"]
                if not _is_strict_int(interval) or interval < 1:
                    result.add_error("uploads.detection_interval", f"must be an integer >= 1, got {interval!r}")

    if "security" in config:
        _validate_security(config["security"], result)

    return result


def validate_config_file(path: str | os.PathLike) -> ValidationResult:
    """Load a JSON config file from disk and validate it."""
    config_path = Path(path)
    result = ValidationResult()

    if not config_path.exists():
        result.add_error("file", f"configuration file not found: {config_path}")
        return result
    if not config_path.is_file():
        result.add_error("file", f"configuration path is not a regular file: {config_path}")
        return result

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        result.add_error("file", f"unable to read configuration file {config_path}: {exc}")
        return result

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        result.add_error(
            "json",
            f"malformed JSON in {config_path} at line {exc.lineno}, column {exc.colno}: {exc.msg}",
        )
        return result

    return validate_config_dict(data)


def _resolve_default_config_path() -> Path:
    env_path = os.environ.get("TRAFFIC_CONFIG", "").strip()
    return project_path(env_path or "config/system_config.json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate Smart Traffic Management configuration (system_config.json).",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to system_config.json (default: $TRAFFIC_CONFIG or config/system_config.json)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as errors and exit 1 if any warnings are reported",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config) if args.config else _resolve_default_config_path()
    result = validate_config_file(config_path)

    for warning in result.warnings:
        print(warning.format(), file=sys.stderr)
    for error in result.errors:
        print(error.format(), file=sys.stderr)

    if result.is_valid(strict=args.strict):
        warn_note = f" ({len(result.warnings)} warning(s))" if result.warnings else ""
        print(f"OK: {config_path} is valid{warn_note}.")
        return 0

    summary_parts = []
    if result.errors:
        summary_parts.append(f"{len(result.errors)} error(s)")
    if result.warnings:
        summary_parts.append(f"{len(result.warnings)} warning(s)")
    mode_note = " (strict mode)" if args.strict and not result.errors else ""
    print(f"FAILED: {config_path} has {', '.join(summary_parts)}{mode_note}.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
