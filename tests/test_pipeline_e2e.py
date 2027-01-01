"""Fast, deterministic end-to-end pipeline and LiveWorker integration tests.

Exercises SmartTrafficManagementSystem and LiveWorker from synthetic BGR frames
and stubbed detections through tracking, lane density, violation detection,
emergency preemption, adaptive signal control, frame annotation, concurrent
snapshot publishing, and SQLite persistence—with zero model weights required.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from dashboard.worker import LiveWorker
from main import SmartTrafficManagementSystem
from tests.conftest import base_config

FRAME_W = 640
FRAME_H = 360

EXPECTED_SNAPSHOT_KEYS = frozenset(
    {
        "timestamp",
        "frame_number",
        "detections",
        "tracks",
        "density",
        "violations",
        "emergencies",
        "signals",
        "stats",
        "detector",
    }
)


def _make_frame(frame_idx: int = 0) -> np.ndarray:
    """Create a deterministic synthetic BGR frame (640x360)."""
    frame = np.full((FRAME_H, FRAME_W, 3), 24, dtype=np.uint8)
    # Subtle per-frame stripe so each frame is distinct and visually realistic.
    offset = (frame_idx * 17) % (FRAME_W - 40)
    cv2.rectangle(frame, (offset, 10), (offset + 40, 30), (60, 80, 100), -1)
    return frame


def _det(bbox: list[int], name: str = "car", confidence: float = 0.92, class_id: int = 2) -> dict:
    return {
        "bbox": list(bbox),
        "class_id": class_id,
        "name": name,
        "confidence": confidence,
    }


def _e2e_config(tmp_path: Path) -> dict:
    """Build an isolated config that never loads model weights from disk."""
    cfg = base_config(tmp_path)
    cfg["resolution"] = [FRAME_W, FRAME_H]
    cfg["fps"] = 30
    cfg["models"]["detector"] = ""
    cfg["models"]["fallback"] = ""
    cfg["models"]["emergency"] = None
    cfg["models"]["allow_download"] = False
    cfg["signal"] = {
        "min_green": 8,
        "max_green": 20,
        "yellow": 3,
        "all_red": 1,
        "adaptive": True,
    }
    cfg["stopline"] = {
        "enabled": True,
        "y": 0.6,
        "lane": "south",
        "y_by_lane": {},
    }
    cfg["violations"] = {
        "red_light": True,
        "footpath": True,
        "cooldown_seconds": 8,
        "min_confidence": 0.4,
    }
    cfg["footpath_regions"] = {
        "west_sidewalk": [[0.0, 0.0], [0.2, 0.0], [0.2, 0.35], [0.0, 0.35]],
    }
    return cfg


@pytest.fixture
def e2e_system(tmp_path: Path) -> SmartTrafficManagementSystem:
    cfg = _e2e_config(tmp_path)
    system = SmartTrafficManagementSystem(config=cfg, setup_logs=False, persist=True)
    # Redirect violation snapshot writes into tmp_path to keep the repo clean.
    system.violation_detector.snapshot_dir = tmp_path / "violations"
    return system


class _SyntheticCapture:
    """In-memory cv2.VideoCapture stub for deterministic LiveWorker testing."""

    def __init__(self, frames: list[np.ndarray], fps: float = 60.0):
        self._frames = frames
        self._fps = fps
        self._index = 0
        self._opened = True
        self.released = False

    def isOpened(self) -> bool:
        return self._opened

    def set(self, prop: int, value: float) -> bool:
        if prop == cv2.CAP_PROP_POS_FRAMES:
            self._index = int(value)
        return True

    def get(self, prop: int) -> float:
        if prop == cv2.CAP_PROP_FPS:
            return self._fps
        if prop == cv2.CAP_PROP_FRAME_WIDTH:
            return float(FRAME_W)
        if prop == cv2.CAP_PROP_FRAME_HEIGHT:
            return float(FRAME_H)
        return 0.0

    def grab(self) -> bool:
        if not self._opened or self._index >= len(self._frames):
            return False
        self._index += 1
        return True

    def read(self):
        if not self._opened or self._index >= len(self._frames):
            return False, None
        frame = self._frames[self._index].copy()
        self._index += 1
        return True, frame

    def release(self) -> None:
        self._opened = False
        self.released = True


def test_pipeline_sequence_updates_counts_tracks_signals_and_frame_buffer(
    e2e_system: SmartTrafficManagementSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Processing a sequence of synthetic frames updates counts, tracks, signals, and JPEG buffer."""
    # Lane polygons on 640x360:
    #   north: x in [150, 325], y in [150, 250]
    #   east:  x in [475, 640], y in [150, 310]
    #   south: x in [250, 475], y in [250, 360]
    #   west:  x in [0, 150],   y in [150, 270]
    # Frame 0: north has 2 cars, east has 1 car -> north gets initial GREEN.
    # Frames 1..4: north has 1 car (same track shifting slightly), east has 3 cars ->
    # after GREEN(8s) -> YELLOW(3s) -> ALL_RED(1s), adaptive controller picks east!
    script = [
        # (timestamp, detections)
        (
            100.0,
            [
                _det([180, 150, 230, 200], "car", 0.95),
                _det([245, 160, 295, 210], "bus", 0.90),
                _det([500, 180, 550, 230], "car", 0.88),
            ],
        ),
        (
            102.0,
            [
                _det([184, 154, 234, 204], "car", 0.94),  # overlaps frame-0 north car
                _det([504, 184, 554, 234], "car", 0.89),  # overlaps frame-0 east car
                _det([560, 185, 610, 235], "truck", 0.91),
                _det([510, 240, 560, 290], "car", 0.87),
            ],
        ),
        # t=109.0 -> min_green (8s) expired -> YELLOW
        (
            109.0,
            [
                _det([186, 156, 236, 206], "car", 0.93),
                _det([506, 186, 556, 236], "car", 0.90),
                _det([562, 187, 612, 237], "truck", 0.91),
                _det([512, 242, 562, 292], "car", 0.86),
            ],
        ),
        # t=113.0 -> yellow (3s) expired -> ALL_RED
        (
            113.0,
            [
                _det([508, 188, 558, 238], "car", 0.90),
                _det([564, 189, 614, 239], "truck", 0.92),
                _det([514, 244, 564, 294], "car", 0.85),
            ],
        ),
        # t=115.0 -> all_red (1s) expired -> adaptive picks highest-demand lane (east)
        (
            115.0,
            [
                _det([510, 190, 560, 240], "car", 0.91),
                _det([566, 191, 616, 241], "truck", 0.93),
                _det([516, 246, 566, 296], "car", 0.88),
            ],
        ),
    ]

    idx = {"i": 0}

    def fake_detect(_frame):
        dets = script[idx["i"]][1]
        idx["i"] += 1
        return dets

    monkeypatch.setattr(e2e_system.density_detector, "detect", fake_detect)

    results_list = []
    annotated_frames = []
    for step, (ts, _dets) in enumerate(script):
        raw = _make_frame(step)
        results, annotated = e2e_system.process_and_render(raw.copy(), now=ts, persist=True)
        results_list.append(results)
        annotated_frames.append((raw, annotated))

    # 1. Lane counts & density levels
    assert results_list[0]["density"]["lane_counts"] == {"north": 2, "east": 1, "south": 0, "west": 0}
    assert results_list[0]["density"]["total_vehicles"] == 3
    assert results_list[1]["density"]["lane_counts"] == {"north": 1, "east": 3, "south": 0, "west": 0}
    assert results_list[1]["density"]["total_vehicles"] == 4
    assert results_list[4]["density"]["lane_counts"]["east"] == 3

    # 2. Stable vehicle tracking IDs across frames
    f0_ids = {t["id"] for t in results_list[0]["tracks"]}
    f1_ids = {t["id"] for t in results_list[1]["tracks"]}
    assert len(f0_ids) == 3
    # Two vehicles from frame 0 persisted into frame 1 with identical track IDs
    assert len(f0_ids & f1_ids) == 2
    # Total unique vehicles across all 5 frames: 3 initial + 2 new in east = 5
    assert results_list[-1]["stats"]["unique_vehicles"] == 5
    assert results_list[-1]["stats"]["frames_processed"] == 5

    # 3. Signal phase progression & adaptive lane selection
    assert results_list[0]["signals"]["phase"] == "GREEN"
    assert results_list[0]["signals"]["green_lane"] == "north"
    assert results_list[2]["signals"]["phase"] == "YELLOW"
    assert results_list[3]["signals"]["phase"] == "ALL_RED"
    assert results_list[4]["signals"]["phase"] == "GREEN"
    assert results_list[4]["signals"]["green_lane"] == "east"

    # 4. Annotated frame & JPEG frame buffer publication
    raw_last, annotated_last = annotated_frames[-1]
    assert annotated_last.shape == raw_last.shape
    assert annotated_last.dtype == np.uint8
    assert not np.array_equal(annotated_last, raw_last), "annotations should modify frame pixels"

    ok, buf = cv2.imencode(".jpg", annotated_last, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    assert ok
    jpeg_bytes = buf.tobytes()
    e2e_system.set_latest_jpeg(jpeg_bytes)

    seq, published = e2e_system.wait_for_frame(0, timeout=1.0)
    assert seq == 1
    assert published == jpeg_bytes
    assert published[:2] == b"\xff\xd8"
    decoded = cv2.imdecode(np.frombuffer(published, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None and decoded.shape == raw_last.shape


def test_snapshot_is_complete_and_json_serializable_during_concurrent_processing(
    e2e_system: SmartTrafficManagementSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """snapshot() returns complete, JSON-serializable telemetry while frames are processed concurrently."""
    call_count = {"n": 0}

    def fake_detect(_frame):
        n = call_count["n"]
        call_count["n"] += 1
        shift = (n % 5) * 4
        return [
            _det([180 + shift, 160, 230 + shift, 210], "car", 0.91),
            _det([500, 190 + shift, 550, 240 + shift], "truck", 0.86),
        ]

    monkeypatch.setattr(e2e_system.density_detector, "detect", fake_detect)

    first_frame_done = threading.Event()
    writer_done = threading.Event()
    errors: list[BaseException] = []
    observed_frames: list[int] = []

    def writer() -> None:
        try:
            for i in range(15):
                e2e_system.process_frame(_make_frame(i), now=10.0 + i * 0.5, persist=True)
                if i == 0:
                    first_frame_done.set()
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            first_frame_done.set()
            writer_done.set()

    def reader() -> None:
        try:
            assert first_frame_done.wait(timeout=2.0)
            while not writer_done.is_set() or len(observed_frames) < 5:
                snap = e2e_system.snapshot()
                if not snap:
                    continue
                assert EXPECTED_SNAPSHOT_KEYS.issubset(snap.keys())
                # Verify strict JSON serializability and clean round-trip.
                encoded = json.dumps(snap, allow_nan=False)
                decoded = json.loads(encoded)
                assert decoded["frame_number"] == snap["frame_number"]
                assert decoded["density"]["total_vehicles"] == 2
                assert decoded["signals"]["phase"] in ("GREEN", "YELLOW", "ALL_RED")
                observed_frames.append(snap["frame_number"])
                if writer_done.is_set():
                    break
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t_writer = threading.Thread(target=writer)
    t_reader = threading.Thread(target=reader)
    t_writer.start()
    t_reader.start()
    t_writer.join(timeout=5.0)
    t_reader.join(timeout=5.0)

    assert not errors, f"concurrent snapshot errors: {errors}"
    assert len(observed_frames) >= 5
    assert observed_frames == sorted(observed_frames), "frame numbers should be non-decreasing"
    assert e2e_system.snapshot()["frame_number"] == 15


def test_violations_and_signal_events_persisted_to_sqlite(
    e2e_system: SmartTrafficManagementSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Red-light violations, footpath violations, signal events, and lane metrics persist to SQLite."""
    # Stop line is at y = 0.6 * 360 = 216.0.
    # Frame 0 (t=10.0): north has 2 cars so north becomes GREEN; east is RED.
    #   - East violator bbox [510, 175, 570, 235] -> centroid (540, 205) < 216.
    #   - Footpath violator bbox [20, 40, 80, 100] -> centroid (50, 70) inside west_sidewalk [0..128, 0..126].
    # Frame 1 (t=11.0): east violator moves to [510, 195, 570, 255] -> centroid (540, 225) >= 216
    #   while east signal is RED (IoU=0.5 -> same track_id -> RED_LIGHT violation).
    # Frame 2 (t=19.0): min_green (8s) elapsed -> north transitions GREEN -> YELLOW (and lane metrics logged again).
    # Frame 3 (t=23.0): yellow (3s) elapsed -> ALL_RED.
    frames_dets = [
        (
            10.0,
            [
                _det([180, 160, 230, 210], "car", 0.95),
                _det([245, 165, 295, 215], "car", 0.92),
                _det([510, 175, 570, 235], "car", 0.94),
                _det([20, 40, 80, 100], "motorcycle", 0.89),
            ],
        ),
        (
            11.0,
            [
                _det([180, 160, 230, 210], "car", 0.95),
                _det([510, 195, 570, 255], "car", 0.94),
            ],
        ),
        (19.0, [_det([180, 160, 230, 210], "car", 0.95)]),
        (23.0, [_det([180, 160, 230, 210], "car", 0.95)]),
    ]

    idx = {"i": 0}

    def fake_detect(_frame):
        dets = frames_dets[idx["i"]][1]
        idx["i"] += 1
        return dets

    monkeypatch.setattr(e2e_system.density_detector, "detect", fake_detect)

    for step, (ts, _dets) in enumerate(frames_dets):
        e2e_system.process_frame(_make_frame(step), now=ts, persist=True)

    violations = e2e_system.db.recent_violations(limit=20)
    by_type = {v["type"]: v for v in violations}
    assert "RED_LIGHT" in by_type, f"expected RED_LIGHT violation, got {violations}"
    assert "FOOTPATH" in by_type, f"expected FOOTPATH violation, got {violations}"

    red_v = by_type["RED_LIGHT"]
    assert red_v["lane_id"] == "east"
    assert red_v["vehicle_class"] == "car"
    assert red_v["snapshot"] and Path(red_v["snapshot"]).exists()

    foot_v = by_type["FOOTPATH"]
    assert foot_v["lane_id"] == "west_sidewalk"
    assert foot_v["vehicle_class"] == "motorcycle"
    assert foot_v["snapshot"] and Path(foot_v["snapshot"]).exists()

    signal_events = e2e_system.db.recent_signals(limit=20)
    states_recorded = {ev["new_state"] for ev in signal_events}
    assert {"GREEN", "YELLOW", "RED"}.issubset(states_recorded)

    summary = e2e_system.db.summary()
    assert summary["violations"] == 2
    assert summary["signal_changes"] >= 3
    assert summary["average_lane_counts"], "lane_metrics should be persisted"


def test_emergency_detection_preempts_signal_and_persists_event(
    e2e_system: SmartTrafficManagementSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An emergency vehicle in a RED lane preempts the signal to GREEN and persists the event."""
    monkeypatch.setattr(
        e2e_system.density_detector,
        "detect",
        lambda _frame: [_det([180, 160, 230, 210], "car", 0.92)],
    )

    # Frame 0: normal processing -> north becomes GREEN, south is RED.
    r0 = e2e_system.process_frame(_make_frame(0), persist=True)
    assert r0["signals"]["green_lane"] == "north"
    assert r0["signals"]["signals"]["south"]["state"] == "RED"

    # Frame 1: emergency detector spots an AMBULANCE inside south polygon (center 360, 300).
    monkeypatch.setattr(
        e2e_system.emergency_detector,
        "analyze_emergency_situation",
        lambda _frame, detections=None: {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "emergency_vehicles": [
                {
                    "type": "AMBULANCE",
                    "bbox": [320, 270, 400, 330],
                    "center": (360, 300),
                    "confidence": 0.96,
                }
            ],
            "accidents": [],
            "available": True,
            "_status": "active",
            "_reason": "",
        },
    )

    raw = _make_frame(1)
    r1, annotated = e2e_system.process_and_render(raw, persist=True)
    assert r1["signals"]["green_lane"] == "south"
    assert r1["signals"]["signals"]["south"]["state"] == "GREEN"
    assert r1["signals"]["emergency"] is True
    assert r1["signals"]["emergency_lane"] == "south"
    assert r1["stats"]["emergency_events"] == 1
    assert annotated.shape == raw.shape

    recent_signals = e2e_system.db.recent_signals(limit=10)
    assert any(
        ev["lane_id"] == "south" and ev["new_state"] == "GREEN" and "emergency" in (ev["reason"] or "")
        for ev in recent_signals
    )


def test_live_worker_lifecycle_with_synthetic_capture_stub(
    e2e_system: SmartTrafficManagementSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiveWorker starts, processes frames from a synthetic capture stub, publishes JPEGs, and stops cleanly."""
    synthetic_frames = [_make_frame(i) for i in range(12)]
    capture_stub = _SyntheticCapture(synthetic_frames, fps=60.0)

    monkeypatch.setattr("dashboard.worker.cv2.VideoCapture", lambda _src: capture_stub)
    monkeypatch.setattr(
        e2e_system.density_detector,
        "detect",
        lambda _frame: [
            _det([190, 165, 240, 215], "car", 0.93),
            _det([505, 195, 555, 245], "bus", 0.88),
        ],
    )

    worker = LiveWorker(
        e2e_system,
        source="synthetic.mp4",
        max_process_fps=30.0,
        stream_fps=30.0,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        seq = 0
        while time.monotonic() < deadline:
            seq, jpeg = e2e_system.wait_for_frame(seq, timeout=0.1)
            if worker.frames_processed >= 3 and jpeg:
                break
    finally:
        worker.stop(timeout=2.0)

    status = worker.status()
    assert worker.running is False
    assert worker._thread is not None and not worker._thread.is_alive()
    assert capture_stub.released is True
    assert status["last_error"] == ""
    assert worker.frames_read >= 3
    assert worker.frames_processed >= 3

    # Verify JPEG frame buffer
    jpeg_bytes = e2e_system.latest_frame_jpeg
    assert jpeg_bytes is not None and len(jpeg_bytes) > 100
    assert jpeg_bytes[:2] == b"\xff\xd8"
    decoded = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None and decoded.shape == (FRAME_H, FRAME_W, 3)

    # Verify telemetry snapshot & SQLite persistence populated by worker
    snap = e2e_system.snapshot()
    assert EXPECTED_SNAPSHOT_KEYS.issubset(snap.keys())
    assert snap["density"]["lane_counts"]["north"] == 1
    assert snap["density"]["lane_counts"]["east"] == 1
    json.dumps(snap, allow_nan=False)
    assert len(e2e_system.db.recent_signals(limit=10)) >= 1
