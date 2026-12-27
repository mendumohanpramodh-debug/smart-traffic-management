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
import os
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigError(ValueError):
    """Raised when the configuration is structurally invalid."""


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
        "max_concurrent_streams": 4,
        "max_streams_per_user": 2,
        "max_stream_seconds": 600,
        "stream_idle_seconds": 30,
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
        "TRAFFIC_UPLOAD_MAX_WORKERS": ("uploads.max_workers", int),
        "TRAFFIC_MAX_CONCURRENT_STREAMS": ("processing.max_concurrent_streams", int),
        "TRAFFIC_MAX_STREAMS_PER_USER": ("processing.max_streams_per_user", int),
        "TRAFFIC_MAX_STREAM_SECONDS": ("processing.max_stream_seconds", float),
        "TRAFFIC_STREAM_IDLE_SECONDS": ("processing.stream_idle_seconds", float),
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


def _validate(config: dict) -> None:
    if not isinstance(config.get("resolution"), (list, tuple)) or len(config["resolution"]) != 2:
        raise ConfigError("resolution must be [width, height]")
    if int(config["resolution"][0]) <= 0 or int(config["resolution"][1]) <= 0:
        raise ConfigError("resolution values must be positive")
    if int(config.get("fps", 0)) <= 0:
        raise ConfigError("fps must be positive")
    if int(config.get("detection_interval", 0)) < 1:
        raise ConfigError("detection_interval must be >= 1")

    lanes = config.get("lanes")
    if not isinstance(lanes, dict) or not lanes:
        raise ConfigError("lanes must be a non-empty object")
    for lane, info in lanes.items():
        region = info.get("region") if isinstance(info, dict) else None
        if not isinstance(region, list) or len(region) < 3:
            raise ConfigError(f"lane {lane!r} needs a polygon with at least 3 points")
        for point in region:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise ConfigError(f"lane {lane!r} has an invalid point: {point!r}")

    signal = config.get("signal", {})
    if not (1 <= int(signal.get("min_green", 0)) <= int(signal.get("max_green", 0))):
        raise ConfigError("signal.min_green must be >= 1 and <= max_green")
    if int(signal.get("yellow", 0)) < 1 or int(signal.get("all_red", 0)) < 0:
        raise ConfigError("signal.yellow must be >= 1 and all_red >= 0")

    model = config.get("models", {}).get("detector")
    if not isinstance(model, str) or not model:
        raise ConfigError("models.detector must be a model path or name")

    uploads = config.get("uploads", {})
    if int(uploads.get("max_workers", 1)) < 1:
        raise ConfigError("uploads.max_workers must be >= 1")

    processing = config.get("processing", {})
    try:
        max_streams = int(processing.get("max_concurrent_streams", 0))
        max_per_user = int(processing.get("max_streams_per_user", 0))
        max_stream_secs = float(processing.get("max_stream_seconds", 0))
        idle_secs = float(processing.get("stream_idle_seconds", 0))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"processing stream limits must be numeric: {exc}") from exc
    if max_streams < 1:
        raise ConfigError("processing.max_concurrent_streams must be >= 1")
    if max_per_user < 1:
        raise ConfigError("processing.max_streams_per_user must be >= 1")
    if max_per_user > max_streams:
        raise ConfigError("processing.max_streams_per_user must be <= processing.max_concurrent_streams")
    if max_stream_secs <= 0:
        raise ConfigError("processing.max_stream_seconds must be > 0")
    if idle_secs <= 0:
        raise ConfigError("processing.stream_idle_seconds must be > 0")


def load_config(path: str | os.PathLike | None = None) -> dict:
    """Load, merge, validate and return the effective configuration."""
    config_path = Path(path) if path else project_path(_env("TRAFFIC_CONFIG", "config/system_config.json"))
    loaded: dict[str, Any] = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"{config_path} must contain a JSON object")

    merged = _deep_merge(DEFAULTS, loaded)
    # Backward-compatible fallback alias for processing.max_stream_clients (from PR #24).
    loaded_proc = loaded.get("processing")
    if (
        isinstance(loaded_proc, dict)
        and "max_stream_clients" in loaded_proc
        and "max_concurrent_streams" not in loaded_proc
    ):
        merged.setdefault("processing", {})["max_concurrent_streams"] = loaded_proc["max_stream_clients"]
    config = _apply_env(merged)
    _validate(config)

    # Normalise numeric types coming from JSON.
    config["fps"] = int(config["fps"])
    config["detection_interval"] = int(config["detection_interval"])
    config["resolution"] = [int(config["resolution"][0]), int(config["resolution"][1])]
    config.setdefault("uploads", {})["max_workers"] = int(config["uploads"].get("max_workers", 1))
    processing = config["processing"]
    processing["max_concurrent_streams"] = int(processing["max_concurrent_streams"])
    processing["max_stream_clients"] = processing["max_concurrent_streams"]
    processing["max_streams_per_user"] = int(processing["max_streams_per_user"])
    processing["max_stream_seconds"] = float(processing["max_stream_seconds"])
    processing["stream_idle_seconds"] = float(processing["stream_idle_seconds"])
    return config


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
