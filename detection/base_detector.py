"""YOLO detector wrapper with explicit model resolution.

No implicit downloads by default: a government deployment must know exactly
which weights are running.  Set ``models.allow_download`` to true only in
development.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config import project_path, resolve_model_path

logger = logging.getLogger("traffic.detector")

YOLO: Any
try:  # keep the app importable on machines without the ML stack
    from ultralytics import YOLO as _YOLO

    YOLO = _YOLO
except Exception:  # pragma: no cover - exercised only when deps are missing
    YOLO = None


@dataclass
class Detection:
    bbox: list[int]
    class_id: int
    name: str
    confidence: float

    def as_dict(self) -> dict:
        return {
            "bbox": self.bbox,
            "class_id": self.class_id,
            "name": self.name,
            "confidence": round(self.confidence, 4),
        }


class BaseDetector:
    def __init__(self, config: dict):
        self.config = config
        models = config.get("models", {})
        self.vehicle_classes = set(models.get("vehicle_classes") or [])
        self.confidence = float(models.get("confidence", 0.35))
        self.iou = float(models.get("iou", 0.45))
        self.imgsz = int(models.get("imgsz", 640))
        self.device = models.get("device", "auto")
        self.allow_download = bool(models.get("allow_download", False))
        self.model: Any = None
        self.model_path: Path | None = None
        self.model_name = ""
        self.load_error = ""
        self._predict_lock = threading.Lock()
        self.load_model(models.get("detector", ""), models.get("fallback", ""))

    # ------------------------------------------------------------------
    def load_model(self, primary: str, fallback: str = "") -> None:
        if YOLO is None:
            self.load_error = "ultralytics is not installed"
            logger.warning(self.load_error)
            return

        resolved = resolve_model_path(self.config)
        if resolved is None and self.allow_download:
            candidate = primary or fallback
            if candidate and not project_path(candidate).exists():
                try:
                    logger.warning(
                        "model %s not found; downloading because allow_download=true",
                        candidate,
                    )
                    self.model = YOLO(candidate)
                    self.model_path = project_path(candidate)
                    self.model_name = candidate
                    return
                except Exception as exc:  # pragma: no cover - network dependent
                    self.load_error = f"download failed: {exc}"
                    logger.error(self.load_error)
                    return
        if resolved is None:
            self.load_error = (
                f"no model file found (looked for {primary!r} and {fallback!r}); "
                "place weights in models/ or set TRAFFIC_MODEL"
            )
            logger.error(self.load_error)
            return

        try:
            self.model = YOLO(str(resolved))
            self.model_path = resolved
            self.model_name = resolved.name
            self.load_error = ""
            logger.info("loaded detector %s", resolved)
        except Exception as exc:
            self.model = None
            self.load_error = f"failed to load {resolved}: {exc}"
            logger.error(self.load_error)

    @property
    def available(self) -> bool:
        return self.model is not None

    def model_info(self) -> dict:
        return {
            "available": self.available,
            "name": self.model_name,
            "path": str(self.model_path) if self.model_path else None,
            "error": self.load_error,
            "confidence": self.confidence,
            "imgsz": self.imgsz,
            "device": self.device,
            "classes": sorted(self.vehicle_classes),
        }

    def _resolve_device(self):
        if self.device and self.device != "auto":
            return self.device
        try:
            import torch

            return "cuda:0" if torch.cuda.is_available() else "cpu"
        except Exception:
            return "cpu"

    def warmup(self) -> None:
        model = self.model
        if model is None:
            return
        import numpy as np

        blank = np.zeros((self.imgsz, self.imgsz, 3), dtype=np.uint8)
        try:
            with self._predict_lock:
                model.predict(
                    source=blank,
                    imgsz=self.imgsz,
                    device=self._resolve_device(),
                    verbose=False,
                )
        except Exception as exc:  # pragma: no cover - hardware dependent
            logger.warning("warmup failed: %s", exc)

    # ------------------------------------------------------------------
    def detect(self, frame) -> list[dict]:
        model = self.model
        if model is None or frame is None:
            return []
        try:
            with self._predict_lock:
                results = model.predict(
                    source=frame,
                    conf=self.confidence,
                    iou=self.iou,
                    imgsz=self.imgsz,
                    device=self._resolve_device(),
                    verbose=False,
                )
        except Exception as exc:
            logger.error("inference failed: %s", exc)
            return []
        if not results:
            return []

        result = results[0]
        boxes = getattr(result, "boxes", None)
        if boxes is None or len(boxes) == 0:
            return []

        names = getattr(self.model, "names", {}) or {}
        height, width = frame.shape[:2]
        detections: list[dict] = []
        for box in boxes:
            coords = box.xyxy[0].tolist()
            class_id = int(box.cls[0].item())
            name = (
                names.get(class_id, str(class_id))
                if isinstance(names, dict)
                else str(class_id)
            )
            if self.vehicle_classes and name not in self.vehicle_classes:
                continue
            x1, y1, x2, y2 = (int(v) for v in coords)
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(width - 1, x2), min(height - 1, y2)
            if x2 <= x1 or y2 <= y1:
                continue
            detections.append(
                Detection(
                    bbox=[x1, y1, x2, y2],
                    class_id=class_id,
                    name=name,
                    confidence=float(box.conf[0].item()),
                ).as_dict()
            )
        return detections
