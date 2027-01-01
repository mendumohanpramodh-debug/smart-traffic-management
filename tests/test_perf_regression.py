"""Automated performance regression tests for key runtime paths.

Thresholds are intentionally generous so tests remain stable on shared CI
runners while still catching severe (10x+) algorithmic or locking regressions.
No YOLO model weights are required.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import time

import numpy as np
import pytest

from core.db import Database
from detection.tracker import SimpleTracker
from detection.traffic_density import TrafficDensityDetector
from detection.violations import ViolationDetector
from tests.conftest import base_config

LANES = {
    "north": {"name": "north", "region": [[0.02, 0.02], [0.48, 0.02], [0.48, 0.48], [0.02, 0.48]]},
    "east": {"name": "east", "region": [[0.52, 0.02], [0.98, 0.02], [0.98, 0.48], [0.52, 0.48]]},
    "south": {"name": "south", "region": [[0.52, 0.52], [0.98, 0.52], [0.98, 0.98], [0.52, 0.98]]},
    "west": {"name": "west", "region": [[0.02, 0.52], [0.48, 0.52], [0.48, 0.98], [0.02, 0.98]]},
}

FOOTPATH_REGIONS = {
    "north_walk": [[0.0, 0.0], [1.0, 0.0], [1.0, 0.06], [0.0, 0.06]],
    "south_walk": [[0.0, 0.94], [1.0, 0.94], [1.0, 1.0], [0.0, 1.0]],
    "west_walk": [[0.0, 0.06], [0.05, 0.06], [0.05, 0.94], [0.0, 0.94]],
    "east_walk": [[0.95, 0.06], [1.0, 0.06], [1.0, 0.94], [0.95, 0.94]],
}


def _detector_config() -> dict:
    return {
        "models": {
            "detector": "models/does-not-exist.pt",
            "fallback": "",
            "confidence": 0.35,
            "device": "cpu",
            "vehicle_classes": ["car", "motorcycle", "bus", "truck"],
            "allow_download": False,
        },
        "lanes": LANES,
        "stopline": {
            "enabled": True,
            "y": 0.6,
            "lane": "south",
            "y_by_lane": {"north": 0.4, "east": 0.45, "south": 0.65, "west": 0.6},
        },
        "violations": {"red_light": True, "footpath": True, "cooldown_seconds": 8, "min_confidence": 0.4},
        "footpath_regions": FOOTPATH_REGIONS,
    }


def _synthetic_detections(
    count: int,
    *,
    frame_idx: int = 0,
    width: int = 640,
    height: int = 360,
) -> list[dict]:
    """Generate deterministic moving vehicle detections laid out on a grid."""
    cols = 10
    rows = max(1, (count + cols - 1) // cols)
    cell_w = max(24, (width - 40) // cols)
    cell_h = max(24, (height - 40) // rows)
    dx = (frame_idx * 2) % 16
    dy = (frame_idx * 2) % 16
    classes = ("car", "motorcycle", "bus", "truck")
    detections: list[dict] = []
    for idx in range(count):
        col = idx % cols
        row = idx // cols
        x1 = 10 + col * cell_w + dx
        y1 = 10 + row * cell_h + dy
        x2 = min(width - 1, x1 + min(36, cell_w - 4))
        y2 = min(height - 1, y1 + min(26, cell_h - 4))
        detections.append(
            {
                "bbox": [x1, y1, x2, y2],
                "class_id": 2,
                "name": classes[idx % len(classes)],
                "confidence": 0.85,
            }
        )
    return detections


@pytest.fixture
def perf_app(tmp_path, monkeypatch):
    """Flask test app without worker threads or YOLO weight loading."""
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)

    config = base_config(tmp_path)
    config["models"]["detector"] = "models/does-not-exist.pt"
    config["models"]["fallback"] = ""
    config["models"]["allow_download"] = False
    cfg_path = tmp_path / "perf_config.json"
    cfg_path.write_text(json.dumps(config), encoding="utf-8")

    from dashboard.app import create_app

    application = create_app(config_path=str(cfg_path), start_worker=False)
    application.config.update(TESTING=True)
    yield application
    application.extensions["traffic"]["worker"].stop()


def test_simple_tracker_update_throughput():
    """SimpleTracker.update() across 50 frames x 50 detections must complete < 2.0s."""
    num_frames = 50
    num_dets = 50
    threshold_s = 2.0

    # Pre-generate deterministic moving detections so setup time is excluded.
    frames_dets = [_synthetic_detections(num_dets, frame_idx=i) for i in range(num_frames)]
    tracker = SimpleTracker(iou_threshold=0.3, max_age=15)

    start = time.perf_counter()
    last_tracks = []
    for frame_dets in frames_dets:
        last_tracks = tracker.update(frame_dets)
    elapsed = time.perf_counter() - start

    assert len(last_tracks) == num_dets
    assert tracker.frame_index == num_frames
    assert elapsed < threshold_s, (
        f"SimpleTracker.update() took {elapsed:.3f}s for {num_frames}x{num_dets} "
        f"(budget: {threshold_s:.1f}s)"
    )


def test_traffic_density_and_draw_detections_throughput():
    """TrafficDensityDetector process_frame + draw_detections on 30 640x360 frames < 3.0s."""
    num_frames = 30
    threshold_s = 3.0
    width, height = 640, 360

    density = TrafficDensityDetector(_detector_config())
    rng = np.random.default_rng(7)
    base_frame = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    frames = [base_frame.copy() for _ in range(num_frames)]
    detections_per_frame = [
        _synthetic_detections(24, frame_idx=i, width=width, height=height) for i in range(num_frames)
    ]

    start = time.perf_counter()
    last_analysis = None
    for frame, detections in zip(frames, detections_per_frame):
        analysis = density.process_frame(frame, detections)
        rendered = density.draw_detections(frame, analysis, detections)
        assert rendered.shape == (height, width, 3)
        last_analysis = analysis
    elapsed = time.perf_counter() - start

    assert last_analysis is not None
    assert last_analysis["total_vehicles"] > 0
    assert elapsed < threshold_s, (
        f"TrafficDensityDetector process_frame+draw_detections took {elapsed:.3f}s "
        f"for {num_frames} frames (budget: {threshold_s:.1f}s)"
    )


def test_violation_detector_polygon_checks_throughput(tmp_path):
    """ViolationDetector.analyze() polygon checks across 50 frames x 30 tracks < 2.0s."""
    num_frames = 50
    num_tracks = 30
    threshold_s = 2.0
    width, height = 640, 360

    config = _detector_config()
    density = TrafficDensityDetector(config)
    detector = ViolationDetector(config, snapshot_dir=tmp_path / "snapshots")
    frame = np.zeros((height, width, 3), dtype=np.uint8)

    # Seed 30 tracks with two-frame history so previous_centroid() is active.
    tracker = SimpleTracker(iou_threshold=0.3, max_age=15)
    tracker.update(_synthetic_detections(num_tracks, frame_idx=0, width=width, height=height))
    tracks = tracker.update(_synthetic_detections(num_tracks, frame_idx=1, width=width, height=height))
    assert len(tracks) == num_tracks

    signal_states = {"north": "RED", "east": "GREEN", "south": "RED", "west": "RED"}
    lane_for_point = lambda pt: density.lane_for_point(pt, width, height)

    start = time.perf_counter()
    total_checked = 0
    for idx in range(num_frames):
        result = detector.analyze(
            frame,
            tracks,
            signal_states,
            lane_for_point=lane_for_point,
            now=1000.0 + idx * 0.2,
        )
        assert "total_violations" in result
        total_checked += len(tracks)
    elapsed = time.perf_counter() - start

    assert total_checked == num_frames * num_tracks
    assert elapsed < threshold_s, (
        f"ViolationDetector.analyze() took {elapsed:.3f}s for {num_frames}x{num_tracks} "
        f"(budget: {threshold_s:.1f}s)"
    )


def test_database_summary_query_latency(tmp_path):
    """Database.summary(hours=24) on seeded SQLite DB (2000 metrics + 200 violations + 200 signals) < 1.0s."""
    threshold_s = 1.0
    db = Database(tmp_path / "perf_summary.db")

    now = datetime.now(timezone.utc)
    lanes = ("north", "east", "south", "west")
    levels = ("CLEAR", "LIGHT", "MODERATE", "HEAVY")
    violation_types = ("RED_LIGHT", "FOOTPATH")
    states = ("RED", "GREEN", "YELLOW", "ALL_RED")

    lane_metric_rows = [
        (
            (now - timedelta(seconds=i * 30)).isoformat(timespec="seconds"),
            lanes[i % len(lanes)],
            (i % 20) + 1,
            levels[i % len(levels)],
        )
        for i in range(2000)
    ]
    violation_rows = [
        (
            (now - timedelta(seconds=i * 120)).isoformat(timespec="seconds"),
            "cam-1",
            lanes[i % len(lanes)],
            violation_types[i % len(violation_types)],
            "car",
            0.88,
            "[10, 20, 50, 60]",
            "{}",
            None,
        )
        for i in range(200)
    ]
    signal_rows = [
        (
            (now - timedelta(seconds=i * 120)).isoformat(timespec="seconds"),
            lanes[i % len(lanes)],
            states[i % len(states)],
            states[(i + 1) % len(states)],
            "adaptive",
            15.0,
        )
        for i in range(200)
    ]

    with db._connect() as conn:
        conn.executemany(
            "INSERT INTO lane_metrics (ts, lane_id, vehicle_count, density_level) VALUES (?,?,?,?)",
            lane_metric_rows,
        )
        conn.executemany(
            "INSERT INTO violations (ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            violation_rows,
        )
        conn.executemany(
            "INSERT INTO signal_events (ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)",
            signal_rows,
        )

    start = time.perf_counter()
    summary = db.summary(hours=24)
    elapsed = time.perf_counter() - start

    assert summary["window_hours"] == 24
    assert summary["violations"] == 200
    assert summary["signal_changes"] == 200
    assert summary["violations_by_type"] == {"RED_LIGHT": 100, "FOOTPATH": 100}
    assert set(summary["average_lane_counts"].keys()) == set(lanes)
    assert elapsed < threshold_s, (
        f"Database.summary(hours=24) took {elapsed:.3f}s (budget: {threshold_s:.1f}s)"
    )


def test_flask_healthz_and_api_status_throughput(perf_app):
    """20 concurrent/burst Flask /healthz and /api/status requests must complete < 3.0s."""
    total_requests = 20
    threshold_s = 3.0
    api_headers = {"X-API-Key": perf_app.config["API_KEY"]}

    def _hit_endpoint(idx: int) -> tuple[str, int, dict]:
        with perf_app.test_client() as client:
            if idx % 2 == 0:
                resp = client.get("/healthz")
                return "/healthz", resp.status_code, resp.get_json()
            resp = client.get("/api/status", headers=api_headers)
            return "/api/status", resp.status_code, resp.get_json()

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_hit_endpoint, range(total_requests)))
    elapsed = time.perf_counter() - start

    assert len(results) == total_requests
    for path, status_code, payload in results:
        assert status_code == 200, f"{path} returned {status_code}"
        if path == "/healthz":
            assert payload["status"] == "ok"
        else:
            assert "signals" in payload and "stats" in payload

    assert elapsed < threshold_s, (
        f"{total_requests} concurrent /healthz + /api/status requests took {elapsed:.3f}s "
        f"(budget: {threshold_s:.1f}s)"
    )
