"""A small IoU tracker.

It is deliberately simple (no Kalman filter) but enough to stop counting the
same vehicle twice and to detect stop-line crossings without a per-frame
flicker.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


def iou(a: list[int], b: list[int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter == 0:
        return 0.0
    area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
    area_b = max(0, bx2 - bx1) * max(0, by2 - by1)
    return inter / float(area_a + area_b - inter)


@dataclass
class Track:
    track_id: int
    bbox: list[int]
    name: str
    confidence: float
    centroid: tuple[float, float]
    first_seen: int
    last_seen: int
    hits: int = 1
    history: deque = field(default_factory=lambda: deque(maxlen=30))
    flagged: set[str] = field(default_factory=set)

    def update(self, detection: dict, frame_index: int) -> None:
        self.bbox = detection["bbox"]
        self.confidence = detection["confidence"]
        self.name = detection["name"]
        self.centroid = self._centroid(self.bbox)
        self.last_seen = frame_index
        self.hits += 1
        self.history.append((frame_index, self.centroid))

    @staticmethod
    def _centroid(bbox: list[int]) -> tuple[float, float]:
        x1, y1, x2, y2 = bbox
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)

    def previous_centroid(self) -> tuple[float, float] | None:
        return self.history[-2][1] if len(self.history) >= 2 else None


class SimpleTracker:
    def __init__(self, iou_threshold: float = 0.3, max_age: int = 15):
        self.iou_threshold = iou_threshold
        self.max_age = max_age
        self.tracks: dict[int, Track] = {}
        self._next_id = 1
        self.frame_index = 0

    def update(self, detections: list[dict]) -> list[Track]:
        self.frame_index += 1
        unmatched = set(self.tracks.keys())
        matched_tracks: list[Track] = []

        for det in detections:
            best_id, best_iou = None, self.iou_threshold
            for track_id in unmatched:
                score = iou(det["bbox"], self.tracks[track_id].bbox)
                if score >= best_iou:
                    best_id, best_iou = track_id, score
            if best_id is None:
                track = Track(
                    track_id=self._next_id,
                    bbox=det["bbox"],
                    name=det["name"],
                    confidence=det["confidence"],
                    centroid=Track._centroid(det["bbox"]),
                    first_seen=self.frame_index,
                    last_seen=self.frame_index,
                )
                track.history.append((self.frame_index, track.centroid))
                self.tracks[track.track_id] = track
                self._next_id += 1
                matched_tracks.append(track)
            else:
                track = self.tracks[best_id]
                track.update(det, self.frame_index)
                unmatched.discard(best_id)
                matched_tracks.append(track)

        for track_id in list(unmatched):
            if self.frame_index - self.tracks[track_id].last_seen > self.max_age:
                del self.tracks[track_id]

        return matched_tracks

    def active(self) -> list[Track]:
        return [t for t in self.tracks.values() if self.frame_index - t.last_seen <= self.max_age]

    def reset(self) -> None:
        self.tracks.clear()
        self.frame_index = 0
