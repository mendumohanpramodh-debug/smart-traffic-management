"""Traffic violation detection (red light and footpath encroachment)."""

from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from shapely.geometry import Point, Polygon
from shapely.prepared import prep

logger = logging.getLogger("traffic.violations")


class SnapshotWriter:
    """Bounded background writer that encodes and saves violation JPEG snapshots."""

    def __init__(self, snapshot_dir: str | Path, *, max_queue_size: int = 32):
        self.snapshot_dir = Path(snapshot_dir)
        self._max_queue_size = max(1, int(max_queue_size))
        self._queue: queue.Queue[tuple[object, list[Path]] | None] = queue.Queue(maxsize=self._max_queue_size)
        self._state_lock = threading.Lock()
        self._cond = threading.Condition()
        self._pending = 0
        self._stop_event = threading.Event()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._created_dirs: set[Path] = set()
        self.dropped_count = 0

    def _ensure_started(self) -> bool:
        with self._state_lock:
            if self._closed:
                return False
            if self._thread is None:
                self._ensure_dir(self.snapshot_dir)
                self._thread = threading.Thread(
                    target=self._run,
                    name="traffic-snapshot-writer",
                    daemon=True,
                )
                self._thread.start()
            return True

    def _ensure_dir(self, directory: Path) -> None:
        if directory in self._created_dirs:
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._created_dirs.add(directory)
        except Exception as exc:  # pragma: no cover - disk/permission issues
            logger.warning("could not create snapshot directory %s: %s", directory, exc)

    def enqueue(self, frame, paths: list[Path]) -> bool:
        if not paths:
            return True
        if not self._ensure_started():
            return False
        with self._cond:
            try:
                self._queue.put_nowait((frame, list(paths)))
            except queue.Full:
                self.dropped_count += 1
                logger.warning(
                    "violation snapshot queue full (maxsize=%d); dropping %d snapshot(s)",
                    self._max_queue_size,
                    len(paths),
                )
                return False
            self._pending += 1
        return True

    def _write_item(self, item: tuple[object, list[Path]]) -> None:
        frame, paths = item
        try:
            import cv2

            ok, buffer = cv2.imencode(".jpg", frame)
            if not ok:
                logger.warning("could not encode violation snapshot JPEG")
                return
            data = buffer.tobytes()
        except Exception as exc:  # pragma: no cover - OpenCV encoding error
            logger.warning("could not encode violation snapshot: %s", exc)
            return

        for path in paths:
            try:
                self._ensure_dir(path.parent)
                path.write_bytes(data)
            except Exception as exc:  # pragma: no cover - disk/permission issues
                logger.warning("could not save violation snapshot %s: %s", path, exc)

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue
            if item is None:
                self._queue.task_done()
                break
            try:
                self._write_item(item)
            finally:
                self._queue.task_done()
                with self._cond:
                    self._pending -= 1
                    if self._pending == 0:
                        self._cond.notify_all()

    def flush(self, timeout: float | None = 5.0) -> bool:
        with self._cond:
            if self._pending == 0:
                return True
            return self._cond.wait_for(lambda: self._pending == 0, timeout=timeout)

    def close(self, timeout: float = 5.0) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is None:
            return
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread.join(timeout=timeout)


class ViolationDetector:
    def __init__(
        self,
        config: dict,
        snapshot_dir: str | Path = "data/violations",
        *,
        create_snapshot_dir: bool = True,
    ):
        self.config = config
        self.snapshot_dir = Path(snapshot_dir)
        self._snapshot_dir_ready = False
        if create_snapshot_dir:
            self._ensure_snapshot_dir()
        stopline = config.get("stopline", {})
        self.stopline_enabled = bool(stopline.get("enabled", True))
        self.stopline_y = float(stopline.get("y", 0.72))
        self.stopline_lane = stopline.get("lane", "south")
        # Optional per-approach calibration: {"north": 0.61, "east": 0.55, ...}
        self.stopline_by_lane = {
            str(lane): float(value) for lane, value in (stopline.get("y_by_lane") or {}).items()
        }
        violations = config.get("violations", {})
        self.red_light_enabled = bool(violations.get("red_light", True))
        self.footpath_enabled = bool(violations.get("footpath", True))
        self.cooldown = float(violations.get("cooldown_seconds", 8))
        self.min_confidence = float(violations.get("min_confidence", 0.4))
        self._last_seen: dict[str, float] = {}
        self._poly_cache: dict[tuple[str, int, int], object | None] = {}

    def _ensure_snapshot_dir(self) -> None:
        if self._snapshot_dir_ready:
            return
        try:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            self._snapshot_dir_ready = True
        except Exception as exc:  # pragma: no cover - disk/permission issues
            logger.warning("could not create snapshot directory: %s", exc)

    def _to_pixels(self, value: float, height: int) -> float:
        return value * height if 0 <= value <= 1 else value

    def _line_y(self, height: int, lane: str | None = None) -> float:
        value = self.stopline_by_lane.get(lane, self.stopline_y) if lane else self.stopline_y
        return self._to_pixels(value, height)

    def _prune_expired(self, now: float) -> None:
        while self._last_seen:
            oldest_key, oldest_ts = next(iter(self._last_seen.items()))
            if now - oldest_ts < self.cooldown:
                break
            del self._last_seen[oldest_key]

    def _cooldown_ok(self, key: str, now: float) -> bool:
        self._prune_expired(now)
        last = self._last_seen.get(key)
        if last is not None and now - last < self.cooldown:
            return False
        if key in self._last_seen:
            del self._last_seen[key]
        self._last_seen[key] = now
        return True

    def _snapshot_path(self, track_id: int) -> Path:
        name = f"violation_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{track_id}.jpg"
        return self.snapshot_dir / name

    def _save_snapshot(self, frame, track_id: int) -> str | None:
        try:
            import cv2

            self._ensure_snapshot_dir()
            path = self._snapshot_path(track_id)
            cv2.imwrite(str(path), frame)
            return str(path)
        except Exception as exc:  # pragma: no cover - disk/permission issues
            logger.warning("could not save violation snapshot: %s", exc)
            return None

    # ------------------------------------------------------------------
    def analyze(
        self,
        frame,
        tracks: list,
        signal_states: dict[str, str] | None = None,
        *,
        lane_for_point=None,
        now: float | None = None,
        save_snapshots: bool = True,
        snapshot_writer: SnapshotWriter | None = None,
    ) -> dict:
        now = time.monotonic() if now is None else now
        if self._last_seen:
            self._prune_expired(now)
        height, width = frame.shape[:2]
        signal_states = signal_states or {}
        red_light: list[dict] = []
        footpath: list[dict] = []
        pending_snapshots: list[tuple[dict, Path]] = []

        footpath_polys: list[tuple[str, object]] = []
        if self.footpath_enabled:
            regions = self.config.get("footpath_regions", {}) or {}
            for region_name, region in regions.items():
                poly = self._prepared_polygon(region_name, region, width, height)
                if poly is not None:
                    footpath_polys.append((region_name, poly))

        for track in tracks:
            if track.confidence < self.min_confidence:
                continue
            prev = track.previous_centroid()
            current = track.centroid
            mapped_lane = lane_for_point(current) if lane_for_point else None
            lane = mapped_lane or self.stopline_lane
            line_y = self._line_y(height, lane)

            if self.red_light_enabled and prev is not None and (mapped_lane or lane_for_point is None):
                crossed = prev[1] < line_y <= current[1]
                if crossed and signal_states.get(lane) == "RED":
                    key = f"red:{track.track_id}"
                    if key not in track.flagged and self._cooldown_ok(key, now):
                        track.flagged.add(key)
                        snapshot: str | None = None
                        target_path: Path | None = None
                        if save_snapshots:
                            if snapshot_writer is not None:
                                target_path = self._snapshot_path(track.track_id)
                                snapshot = str(target_path)
                            else:
                                snapshot = self._save_snapshot(frame, track.track_id)
                        record = {
                            "track_id": track.track_id,
                            "lane_id": lane,
                            "type": "RED_LIGHT",
                            "vehicle_class": track.name,
                            "confidence": round(track.confidence, 4),
                            "bbox": track.bbox,
                            "snapshot": snapshot,
                        }
                        red_light.append(record)
                        if target_path is not None:
                            pending_snapshots.append((record, target_path))

            if footpath_polys:
                point = Point(*current)
                for region_name, poly in footpath_polys:
                    if poly.contains(point):
                        key = f"foot:{track.track_id}:{region_name}"
                        if key not in track.flagged and self._cooldown_ok(key, now):
                            track.flagged.add(key)
                            snapshot = None
                            target_path = None
                            if save_snapshots:
                                if snapshot_writer is not None:
                                    target_path = self._snapshot_path(track.track_id)
                                    snapshot = str(target_path)
                                else:
                                    snapshot = self._save_snapshot(frame, track.track_id)
                            record = {
                                "track_id": track.track_id,
                                "lane_id": region_name,
                                "type": "FOOTPATH",
                                "vehicle_class": track.name,
                                "confidence": round(track.confidence, 4),
                                "bbox": track.bbox,
                                "snapshot": snapshot,
                            }
                            footpath.append(record)
                            if target_path is not None:
                                pending_snapshots.append((record, target_path))

        if pending_snapshots and snapshot_writer is not None:
            frame_copy = frame.copy()
            paths = [path for _, path in pending_snapshots]
            if not snapshot_writer.enqueue(frame_copy, paths):
                for record, _ in pending_snapshots:
                    record["snapshot"] = None

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total_violations": len(red_light) + len(footpath),
            "red_light_violations": red_light,
            "footpath_violations": footpath,
            "helmet_violations": [],
            "counts": {"red_light": len(red_light), "footpath": len(footpath), "helmet": 0},
        }

    def _prepared_polygon(self, region_name: str, region, width: int, height: int):
        key = (region_name, width, height)
        if key in self._poly_cache:
            return self._poly_cache[key]
        poly = self._polygon(region, width, height)
        prepared = prep(poly) if poly is not None else None
        self._poly_cache[key] = prepared
        return prepared

    def _polygon(self, region, width: int, height: int):
        if not region or len(region) < 3:
            return None

        normalized = all(0 <= float(v) <= 1 for point in region for v in point)
        points = (
            [(float(x) * width, float(y) * height) for x, y in region]
            if normalized
            else [(float(x), float(y)) for x, y in region]
        )
        return Polygon(points)

    # ------------------------------------------------------------------
    def draw_violations(self, frame, violations: dict):
        import cv2

        if self.stopline_enabled:
            lines = self.stopline_by_lane or {self.stopline_lane: self.stopline_y}
            for lane, _ in lines.items():
                y = int(self._line_y(frame.shape[0], lane))
                cv2.line(frame, (0, y), (frame.shape[1], y), (0, 200, 255), 2)
                cv2.putText(
                    frame,
                    f"STOP LINE ({lane.upper()})",
                    (10, max(16, y - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (0, 200, 255),
                    1,
                    cv2.LINE_AA,
                )

        for key, color, label in (
            ("red_light_violations", (0, 140, 255), "RED LIGHT"),
            ("footpath_violations", (0, 0, 255), "FOOTPATH"),
        ):
            for item in violations.get(key, []):
                x1, y1, x2, y2 = item.get("bbox", [0, 0, 0, 0])
                cv2.rectangle(frame, (x1, y1), (x2, y2), color, 3)
                cv2.putText(
                    frame,
                    f"{label} #{item.get('track_id', '?')}",
                    (x1, max(18, y1 - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    color,
                    2,
                    cv2.LINE_AA,
                )
        return frame
