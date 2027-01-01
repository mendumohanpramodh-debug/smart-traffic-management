"""Configuration loading, validation and path resolution.

The system is configured by ``config/system_config.json``.  Every value can be
overridden with an environment variable so that a deployment never has to edit
files inside the image (12-factor style).

Design goals:
* deterministic defaults that work on a fresh clone
* strict validation with actionable error messages
* no hidden downloads: model files must exist locally unless explicitly allowed
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigError(ValueError):
    """Raised when the configuration is structurally invalid."""


class ConfigValidationError(ConfigError):
    """Raised when zone or configuration fields fail validation."""

    def __init__(self, message: str, field_errors: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.field_errors: list[dict[str, str]] = field_errors or []


DEFAULTS: dict[str, Any] = {
    "camera_source": "data/demo.mp4",
    "resolution": [1280, 720],
    "fps": 25,
    "detection_interval": 1,
    "loop_video": True,
    "models": {
        "detector": "models/yolo11m.pt",
        "fallback": "models/yolo11n.pt",
        "confidence": 0.35,
        "iou": 0.45,
        "imgsz": 640,
        "device": "auto",
        "allow_download": False,
        "emergency": None,
        "vehicle_classes": ["bicycle", "car", "motorcycle", "bus", "truck"],
    },
    "processing": {
        "max_fps": 3.0,
        "stream_fps": 15.0,
        "max_stream_clients": 6,
    },
    "lanes": {
        "north": {
            "name": "North approach",
            "region": [[0.25, 0.0], [0.75, 0.0], [0.75, 0.5], [0.25, 0.5]],
        },
        "east": {
            "name": "East approach",
            "region": [[0.75, 0.25], [1.0, 0.25], [1.0, 0.75], [0.75, 0.75]],
        },
        "south": {
            "name": "South approach",
            "region": [[0.25, 0.5], [0.75, 0.5], [0.75, 1.0], [0.25, 1.0]],
        },
        "west": {
            "name": "West approach",
            "region": [[0.0, 0.25], [0.25, 0.25], [0.25, 0.75], [0.0, 0.75]],
        },
    },
    "stopline": {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {}},
    "signal": {
        "min_green": 8,
        "max_green": 45,
        "yellow": 3,
        "all_red": 1,
        "adaptive": True,
    },
    "violations": {
        "red_light": True,
        "footpath": True,
        "cooldown_seconds": 8,
        "min_confidence": 0.4,
    },
    "footpath_regions": {},
    "database": {"path": "data/traffic.db"},
    "logging": {"level": "INFO", "dir": "logs"},
    "uploads": {
        "dir": "uploads",
        "output_dir": "output",
        "max_mb": 200,
        "detection_interval": 2,
        "max_workers": 1,
        "max_queue_size": 4,
        "max_frames": 900,
        "max_duration_seconds": 60,
        "output_retention_hours": 24,
        "max_output_files": 50,
        "max_output_mb": 500,
    },
    "retention": {"days": 90, "purge_on_start": False},
    "alerts": {
        "queue_size": 256,
        "timeout_seconds": 5.0,
        "max_retries": 3,
        "backoff_seconds": 0.5,
        "allow_private_urls": False,
        "signing_secret": "",
    },
    "security": {
        "host": "127.0.0.1",
        "port": 5000,
        "secret_key": "",
        "api_key": "",
        "session_hours": 8,
        "max_login_attempts": 5,
        "login_window_seconds": 300,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def project_path(value: str | os.PathLike) -> Path:
    """Resolve a path relative to the project root (absolute paths pass through)."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _apply_env(config: dict) -> dict:
    """Apply deployment environment overrides."""
    mapping = {
        "TRAFFIC_CAMERA_SOURCE": ("camera_source", str),
        "TRAFFIC_DETECTION_INTERVAL": ("detection_interval", int),
        "TRAFFIC_MODEL": ("models.detector", str),
        "TRAFFIC_CONFIDENCE": ("models.confidence", float),
        "TRAFFIC_DEVICE": ("models.device", str),
        "TRAFFIC_HOST": ("security.host", str),
        "TRAFFIC_PORT": ("security.port", int),
        "TRAFFIC_SECRET_KEY": ("security.secret_key", str),
        "TRAFFIC_API_KEY": ("security.api_key", str),
        "TRAFFIC_DB_PATH": ("database.path", str),
        "TRAFFIC_LOG_LEVEL": ("logging.level", str),
    }
    for env_name, (dotted, caster) in mapping.items():
        raw = _env(env_name)
        if raw is None:
            continue
        node = config
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        try:
            node[parts[-1]] = caster(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{env_name} has invalid value {raw!r}: {exc}") from exc
    return config


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_polygon(
    points: Any,
    field_prefix: str,
    errors: list[dict[str, str]],
) -> list[list[float]] | None:
    if not isinstance(points, list) or len(points) < 3:
        errors.append({"field": field_prefix, "message": f"{field_prefix} needs a polygon with at least 3 points"})
        return None
    normalized_points: list[list[float]] = []
    valid = True
    for idx, point in enumerate(points):
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            errors.append({"field": f"{field_prefix}[{idx}]", "message": f"{field_prefix} has an invalid point: {point!r}"})
            valid = False
            continue
        x, y = point
        if not (_is_number(x) and _is_number(y)):
            errors.append({"field": f"{field_prefix}[{idx}]", "message": f"{field_prefix} point {idx} coordinates must be numbers"})
            valid = False
            continue
        fx, fy = float(x), float(y)
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            errors.append(
                {
                    "field": f"{field_prefix}[{idx}]",
                    "message": f"{field_prefix} point {idx} coordinates must be normalized within [0.0, 1.0]",
                }
            )
            valid = False
            continue
        normalized_points.append([round(fx, 4), round(fy, 4)])
    return normalized_points if valid else None


def validate_zones(
    lanes: Any,
    stopline: Any = None,
    footpath_regions: Any = None,
) -> dict[str, Any]:
    """Validate and normalize ``lanes``, ``stopline``, and ``footpath_regions``.

    Raises :class:`ConfigValidationError` with field-level details on failure.
    """
    errors: list[dict[str, str]] = []
    norm_lanes: dict[str, dict[str, Any]] = {}
    active_lanes = 0

    if not isinstance(lanes, dict) or not lanes:
        errors.append({"field": "lanes", "message": "lanes must be a non-empty object"})
    else:
        for raw_lane, info in lanes.items():
            lane = str(raw_lane).strip() if isinstance(raw_lane, str) else ""
            if not lane:
                errors.append({"field": "lanes", "message": "lane identifiers must be non-empty strings"})
                continue
            if not isinstance(info, dict):
                errors.append({"field": f"lanes.{lane}", "message": f"lane {lane!r} must be an object"})
                continue
            enabled = info.get("enabled", True)
            if not isinstance(enabled, bool):
                errors.append({"field": f"lanes.{lane}.enabled", "message": f"lane {lane!r} enabled flag must be a boolean"})
                continue
            name = info.get("name", lane)
            if not isinstance(name, str) or not name.strip():
                name = lane
            pts = _validate_polygon(info.get("region"), f"lanes.{lane}.region", errors)
            if pts is not None:
                norm_lanes[lane] = {
                    "name": name.strip(),
                    "region": pts,
                    "enabled": enabled,
                }
                if enabled:
                    active_lanes += 1
        if norm_lanes and active_lanes == 0:
            errors.append({"field": "lanes", "message": "at least one lane must be enabled"})

    norm_stopline: dict[str, Any] = {
        "enabled": True,
        "y": 0.6,
        "lane": next((k for k, v in norm_lanes.items() if v.get("enabled", True)), "south"),
        "y_by_lane": {},
    }
    if stopline is not None:
        if not isinstance(stopline, dict):
            errors.append({"field": "stopline", "message": "stopline must be an object"})
        else:
            sl_enabled = stopline.get("enabled", True)
            if not isinstance(sl_enabled, bool):
                errors.append({"field": "stopline.enabled", "message": "stopline.enabled must be a boolean"})
            sl_y = stopline.get("y", 0.6)
            if not _is_number(sl_y) or not (0.0 <= float(sl_y) <= 1.0):
                errors.append({"field": "stopline.y", "message": "stopline.y must be a number within [0.0, 1.0]"})
            else:
                sl_y = round(float(sl_y), 4)
            sl_lane = stopline.get("lane", norm_stopline["lane"])
            if not isinstance(sl_lane, str) or not sl_lane.strip():
                errors.append({"field": "stopline.lane", "message": "stopline.lane must be a non-empty string"})
            else:
                sl_lane = sl_lane.strip()
            raw_by_lane = stopline.get("y_by_lane", {})
            norm_by_lane: dict[str, float] = {}
            if raw_by_lane is None:
                raw_by_lane = {}
            if not isinstance(raw_by_lane, dict):
                errors.append({"field": "stopline.y_by_lane", "message": "stopline.y_by_lane must be an object"})
            else:
                for k, v in raw_by_lane.items():
                    lane_key = str(k).strip() if isinstance(k, str) else ""
                    if not lane_key:
                        errors.append({"field": "stopline.y_by_lane", "message": "stopline.y_by_lane keys must be non-empty strings"})
                        continue
                    if not _is_number(v) or not (0.0 <= float(v) <= 1.0):
                        errors.append(
                            {
                                "field": f"stopline.y_by_lane.{lane_key}",
                                "message": f"stopline.y_by_lane.{lane_key} must be a number within [0.0, 1.0]",
                            }
                        )
                        continue
                    norm_by_lane[lane_key] = round(float(v), 4)
            if not errors or (isinstance(sl_enabled, bool) and _is_number(sl_y)):
                norm_stopline = {
                    "enabled": bool(sl_enabled) if isinstance(sl_enabled, bool) else True,
                    "y": float(sl_y) if _is_number(sl_y) else 0.6,
                    "lane": sl_lane if isinstance(sl_lane, str) and sl_lane else norm_stopline["lane"],
                    "y_by_lane": norm_by_lane,
                }

    norm_footpaths: dict[str, dict[str, Any]] = {}
    if footpath_regions is not None:
        if not isinstance(footpath_regions, dict):
            errors.append({"field": "footpath_regions", "message": "footpath_regions must be an object"})
        else:
            for raw_name, entry in footpath_regions.items():
                zone_id = str(raw_name).strip() if isinstance(raw_name, str) else ""
                if not zone_id:
                    errors.append({"field": "footpath_regions", "message": "footpath region identifiers must be non-empty strings"})
                    continue
                if isinstance(entry, list):
                    pts = _validate_polygon(entry, f"footpath_regions.{zone_id}", errors)
                    if pts is not None:
                        norm_footpaths[zone_id] = {"name": zone_id, "region": pts, "enabled": True}
                elif isinstance(entry, dict):
                    enabled = entry.get("enabled", True)
                    if not isinstance(enabled, bool):
                        errors.append(
                            {
                                "field": f"footpath_regions.{zone_id}.enabled",
                                "message": f"footpath_regions.{zone_id}.enabled must be a boolean",
                            }
                        )
                        continue
                    display_name = entry.get("name", zone_id)
                    if not isinstance(display_name, str) or not display_name.strip():
                        display_name = zone_id
                    pts = _validate_polygon(entry.get("region"), f"footpath_regions.{zone_id}.region", errors)
                    if pts is not None:
                        norm_footpaths[zone_id] = {
                            "name": display_name.strip(),
                            "region": pts,
                            "enabled": enabled,
                        }
                else:
                    errors.append(
                        {
                            "field": f"footpath_regions.{zone_id}",
                            "message": f"footpath_regions.{zone_id} must be a polygon list or object",
                        }
                    )

    if errors:
        raise ConfigValidationError("; ".join(item["message"] for item in errors), field_errors=errors)

    return {
        "lanes": norm_lanes,
        "stopline": norm_stopline,
        "footpath_regions": norm_footpaths,
    }


def _validate(config: dict) -> None:
    if not isinstance(config.get("resolution"), (list, tuple)) or len(config["resolution"]) != 2:
        raise ConfigError("resolution must be [width, height]")
    if int(config["resolution"][0]) <= 0 or int(config["resolution"][1]) <= 0:
        raise ConfigError("resolution values must be positive")
    if int(config.get("fps", 0)) <= 0:
        raise ConfigError("fps must be positive")
    if int(config.get("detection_interval", 0)) < 1:
        raise ConfigError("detection_interval must be >= 1")

    validate_zones(
        config.get("lanes"),
        config.get("stopline"),
        config.get("footpath_regions", {}),
    )

    signal = config.get("signal", {})
    if not (1 <= int(signal.get("min_green", 0)) <= int(signal.get("max_green", 0))):
        raise ConfigError("signal.min_green must be >= 1 and <= max_green")
    if int(signal.get("yellow", 0)) < 1 or int(signal.get("all_red", 0)) < 0:
        raise ConfigError("signal.yellow must be >= 1 and all_red >= 0")

    model = config.get("models", {}).get("detector")
    if not isinstance(model, str) or not model:
        raise ConfigError("models.detector must be a model path or name")


def resolve_config_path(path: str | os.PathLike | None = None) -> Path:
    """Resolve the configuration JSON path using the same rules as ``load_config``."""
    return Path(path) if path else project_path(_env("TRAFFIC_CONFIG", "config/system_config.json"))


def load_config(path: str | os.PathLike | None = None) -> dict:
    """Load, merge, validate and return the effective configuration."""
    config_path = resolve_config_path(path)
    loaded: dict[str, Any] = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"{config_path} must contain a JSON object")

    config = _apply_env(_deep_merge(DEFAULTS, loaded))
    _validate(config)

    # Normalise numeric types coming from JSON.
    config["fps"] = int(config["fps"])
    config["detection_interval"] = int(config["detection_interval"])
    config["resolution"] = [int(config["resolution"][0]), int(config["resolution"][1])]
    return config


def save_zone_config(zones: dict[str, Any], path: str | os.PathLike | None = None) -> dict[str, Any]:
    """Validate and atomically merge zone updates into the configuration file.

    Only ``lanes``, ``stopline``, and ``footpath_regions`` are updated on disk;
    all other settings (including secrets and camera credentials) are preserved
    verbatim from the existing JSON file.
    """
    if not isinstance(zones, dict):
        raise ConfigValidationError("payload must be a JSON object", field_errors=[{"field": "body", "message": "payload must be a JSON object"}])

    normalized = validate_zones(
        zones.get("lanes"),
        zones.get("stopline"),
        zones.get("footpath_regions", {}),
    )

    config_path = resolve_config_path(path)
    existing: dict[str, Any] = {}
    if config_path.exists():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{config_path} must contain a JSON object")
        existing = raw

    merged = copy.deepcopy(existing)
    merged["lanes"] = copy.deepcopy(normalized["lanes"])
    merged["stopline"] = copy.deepcopy(normalized["stopline"])
    merged["footpath_regions"] = copy.deepcopy(normalized["footpath_regions"])

    config_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(merged, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(config_path.parent),
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, config_path)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    return normalized


def resolve_model_path(config: dict) -> Path | None:
    """Return the first existing model file, or None when nothing is available."""
    models = config.get("models", {})
    for key in ("detector", "fallback"):
        raw = models.get(key)
        if not raw:
            continue
        path = project_path(raw)
        if path.exists():
            return path
    return None


class StoplineConfig(NamedTuple):
    """Parsed stopline configuration values."""

    enabled: bool
    y: float
    lane: str
    y_by_lane: dict[str, float]


def parse_stopline_config(
    config: dict,
    default_y: float = DEFAULTS["stopline"]["y"],
) -> StoplineConfig:
    """Parse stopline settings from a config dict with an optional fallback Y."""
    stopline = config.get("stopline") or {}
    enabled = bool(stopline.get("enabled", DEFAULTS["stopline"]["enabled"]))
    raw_y = stopline.get("y")
    y = float(default_y if raw_y is None else raw_y)
    lane = str(stopline.get("lane") or DEFAULTS["stopline"]["lane"])
    y_by_lane = {
        str(lane_id): float(value)
        for lane_id, value in (stopline.get("y_by_lane") or {}).items()
    }
    return StoplineConfig(enabled=enabled, y=y, lane=lane, y_by_lane=y_by_lane)


def active_stoplines(
    y_by_lane: dict[str, float] | None,
    default_lane: str,
    default_y: float,
) -> dict[str, float]:
    """Return configured per-lane stop lines or fall back to the single default line."""
    return dict(y_by_lane) if y_by_lane else {default_lane: default_y}


def stopline_y_to_pixels(value: float, height: int) -> float:
    """Convert a normalized [0, 1] stop-line Y coordinate to pixels, or keep pixel values."""
    coord = float(value)
    return coord * height if 0 <= coord <= 1 else coord


def _mask_userinfo(userinfo: str) -> str:
    """Mask embedded credentials in URL userinfo."""
    if ":" in userinfo:
        username, _, _ = userinfo.partition(":")
        if username:
            return f"{username}:***"
    return "***"


def redact_source(source: Any) -> Any:
    """Redact embedded URL credentials from a camera source while preserving non-URLs."""
    if not isinstance(source, str) or "://" not in source:
        return source

    parsed = urlsplit(source)
    if not parsed.scheme:
        return source

    if "@" in parsed.netloc:
        userinfo, hostport = parsed.netloc.rsplit("@", 1)
        redacted_netloc = f"{_mask_userinfo(userinfo)}@{hostport}"
        return urlunsplit((parsed.scheme, redacted_netloc, parsed.path, parsed.query, parsed.fragment))

    # Handle unencoded '/' inside a URL password (e.g. rtsp://user:pa/ss@host:554/live),
    # which causes urlsplit to split the authority at '/' and leave '@' in parsed.path.
    if ":" in parsed.netloc and "@" in parsed.path:
        invalid_port = False
        try:
            _ = parsed.port
        except ValueError:
            invalid_port = True
        if invalid_port:
            combined = f"{parsed.netloc}{parsed.path}"
            userinfo, rest = combined.rsplit("@", 1)
            hostport, sep, path_tail = rest.partition("/")
            new_path = f"/{path_tail}" if sep else ""
            redacted_netloc = f"{_mask_userinfo(userinfo)}@{hostport}"
            return urlunsplit((parsed.scheme, redacted_netloc, new_path, parsed.query, parsed.fragment))

    return source


def redact(config: dict) -> dict:
    """Return a copy safe to log or display (secrets masked)."""
    safe = copy.deepcopy(config)
    if "camera_source" in safe:
        safe["camera_source"] = redact_source(safe["camera_source"])
    security = safe.get("security", {})
    for key in ("secret_key", "api_key"):
        if security.get(key):
            security[key] = "***"
    alerts = safe.get("alerts")
    if isinstance(alerts, dict):
        for key in ("signing_secret", "webhook_secret", "secret"):
            if alerts.get(key):
                alerts[key] = "***"
        rules = alerts.get("rules")
        if isinstance(rules, list):
            for rule in rules:
                if isinstance(rule, dict) and rule.get("secret"):
                    rule["secret"] = "***"
    return safe
