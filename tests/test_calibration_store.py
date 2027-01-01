"""Unit tests for core.calibration_store."""

from __future__ import annotations

import dataclasses
import json
import math
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.calibration_store import (
    CalibrationProfile,
    CalibrationStore,
    validate_camera_id,
)


def _sample_lanes(offset: float = 0.0) -> dict[str, list[list[float]]]:
    return {
        "north": [
            [100.0 + offset, 50.0],
            [400.0 + offset, 50.0],
            [400.0 + offset, 350.0],
            [100.0 + offset, 350.0],
        ],
        "south": [
            [500.0, 360.0],
            [900.0, 360.0],
            [900.0, 700.0],
            [500.0, 700.0],
        ],
    }


def _sample_footpath() -> list[list[float]]:
    return [[0.0, 600.0], [1280.0, 600.0], [1280.0, 720.0], [0.0, 720.0]]


def test_save_and_load_latest_and_specific_version(tmp_path: Path) -> None:
    store = CalibrationStore(tmp_path / "calibrations")
    assert store.list_cameras() == []
    assert store.get_latest("cam_north_1") is None
    assert store.get_version("cam_north_1", 1) is None
    assert store.list_versions("cam_north_1") == []

    ts = datetime(2026, 6, 1, 12, 30, 0, tzinfo=UTC)
    saved = store.save_profile(
        "cam_north_1",
        1280,
        720,
        _sample_lanes(),
        footpath=_sample_footpath(),
        pixels_per_meter=15.5,
        updated_by="operator-a",
        note="Initial field calibration",
        now=ts,
    )

    assert saved.camera_id == "cam_north_1"
    assert saved.version == 1
    assert saved.frame_width == 1280
    assert saved.frame_height == 720
    assert saved.pixels_per_meter == 15.5
    assert saved.updated_by == "operator-a"
    assert saved.updated_at == "2026-06-01T12:30:00+00:00"
    assert saved.note == "Initial field calibration"
    assert saved.footpath == (
        (0.0, 600.0),
        (1280.0, 600.0),
        (1280.0, 720.0),
        (0.0, 720.0),
    )

    assert store.get_latest("cam_north_1") == saved
    assert store.get_version("cam_north_1", 1) == saved
    assert store.get_version("cam_north_1", 2) is None
    assert store.get_version("cam_north_1", 0) is None
    assert store.get_version("cam_north_1", True) is None
    assert store.list_cameras() == ["cam_north_1"]

    with pytest.raises(dataclasses.FrozenInstanceError):
        saved.version = 99  # type: ignore[misc]


def test_version_auto_increment_and_history_listing(tmp_path: Path) -> None:
    store = CalibrationStore(tmp_path)
    p1 = store.save_profile(
        "intersection-01",
        1280,
        720,
        _sample_lanes(0.0),
        updated_by="alice",
        note="v1",
        now="2026-06-01T08:00:00+00:00",
    )
    p2 = store.save_profile(
        "intersection-01",
        1920,
        1080,
        _sample_lanes(25.0),
        footpath=_sample_footpath(),
        pixels_per_meter=18.0,
        updated_by="bob",
        note="v2 high-res",
        now="2026-06-01T09:00:00+00:00",
    )
    p3 = store.save_profile(
        "intersection-01",
        1920,
        1080,
        _sample_lanes(50.0),
        pixels_per_meter=20.0,
        updated_by="carol",
        note="v3 tweak",
        now="2026-06-01T10:00:00+00:00",
    )

    assert [p1.version, p2.version, p3.version] == [1, 2, 3]
    assert store.get_latest("intersection-01") == p3
    assert store.get_version("intersection-01", 1) == p1
    assert store.get_version("intersection-01", 2) == p2
    assert store.get_version("intersection-01", 3) == p3

    history = store.list_versions("intersection-01")
    assert len(history) == 3
    assert [entry["version"] for entry in history] == [1, 2, 3]
    assert [entry["updated_by"] for entry in history] == ["alice", "bob", "carol"]
    assert [entry["note"] for entry in history] == ["v1", "v2 high-res", "v3 tweak"]
    assert [entry["has_footpath"] for entry in history] == [False, True, False]
    assert history[1]["frame_width"] == 1920
    assert history[1]["lane_count"] == 2
    assert history[1]["lane_names"] == ["north", "south"]


def test_rollback_creates_new_monotonically_increasing_version(tmp_path: Path) -> None:
    store = CalibrationStore(tmp_path)
    v1 = store.save_profile(
        "cam-A",
        1280,
        720,
        _sample_lanes(0.0),
        footpath=_sample_footpath(),
        pixels_per_meter=14.0,
        updated_by="alice",
        note="baseline",
        now="2026-06-01T08:00:00+00:00",
    )
    store.save_profile(
        "cam-A",
        1920,
        1080,
        _sample_lanes(80.0),
        footpath=None,
        pixels_per_meter=22.0,
        updated_by="bob",
        note="bad update",
        now="2026-06-01T09:00:00+00:00",
    )

    v3 = store.rollback(
        "cam-A",
        1,
        updated_by="admin",
        now="2026-06-01T10:00:00+00:00",
    )

    assert v3.version == 3
    assert v3.frame_width == v1.frame_width
    assert v3.frame_height == v1.frame_height
    assert v3.lanes == v1.lanes
    assert v3.footpath == v1.footpath
    assert v3.pixels_per_meter == v1.pixels_per_meter
    assert v3.updated_by == "admin"
    assert v3.updated_at == "2026-06-01T10:00:00+00:00"
    assert "1" in v3.note

    assert store.get_latest("cam-A") == v3
    assert [v["version"] for v in store.list_versions("cam-A")] == [1, 2, 3]

    with pytest.raises(ValueError):
        store.rollback("cam-A", 99)
    with pytest.raises(ValueError):
        store.rollback("cam-A", 0)
    with pytest.raises(ValueError):
        store.rollback("unknown-cam", 1)


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        " ",
        ".",
        "..",
        "../secret",
        "..\\secret",
        "cam/1",
        "cam\\1",
        "cam.json",
        ".hidden",
        "cam 1",
        "cam_1\n",
        "cam_1\x00",
        "cam:1",
    ],
)
def test_path_traversal_and_invalid_camera_id_rejected(tmp_path: Path, bad_id: str) -> None:
    store = CalibrationStore(tmp_path)

    with pytest.raises(ValueError):
        validate_camera_id(bad_id)
    with pytest.raises(ValueError):
        store.save_profile(bad_id, 1280, 720, _sample_lanes())
    with pytest.raises(ValueError):
        store.get_latest(bad_id)
    with pytest.raises(ValueError):
        store.get_version(bad_id, 1)
    with pytest.raises(ValueError):
        store.list_versions(bad_id)
    with pytest.raises(ValueError):
        store.rollback(bad_id, 1)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"frame_width": 0, "frame_height": 720, "lanes": _sample_lanes()},
        {"frame_width": -1280, "frame_height": 720, "lanes": _sample_lanes()},
        {"frame_width": True, "frame_height": 720, "lanes": _sample_lanes()},
        {"frame_width": 1280, "frame_height": 0, "lanes": _sample_lanes()},
        {"frame_width": 1280, "frame_height": 720, "lanes": _sample_lanes(), "pixels_per_meter": 0},
        {"frame_width": 1280, "frame_height": 720, "lanes": _sample_lanes(), "pixels_per_meter": -5.0},
        {"frame_width": 1280, "frame_height": 720, "lanes": _sample_lanes(), "pixels_per_meter": math.nan},
        {"frame_width": 1280, "frame_height": 720, "lanes": _sample_lanes(), "pixels_per_meter": math.inf},
        {"frame_width": 1280, "frame_height": 720, "lanes": _sample_lanes(), "pixels_per_meter": True},
        {"frame_width": 1280, "frame_height": 720, "lanes": {}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"": [[0, 0], [10, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[0, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[0, 0, 1], [10, 0, 1], [10, 10, 1]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[math.nan, 0], [10, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[math.inf, 0], [10, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[-1, 0], [10, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[0, 0], [1281, 0], [10, 10]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[0, 0], [10, 0], [10, 721]]}},
        {"frame_width": 1280, "frame_height": 720, "lanes": {"north": [[True, 0], [10, 0], [10, 10]]}},
        {
            "frame_width": 1280,
            "frame_height": 720,
            "lanes": _sample_lanes(),
            "footpath": [[0, 0], [10, 10]],
        },
        {
            "frame_width": 1280,
            "frame_height": 720,
            "lanes": _sample_lanes(),
            "footpath": [[0, 0], [1300, 0], [10, 10]],
        },
    ],
)
def test_invalid_profile_and_polygon_rejected(tmp_path: Path, kwargs: dict) -> None:
    store = CalibrationStore(tmp_path)
    with pytest.raises(ValueError):
        store.save_profile("cam_valid", **kwargs)
    assert store.get_latest("cam_valid") is None
    assert not (tmp_path / "cam_valid.json").exists()


def test_persistence_across_store_restarts(tmp_path: Path) -> None:
    store_dir = tmp_path / "persist"
    store1 = CalibrationStore(store_dir)
    v1 = store1.save_profile(
        "cam_b",
        1280,
        720,
        _sample_lanes(0.0),
        footpath=_sample_footpath(),
        pixels_per_meter=11.25,
        updated_by="ops1",
        note="first",
        now="2026-06-01T00:00:00+00:00",
    )
    v2 = store1.save_profile(
        "cam_a",
        640,
        480,
        {"east": [[0, 0], [640, 0], [640, 480]]},
        updated_by="ops2",
        note="second cam",
        now="2026-06-01T01:00:00+00:00",
    )

    # Place an unrelated file and hidden temp file to ensure list_cameras ignores them.
    (store_dir / "README.txt").write_text("ignore", encoding="utf-8")
    (store_dir / ".cam_b.1234.tmp").write_text("{}", encoding="utf-8")

    # Simulate restart with a brand new CalibrationStore instance.
    store2 = CalibrationStore(store_dir)
    assert store2.list_cameras() == ["cam_a", "cam_b"]
    assert store2.get_latest("cam_b") == v1
    assert store2.get_latest("cam_a") == v2

    raw = json.loads((store_dir / "cam_b.json").read_text(encoding="utf-8"))
    assert raw["camera_id"] == "cam_b"
    assert len(raw["versions"]) == 1
    assert CalibrationProfile.from_dict(raw["versions"][0]) == v1


def test_thread_safety_concurrent_saves_and_reads(tmp_path: Path) -> None:
    store = CalibrationStore(tmp_path)
    camera_id = "cam_concurrent"
    num_threads = 8
    saves_per_thread = 10
    errors: list[BaseException] = []
    saved_versions: list[int] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(num_threads)

    def worker(tid: int) -> None:
        try:
            barrier.wait()
            for step in range(saves_per_thread):
                profile = store.save_profile(
                    camera_id,
                    1280,
                    720,
                    _sample_lanes(float(tid * 10 + step)),
                    updated_by=f"worker-{tid}",
                    note=f"t{tid}-s{step}",
                    now="2026-06-01T12:00:00+00:00",
                )
                with results_lock:
                    saved_versions.append(profile.version)
                latest = store.get_latest(camera_id)
                assert latest is not None
                assert latest.version >= profile.version
                versions = store.list_versions(camera_id)
                assert len(versions) >= profile.version
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    expected_total = num_threads * saves_per_thread
    assert sorted(saved_versions) == list(range(1, expected_total + 1))

    reloaded = CalibrationStore(tmp_path)
    history = reloaded.list_versions(camera_id)
    assert len(history) == expected_total
    assert [entry["version"] for entry in history] == list(range(1, expected_total + 1))
    latest = reloaded.get_latest(camera_id)
    assert latest is not None
    assert latest.version == expected_total
    # No leftover atomic temp files.
    assert [p.name for p in tmp_path.iterdir()] == [f"{camera_id}.json"]
