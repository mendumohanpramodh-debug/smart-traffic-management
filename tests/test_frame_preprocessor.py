from __future__ import annotations

import numpy as np
import pytest

from detection.frame_preprocessor import (
    FrameLightMetrics,
    FramePreprocessor,
    PreprocessConfig,
    estimate_brightness,
)


def _make_synthetic_frame(base_value: int, shape: tuple[int, int, int] = (120, 160, 3)) -> np.ndarray:
    """Build a deterministic BGR uint8 frame with subtle texture around base_value."""
    rng = np.random.default_rng(7)
    noise = rng.integers(-8, 9, size=shape, dtype=np.int16)
    return np.clip(base_value + noise, 0, 255).astype(np.uint8)


def test_bright_frame_passthrough():
    preprocessor = FramePreprocessor()
    bright = _make_synthetic_frame(150)
    snapshot = bright.copy()

    processed, metrics = preprocessor.process(bright)

    assert isinstance(metrics, FrameLightMetrics)
    assert metrics.mean_luma >= preprocessor.config.low_light_threshold
    assert metrics.is_low_light is False
    assert metrics.enhanced is False
    assert processed is bright
    assert np.array_equal(processed, snapshot)


def test_dark_frame_enhancement_increases_luma_and_preserves_shape_and_dtype():
    preprocessor = FramePreprocessor()
    dark = _make_synthetic_frame(28)

    processed, metrics = preprocessor.process(dark)

    assert metrics.is_low_light is True
    assert metrics.enhanced is True
    assert metrics.mean_luma < preprocessor.config.low_light_threshold
    assert processed is not None
    assert processed is not dark
    assert processed.shape == dark.shape
    assert processed.dtype == np.uint8

    output_luma = estimate_brightness(processed)
    assert output_luma > metrics.mean_luma


def test_input_frame_is_not_mutated_in_place():
    preprocessor = FramePreprocessor()
    dark = _make_synthetic_frame(24)
    original = dark.copy()

    processed, metrics = preprocessor.process(dark)

    assert metrics.enhanced is True
    assert np.array_equal(dark, original)
    assert not np.array_equal(processed, original)


def test_disabled_mode_skips_enhancement_on_dark_frame():
    config = PreprocessConfig(enabled=False)
    preprocessor = FramePreprocessor(config=config)
    dark = _make_synthetic_frame(20)
    original = dark.copy()

    processed, metrics = preprocessor.process(dark)

    assert metrics.is_low_light is True
    assert metrics.enhanced is False
    assert processed is dark
    assert np.array_equal(processed, original)


def test_none_and_empty_frames_handled_gracefully():
    preprocessor = FramePreprocessor()

    processed_none, metrics_none = preprocessor.process(None)
    assert processed_none is None
    assert metrics_none == FrameLightMetrics(mean_luma=0.0, is_low_light=False, enhanced=False)

    empty = np.empty((0, 0, 3), dtype=np.uint8)
    processed_empty, metrics_empty = preprocessor.process(empty)
    assert processed_empty is empty
    assert processed_empty.size == 0
    assert metrics_empty == FrameLightMetrics(mean_luma=0.0, is_low_light=False, enhanced=False)


def test_estimate_brightness_variants():
    assert estimate_brightness(None) == 0.0
    assert estimate_brightness(np.empty((0, 0, 3), dtype=np.uint8)) == 0.0
    assert estimate_brightness(np.full((32, 32, 3), 40, dtype=np.uint8)) == pytest.approx(40.0)
    assert estimate_brightness(np.full((32, 32), 90, dtype=np.uint8)) == pytest.approx(90.0)
    assert FramePreprocessor.estimate_brightness(np.full((16, 16, 3), 120, dtype=np.uint8)) == pytest.approx(120.0)


def test_gamma_lut_is_cached_and_callable_interface_works():
    preprocessor = FramePreprocessor(PreprocessConfig(gamma=1.5))
    lut_ref = preprocessor._gamma_lut
    assert lut_ref.shape == (256,)
    assert lut_ref.dtype == np.uint8
    assert lut_ref.flags.writeable is False

    dark = _make_synthetic_frame(30)
    processed_1, metrics_1 = preprocessor(dark)
    processed_2, metrics_2 = preprocessor.process(dark)

    assert preprocessor._gamma_lut is lut_ref
    assert metrics_1 == metrics_2
    assert np.array_equal(processed_1, processed_2)


def test_grayscale_and_bgra_dark_frames_supported():
    preprocessor = FramePreprocessor()

    gray = _make_synthetic_frame(25, shape=(64, 64, 1))[:, :, 0]
    out_gray, metrics_gray = preprocessor.process(gray)
    assert metrics_gray.enhanced is True
    assert out_gray.shape == gray.shape
    assert out_gray.dtype == np.uint8
    assert estimate_brightness(out_gray) > metrics_gray.mean_luma

    bgra = np.dstack((_make_synthetic_frame(25, shape=(64, 64, 3)), np.full((64, 64), 200, dtype=np.uint8)))
    out_bgra, metrics_bgra = preprocessor.process(bgra)
    assert metrics_bgra.enhanced is True
    assert out_bgra.shape == bgra.shape
    assert out_bgra.dtype == np.uint8
    assert np.array_equal(out_bgra[:, :, 3], bgra[:, :, 3])
    assert estimate_brightness(out_bgra) > metrics_bgra.mean_luma


@pytest.mark.parametrize(
    "kwargs",
    [
        {"low_light_threshold": -1.0},
        {"low_light_threshold": 256.0},
        {"clahe_clip_limit": 0.0},
        {"clahe_grid_size": 0},
        {"gamma": 0.0},
    ],
)
def test_config_validation_rejects_invalid_values(kwargs):
    with pytest.raises(ValueError):
        PreprocessConfig(**kwargs)
