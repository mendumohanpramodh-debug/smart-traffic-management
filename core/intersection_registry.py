"""Standalone, stdlib-only multi-intersection and camera registry store.

Provides immutable, validated configuration models (:class:`CameraConfig`,
:class:`IntersectionConfig`) and a thread-safe, JSON file-backed registry
(:class:`IntersectionRegistry`) with atomic persistence and credential
redaction for camera stream URLs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "SLUG_PATTERN",
    "CameraConfig",
    "IntersectionConfig",
    "IntersectionRegistry",
    "redact_source",
]

SLUG_PATTERN = re.compile(r"\A[a-z0-9_-]+\Z")
SCHEMA_VERSION = 1


def _validate_slug(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not SLUG_PATTERN.fullmatch(value):
        raise ValueError(
            f"{field_name} must be a non-empty slug matching [a-z0-9_-]+, got {value!r}"
        )
    return value


def _validate_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _validate_coordinate(
    value: Any, field_name: str, *, min_value: float, max_value: float
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number or None, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or not (min_value <= numeric <= max_value):
        raise ValueError(
            f"{field_name} must be between {min_value} and {max_value}, got {value!r}"
        )
    return numeric


def _mask_userinfo(userinfo: str) -> str:
    """Mask embedded credentials in URL userinfo."""
    if ":" in userinfo:
        username, _, _ = userinfo.partition(":")
        if username:
            return f"{username}:***"
    return "***"


def redact_source(source: str | int) -> str | int:
    """Redact embedded URL credentials from a camera source while preserving non-URLs."""
    if not isinstance(source, str) or "://" not in source:
        return source

    parsed = urlsplit(source)
    if not parsed.scheme:
        return source

    if "@" in parsed.netloc:
        userinfo, hostport = parsed.netloc.rsplit("@", 1)
        redacted_netloc = f"{_mask_userinfo(userinfo)}@{hostport}"
        return urlunsplit(
            (parsed.scheme, redacted_netloc, parsed.path, parsed.query, parsed.fragment)
        )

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
            return urlunsplit(
                (parsed.scheme, redacted_netloc, new_path, parsed.query, parsed.fragment)
            )

    return source


@dataclass(frozen=True)
class CameraConfig:
    """Immutable configuration for a single camera feed attached to an intersection."""

    camera_id: str
    source: str | int
    fps_target: float = 15.0
    resolution: tuple[int, int] = (1280, 720)
    enabled: bool = True
    role: str = "primary"

    def __post_init__(self) -> None:
        _validate_slug(self.camera_id, "camera_id")

        if isinstance(self.source, bool):
            raise ValueError(f"source must be a non-empty string or non-negative int, got {self.source!r}")
        if isinstance(self.source, int):
            if self.source < 0:
                raise ValueError(f"source device index must be >= 0, got {self.source!r}")
        elif isinstance(self.source, str):
            if not self.source.strip():
                raise ValueError("source must be a non-empty string")
        else:
            raise ValueError(
                f"source must be a non-empty string or non-negative int, got {self.source!r}"
            )

        if isinstance(self.fps_target, bool) or not isinstance(self.fps_target, (int, float)):
            raise ValueError(f"fps_target must be a positive number, got {self.fps_target!r}")
        fps = float(self.fps_target)
        if not math.isfinite(fps) or fps <= 0.0:
            raise ValueError(f"fps_target must be finite and > 0, got {self.fps_target!r}")
        object.__setattr__(self, "fps_target", fps)

        if not isinstance(self.resolution, (tuple, list)) or len(self.resolution) != 2:
            raise ValueError(
                f"resolution must be a (width, height) pair of positive ints, got {self.resolution!r}"
            )
        width, height = self.resolution
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or width <= 0
            or height <= 0
        ):
            raise ValueError(
                f"resolution values must be positive integers, got {self.resolution!r}"
            )
        object.__setattr__(self, "resolution", (width, height))

        if not isinstance(self.enabled, bool):
            raise ValueError(f"enabled must be a bool, got {self.enabled!r}")

        _validate_non_empty_str(self.role, "role")

    def safe_source(self) -> str | int:
        """Return ``source`` with any embedded URL credentials redacted."""
        return redact_source(self.source)

    def to_dict(self, *, redact_credentials: bool = True) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary (redacts URL credentials by default)."""
        return {
            "camera_id": self.camera_id,
            "source": self.safe_source() if redact_credentials else self.source,
            "fps_target": self.fps_target,
            "resolution": [self.resolution[0], self.resolution[1]],
            "enabled": self.enabled,
            "role": self.role,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CameraConfig:
        """Construct a validated :class:`CameraConfig` from a dictionary."""
        if not isinstance(data, Mapping):
            raise ValueError(f"camera entry must be a mapping, got {type(data).__name__}")
        for required in ("camera_id", "source"):
            if required not in data:
                raise ValueError(f"camera entry is missing required field {required!r}")
        raw_res = data.get("resolution", (1280, 720))
        resolution = tuple(raw_res) if isinstance(raw_res, list) else raw_res
        return cls(
            camera_id=data["camera_id"],
            source=data["source"],
            fps_target=data.get("fps_target", 15.0),
            resolution=resolution,
            enabled=data.get("enabled", True),
            role=data.get("role", "primary"),
        )


@dataclass(frozen=True)
class IntersectionConfig:
    """Immutable configuration for a monitored traffic intersection."""

    intersection_id: str
    name: str
    region: str
    lanes: tuple[str, ...] = ("lane_1", "lane_2", "lane_3", "lane_4")
    latitude: float | None = None
    longitude: float | None = None
    cameras: tuple[CameraConfig, ...] = ()
    tags: tuple[str, ...] = ()
    enabled: bool = True

    def __post_init__(self) -> None:
        _validate_slug(self.intersection_id, "intersection_id")
        _validate_non_empty_str(self.name, "name")
        _validate_non_empty_str(self.region, "region")

        if not isinstance(self.lanes, (tuple, list)) or len(self.lanes) == 0:
            raise ValueError("lanes must be a non-empty tuple or list of lane names")
        normalized_lanes: list[str] = []
        seen_lanes: set[str] = set()
        for lane in self.lanes:
            _validate_non_empty_str(lane, "lane")
            if lane in seen_lanes:
                raise ValueError(f"lanes must not contain duplicates: {lane!r}")
            seen_lanes.add(lane)
            normalized_lanes.append(lane)
        object.__setattr__(self, "lanes", tuple(normalized_lanes))

        lat = _validate_coordinate(
            self.latitude, "latitude", min_value=-90.0, max_value=90.0
        )
        lon = _validate_coordinate(
            self.longitude, "longitude", min_value=-180.0, max_value=180.0
        )
        object.__setattr__(self, "latitude", lat)
        object.__setattr__(self, "longitude", lon)

        if not isinstance(self.cameras, (tuple, list)):
            raise ValueError("cameras must be a tuple or list of CameraConfig instances")
        normalized_cameras: list[CameraConfig] = []
        seen_camera_ids: set[str] = set()
        for camera in self.cameras:
            if not isinstance(camera, CameraConfig):
                raise ValueError(
                    f"cameras entries must be CameraConfig instances, got {type(camera).__name__}"
                )
            if camera.camera_id in seen_camera_ids:
                raise ValueError(
                    f"duplicate camera_id {camera.camera_id!r} in intersection {self.intersection_id!r}"
                )
            seen_camera_ids.add(camera.camera_id)
            normalized_cameras.append(camera)
        object.__setattr__(self, "cameras", tuple(normalized_cameras))

        if not isinstance(self.tags, (tuple, list)):
            raise ValueError("tags must be a tuple or list of non-empty strings")
        normalized_tags: list[str] = []
        for tag in self.tags:
            _validate_non_empty_str(tag, "tag")
            normalized_tags.append(tag)
        object.__setattr__(self, "tags", tuple(normalized_tags))

        if not isinstance(self.enabled, bool):
            raise ValueError(f"enabled must be a bool, got {self.enabled!r}")

    def to_dict(self, *, redact_credentials: bool = True) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary (redacts camera credentials by default)."""
        return {
            "intersection_id": self.intersection_id,
            "name": self.name,
            "region": self.region,
            "lanes": list(self.lanes),
            "latitude": self.latitude,
            "longitude": self.longitude,
            "cameras": [
                cam.to_dict(redact_credentials=redact_credentials) for cam in self.cameras
            ],
            "tags": list(self.tags),
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IntersectionConfig:
        """Construct a validated :class:`IntersectionConfig` from a dictionary."""
        if not isinstance(data, Mapping):
            raise ValueError(
                f"intersection entry must be a mapping, got {type(data).__name__}"
            )
        for required in ("intersection_id", "name", "region"):
            if required not in data:
                raise ValueError(
                    f"intersection entry is missing required field {required!r}"
                )

        raw_cameras = data.get("cameras", ())
        if not isinstance(raw_cameras, (tuple, list)):
            raise ValueError("cameras must be a list of camera objects")
        cameras = tuple(
            cam if isinstance(cam, CameraConfig) else CameraConfig.from_dict(cam)
            for cam in raw_cameras
        )

        raw_lanes = data.get("lanes", ("lane_1", "lane_2", "lane_3", "lane_4"))
        lanes = tuple(raw_lanes) if isinstance(raw_lanes, list) else raw_lanes

        raw_tags = data.get("tags", ())
        tags = tuple(raw_tags) if isinstance(raw_tags, list) else raw_tags

        return cls(
            intersection_id=data["intersection_id"],
            name=data["name"],
            region=data["region"],
            lanes=lanes,
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            cameras=cameras,
            tags=tags,
            enabled=data.get("enabled", True),
        )


class IntersectionRegistry:
    """Thread-safe in-memory and JSON file-backed intersection registry."""

    def __init__(self, initial: Iterable[IntersectionConfig] = ()) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, IntersectionConfig] = {}
        for intersection in initial:
            self.register(intersection)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def __contains__(self, intersection_id: object) -> bool:
        if not isinstance(intersection_id, str):
            return False
        with self._lock:
            return intersection_id in self._items

    def register(self, intersection: IntersectionConfig) -> IntersectionConfig:
        """Register a new intersection; raises :class:`ValueError` if ID already exists."""
        if not isinstance(intersection, IntersectionConfig):
            raise TypeError(
                f"expected IntersectionConfig, got {type(intersection).__name__}"
            )
        with self._lock:
            if intersection.intersection_id in self._items:
                raise ValueError(
                    f"intersection {intersection.intersection_id!r} is already registered"
                )
            self._items[intersection.intersection_id] = intersection
            return intersection

    def get(self, intersection_id: str) -> IntersectionConfig | None:
        """Return the intersection for ``intersection_id``, or ``None`` if absent."""
        with self._lock:
            return self._items.get(intersection_id)

    def update(self, intersection: IntersectionConfig) -> IntersectionConfig:
        """Replace an existing intersection; raises :class:`KeyError` if not registered."""
        if not isinstance(intersection, IntersectionConfig):
            raise TypeError(
                f"expected IntersectionConfig, got {type(intersection).__name__}"
            )
        with self._lock:
            if intersection.intersection_id not in self._items:
                raise KeyError(
                    f"intersection {intersection.intersection_id!r} not found"
                )
            self._items[intersection.intersection_id] = intersection
            return intersection

    def remove(self, intersection_id: str) -> IntersectionConfig:
        """Remove and return an intersection; raises :class:`KeyError` if not registered."""
        with self._lock:
            if intersection_id not in self._items:
                raise KeyError(f"intersection {intersection_id!r} not found")
            return self._items.pop(intersection_id)

    def list_all(
        self,
        *,
        region: str | None = None,
        tag: str | None = None,
        enabled_only: bool = False,
    ) -> list[IntersectionConfig]:
        """Return registered intersections matching optional filters, sorted by ID."""
        with self._lock:
            items = list(self._items.values())

        result = [
            item
            for item in items
            if (region is None or item.region == region)
            and (tag is None or tag in item.tags)
            and (not enabled_only or item.enabled)
        ]
        result.sort(key=lambda item: item.intersection_id)
        return result

    def save_json(
        self,
        path: str | os.PathLike[str],
        *,
        redact_credentials: bool = False,
    ) -> Path:
        """Atomically persist the registry to ``path`` as JSON."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            ordered = sorted(self._items.values(), key=lambda item: item.intersection_id)
            payload = {
                "version": SCHEMA_VERSION,
                "intersections": [
                    item.to_dict(redact_credentials=redact_credentials)
                    for item in ordered
                ],
            }
            encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"

            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=target.parent,
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    tmp_path = Path(handle.name)
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
                tmp_path = None
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

        return target

    def load_json(self, path: str | os.PathLike[str]) -> int:
        """Load and validate intersections from a JSON file, replacing current state atomically."""
        source = Path(path)
        raw_text = source.read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in {source}: {exc}") from exc

        if isinstance(parsed, dict):
            entries = parsed.get("intersections")
            if not isinstance(entries, list):
                raise ValueError(
                    f"JSON object in {source} must contain an 'intersections' list"
                )
        elif isinstance(parsed, list):
            entries = parsed
        else:
            raise ValueError(
                f"JSON in {source} must be an object or list of intersections"
            )

        loaded: dict[str, IntersectionConfig] = {}
        for entry in entries:
            item = IntersectionConfig.from_dict(entry)
            if item.intersection_id in loaded:
                raise ValueError(
                    f"duplicate intersection_id {item.intersection_id!r} in {source}"
                )
            loaded[item.intersection_id] = item

        with self._lock:
            self._items = loaded
            return len(self._items)

    @classmethod
    def from_json(cls, path: str | os.PathLike[str]) -> IntersectionRegistry:
        """Create a new :class:`IntersectionRegistry` populated from ``path``."""
        registry = cls()
        registry.load_json(path)
        return registry
