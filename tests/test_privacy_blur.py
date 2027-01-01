"""Deterministic unit tests for detection.privacy_blur (pure NumPy, no cv2)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, dataclass

import numpy as np
import pytest

from detection.privacy_blur import (
    PrivacyRedactionConfig,
    RedactionRegion,
    compute_redaction_regions,
    redact_frame,
)


def _synthetic_frame(height: int = 240, width: int = 320, channels: int = 3) -> np.ndarray:
    """Create a deterministic high-frequency synthetic uint8 frame.

    Using a checkerboard + ramp pattern ensures every non-trivial region has
    distinct local contrast so pixelate, box_blur, and solid all deterministically
    modify pixels inside any redacted region.
    """
    yy, xx = np.indices((height, width))
    checker = ((yy // 2 + xx // 2) % 2) * 120 + 40
    r = ((xx * 3 + checker) % 256).astype(np.uint8)
    g = ((yy * 5 + checker) % 256).astype(np.uint8)
    b = (((xx + yy) * 2 + 180 - checker) % 256).astype(np.uint8)
    if channels == 1:
        return r
    return np.stack([r, g, b], axis=-1)


def _region_mask(height: int, width: int, regions: list[RedactionRegion]) -> np.ndarray:
    mask = np.zeros((height, width), dtype=bool)
    for reg in regions:
        mask[reg.y1 : reg.y2, reg.x1 : reg.x2] = True
    return mask


@dataclass
class _StubDetection:
    bbox: list[int]
    name: str


def test_default_config_values_and_immutability():
    cfg = PrivacyRedactionConfig()
    assert cfg.enabled is True
    assert cfg.method == "pixelate"
    assert cfg.pixel_block_size == 12
    assert cfg.blur_kernel == 21
    assert cfg.plate_band_ratio == (0.65, 1.0)
    assert cfg.cabin_band_ratio == (0.10, 0.45)
    assert cfg.redact_plates is True
    assert cfg.redact_faces is True
    assert cfg.min_region_px == 8

    with pytest.raises(FrozenInstanceError):
        cfg.enabled = False  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"method": "gaussian"},
        {"method": ""},
        {"pixel_block_size": 0},
        {"pixel_block_size": -4},
        {"pixel_block_size": True},
        {"blur_kernel": 0},
        {"blur_kernel": -5},
        {"blur_kernel": False},
        {"min_region_px": 0},
        {"min_region_px": -1},
        {"plate_band_ratio": (0.8, 0.5)},
        {"plate_band_ratio": (0.5, 0.5)},
        {"plate_band_ratio": (-0.1, 0.5)},
        {"plate_band_ratio": (0.2, 1.2)},
        {"plate_band_ratio": (0.1,)},
        {"cabin_band_ratio": (0.6, 0.4)},
        {"cabin_band_ratio": (float("nan"), 0.5)},
        {"enabled": "yes"},
        {"redact_plates": 1},
        {"redact_faces": 0},
    ],
)
def test_invalid_config_rejected(kwargs):
    with pytest.raises((ValueError, TypeError)):
        PrivacyRedactionConfig(**kwargs)


def test_redaction_region_to_dict():
    region = RedactionRegion(x1=10, y1=20, x2=110, y2=60, kind="plate")
    assert region.width == 100
    assert region.height == 40
    assert region.to_dict() == {
        "x1": 10,
        "y1": 20,
        "x2": 110,
        "y2": 60,
        "kind": "plate",
    }


def test_compute_regions_for_vehicles_and_pedestrians():
    detections = [
        {"bbox": [20, 40, 120, 140], "name": "car"},
        {"bbox": [160, 50, 220, 170], "name": "person"},
        {"bbox": [230, 60, 300, 160], "name": "motorcycle"},
        {"bbox": [10, 10, 50, 50], "name": "traffic light"},
    ]
    regions = compute_redaction_regions(detections, frame_width=320, frame_height=240)
    kinds = [r.kind for r in regions]
    assert kinds == ["plate", "cabin", "face", "plate", "face"]

    # Car plate band: y1=40 + 100*0.65 = 105, y2=140
    assert regions[0] == RedactionRegion(x1=20, y1=105, x2=120, y2=140, kind="plate")
    # Car cabin band: y1=40 + 100*0.10 = 50, y2=40 + 100*0.45 = 85
    assert regions[1] == RedactionRegion(x1=20, y1=50, x2=120, y2=85, kind="cabin")
    # Person face band: y1=50 + 120*0.10 = 62, y2=50 + 120*0.45 = 104
    assert regions[2] == RedactionRegion(x1=160, y1=62, x2=220, y2=104, kind="face")


def test_compute_regions_accepts_object_detections_and_selective_toggles():
    detections = [
        _StubDetection(bbox=[20, 20, 120, 120], name="Truck"),
        _StubDetection(bbox=[140, 20, 200, 120], name="bicycle"),
    ]
    plates_only = PrivacyRedactionConfig(redact_plates=True, redact_faces=False)
    regions_plates = compute_redaction_regions(detections, 320, 240, config=plates_only)
    assert len(regions_plates) == 1
    assert regions_plates[0].kind == "plate"

    faces_only = PrivacyRedactionConfig(redact_plates=False, redact_faces=True)
    regions_faces = compute_redaction_regions(detections, 320, 240, config=faces_only)
    assert [r.kind for r in regions_faces] == ["cabin", "face"]


def test_clamping_out_of_bounds_and_min_region_filtering():
    detections = [
        # Partially out-of-bounds on top-left and bottom-right
        {"bbox": [-30, -20, 80, 100], "name": "bus"},
        {"bbox": [260, 160, 380, 280], "name": "car"},
        # Completely outside the frame
        {"bbox": [-100, -100, -10, -10], "name": "car"},
        {"bbox": [400, 300, 500, 400], "name": "person"},
        # Too small after band projection (< min_region_px=8)
        {"bbox": [100, 100, 115, 115], "name": "car"},
    ]
    regions = compute_redaction_regions(detections, frame_width=320, frame_height=240)
    assert len(regions) > 0
    for reg in regions:
        assert 0 <= reg.x1 < reg.x2 <= 320
        assert 0 <= reg.y1 < reg.y2 <= 240
        assert reg.width >= 8
        assert reg.height >= 8


@pytest.mark.parametrize("method", ["pixelate", "box_blur", "solid"])
def test_redact_frame_methods_non_mutation_and_spatial_isolation(method):
    frame = _synthetic_frame(height=240, width=320, channels=3)
    original_snapshot = frame.copy()
    detections = [
        {"bbox": [25, 30, 140, 160], "name": "car"},
        {"bbox": [180, 45, 255, 190], "name": "person"},
    ]
    cfg = PrivacyRedactionConfig(method=method, pixel_block_size=10, blur_kernel=15)

    redacted, regions = redact_frame(frame, detections, config=cfg)

    # Caller's input frame must never be mutated.
    assert redacted is not frame
    assert np.array_equal(frame, original_snapshot)
    assert redacted.shape == frame.shape
    assert redacted.dtype == np.uint8
    assert len(regions) == 3

    mask = _region_mask(240, 320, regions)
    # Zero modification outside all redaction regions.
    assert np.array_equal(redacted[~mask], original_snapshot[~mask])

    # Every individual region must have actual pixel modifications inside it.
    for reg in regions:
        before = original_snapshot[reg.y1 : reg.y2, reg.x1 : reg.x2]
        after = redacted[reg.y1 : reg.y2, reg.x1 : reg.x2]
        assert not np.array_equal(before, after)
        if method == "solid":
            assert np.all(after == 0)


def test_pixelate_handles_non_divisible_and_smaller_than_block_regions():
    frame = _synthetic_frame(height=100, width=100, channels=3)
    detections = [{"bbox": [10, 10, 47, 53], "name": "car"}]
    cfg = PrivacyRedactionConfig(method="pixelate", pixel_block_size=25, min_region_px=8)

    redacted, regions = redact_frame(frame, detections, config=cfg)
    assert len(regions) == 2
    mask = _region_mask(100, 100, regions)
    assert np.array_equal(redacted[~mask], frame[~mask])
    for reg in regions:
        assert not np.array_equal(
            redacted[reg.y1 : reg.y2, reg.x1 : reg.x2],
            frame[reg.y1 : reg.y2, reg.x1 : reg.x2],
        )


def test_box_blur_reduces_local_variance_and_supports_grayscale():
    gray = _synthetic_frame(height=120, width=160, channels=1)
    detections = [{"bbox": [20, 20, 140, 110], "name": "car"}]
    cfg = PrivacyRedactionConfig(method="box_blur", blur_kernel=11)

    redacted, regions = redact_frame(gray, detections, config=cfg)
    assert redacted.ndim == 2
    assert redacted.dtype == np.uint8
    assert len(regions) == 2
    for reg in regions:
        before = gray[reg.y1 : reg.y2, reg.x1 : reg.x2].astype(np.float64)
        after = redacted[reg.y1 : reg.y2, reg.x1 : reg.x2].astype(np.float64)
        assert after.std() < before.std()


def test_disabled_mode_passthrough_returns_unmodified_copy():
    frame = _synthetic_frame(height=120, width=160, channels=3)
    detections = [{"bbox": [10, 10, 100, 100], "name": "car"}]
    cfg = PrivacyRedactionConfig(enabled=False)

    redacted, regions = redact_frame(frame, detections, config=cfg)
    assert regions == []
    assert redacted is not frame
    assert np.array_equal(redacted, frame)
    assert compute_redaction_regions(detections, 160, 120, config=cfg) == []


def test_redact_frame_rejects_invalid_frame_inputs():
    with pytest.raises(TypeError):
        redact_frame([[0, 0]], [])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        redact_frame(np.zeros((10,), dtype=np.uint8), [])
    with pytest.raises(ValueError):
        redact_frame(np.zeros((10, 10, 3), dtype=np.float32), [])
