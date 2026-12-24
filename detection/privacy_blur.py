"""Standalone pure-NumPy privacy redaction filter for traffic frames and snapshots.

Redacts license-plate bands on vehicles and face/cabin bands on pedestrians,
cyclists, motorcyclists, and vehicle cabins without requiring OpenCV (``cv2``),
PyYAML, or YOLO weights.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np

VALID_METHODS: frozenset[str] = frozenset({"pixelate", "box_blur", "solid"})

PLATE_CLASSES: frozenset[str] = frozenset({"car", "bus", "truck", "motorcycle"})
FACE_CLASSES: frozenset[str] = frozenset({"person", "bicycle", "motorcycle"})
CABIN_CLASSES: frozenset[str] = frozenset({"car", "bus", "truck"})


def _validate_positive_int(name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")


def _validate_band_ratio(name: str, ratio: Any) -> None:
    if not isinstance(ratio, (tuple, list)) or len(ratio) != 2:
        raise ValueError(f"{name} must be a 2-tuple of (start, end) ratios, got {ratio!r}")
    start, end = ratio
    if isinstance(start, bool) or isinstance(end, bool):
        raise TypeError(f"{name} bounds must be numeric, got {ratio!r}")
    try:
        start_f = float(start)
        end_f = float(end)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} bounds must be numeric, got {ratio!r}") from exc
    if not (math.isfinite(start_f) and math.isfinite(end_f)):
        raise ValueError(f"{name} bounds must be finite, got {ratio!r}")
    if not (0.0 <= start_f < end_f <= 1.0):
        raise ValueError(f"{name} must satisfy 0.0 <= start < end <= 1.0, got {ratio!r}")


@dataclass(frozen=True)
class PrivacyRedactionConfig:
    """Immutable configuration controlling privacy redaction behavior."""

    enabled: bool = True
    method: str = "pixelate"
    pixel_block_size: int = 12
    blur_kernel: int = 21
    plate_band_ratio: tuple[float, float] = (0.65, 1.0)
    cabin_band_ratio: tuple[float, float] = (0.10, 0.45)
    redact_plates: bool = True
    redact_faces: bool = True
    min_region_px: int = 8

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise TypeError(f"enabled must be a bool, got {self.enabled!r}")
        if self.method not in VALID_METHODS:
            raise ValueError(
                f"method must be one of {sorted(VALID_METHODS)}, got {self.method!r}"
            )
        _validate_positive_int("pixel_block_size", self.pixel_block_size)
        _validate_positive_int("blur_kernel", self.blur_kernel)
        _validate_positive_int("min_region_px", self.min_region_px)
        _validate_band_ratio("plate_band_ratio", self.plate_band_ratio)
        _validate_band_ratio("cabin_band_ratio", self.cabin_band_ratio)
        if not isinstance(self.redact_plates, bool):
            raise TypeError(f"redact_plates must be a bool, got {self.redact_plates!r}")
        if not isinstance(self.redact_faces, bool):
            raise TypeError(f"redact_faces must be a bool, got {self.redact_faces!r}")


@dataclass(frozen=True)
class RedactionRegion:
    """Clamped pixel-space region scheduled for privacy redaction."""

    x1: int
    y1: int
    x2: int
    y2: int
    kind: str

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    def to_dict(self) -> dict[str, int | str]:
        return {
            "x1": self.x1,
            "y1": self.y1,
            "x2": self.x2,
            "y2": self.y2,
            "kind": self.kind,
        }


def _extract_detection(det: Any) -> tuple[tuple[float, float, float, float], str] | None:
    """Extract ``(x1, y1, x2, y2)`` and normalized class name from a dict or object."""
    if isinstance(det, Mapping):
        raw_bbox = det.get("bbox")
        raw_name = (
            det.get("name")
            or det.get("label")
            or det.get("class_name")
            or det.get("vehicle_class")
            or ""
        )
    else:
        raw_bbox = getattr(det, "bbox", None)
        raw_name = (
            getattr(det, "name", None)
            or getattr(det, "label", None)
            or getattr(det, "class_name", None)
            or getattr(det, "vehicle_class", None)
            or ""
        )

    if raw_bbox is None or len(raw_bbox) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in raw_bbox)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    if x2 <= x1 or y2 <= y1:
        return None

    name = str(raw_name).strip().lower()
    if not name:
        return None
    return (x1, y1, x2, y2), name


def _clamped_band(
    bbox: tuple[float, float, float, float],
    band_ratio: tuple[float, float],
    frame_width: int,
    frame_height: int,
    min_region_px: int,
    kind: str,
) -> RedactionRegion | None:
    bx1, by1, bx2, by2 = bbox
    box_h = by2 - by1
    r0, r1 = band_ratio

    rx1 = max(0, min(frame_width, math.floor(bx1)))
    rx2 = max(0, min(frame_width, math.ceil(bx2)))
    ry1 = max(0, min(frame_height, math.floor(by1 + box_h * r0)))
    ry2 = max(0, min(frame_height, math.ceil(by1 + box_h * r1)))

    if (rx2 - rx1) < min_region_px or (ry2 - ry1) < min_region_px:
        return None
    return RedactionRegion(x1=rx1, y1=ry1, x2=rx2, y2=ry2, kind=kind)


def compute_redaction_regions(
    detections: Iterable[Any],
    frame_width: int,
    frame_height: int,
    config: PrivacyRedactionConfig | None = None,
) -> list[RedactionRegion]:
    """Compute clamped license-plate and face/cabin redaction regions.

    Args:
        detections: Iterable of detection dicts (with ``bbox`` and ``name``) or
            objects with ``.bbox`` and ``.name`` attributes.
        frame_width: Frame width in pixels.
        frame_height: Frame height in pixels.
        config: Optional ``PrivacyRedactionConfig`` (defaults to standard config).

    Returns:
        List of clamped ``RedactionRegion`` instances meeting ``min_region_px``.
    """
    cfg = config if config is not None else PrivacyRedactionConfig()
    if not cfg.enabled or frame_width <= 0 or frame_height <= 0 or not detections:
        return []

    regions: list[RedactionRegion] = []
    for det in detections:
        extracted = _extract_detection(det)
        if extracted is None:
            continue
        bbox, cls_name = extracted

        if cfg.redact_plates and cls_name in PLATE_CLASSES:
            region = _clamped_band(
                bbox=bbox,
                band_ratio=cfg.plate_band_ratio,
                frame_width=frame_width,
                frame_height=frame_height,
                min_region_px=cfg.min_region_px,
                kind="plate",
            )
            if region is not None:
                regions.append(region)

        if cfg.redact_faces:
            if cls_name in FACE_CLASSES:
                region = _clamped_band(
                    bbox=bbox,
                    band_ratio=cfg.cabin_band_ratio,
                    frame_width=frame_width,
                    frame_height=frame_height,
                    min_region_px=cfg.min_region_px,
                    kind="face",
                )
                if region is not None:
                    regions.append(region)
            elif cls_name in CABIN_CLASSES:
                region = _clamped_band(
                    bbox=bbox,
                    band_ratio=cfg.cabin_band_ratio,
                    frame_width=frame_width,
                    frame_height=frame_height,
                    min_region_px=cfg.min_region_px,
                    kind="cabin",
                )
                if region is not None:
                    regions.append(region)

    return regions


def _pixelate_patch(patch: np.ndarray, block_size: int) -> np.ndarray:
    """Pixelate a 2D or 3D uint8 patch using pure NumPy block averaging."""
    if block_size <= 1:
        return patch.copy()

    h, w = patch.shape[:2]
    out = np.empty_like(patch)
    bh = h // block_size
    bw = w // block_size
    full_h = bh * block_size
    full_w = bw * block_size
    tail_shape = patch.shape[2:]

    if bh > 0 and bw > 0:
        interior = patch[:full_h, :full_w].reshape(bh, block_size, bw, block_size, *tail_shape)
        means = np.rint(interior.mean(axis=(1, 3))).clip(0, 255).astype(np.uint8)
        out[:full_h, :full_w] = np.repeat(np.repeat(means, block_size, axis=0), block_size, axis=1)

    if full_h < h and bw > 0:
        rem_h = h - full_h
        strip = patch[full_h:h, :full_w].reshape(rem_h, bw, block_size, *tail_shape)
        means = np.rint(strip.mean(axis=(0, 2))).clip(0, 255).astype(np.uint8)
        out[full_h:h, :full_w] = np.repeat(means, block_size, axis=0)[None, ...]

    if full_w < w and bh > 0:
        rem_w = w - full_w
        strip = patch[:full_h, full_w:w].reshape(bh, block_size, rem_w, *tail_shape)
        means = np.rint(strip.mean(axis=(1, 2))).clip(0, 255).astype(np.uint8)
        out[:full_h, full_w:w] = np.repeat(means, block_size, axis=0)[:, None, ...]

    if full_h < h and full_w < w:
        corner = patch[full_h:h, full_w:w]
        mean = np.rint(corner.mean(axis=(0, 1))).clip(0, 255).astype(np.uint8)
        out[full_h:h, full_w:w] = mean

    return out


def _box_blur_patch(patch: np.ndarray, kernel_size: int) -> np.ndarray:
    """Apply an exact O(H*W*C) box blur using a pure-NumPy summed-area table."""
    if kernel_size <= 1:
        return patch.copy()

    pad_before = kernel_size // 2
    pad_after = kernel_size - 1 - pad_before
    if patch.ndim == 2:
        pad_width: tuple[tuple[int, int], ...] = (
            (pad_before, pad_after),
            (pad_before, pad_after),
        )
    else:
        pad_width = (
            (pad_before, pad_after),
            (pad_before, pad_after),
            (0, 0),
        )

    padded = np.pad(patch.astype(np.int64), pad_width, mode="edge")
    sat = np.zeros(
        (padded.shape[0] + 1, padded.shape[1] + 1, *padded.shape[2:]),
        dtype=np.int64,
    )
    sat[1:, 1:] = padded.cumsum(axis=0).cumsum(axis=1)

    k = kernel_size
    window_sum = sat[k:, k:] - sat[:-k, k:] - sat[k:, :-k] + sat[:-k, :-k]
    return np.rint(window_sum / float(k * k)).clip(0, 255).astype(np.uint8)


def redact_frame(
    frame: np.ndarray,
    detections: Iterable[Any],
    config: PrivacyRedactionConfig | None = None,
) -> tuple[np.ndarray, list[RedactionRegion]]:
    """Return a redacted copy of ``frame`` and the applied ``RedactionRegion`` list.

    The caller's ``frame`` array is never mutated.
    """
    if not isinstance(frame, np.ndarray):
        raise TypeError(f"frame must be a numpy.ndarray, got {type(frame).__name__}")
    if frame.ndim not in (2, 3):
        raise ValueError(f"frame must be 2D (HxW) or 3D (HxWxC), got shape {frame.shape}")
    if frame.dtype != np.uint8:
        raise ValueError(f"frame dtype must be uint8, got {frame.dtype}")

    cfg = config if config is not None else PrivacyRedactionConfig()
    redacted = frame.copy()

    if not cfg.enabled or frame.shape[0] == 0 or frame.shape[1] == 0:
        return redacted, []

    frame_height, frame_width = frame.shape[:2]
    regions = compute_redaction_regions(detections, frame_width, frame_height, config=cfg)

    for region in regions:
        roi = redacted[region.y1 : region.y2, region.x1 : region.x2]
        if cfg.method == "pixelate":
            redacted[region.y1 : region.y2, region.x1 : region.x2] = _pixelate_patch(
                roi, cfg.pixel_block_size
            )
        elif cfg.method == "box_blur":
            redacted[region.y1 : region.y2, region.x1 : region.x2] = _box_blur_patch(
                roi, cfg.blur_kernel
            )
        elif cfg.method == "solid":
            redacted[region.y1 : region.y2, region.x1 : region.x2] = 0

    return redacted, regions
