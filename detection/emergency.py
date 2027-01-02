"""Emergency vehicle detection.

Stock COCO weights do not contain ambulance/fire-truck classes, so automatic
detection is explicitly reported as unavailable instead of pretending.  A
custom model can be supplied via ``models.emergency``; when present it is used
and any detection is returned as an emergency vehicle.

Manual priority (operator override / 108-style dispatch feed) always works and
is handled by the signal controller.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config import project_path

logger = logging.getLogger("traffic.emergency")

YOLO: Any
try:
    from ultralytics import YOLO as _YOLO

    YOLO = _YOLO
except Exception:  # pragma: no cover
    YOLO = None


class EmergencyAccidentDetector:
    def __init__(self, config: dict):
        self.config = config
        raw = (config.get("models", {}) or {}).get("emergency")
        self.model: Any = None
        self.model_path: Path | None = None
        self.reason = "stock COCO classes do not include emergency vehicle types"
        self._predict_lock = threading.Lock()
        if raw and YOLO is not None:
            path = project_path(raw)
            if path.exists():
                try:
                    self.model = YOLO(str(path))
                    self.model_path = path
                    self.reason = ""
                    logger.info("loaded emergency detector %s", path)
                except Exception as exc:
                    self.reason = f"failed to load emergency model: {exc}"
                    logger.error(self.reason)

    @property
    def available(self) -> bool:
        return self.model is not None

    def analyze_emergency_situation(
        self, frame, detections: list[dict] | None = None
    ) -> dict:
        emergencies: list[dict] = []
        if self.model is not None and frame is not None:
            try:
                with self._predict_lock:
                    result = self.model.predict(source=frame, verbose=False)[0]
                names = getattr(self.model, "names", {}) or {}
                for box in getattr(result, "boxes", []) or []:
                    coords = [int(v) for v in box.xyxy[0].tolist()]
                    class_id = int(box.cls[0].item())
                    name = (
                        names.get(class_id, str(class_id))
                        if isinstance(names, dict)
                        else str(class_id)
                    )
                    emergencies.append(
                        {
                            "type": name.upper(),
                            "bbox": coords,
                            "center": (
                                (coords[0] + coords[2]) // 2,
                                (coords[1] + coords[3]) // 2,
                            ),
                            "confidence": round(float(box.conf[0].item()), 4),
                        }
                    )
            except Exception as exc:
                logger.error("emergency inference failed: %s", exc)

        return {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "emergency_vehicles": emergencies,
            "accidents": [],
            "available": self.available,
            "_status": "active" if self.available else "unavailable_v1",
            "_reason": self.reason,
        }

    def draw_emergency_analysis(self, frame, analysis: dict):
        import cv2

        for item in analysis.get("emergency_vehicles", []):
            x1, y1, x2, y2 = item["bbox"]
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 3)
            cv2.putText(
                frame,
                f"EMERGENCY: {item['type']}",
                (x1, max(18, y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 0, 255),
                2,
                cv2.LINE_AA,
            )
        return frame
