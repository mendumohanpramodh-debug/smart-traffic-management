"""Camera feed health analyzer for detecting black frames, frozen feeds, and blur/occlusion."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None


@dataclass
class CameraHealthConfig:
    """Thresholds and limits controlling camera health classification."""

    black_luma_threshold: float = 12.0
    black_frame_limit: int = 5
    freeze_diff_threshold: float = 1.0
    freeze_frame_limit: int = 15
    blur_variance_threshold: float = 15.0
    sample_width: int = 160
    sample_height: int = 90

    def __post_init__(self) -> None:
        if self.black_luma_threshold < 0:
            raise ValueError("black_luma_threshold must be >= 0")
        if self.black_frame_limit < 1:
            raise ValueError("black_frame_limit must be >= 1")
        if self.freeze_diff_threshold < 0:
            raise ValueError("freeze_diff_threshold must be >= 0")
        if self.freeze_frame_limit < 1:
            raise ValueError("freeze_frame_limit must be >= 1")
        if self.blur_variance_threshold < 0:
            raise ValueError("blur_variance_threshold must be >= 0")
        if self.sample_width < 3 or self.sample_height < 3:
            raise ValueError("sample_width and sample_height must be >= 3")


@dataclass
class CameraHealthStatus:
    """Structured health report produced after inspecting a camera frame."""

    healthy: bool
    state: str
    issues: list[str] = field(default_factory=list)
    brightness: float = 0.0
    blur_score: float = 0.0
    consecutive_black: int = 0
    consecutive_frozen: int = 0
    frames_inspected: int = 0
    timestamp: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the health status into a JSON-compatible dictionary."""
        return {
            "healthy": self.healthy,
            "state": self.state,
            "issues": list(self.issues),
            "brightness": float(self.brightness),
            "blur_score": float(self.blur_score),
            "consecutive_black": self.consecutive_black,
            "consecutive_frozen": self.consecutive_frozen,
            "frames_inspected": self.frames_inspected,
            "timestamp": self.timestamp,
        }


def _to_downscaled_gray(
    frame: np.ndarray,
    sample_width: int,
    sample_height: int,
) -> np.ndarray:
    """Convert a BGR/BGRA/grayscale frame to a downscaled float32 grayscale array."""
    height, width = frame.shape[:2]
    target_w = min(width, sample_width)
    target_h = min(height, sample_height)

    resized = frame
    if width != target_w or height != target_h:
        if cv2 is not None:
            resized = cv2.resize(
                frame,
                (target_w, target_h),
                interpolation=cv2.INTER_AREA,
            )
        else:
            row_idx = np.linspace(0, height - 1, target_h, dtype=np.intp)
            col_idx = np.linspace(0, width - 1, target_w, dtype=np.intp)
            resized = frame[np.ix_(row_idx, col_idx)]

    if resized.ndim == 2:
        return resized.astype(np.float32, copy=False)

    channels = resized.shape[2]
    if channels == 1:
        return resized[:, :, 0].astype(np.float32, copy=False)
    if channels >= 3:
        # OpenCV frames are BGR/BGRA; compute BT.601 luma on the first 3 channels.
        bgr = resized[:, :, :3].astype(np.float32, copy=False)
        return 0.114 * bgr[:, :, 0] + 0.587 * bgr[:, :, 1] + 0.299 * bgr[:, :, 2]

    return np.mean(resized.astype(np.float32, copy=False), axis=2)


def _laplacian_variance(gray: np.ndarray) -> float:
    """Compute the variance of the 4-neighbor discrete Laplacian."""
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    return float(np.var(lap))


class CameraHealthMonitor:
    """Stateful monitor that inspects camera frames for feed health issues."""

    def __init__(self, config: CameraHealthConfig | None = None) -> None:
        self.config = config if config is not None else CameraHealthConfig()
        self._prev_gray: np.ndarray | None = None
        self._consecutive_black: int = 0
        self._consecutive_frozen: int = 0
        self._frames_inspected: int = 0
        self._last_status: CameraHealthStatus | None = None

    @property
    def last_status(self) -> CameraHealthStatus | None:
        """Return the most recently computed status, if any."""
        return self._last_status

    def reset(self) -> None:
        """Clear accumulated frame history and issue counters."""
        self._prev_gray = None
        self._consecutive_black = 0
        self._consecutive_frozen = 0
        self._frames_inspected = 0
        self._last_status = None

    def inspect(
        self,
        frame: np.ndarray | None,
        now: float | None = None,
    ) -> CameraHealthStatus:
        """Inspect a BGR or grayscale frame and return its health status."""
        timestamp = time.time() if now is None else float(now)

        if frame is None:
            self._prev_gray = None
            status = CameraHealthStatus(
                healthy=False,
                state="fault",
                issues=["missing_frame"],
                brightness=0.0,
                blur_score=0.0,
                consecutive_black=self._consecutive_black,
                consecutive_frozen=self._consecutive_frozen,
                frames_inspected=self._frames_inspected,
                timestamp=timestamp,
            )
            self._last_status = status
            return status

        arr = np.asarray(frame)
        if arr.size == 0 or arr.ndim not in (2, 3) or arr.shape[0] == 0 or arr.shape[1] == 0:
            self._prev_gray = None
            status = CameraHealthStatus(
                healthy=False,
                state="fault",
                issues=["empty_frame"],
                brightness=0.0,
                blur_score=0.0,
                consecutive_black=self._consecutive_black,
                consecutive_frozen=self._consecutive_frozen,
                frames_inspected=self._frames_inspected,
                timestamp=timestamp,
            )
            self._last_status = status
            return status

        gray = _to_downscaled_gray(arr, self.config.sample_width, self.config.sample_height)
        self._frames_inspected += 1

        brightness = float(np.mean(gray))
        blur_score = _laplacian_variance(gray)

        is_black = brightness <= self.config.black_luma_threshold
        if is_black:
            self._consecutive_black += 1
        else:
            self._consecutive_black = 0

        if self._prev_gray is not None and self._prev_gray.shape == gray.shape:
            mean_diff = float(np.mean(np.abs(gray - self._prev_gray)))
            if mean_diff <= self.config.freeze_diff_threshold:
                self._consecutive_frozen += 1
            else:
                self._consecutive_frozen = 0
        else:
            self._consecutive_frozen = 0

        self._prev_gray = gray

        issues: list[str] = []
        has_fault = False

        if self._consecutive_black >= self.config.black_frame_limit:
            issues.append("black_frame")
            has_fault = True

        if self._consecutive_frozen >= self.config.freeze_frame_limit:
            issues.append("frozen_feed")
            has_fault = True

        if not is_black and blur_score < self.config.blur_variance_threshold:
            issues.append("blur_or_occluded")

        if has_fault:
            state = "fault"
        elif issues:
            state = "degraded"
        else:
            state = "ok"

        status = CameraHealthStatus(
            healthy=(state == "ok"),
            state=state,
            issues=issues,
            brightness=brightness,
            blur_score=blur_score,
            consecutive_black=self._consecutive_black,
            consecutive_frozen=self._consecutive_frozen,
            frames_inspected=self._frames_inspected,
            timestamp=timestamp,
        )
        self._last_status = status
        return status
