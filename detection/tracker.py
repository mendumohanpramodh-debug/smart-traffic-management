"""A small IoU tracker.

It is deliberately simple (no Kalman filter) but enough to stop counting the
same vehicle twice and to detect stop-line crossings without a per-frame
flicker.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

np: Any
try:
    import numpy as _np

    np = _np
except ImportError:  # pragma: no cover
    np = None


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


def _iou_matrix(det_boxes: list[list[int]], track_boxes: list[list[int]]):
    """Compute pairwise IoU matrix of shape (len(det_boxes), len(track_boxes))."""
    if not det_boxes or not track_boxes:
        return np.empty((len(det_boxes), len(track_boxes)), dtype=np.float64)

    a = np.asarray(det_boxes, dtype=np.float64)
    b = np.asarray(track_boxes, dtype=np.float64)

    ix1 = np.maximum(a[:, 0:1], b[:, 0])
    iy1 = np.maximum(a[:, 1:2], b[:, 1])
    ix2 = np.minimum(a[:, 2:3], b[:, 2])
    iy2 = np.minimum(a[:, 3:4], b[:, 3])

    iw = np.maximum(0.0, ix2 - ix1)
    ih = np.maximum(0.0, iy2 - iy1)
    inter = iw * ih

    area_a = np.maximum(0.0, a[:, 2] - a[:, 0]) * np.maximum(0.0, a[:, 3] - a[:, 1])
    area_b = np.maximum(0.0, b[:, 2] - b[:, 0]) * np.maximum(0.0, b[:, 3] - b[:, 1])
    union = area_a[:, None] + area_b[None, :] - inter

    out = np.zeros_like(inter, dtype=np.float64)
    np.divide(inter, union, out=out, where=(inter > 0.0) & (union > 0.0))
    return out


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

    def _create_track(self, det: dict) -> Track:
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
        return track

    def _prune_stale(self, track_ids) -> None:
        for track_id in list(track_ids):
            if self.frame_index - self.tracks[track_id].last_seen > self.max_age:
                del self.tracks[track_id]

    def update(self, detections: list[dict]) -> list[Track]:
        self.frame_index += 1
        if not detections:
            self._prune_stale(self.tracks.keys())
            return []

        if not self.tracks:
            return [self._create_track(det) for det in detections]

        if np is None:
            return self._update_python(detections)

        track_ids = list(self.tracks.keys())
        num_tracks = len(track_ids)
        num_dets = len(detections)
        scores = _iou_matrix(
            [det["bbox"] for det in detections],
            [self.tracks[tid].bbox for tid in track_ids],
        )

        used = [False] * num_tracks
        remaining = num_tracks
        matched_tracks: list[Track] = []

        for row_idx, det in enumerate(detections):
            if remaining > 0:
                row = scores[row_idx]
                best_col = int(row.argmax())
                best_score = float(row[best_col])
            else:
                best_col = -1
                best_score = -1.0

            if best_col >= 0 and best_score >= self.iou_threshold:
                best_id = track_ids[best_col]
                track = self.tracks[best_id]
                track.update(det, self.frame_index)
                used[best_col] = True
                remaining -= 1
                if remaining > 0 and row_idx + 1 < num_dets:
                    scores[row_idx + 1 :, best_col] = -1.0
                matched_tracks.append(track)
            else:
                matched_tracks.append(self._create_track(det))

        unmatched_ids = [
            track_id for col_idx, track_id in enumerate(track_ids) if not used[col_idx]
        ]
        self._prune_stale(unmatched_ids)
        return matched_tracks

    def _update_python(self, detections: list[dict]) -> list[Track]:
        track_ids = list(self.tracks.keys())
        unmatched = set(track_ids)
        matched_tracks: list[Track] = []

        for det in detections:
            db = det["bbox"]
            dx1, dy1, dx2, dy2 = db
            best_id, best_iou = None, -1.0
            for track_id in track_ids:
                if track_id not in unmatched:
                    continue
                tb = self.tracks[track_id].bbox
                if dx2 <= tb[0] or tb[2] <= dx1 or dy2 <= tb[1] or tb[3] <= dy1:
                    if best_iou >= 0.0 or self.iou_threshold > 0.0:
                        continue
                    score = 0.0
                else:
                    score = iou(db, tb)
                if score > best_iou and score >= self.iou_threshold:
                    best_id, best_iou = track_id, score
            if best_id is None:
                matched_tracks.append(self._create_track(det))
            else:
                track = self.tracks[best_id]
                track.update(det, self.frame_index)
                unmatched.discard(best_id)
                matched_tracks.append(track)

        self._prune_stale(unmatched)
        return matched_tracks

    def active(self) -> list[Track]:
        return [
            t
            for t in self.tracks.values()
            if self.frame_index - t.last_seen <= self.max_age
        ]

    def reset(self) -> None:
        self.tracks.clear()
        self.frame_index = 0
