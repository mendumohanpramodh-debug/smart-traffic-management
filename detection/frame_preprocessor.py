"""Adaptive night/low-light frame preprocessor for vehicle detection.

Estimates frame luma and, when lighting falls below a configurable threshold,
enhances local contrast with LAB-space CLAHE followed by LUT-cached gamma
correction without mutating the input frame.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class PreprocessConfig:
    """Configuration for adaptive low-light frame preprocessing."""

    enabled: bool = True
    low_light_threshold: float = 65.0
    clahe_clip_limit: float = 2.0
    clahe_grid_size: int = 8
    gamma: float = 1.35

    def __post_init__(self) -> None:
        if not 0.0 <= float(self.low_light_threshold) <= 255.0:
            raise ValueError("low_light_threshold must be between 0.0 and 255.0")
        if float(self.clahe_clip_limit) <= 0.0:
            raise ValueError("clahe_clip_limit must be positive")
        if int(self.clahe_grid_size) < 1:
            raise ValueError("clahe_grid_size must be at least 1")
        if float(self.gamma) <= 0.0:
            raise ValueError("gamma must be positive")


@dataclass(frozen=True)
class FrameLightMetrics:
    """Brightness and enhancement metadata for a processed frame."""

    mean_luma: float
    is_low_light: bool
    enhanced: bool


def _build_gamma_lut(gamma: float) -> np.ndarray:
    """Build a 256-entry uint8 lookup table for gamma correction.

    Values > 1.0 brighten dark regions (``output = input ** (1 / gamma)``).
    """
    inv_gamma = 1.0 / float(gamma)
    indices = np.arange(256, dtype=np.float32) / 255.0
    lut = np.clip(np.round((indices ** inv_gamma) * 255.0), 0, 255).astype(np.uint8)
    lut.flags.writeable = False
    return lut


def estimate_brightness(frame: np.ndarray | None) -> float:
    """Compute the mean luma (0..255) of a BGR, BGRA, or grayscale frame.

    Returns ``0.0`` for ``None`` or empty frames.
    """
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        return 0.0

    if frame.ndim == 2 or (frame.ndim == 3 and frame.shape[2] == 1):
        return float(np.mean(frame))

    if frame.ndim == 3 and frame.shape[2] in (3, 4):
        src = frame
        if src.dtype not in (np.uint8, np.uint16, np.float32):
            src = np.clip(src, 0, 255).astype(np.uint8)
        code = cv2.COLOR_BGR2GRAY if src.shape[2] == 3 else cv2.COLOR_BGRA2GRAY
        gray = cv2.cvtColor(src, code)
        return float(np.mean(gray))

    return float(np.mean(frame))


class FramePreprocessor:
    """Adaptive low-light preprocessor using LAB-space CLAHE and gamma LUT."""

    def __init__(self, config: PreprocessConfig | None = None) -> None:
        self.config = config if config is not None else PreprocessConfig()
        grid = int(self.config.clahe_grid_size)
        self._clahe = cv2.createCLAHE(
            clipLimit=float(self.config.clahe_clip_limit),
            tileGridSize=(grid, grid),
        )
        self._gamma_lut = _build_gamma_lut(self.config.gamma)
        self._apply_gamma = abs(float(self.config.gamma) - 1.0) > 1e-6

    @staticmethod
    def estimate_brightness(frame: np.ndarray | None) -> float:
        """Compute mean luma of a frame (delegates to module-level helper)."""
        return estimate_brightness(frame)

    def _enhance_bgr(self, bgr_frame: np.ndarray) -> np.ndarray:
        lab = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2LAB)
        l_chan, a_chan, b_chan = cv2.split(lab)
        l_enhanced = self._clahe.apply(l_chan)
        merged = cv2.merge((l_enhanced, a_chan, b_chan))
        enhanced = cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)
        if self._apply_gamma:
            enhanced = cv2.LUT(enhanced, self._gamma_lut)
        return enhanced

    def _enhance(self, frame: np.ndarray) -> np.ndarray:
        src = frame if frame.dtype == np.uint8 else np.clip(frame, 0, 255).astype(np.uint8)

        if src.ndim == 2:
            enhanced = self._clahe.apply(src)
            if self._apply_gamma:
                enhanced = cv2.LUT(enhanced, self._gamma_lut)
            return enhanced

        if src.ndim == 3 and src.shape[2] == 3:
            return self._enhance_bgr(src)

        if src.ndim == 3 and src.shape[2] == 4:
            enhanced_bgr = self._enhance_bgr(src[:, :, :3])
            return np.dstack((enhanced_bgr, src[:, :, 3]))

        enhanced = src.copy()
        if self._apply_gamma:
            enhanced = cv2.LUT(enhanced, self._gamma_lut)
        return enhanced

    def process(
        self, frame: np.ndarray | None
    ) -> tuple[np.ndarray | None, FrameLightMetrics]:
        """Adaptively enhance low-light frames without mutating the input.

        Returns ``(processed_frame, FrameLightMetrics(mean_luma, is_low_light, enhanced))``.
        """
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            return frame, FrameLightMetrics(mean_luma=0.0, is_low_light=False, enhanced=False)

        mean_luma = estimate_brightness(frame)
        is_low_light = mean_luma < float(self.config.low_light_threshold)

        if not self.config.enabled or not is_low_light:
            return frame, FrameLightMetrics(
                mean_luma=mean_luma,
                is_low_light=is_low_light,
                enhanced=False,
            )

        enhanced = self._enhance(frame)
        return enhanced, FrameLightMetrics(
            mean_luma=mean_luma,
            is_low_light=True,
            enhanced=True,
        )

    def __call__(
        self, frame: np.ndarray | None
    ) -> tuple[np.ndarray | None, FrameLightMetrics]:
        return self.process(frame)
