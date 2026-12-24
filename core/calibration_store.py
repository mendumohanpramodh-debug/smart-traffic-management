"""Versioned camera calibration and ROI zone profile store.

Standalone, standard-library-only persistence layer for per-camera ROI lane
polygons, optional footpath polygon, frame geometry, and scale calibration
(``pixels_per_meter``).

Each camera's full version history is persisted atomically as JSON at
``<store_dir>/<camera_id>.json``.  Every update appends a new monotonically
increasing version; rollbacks also append a new version with the restored
geometry so history remains strictly append-only and auditable.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Point2D = tuple[float, float]
Polygon = tuple[Point2D, ...]

_CAMERA_ID_RE = re.compile(r"[a-zA-Z0-9_-]+")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _format_timestamp(now: datetime | str | None) -> str:
    if now is None:
        return _utc_now_iso()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)
        return now.isoformat()
    if isinstance(now, str):
        value = now.strip()
        if not value:
            raise ValueError("updated_at timestamp must be a non-empty string")
        return value
    raise TypeError("now must be a datetime, ISO-8601 string, or None")


def validate_camera_id(camera_id: str) -> str:
    """Validate ``camera_id`` against path traversal using ``[a-zA-Z0-9_-]+``."""
    if not isinstance(camera_id, str) or not _CAMERA_ID_RE.fullmatch(camera_id):
        raise ValueError(
            "camera_id must be a non-empty string matching [a-zA-Z0-9_-]+"
        )
    return camera_id


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_positive_float(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be a finite number greater than 0")
    return float(value)


def _validate_polygon(
    points: Any,
    *,
    frame_width: int,
    frame_height: int,
    label: str,
) -> Polygon:
    if isinstance(points, (str, bytes)) or not isinstance(points, Sequence):
        raise ValueError(f"{label} polygon must be a sequence of at least 3 2D points")
    if len(points) < 3:
        raise ValueError(f"{label} polygon must contain at least 3 points")

    canonical: list[Point2D] = []
    for idx, pt in enumerate(points):
        if (
            isinstance(pt, (str, bytes))
            or not isinstance(pt, Sequence)
            or len(pt) != 2
        ):
            raise ValueError(f"{label} point {idx} must be a 2D (x, y) pair")
        raw_x, raw_y = pt[0], pt[1]
        if (
            isinstance(raw_x, bool)
            or isinstance(raw_y, bool)
            or not isinstance(raw_x, (int, float))
            or not isinstance(raw_y, (int, float))
        ):
            raise ValueError(f"{label} point {idx} coordinates must be numeric")
        x = float(raw_x)
        y = float(raw_y)
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"{label} point {idx} coordinates must be finite")
        if not (0.0 <= x <= frame_width and 0.0 <= y <= frame_height):
            raise ValueError(
                f"{label} point {idx} ({x}, {y}) is outside frame bounds "
                f"[0..{frame_width}] x [0..{frame_height}]"
            )
        canonical.append((x, y))
    return tuple(canonical)


@dataclass(frozen=True)
class CalibrationProfile:
    """Immutable, validated camera calibration and ROI polygon profile."""

    camera_id: str
    version: int
    frame_width: int
    frame_height: int
    lanes: dict[str, Polygon]
    footpath: Polygon | None = None
    pixels_per_meter: float = 12.0
    updated_by: str = "system"
    updated_at: str = field(default_factory=_utc_now_iso)
    note: str = ""

    def __post_init__(self) -> None:
        validate_camera_id(self.camera_id)
        version = _validate_positive_int(self.version, "version")
        frame_width = _validate_positive_int(self.frame_width, "frame_width")
        frame_height = _validate_positive_int(self.frame_height, "frame_height")
        pixels_per_meter = _validate_positive_float(
            self.pixels_per_meter, "pixels_per_meter"
        )

        if not isinstance(self.lanes, Mapping) or len(self.lanes) == 0:
            raise ValueError("lanes must be a non-empty mapping of lane name to polygon")

        normalized_lanes: dict[str, Polygon] = {}
        for lane_name, polygon in self.lanes.items():
            if not isinstance(lane_name, str) or not lane_name.strip():
                raise ValueError("lane names must be non-empty strings")
            normalized_lanes[lane_name] = _validate_polygon(
                polygon,
                frame_width=frame_width,
                frame_height=frame_height,
                label=f"lane {lane_name!r}",
            )

        normalized_footpath: Polygon | None = None
        if self.footpath is not None:
            normalized_footpath = _validate_polygon(
                self.footpath,
                frame_width=frame_width,
                frame_height=frame_height,
                label="footpath",
            )

        if not isinstance(self.updated_by, str) or not self.updated_by.strip():
            raise ValueError("updated_by must be a non-empty string")
        updated_at = _format_timestamp(self.updated_at)
        if not isinstance(self.note, str):
            raise ValueError("note must be a string")

        object.__setattr__(self, "version", version)
        object.__setattr__(self, "frame_width", frame_width)
        object.__setattr__(self, "frame_height", frame_height)
        object.__setattr__(self, "lanes", normalized_lanes)
        object.__setattr__(self, "footpath", normalized_footpath)
        object.__setattr__(self, "pixels_per_meter", pixels_per_meter)
        object.__setattr__(self, "updated_by", self.updated_by.strip())
        object.__setattr__(self, "updated_at", updated_at)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this profile to a JSON-compatible dictionary."""
        return {
            "camera_id": self.camera_id,
            "version": self.version,
            "frame_width": self.frame_width,
            "frame_height": self.frame_height,
            "lanes": {
                name: [[x, y] for x, y in polygon]
                for name, polygon in self.lanes.items()
            },
            "footpath": (
                [[x, y] for x, y in self.footpath]
                if self.footpath is not None
                else None
            ),
            "pixels_per_meter": self.pixels_per_meter,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CalibrationProfile:
        """Construct and validate a ``CalibrationProfile`` from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("profile payload must be a JSON object")
        required = ("camera_id", "version", "frame_width", "frame_height", "lanes")
        missing = [key for key in required if key not in data]
        if missing:
            raise ValueError(f"profile payload missing required fields: {', '.join(missing)}")
        return cls(
            camera_id=data["camera_id"],
            version=data["version"],
            frame_width=data["frame_width"],
            frame_height=data["frame_height"],
            lanes=data["lanes"],
            footpath=data.get("footpath"),
            pixels_per_meter=data.get("pixels_per_meter", 12.0),
            updated_by=data.get("updated_by", "system"),
            updated_at=data.get("updated_at") or _utc_now_iso(),
            note=data.get("note", ""),
        )


class CalibrationStore:
    """Thread-safe, atomic JSON-backed store for versioned camera calibrations."""

    def __init__(self, store_dir: str | os.PathLike[str]) -> None:
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self._resolved_dir = self.store_dir.resolve()
        self._lock = threading.RLock()

    def _camera_path(self, camera_id: str) -> Path:
        safe_id = validate_camera_id(camera_id)
        candidate = (self.store_dir / f"{safe_id}.json").resolve()
        if candidate.parent != self._resolved_dir:
            raise ValueError(f"camera_id {camera_id!r} resolves outside store_dir")
        return candidate

    def _load_versions_unlocked(self, camera_id: str) -> list[CalibrationProfile]:
        path = self._camera_path(camera_id)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read calibration history for {camera_id!r}: {exc}") from exc

        if not isinstance(raw, Mapping) or not isinstance(raw.get("versions"), list):
            raise ValueError(f"Invalid calibration history format for {camera_id!r}")

        profiles = [CalibrationProfile.from_dict(item) for item in raw["versions"]]
        for profile in profiles:
            if profile.camera_id != camera_id:
                raise ValueError(
                    f"Calibration file for {camera_id!r} contains mismatched "
                    f"camera_id {profile.camera_id!r}"
                )
        profiles.sort(key=lambda p: p.version)
        return profiles

    def _write_versions_unlocked(
        self, camera_id: str, profiles: Sequence[CalibrationProfile]
    ) -> None:
        path = self._camera_path(camera_id)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "camera_id": camera_id,
            "versions": [profile.to_dict() for profile in profiles],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.store_dir,
                prefix=f".{camera_id}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def save_profile(
        self,
        camera_id: str,
        frame_width: int,
        frame_height: int,
        lanes: Mapping[str, Sequence[Sequence[float]]],
        *,
        footpath: Sequence[Sequence[float]] | None = None,
        pixels_per_meter: float = 12.0,
        updated_by: str = "system",
        note: str = "",
        now: datetime | str | None = None,
    ) -> CalibrationProfile:
        """Validate and persist a new calibration version for ``camera_id``."""
        validate_camera_id(camera_id)
        timestamp = _format_timestamp(now)
        with self._lock:
            existing = self._load_versions_unlocked(camera_id)
            next_version = (existing[-1].version + 1) if existing else 1
            profile = CalibrationProfile(
                camera_id=camera_id,
                version=next_version,
                frame_width=frame_width,
                frame_height=frame_height,
                lanes=lanes,  # type: ignore[arg-type]
                footpath=footpath,  # type: ignore[arg-type]
                pixels_per_meter=pixels_per_meter,
                updated_by=updated_by,
                updated_at=timestamp,
                note=note,
            )
            existing.append(profile)
            self._write_versions_unlocked(camera_id, existing)
            return profile

    def get_latest(self, camera_id: str) -> CalibrationProfile | None:
        """Return the latest ``CalibrationProfile`` for ``camera_id``, or ``None``."""
        validate_camera_id(camera_id)
        with self._lock:
            versions = self._load_versions_unlocked(camera_id)
            return versions[-1] if versions else None

    def get_version(self, camera_id: str, version: int) -> CalibrationProfile | None:
        """Return a specific ``CalibrationProfile`` version, or ``None`` if absent."""
        validate_camera_id(camera_id)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return None
        with self._lock:
            for profile in self._load_versions_unlocked(camera_id):
                if profile.version == version:
                    return profile
            return None

    def list_versions(self, camera_id: str) -> list[dict[str, Any]]:
        """Return ordered metadata summaries for all versions of ``camera_id``."""
        validate_camera_id(camera_id)
        with self._lock:
            versions = self._load_versions_unlocked(camera_id)
            return [
                {
                    "camera_id": profile.camera_id,
                    "version": profile.version,
                    "frame_width": profile.frame_width,
                    "frame_height": profile.frame_height,
                    "lane_count": len(profile.lanes),
                    "lane_names": list(profile.lanes.keys()),
                    "has_footpath": profile.footpath is not None,
                    "pixels_per_meter": profile.pixels_per_meter,
                    "updated_by": profile.updated_by,
                    "updated_at": profile.updated_at,
                    "note": profile.note,
                }
                for profile in versions
            ]

    def rollback(
        self,
        camera_id: str,
        target_version: int,
        *,
        updated_by: str = "system",
        now: datetime | str | None = None,
    ) -> CalibrationProfile:
        """Restore geometry from ``target_version`` as a new monotonically increasing version."""
        validate_camera_id(camera_id)
        if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1:
            raise ValueError(f"Invalid target_version {target_version!r} for camera {camera_id!r}")
        timestamp = _format_timestamp(now)
        with self._lock:
            existing = self._load_versions_unlocked(camera_id)
            target = next((p for p in existing if p.version == target_version), None)
            if target is None:
                raise ValueError(
                    f"Version {target_version} not found for camera {camera_id!r}"
                )
            next_version = existing[-1].version + 1
            restored = CalibrationProfile(
                camera_id=camera_id,
                version=next_version,
                frame_width=target.frame_width,
                frame_height=target.frame_height,
                lanes=dict(target.lanes),
                footpath=target.footpath,
                pixels_per_meter=target.pixels_per_meter,
                updated_by=updated_by,
                updated_at=timestamp,
                note=f"Rollback to version {target_version}",
            )
            existing.append(restored)
            self._write_versions_unlocked(camera_id, existing)
            return restored

    def list_cameras(self) -> list[str]:
        """Return sorted camera IDs that have persisted calibration histories."""
        with self._lock:
            if not self.store_dir.exists():
                return []
            cameras: list[str] = []
            for entry in self.store_dir.iterdir():
                if (
                    entry.is_file()
                    and entry.suffix == ".json"
                    and _CAMERA_ID_RE.fullmatch(entry.stem)
                ):
                    cameras.append(entry.stem)
            cameras.sort()
            return cameras


__all__ = [
    "CalibrationProfile",
    "CalibrationStore",
    "Point2D",
    "Polygon",
    "validate_camera_id",
]
