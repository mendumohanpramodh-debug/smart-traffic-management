"""Track ID stability and short-occlusion recovery for vehicle tracking.

Wraps IoU-based data association with constant-velocity bounding-box prediction
so vehicles temporarily occluded for 1..``max_missed`` frames are re-associated
with their original ``track_id`` instead of minting duplicate IDs.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

BBox = tuple[float, float, float, float]


def _normalize_bbox(raw: Any) -> BBox | None:
    """Extract and validate an ``(x1, y1, x2, y2)`` bounding box.

    Accepts either a mapping containing a ``"bbox"`` key or a 4-element numeric
    sequence. Returns ``None`` for malformed, non-finite, zero-area, or
    inverted boxes.
    """
    if isinstance(raw, Mapping):
        coords = raw.get("bbox")
    else:
        coords = raw

    if isinstance(coords, (str, bytes)) or not isinstance(coords, Sequence) or len(coords) != 4:
        return None

    values: list[float] = []
    for item in coords:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        val = float(item)
        if not math.isfinite(val):
            return None
        values.append(val)

    x1, y1, x2, y2 = values
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _bbox_centroid(bbox: BBox) -> tuple[float, float]:
    x1, y1, x2, y2 = bbox
    return ((x1 + x2) * 0.5, (y1 + y2) * 0.5)


def _shift_bbox(bbox: BBox, velocity_xy: tuple[float, float], steps: int = 1) -> BBox:
    x1, y1, x2, y2 = bbox
    dx = velocity_xy[0] * steps
    dy = velocity_xy[1] * steps
    return (x1 + dx, y1 + dy, x2 + dx, y2 + dy)


def bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute Intersection-over-Union between two ``(x1, y1, x2, y2)`` boxes.

    Returns ``0.0`` for disjoint, zero-area, inverted, or non-finite boxes.
    """
    box_a = _normalize_bbox(a)
    box_b = _normalize_bbox(b)
    if box_a is None or box_b is None:
        return 0.0

    ax1, ay1, ax2, ay2 = box_a
    bx1, by1, bx2, by2 = box_b

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = ix2 - ix1
    ih = iy2 - iy1
    if iw <= 0.0 or ih <= 0.0:
        return 0.0

    inter = iw * ih
    area_a = (ax2 - ax1) * (ay2 - ay1)
    area_b = (bx2 - bx1) * (by2 - by1)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return inter / union


@dataclass
class StableTrackState:
    """State snapshot for a tracked vehicle with velocity and occlusion metadata."""

    track_id: int
    bbox: BBox
    velocity_xy: tuple[float, float] = (0.0, 0.0)
    missed_frames: int = 0
    hits: int = 1
    confirmed: bool = False
    last_seen_ts: float = 0.0

    @property
    def centroid(self) -> tuple[float, float]:
        """Center point ``(cx, cy)`` of the last observed bounding box."""
        return _bbox_centroid(self.bbox)

    def predicted_bbox(self, steps: int = 1) -> BBox:
        """Project ``bbox`` forward by ``steps`` frames using constant velocity."""
        return _shift_bbox(self.bbox, self.velocity_xy, steps=steps)


class OcclusionAwareTracker:
    """IoU tracker with constant-velocity prediction for short-occlusion recovery.

    Parameters
    ----------
    iou_threshold:
        Minimum IoU between a detection and a track's predicted bounding box
        required for association (``0.0 <= iou_threshold <= 1.0``).
    max_missed:
        Maximum consecutive missed frames a track is retained before expiring
        (``max_missed >= 0``). Occlusions of ``1..max_missed`` frames can be
        recovered with the original ``track_id``.
    min_hits:
        Number of matched detections required before a tentative track becomes
        ``confirmed`` (``min_hits >= 1``).
    velocity_alpha:
        Exponential smoothing factor for per-frame velocity updates
        (``0.0 <= velocity_alpha <= 1.0``). Higher values weight the latest
        observation more strongly.
    """

    def __init__(
        self,
        iou_threshold: float = 0.3,
        max_missed: int = 5,
        min_hits: int = 2,
        velocity_alpha: float = 0.5,
    ) -> None:
        if not (0.0 <= iou_threshold <= 1.0) or not math.isfinite(iou_threshold):
            raise ValueError("iou_threshold must be a finite float in [0.0, 1.0]")
        if max_missed < 0:
            raise ValueError("max_missed must be >= 0")
        if min_hits < 1:
            raise ValueError("min_hits must be >= 1")
        if not (0.0 <= velocity_alpha <= 1.0) or not math.isfinite(velocity_alpha):
            raise ValueError("velocity_alpha must be a finite float in [0.0, 1.0]")

        self.iou_threshold = float(iou_threshold)
        self.max_missed = int(max_missed)
        self.min_hits = int(min_hits)
        self.velocity_alpha = float(velocity_alpha)

        self._tracks: dict[int, StableTrackState] = {}
        self._next_id = 1
        self._recovered_occlusions = 0
        self._id_switches_avoided = 0
        self._total_tracks_created = 0

    def _create_track(self, bbox: BBox, ts: float) -> StableTrackState:
        track = StableTrackState(
            track_id=self._next_id,
            bbox=bbox,
            velocity_xy=(0.0, 0.0),
            missed_frames=0,
            hits=1,
            confirmed=1 >= self.min_hits,
            last_seen_ts=ts,
        )
        self._tracks[track.track_id] = track
        self._next_id += 1
        self._total_tracks_created += 1
        return track

    def _age_and_prune(self, unmatched_track_ids: Iterable[int]) -> None:
        for track_id in list(unmatched_track_ids):
            track = self._tracks[track_id]
            track.missed_frames += 1
            if track.missed_frames > self.max_missed:
                del self._tracks[track_id]

    def _update_matched_track(
        self,
        track: StableTrackState,
        new_bbox: BBox,
        pred_iou: float,
        ts: float,
    ) -> None:
        was_occluded = track.missed_frames > 0
        static_iou = bbox_iou(new_bbox, track.bbox)

        elapsed_frames = track.missed_frames + 1
        old_cx, old_cy = _bbox_centroid(track.bbox)
        new_cx, new_cy = _bbox_centroid(new_bbox)
        obs_vx = (new_cx - old_cx) / elapsed_frames
        obs_vy = (new_cy - old_cy) / elapsed_frames

        if track.hits == 1:
            # Bootstrap velocity directly from the first observed displacement.
            new_vx, new_vy = obs_vx, obs_vy
        else:
            alpha = self.velocity_alpha
            prev_vx, prev_vy = track.velocity_xy
            new_vx = alpha * obs_vx + (1.0 - alpha) * prev_vx
            new_vy = alpha * obs_vy + (1.0 - alpha) * prev_vy

        track.bbox = new_bbox
        track.velocity_xy = (new_vx, new_vy)
        track.missed_frames = 0
        track.hits += 1
        if track.hits >= self.min_hits:
            track.confirmed = True
        track.last_seen_ts = ts

        if was_occluded:
            self._recovered_occlusions += 1
            self._id_switches_avoided += 1
        elif static_iou < self.iou_threshold <= pred_iou:
            self._id_switches_avoided += 1

    def update(
        self,
        detections: Iterable[Any] | None,
        timestamp: float | None = None,
    ) -> list[StableTrackState]:
        """Process detections for a single frame and return matched tracks.

        Each detection may be a dictionary with a ``"bbox"`` key (matching
        ``SimpleTracker`` conventions) or a raw 4-element ``[x1, y1, x2, y2]``
        sequence. Invalid or degenerate boxes are ignored safely.
        """
        ts = time.monotonic() if timestamp is None else float(timestamp)

        valid_boxes: list[BBox] = []
        if detections is not None:
            for det in detections:
                box = _normalize_bbox(det)
                if box is not None:
                    valid_boxes.append(box)

        if not valid_boxes:
            self._age_and_prune(self._tracks.keys())
            return []

        if not self._tracks:
            return [self._create_track(box, ts) for box in valid_boxes]

        # Predict each active track's position for the current frame.
        predicted_boxes: dict[int, BBox] = {
            tid: track.predicted_bbox(steps=track.missed_frames + 1)
            for tid, track in self._tracks.items()
        }

        # Score all candidate (detection, track) pairs above iou_threshold.
        candidates: list[tuple[float, bool, int, int, int]] = []
        for det_idx, det_box in enumerate(valid_boxes):
            for tid, pred_box in predicted_boxes.items():
                score = bbox_iou(det_box, pred_box)
                if score >= self.iou_threshold:
                    track = self._tracks[tid]
                    # Sort key: highest IoU, confirmed before tentative,
                    # fewer missed frames, deterministic track_id & det_idx.
                    candidates.append(
                        (-score, not track.confirmed, track.missed_frames, tid, det_idx)
                    )

        candidates.sort()

        matched_by_det: dict[int, StableTrackState] = {}
        matched_track_ids: set[int] = set()

        for neg_score, _not_confirmed, _missed, tid, det_idx in candidates:
            if det_idx in matched_by_det or tid in matched_track_ids:
                continue
            track = self._tracks[tid]
            self._update_matched_track(track, valid_boxes[det_idx], -neg_score, ts)
            matched_by_det[det_idx] = track
            matched_track_ids.add(tid)

        unmatched_track_ids = [tid for tid in self._tracks if tid not in matched_track_ids]
        self._age_and_prune(unmatched_track_ids)

        for det_idx, det_box in enumerate(valid_boxes):
            if det_idx not in matched_by_det:
                matched_by_det[det_idx] = self._create_track(det_box, ts)

        return [matched_by_det[idx] for idx in range(len(valid_boxes))]

    def metrics(self) -> dict[str, int]:
        """Return current track stability and occlusion recovery metrics."""
        return {
            "active_tracks": len(self._tracks),
            "recovered_occlusions": self._recovered_occlusions,
            "id_switches_avoided": self._id_switches_avoided,
            "total_tracks_created": self._total_tracks_created,
        }

    def get_active_tracks(self) -> list[StableTrackState]:
        """Return all currently tracked states (including briefly occluded tracks)."""
        return list(self._tracks.values())

    def get_confirmed_tracks(self) -> list[StableTrackState]:
        """Return all active tracks that have reached ``min_hits`` confirmation."""
        return [track for track in self._tracks.values() if track.confirmed]

    def get_track(self, track_id: int) -> StableTrackState | None:
        """Look up an active track by ``track_id``."""
        return self._tracks.get(track_id)

    def reset(self) -> None:
        """Clear all active tracks and reset IDs and stability metrics."""
        self._tracks.clear()
        self._next_id = 1
        self._recovered_occlusions = 0
        self._id_switches_avoided = 0
        self._total_tracks_created = 0
