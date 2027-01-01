"""Shared video source resolution and OpenCV VideoCapture initialization."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import cv2

from core.config import project_path


def resolve_video_source(source: Any) -> Any:
    """Resolve local file paths relative to the project root while preserving devices and stream URLs."""
    if isinstance(source, str) and source not in ("0", "") and "://" not in source:
        return str(project_path(source))
    return source


def open_video_capture(
    source: Any,
    resolution: Sequence[int] | None = None,
) -> cv2.VideoCapture | None:
    """Open a cv2.VideoCapture for *source*, applying optional (width, height) dimensions."""
    resolved = resolve_video_source(source)
    cap = cv2.VideoCapture(resolved)
    if not cap.isOpened():
        return None
    if resolution is not None:
        width, height = resolution
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    return cap
