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
import ipaddress
import json
import os
import re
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

    config = _apply_env(_deep_merge(DEFAULTS, loaded))
    _validate(config)

    # Normalise numeric types coming from JSON.
    config["fps"] = int(config["fps"])
    config["detection_interval"] = int(config["detection_interval"])
    config["resolution"] = [int(config["resolution"][0]), int(config["resolution"][1])]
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


_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _mask_userinfo(userinfo: str) -> str:
    """Mask embedded credentials in URL userinfo."""
    if ":" in userinfo:
        username, _, _ = userinfo.partition(":")
        if username:
            return f"{username}:***"
    return "***"


def _parse_hostport(candidate: str) -> tuple[str, int | None, bool] | None:
    """Parse a URL ``host[:port]`` candidate into ``(host, port, is_ip)``."""
    if not candidate or any(ch.isspace() for ch in candidate):
        return None

    if candidate.startswith("["):
        end = candidate.find("]")
        if end == -1:
            return None
        host = candidate[1:end]
        rest = candidate[end + 1 :]
        port: int | None = None
        if rest:
            if not rest.startswith(":"):
                return None
            port_str = rest[1:]
            if not (port_str.isascii() and port_str.isdigit()):
                return None
            port = int(port_str)
            if port > 65535:
                return None
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        return (host, port, True)

    host, sep, port_str = candidate.partition(":")
    if not host:
        return None
    port = None
    if sep:
        if not (port_str.isascii() and port_str.isdigit()):
            return None
        port = int(port_str)
        if port > 65535:
            return None

    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        pass
    else:
        return (host, port, True)

    trimmed = host.removesuffix(".")
    if not trimmed or len(trimmed) > 253:
        return None
    if any(not _HOST_LABEL_RE.match(label) for label in trimmed.split(".")):
        return None
    return (host, port, False)


def _is_strong_hostport(parsed_hp: tuple[str, int | None, bool]) -> bool:
    """Return True for unambiguous host authorities (IP, explicit port, FQDN, or localhost)."""
    host, port, is_ip = parsed_hp
    return is_ip or port is not None or "." in host or host.lower() == "localhost"


def _split_authority_tail(after_at: str) -> tuple[str, str]:
    """Split text after ``@`` into ``(hostport, suffix)`` at the first ``/``, ``?``, or ``#``."""
    end = len(after_at)
    for delim in ("/", "?", "#"):
        idx = after_at.find(delim)
        if idx != -1 and idx < end:
            end = idx
    return after_at[:end], after_at[end:]


def _find_credential_split(rest: str, *, require_strong: bool) -> tuple[str, str, str] | None:
    """Find the rightmost ``@`` in *rest* that precedes a valid host authority."""
    search_end = len(rest)
    while True:
        at_idx = rest.rfind("@", 0, search_end)
        if at_idx == -1:
            return None
        userinfo = rest[:at_idx]
        hostport, suffix = _split_authority_tail(rest[at_idx + 1 :])
        hp = _parse_hostport(hostport)
        if hp is not None and (not require_strong or _is_strong_hostport(hp)):
            return (userinfo, hostport, suffix)
        search_end = at_idx


def redact_source(source: Any) -> Any:
    """Redact embedded URL credentials from a camera source while preserving non-URLs."""
    if not isinstance(source, str) or "://" not in source:
        return source

    parsed = urlsplit(source)
    if not parsed.scheme:
        return source

    _, _, rest = source.partition("://")
    if "@" not in rest:
        return source

    if "@" in parsed.netloc:
        userinfo, hostport = parsed.netloc.rsplit("@", 1)
        hp = _parse_hostport(hostport)
        if hp is not None and _is_strong_hostport(hp):
            redacted_netloc = f"{_mask_userinfo(userinfo)}@{hostport}"
            return urlunsplit((parsed.scheme, redacted_netloc, parsed.path, parsed.query, parsed.fragment))

        # Password may contain '@' alongside '?', '#', or '/' causing urlsplit to stop early.
        later_match = _find_credential_split(rest, require_strong=True)
        if later_match is not None:
            userinfo, hostport, suffix = later_match
            return f"{parsed.scheme}://{_mask_userinfo(userinfo)}@{hostport}{suffix}"

        redacted_netloc = f"{_mask_userinfo(userinfo)}@{hostport}"
        return urlunsplit((parsed.scheme, redacted_netloc, parsed.path, parsed.query, parsed.fragment))

    # '@' is outside parsed.netloc (in path, query, or fragment). Only redact when
    # parsed.netloc has a ':' (potential user:pass prefix).
    if ":" not in parsed.netloc:
        return source

    netloc_hp = _parse_hostport(parsed.netloc)
    if netloc_hp is not None:
        # An IP literal in parsed.netloc (e.g. http://127.0.0.1:8080/users/@alice/feed)
        # is a real host, not credentials.
        if netloc_hp[2]:
            return source
        # For non-IP host:port prefixes (e.g. camuser:1234/pass@127.0.0.1:554/live),
        # require a strong host authority after '@'.
        match = _find_credential_split(rest, require_strong=True)
    else:
        # parsed.netloc is not a valid host:port (e.g. camuser:p?pass@host or :1234/pass@host).
        match = _find_credential_split(rest, require_strong=True) or _find_credential_split(
            rest, require_strong=False
        )

    if match is None:
        return source

    userinfo, hostport, suffix = match
    return f"{parsed.scheme}://{_mask_userinfo(userinfo)}@{hostport}{suffix}"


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
