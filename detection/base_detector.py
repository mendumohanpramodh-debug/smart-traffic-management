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

from core.config import project_path, resolve_model_path

logger = logging.getLogger("traffic.detector")

try:  # keep the app importable on machines without the ML stack
    from ultralytics import YOLO
except Exception:  # pragma: no cover - exercised only when deps are missing
    YOLO = None


def _to_list(values):
    if hasattr(values, "detach"):
        values = values.detach()
    if hasattr(values, "cpu"):
        values = values.cpu()
    if hasattr(values, "numpy"):
        values = values.numpy()
    if hasattr(values, "tolist"):
        return values.tolist()
    return list(values)


def _lookup_class_name(names, class_id: int) -> str:
    if isinstance(names, dict):
        if class_id in names:
            return str(names[class_id])
        key = str(class_id)
        if key in names:
            return str(names[key])
        return key
    if isinstance(names, (list, tuple)):
        if 0 <= class_id < len(names):
            return str(names[class_id])
        return str(class_id)
    return str(class_id)


def _extract_boxes(boxes) -> list[tuple[list[float], int, float]]:
    if boxes is None:
        return []

    xyxy = getattr(boxes, "xyxy", None)
    cls = getattr(boxes, "cls", None)
    conf = getattr(boxes, "conf", None)
    if xyxy is not None and cls is not None and conf is not None:
        xyxy_list = _to_list(xyxy)
        cls_list = _to_list(cls)
        conf_list = _to_list(conf)
        extracted: list[tuple[list[float], int, float]] = []
        for coords, cls_val, conf_val in zip(xyxy_list, cls_list, conf_list):
            if isinstance(cls_val, (list, tuple)):
                cls_val = cls_val[0]
            if isinstance(conf_val, (list, tuple)):
                conf_val = conf_val[0]
            extracted.append((coords, int(cls_val), float(conf_val)))
        return extracted

    extracted = []
    for box in boxes:
        coords = _to_list(box.xyxy[0])
        cls_raw = box.cls[0]
        class_id = int(cls_raw.item() if hasattr(cls_raw, "item") else cls_raw)
        conf_raw = box.conf[0]
        confidence = float(conf_raw.item() if hasattr(conf_raw, "item") else conf_raw)
        extracted.append((coords, class_id, confidence))
    return extracted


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
        self._resolved_device = self._resolve_device()
        self.allow_download = bool(models.get("allow_download", False))
        self.model = None
        self.model_path: Path | None = None
        self.model_name = ""
        self.load_error = ""
        self._allowed_class_ids: list[int] | None = None
        self._allowed_classes_model: object | None = None
        self._predict_lock = threading.Lock()
        self.load_model(models.get("detector", ""), models.get("fallback", ""))

    # ------------------------------------------------------------------
    def _compute_allowed_class_ids(self) -> list[int] | None:
        if not self.vehicle_classes or self.model is None:
            return None
        names = getattr(self.model, "names", None)
        if not names:
            return None
        if isinstance(names, dict):
            return sorted(int(cid) for cid, cname in names.items() if cname in self.vehicle_classes)
        if isinstance(names, (list, tuple)):
            return sorted(cid for cid, cname in enumerate(names) if cname in self.vehicle_classes)
        return None

    def _refresh_allowed_class_ids(self) -> None:
        self._allowed_class_ids = self._compute_allowed_class_ids()
        self._allowed_classes_model = self.model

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
                    logger.warning("model %s not found; downloading because allow_download=true", candidate)
                    self.model = YOLO(candidate)
                    self.model_path = project_path(candidate)
                    self.model_name = candidate
                    self._refresh_allowed_class_ids()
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
            self._refresh_allowed_class_ids()
            logger.info("loaded detector %s", resolved)
        except Exception as exc:
            self.model = None
            self._refresh_allowed_class_ids()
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
        if not self.available:
            return
        import numpy as np

        blank = np.zeros((self.imgsz, self.imgsz, 3), dtype=np.uint8)
        try:
            with self._predict_lock:
                self.model.predict(source=blank, imgsz=self.imgsz, device=self._resolved_device, verbose=False)
        except Exception as exc:  # pragma: no cover - hardware dependent
            logger.warning("warmup failed: %s", exc)

    # ------------------------------------------------------------------
    def detect(self, frame) -> list[dict]:
        if not self.available or frame is None:
            return []
        if self._allowed_classes_model is not self.model:
            self._refresh_allowed_class_ids()
        if self._allowed_class_ids is not None and len(self._allowed_class_ids) == 0:
            return []

        predict_kwargs = {
            "source": frame,
            "conf": self.confidence,
            "iou": self.iou,
            "imgsz": self.imgsz,
            "device": self._resolved_device,
            "verbose": False,
        }
        if self._allowed_class_ids is not None:
            predict_kwargs["classes"] = self._allowed_class_ids

        try:
            with self._predict_lock:
                results = self.model.predict(**predict_kwargs)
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
        for coords, class_id, confidence in _extract_boxes(boxes):
            name = _lookup_class_name(names, class_id)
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
                    confidence=confidence,
                ).as_dict()
            )
        return detections
