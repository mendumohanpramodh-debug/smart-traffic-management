"""Deterministic unit tests for detection.multi_camera_health."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import importlib.util
import json
from pathlib import Path
import sys
import threading

import pytest

try:
    from detection.multi_camera_health import (
        CameraHealthThresholds,
        CameraStatus,
        MultiCameraHealthAggregator,
    )
except ModuleNotFoundError:
    # Allow running in minimal stdlib-only environments where detection/__init__.py
    # cannot import optional CV/ML dependencies (e.g. cv2, shapely).
    _MODULE_PATH = Path(__file__).resolve().parent.parent / "detection" / "multi_camera_health.py"
    _SPEC = importlib.util.spec_from_file_location("multi_camera_health", _MODULE_PATH)
    assert _SPEC is not None and _SPEC.loader is not None
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules[_SPEC.name] = _MOD
    _SPEC.loader.exec_module(_MOD)
    CameraHealthThresholds = _MOD.CameraHealthThresholds
    CameraStatus = _MOD.CameraStatus
    MultiCameraHealthAggregator = _MOD.MultiCameraHealthAggregator


class TestCameraHealthThresholds:
    def test_defaults_and_immutability(self):
        thresholds = CameraHealthThresholds()
        assert thresholds.stale_seconds == 10.0
        assert thresholds.offline_seconds == 30.0
        assert thresholds.min_fps == 5.0
        assert thresholds.max_consecutive_errors == 5

        with pytest.raises(FrozenInstanceError):
            thresholds.stale_seconds = 12.0  # type: ignore[misc]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"stale_seconds": 0.0},
            {"stale_seconds": -1.0},
            {"stale_seconds": float("nan")},
            {"stale_seconds": float("inf")},
            {"stale_seconds": True},
            {"stale_seconds": 10.0, "offline_seconds": 10.0},
            {"stale_seconds": 10.0, "offline_seconds": 5.0},
            {"offline_seconds": float("inf")},
            {"min_fps": -0.1},
            {"min_fps": float("nan")},
            {"min_fps": False},
            {"max_consecutive_errors": 0},
            {"max_consecutive_errors": -3},
            {"max_consecutive_errors": True},
            {"max_consecutive_errors": 2.5},
        ],
    )
    def test_invalid_thresholds_raise_value_error(self, kwargs):
        with pytest.raises(ValueError):
            CameraHealthThresholds(**kwargs)


class TestCameraLifecycleAndTransitions:
    def test_unknown_to_online_to_stale_to_offline(self):
        agg = MultiCameraHealthAggregator(
            CameraHealthThresholds(
                stale_seconds=10.0,
                offline_seconds=30.0,
                min_fps=5.0,
                max_consecutive_errors=5,
            )
        )
        agg.register_camera("cam-north", intersection_id="int-1")

        unknown = agg.camera_report("cam-north", now=100.0)
        assert unknown["status"] == CameraStatus.UNKNOWN
        assert unknown["age_seconds"] is None
        assert unknown["fps"] is None
        assert unknown["consecutive_errors"] == 0
        assert unknown["black_frame_count"] == 0
        assert unknown["frozen_frame_count"] == 0
        assert "no_frames_received" in unknown["reasons"]

        # Healthy frame -> ONLINE
        agg.record_frame("cam-north", fps=24.0, now=100.0)
        online = agg.camera_report("cam-north", now=105.0)
        assert online["status"] == CameraStatus.ONLINE
        assert online["age_seconds"] == pytest.approx(5.0)
        assert online["fps"] == pytest.approx(24.0)
        assert online["reasons"] == []

        # Past stale_seconds -> DEGRADED
        stale = agg.camera_report("cam-north", now=110.0)
        assert stale["status"] == CameraStatus.DEGRADED
        assert stale["age_seconds"] == pytest.approx(10.0)
        assert "stale_frame" in stale["reasons"]

        # Past offline_seconds -> OFFLINE (supersedes stale_frame)
        offline = agg.camera_report("cam-north", now=130.0)
        assert offline["status"] == CameraStatus.OFFLINE
        assert offline["age_seconds"] == pytest.approx(30.0)
        assert "frame_timeout" in offline["reasons"]
        assert "stale_frame" not in offline["reasons"]

        # Fresh valid frame recovers back to ONLINE
        agg.record_frame("cam-north", fps=20.0, now=135.0)
        recovered = agg.camera_report("cam-north", now=136.0)
        assert recovered["status"] == CameraStatus.ONLINE
        assert recovered["age_seconds"] == pytest.approx(1.0)
        assert recovered["reasons"] == []

    def test_degraded_modes_low_fps_black_and_frozen(self):
        agg = MultiCameraHealthAggregator(CameraHealthThresholds(min_fps=10.0))
        agg.register_camera("cam-1", intersection_id="int-a")

        # Low FPS
        agg.record_frame("cam-1", fps=4.5, now=10.0)
        report = agg.camera_report("cam-1", now=11.0)
        assert report["status"] == CameraStatus.DEGRADED
        assert report["reasons"] == ["low_fps"]

        # Black frame
        agg.record_frame("cam-1", fps=15.0, black_frame=True, now=12.0)
        report = agg.camera_report("cam-1", now=13.0)
        assert report["status"] == CameraStatus.DEGRADED
        assert report["black_frame_count"] == 1
        assert report["frozen_frame_count"] == 0
        assert "black_frame" in report["reasons"]

        # Frozen frame
        agg.record_frame("cam-1", fps=15.0, frozen=True, now=14.0)
        report = agg.camera_report("cam-1", now=15.0)
        assert report["status"] == CameraStatus.DEGRADED
        assert report["black_frame_count"] == 1
        assert report["frozen_frame_count"] == 1
        assert "frozen_frame" in report["reasons"]
        assert "black_frame" not in report["reasons"]

        # Both black and frozen simultaneously with low fps
        agg.record_frame("cam-1", fps=2.0, black_frame=True, frozen=True, now=16.0)
        report = agg.camera_report("cam-1", now=17.0)
        assert report["status"] == CameraStatus.DEGRADED
        assert report["black_frame_count"] == 2
        assert report["frozen_frame_count"] == 2
        assert set(report["reasons"]) == {"low_fps", "black_frame", "frozen_frame"}

        # Clean frame restores ONLINE while preserving historical counts
        agg.record_frame("cam-1", fps=25.0, now=18.0)
        report = agg.camera_report("cam-1", now=19.0)
        assert report["status"] == CameraStatus.ONLINE
        assert report["black_frame_count"] == 2
        assert report["frozen_frame_count"] == 2
        assert report["reasons"] == []

    def test_error_streak_and_recovery_on_valid_frame(self):
        agg = MultiCameraHealthAggregator(CameraHealthThresholds(max_consecutive_errors=3))
        agg.register_camera("cam-east", intersection_id="int-1")
        agg.record_frame("cam-east", fps=20.0, now=100.0)

        # 2 errors -> DEGRADED
        agg.record_error("cam-east", "rtsp timeout 1", now=101.0)
        agg.record_error("cam-east", "rtsp timeout 2", now=102.0)
        degraded = agg.camera_report("cam-east", now=102.5)
        assert degraded["status"] == CameraStatus.DEGRADED
        assert degraded["consecutive_errors"] == 2
        assert degraded["last_error"] == "rtsp timeout 2"
        assert "error_streak" in degraded["reasons"]

        # Black/frozen frames do NOT clear the error streak
        agg.record_frame("cam-east", fps=20.0, black_frame=True, now=103.0)
        still_degraded = agg.camera_report("cam-east", now=103.5)
        assert still_degraded["consecutive_errors"] == 2
        assert still_degraded["status"] == CameraStatus.DEGRADED

        # 3rd consecutive error -> OFFLINE
        agg.record_error("cam-east", "rtsp disconnect", now=104.0)
        offline = agg.camera_report("cam-east", now=104.5)
        assert offline["status"] == CameraStatus.OFFLINE
        assert offline["consecutive_errors"] == 3
        assert "max_consecutive_errors" in offline["reasons"]

        # Valid frame resets consecutive_errors and recovers ONLINE
        agg.record_frame("cam-east", fps=20.0, now=105.0)
        recovered = agg.camera_report("cam-east", now=105.5)
        assert recovered["status"] == CameraStatus.ONLINE
        assert recovered["consecutive_errors"] == 0
        assert recovered["error_count"] == 3
        assert recovered["reasons"] == []

    def test_unregistered_camera_report_raises_key_error(self):
        agg = MultiCameraHealthAggregator()
        with pytest.raises(KeyError):
            agg.camera_report("does-not-exist", now=10.0)

    def test_errors_before_any_frame(self):
        agg = MultiCameraHealthAggregator(CameraHealthThresholds(max_consecutive_errors=2))
        agg.register_camera("cam-boot")

        agg.record_error("cam-boot", "connect failed", now=1.0)
        r1 = agg.camera_report("cam-boot", now=2.0)
        assert r1["status"] == CameraStatus.DEGRADED
        assert set(r1["reasons"]) == {"no_frames_received", "error_streak"}

        agg.record_error("cam-boot", "connect failed again", now=3.0)
        r2 = agg.camera_report("cam-boot", now=4.0)
        assert r2["status"] == CameraStatus.OFFLINE
        assert set(r2["reasons"]) == {"no_frames_received", "max_consecutive_errors"}

    def test_input_validation_and_idempotent_reregistration(self):
        agg = MultiCameraHealthAggregator()
        with pytest.raises(ValueError):
            agg.register_camera("")
        with pytest.raises(ValueError):
            agg.register_camera("cam-1", intersection_id="   ")
        with pytest.raises(ValueError):
            agg.record_frame("cam-1", fps=-1.0, now=1.0)
        with pytest.raises(ValueError):
            agg.record_frame("cam-1", fps=10.0, now=float("nan"))

        agg.register_camera("cam-1", intersection_id="int-old")
        agg.record_frame("cam-1", fps=15.0, now=10.0)
        agg.register_camera("cam-1", intersection_id="int-new")
        report = agg.camera_report("cam-1", now=11.0)
        assert report["intersection_id"] == "int-new"
        assert report["status"] == CameraStatus.ONLINE
        assert report["frame_count"] == 1


class TestFleetSummaryAndIntersections:
    def test_empty_fleet_summary(self):
        agg = MultiCameraHealthAggregator()
        summary = agg.fleet_summary(now=50.0)
        assert summary["status"] == "critical"
        assert summary["total_cameras"] == 0
        assert summary["availability_pct"] == 0.0
        assert summary["counts_by_status"] == {
            "online": 0,
            "degraded": 0,
            "offline": 0,
            "unknown": 0,
        }
        assert summary["intersections"] == {}
        assert summary["cameras"] == []
        # Must be strictly JSON-serializable
        assert json.loads(json.dumps(summary)) == summary

    def test_healthy_degraded_critical_and_per_intersection_breakdown(self):
        agg = MultiCameraHealthAggregator(
            CameraHealthThresholds(stale_seconds=10.0, offline_seconds=30.0, min_fps=5.0)
        )
        # Register cameras out of alphabetical order to verify sorting
        agg.register_camera("cam-b2", intersection_id="int-b")
        agg.register_camera("cam-a1", intersection_id="int-a")
        agg.register_camera("cam-b1", intersection_id="int-b")
        agg.register_camera("cam-a2", intersection_id="int-a")

        # All 4 online -> healthy, 100% availability
        for cid in ("cam-a1", "cam-a2", "cam-b1", "cam-b2"):
            agg.record_frame(cid, fps=20.0, now=100.0)

        healthy = agg.fleet_summary(now=105.0)
        assert healthy["status"] == "healthy"
        assert healthy["total_cameras"] == 4
        assert healthy["availability_pct"] == 100.0
        assert healthy["counts_by_status"] == {
            "online": 4,
            "degraded": 0,
            "offline": 0,
            "unknown": 0,
        }
        assert [c["camera_id"] for c in healthy["cameras"]] == [
            "cam-a1",
            "cam-a2",
            "cam-b1",
            "cam-b2",
        ]
        assert list(healthy["intersections"].keys()) == ["int-a", "int-b"]
        assert healthy["intersections"]["int-a"]["status"] == "healthy"
        assert healthy["intersections"]["int-a"]["availability_pct"] == 100.0
        assert healthy["intersections"]["int-b"]["camera_ids"] == ["cam-b1", "cam-b2"]

        # Degrade cam-b1 (low fps) and let cam-b2 go offline -> fleet degraded or critical?
        # Here: cam-a1 online, cam-a2 online, cam-b1 degraded, cam-b2 offline
        # -> 1 offline of 4 (< 50%), 3 operational of 4 = 75.0% -> fleet degraded
        # -> int-a: 2/2 online (healthy, 100%)
        # -> int-b: 1 degraded, 1 offline (50% offline -> critical, 50%)
        agg.record_frame("cam-a1", fps=20.0, now=135.0)
        agg.record_frame("cam-a2", fps=20.0, now=135.0)
        agg.record_frame("cam-b1", fps=2.0, now=135.0)
        # cam-b2 last seen at 100.0 -> age 35.0 >= 30.0 -> offline

        mixed = agg.fleet_summary(now=135.0)
        assert mixed["status"] == "degraded"
        assert mixed["availability_pct"] == 75.0
        assert mixed["counts_by_status"] == {
            "online": 2,
            "degraded": 1,
            "offline": 1,
            "unknown": 0,
        }
        assert mixed["intersections"]["int-a"]["status"] == "healthy"
        assert mixed["intersections"]["int-a"]["availability_pct"] == 100.0
        assert mixed["intersections"]["int-b"]["status"] == "critical"
        assert mixed["intersections"]["int-b"]["availability_pct"] == 50.0

        # Now let cam-a2 also go offline -> 2 of 4 offline (50%) -> fleet critical
        agg.record_frame("cam-a1", fps=20.0, now=170.0)
        agg.record_frame("cam-b1", fps=2.0, now=170.0)
        critical = agg.fleet_summary(now=170.0)
        assert critical["status"] == "critical"
        assert critical["availability_pct"] == 50.0
        assert critical["counts_by_status"]["offline"] == 2
        assert json.loads(json.dumps(critical)) == critical


class TestThreadSafety:
    def test_concurrent_updates_and_reads(self):
        agg = MultiCameraHealthAggregator()
        num_cameras = 8
        iterations = 100
        errors: list[BaseException] = []

        for idx in range(num_cameras):
            agg.register_camera(f"cam-{idx}", intersection_id=f"int-{idx % 2}")

        def writer(cam_idx: int) -> None:
            cam_id = f"cam-{cam_idx}"
            try:
                for step in range(1, iterations + 1):
                    ts = float(step)
                    if step % 10 == 0:
                        agg.record_error(cam_id, f"err-{step}", now=ts)
                    else:
                        agg.record_frame(
                            cam_id,
                            fps=20.0,
                            black_frame=(step % 15 == 0),
                            frozen=(step % 25 == 0),
                            now=ts,
                        )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def reader() -> None:
            try:
                for step in range(1, iterations + 1):
                    summary = agg.fleet_summary(now=float(step))
                    assert summary["total_cameras"] == num_cameras
                    assert summary["status"] in {"healthy", "degraded", "critical"}
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(num_cameras)]
        threads.extend(threading.Thread(target=reader) for _ in range(4))

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors

        final_summary = agg.fleet_summary(now=float(iterations))
        assert final_summary["total_cameras"] == num_cameras
        for report in final_summary["cameras"]:
            assert report["frame_count"] == 90
            assert report["error_count"] == 10
            # Multiples of 15 not divisible by 10 in 1..100: 15, 45, 75
            assert report["black_frame_count"] == 3
            # Multiples of 25 not divisible by 10 in 1..100: 25, 75
            assert report["frozen_frame_count"] == 2

    def test_concurrent_same_camera_contention(self):
        agg = MultiCameraHealthAggregator()
        agg.register_camera("shared-cam", intersection_id="int-shared")
        num_threads = 6
        per_thread = 50
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for step in range(1, per_thread + 1):
                    ts = float(tid * per_thread + step)
                    agg.record_frame("shared-cam", fps=15.0, black_frame=(step % 5 == 0), now=ts)
                    agg.record_error("shared-cam", f"err-{tid}-{step}", now=ts)
                    agg.camera_report("shared-cam", now=ts)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        report = agg.camera_report("shared-cam", now=float(num_threads * per_thread + 1))
        assert report["frame_count"] == num_threads * per_thread
        assert report["error_count"] == num_threads * per_thread
        assert report["black_frame_count"] == num_threads * (per_thread // 5)
