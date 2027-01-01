"""Unit tests for the standalone multi-intersection & camera registry store."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import json
import math
from pathlib import Path
import threading

import pytest

from core.intersection_registry import (
    CameraConfig,
    IntersectionConfig,
    IntersectionRegistry,
    redact_source,
)


def _sample_intersection(
    intersection_id: str = "downtown_main",
    *,
    name: str = "Main & 1st",
    region: str = "downtown",
    tags: tuple[str, ...] = ("corridor_a", "priority"),
    enabled: bool = True,
    cameras: tuple[CameraConfig, ...] | None = None,
) -> IntersectionConfig:
    if cameras is None:
        cameras = (
            CameraConfig(
                camera_id="cam_north",
                source="rtsp://operator:s3cr3t@10.0.1.10:554/stream1",
                fps_target=20.0,
                resolution=(1920, 1080),
                role="primary",
            ),
        )
    return IntersectionConfig(
        intersection_id=intersection_id,
        name=name,
        region=region,
        lanes=("north", "east", "south", "west"),
        latitude=37.7749,
        longitude=-122.4194,
        cameras=cameras,
        tags=tags,
        enabled=enabled,
    )


# ---------------------------------------------------------------------------
# CameraConfig validation & credential redaction
# ---------------------------------------------------------------------------


def test_camera_config_defaults_and_immutability():
    cam = CameraConfig(camera_id="cam-1", source="data/demo.mp4")
    assert cam.fps_target == 15.0
    assert cam.resolution == (1280, 720)
    assert cam.enabled is True
    assert cam.role == "primary"

    with pytest.raises(FrozenInstanceError):
        cam.fps_target = 30.0  # type: ignore[misc]


def test_camera_config_accepts_device_index_and_list_resolution():
    cam = CameraConfig(camera_id="usb_0", source=0, resolution=[640, 480])  # type: ignore[arg-type]
    assert cam.source == 0
    assert cam.safe_source() == 0
    assert cam.resolution == (640, 480)


@pytest.mark.parametrize(
    "bad_id",
    ["", "Upper", "cam 1", "cam.1", "cam/1", "cam_1\n", None],
)
def test_camera_config_rejects_invalid_slug(bad_id):
    with pytest.raises(ValueError, match="camera_id"):
        CameraConfig(camera_id=bad_id, source="data/demo.mp4")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_source", ["", "   ", -1, True, False, None])
def test_camera_config_rejects_invalid_source(bad_source):
    with pytest.raises(ValueError, match="source"):
        CameraConfig(camera_id="cam_1", source=bad_source)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_fps", [0, -5.0, math.nan, math.inf, -math.inf, True, "15"])
def test_camera_config_rejects_invalid_fps(bad_fps):
    with pytest.raises(ValueError, match="fps_target"):
        CameraConfig(camera_id="cam_1", source="data/demo.mp4", fps_target=bad_fps)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_res",
    [(0, 720), (1280, -1), (1280,), (1280, 720, 3), (True, 720), (1280.5, 720), "1280x720"],
)
def test_camera_config_rejects_invalid_resolution(bad_res):
    with pytest.raises(ValueError, match="resolution"):
        CameraConfig(camera_id="cam_1", source="data/demo.mp4", resolution=bad_res)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("rtsp://camuser:secret@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsps://admin:p@ss@10.0.0.2:322/h264", "rtsps://admin:***@10.0.0.2:322/h264"),
        ("rtsp://user:pa/ss@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://user:pass@[::1]:554/live", "rtsp://user:***@[::1]:554/live"),
        ("rtsp://tokenonly@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://:onlypass@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://127.0.0.1:554/live", "rtsp://127.0.0.1:554/live"),
        ("http://admin:pw123@10.0.0.5:8080/mjpg?q=1", "http://admin:***@10.0.0.5:8080/mjpg?q=1"),
        ("data/demo.mp4", "data/demo.mp4"),
        (0, 0),
    ],
)
def test_rtsp_credential_redaction_in_safe_source_and_to_dict(raw, expected):
    assert redact_source(raw) == expected
    cam = CameraConfig(camera_id="cam_rtsp", source=raw)
    assert cam.safe_source() == expected
    d = cam.to_dict()
    assert d["source"] == expected
    assert d["resolution"] == [1280, 720]
    if isinstance(raw, str) and "@" in raw:
        assert "secret" not in str(d["source"])
        assert "p@ss" not in str(d["source"])
        assert "pa/ss" not in str(d["source"])
        assert "onlypass" not in str(d["source"])


def test_intersection_to_dict_redacts_camera_credentials():
    intersection = _sample_intersection()
    serialized = intersection.to_dict()
    assert serialized["cameras"][0]["source"] == "rtsp://operator:***@10.0.1.10:554/stream1"
    assert "s3cr3t" not in json.dumps(serialized)


# ---------------------------------------------------------------------------
# IntersectionConfig validation
# ---------------------------------------------------------------------------


def test_intersection_config_defaults_and_immutability():
    item = IntersectionConfig(
        intersection_id="north-gate_01",
        name="North Gate",
        region="north",
    )
    assert item.lanes == ("lane_1", "lane_2", "lane_3", "lane_4")
    assert item.latitude is None
    assert item.longitude is None
    assert item.cameras == ()
    assert item.tags == ()
    assert item.enabled is True

    with pytest.raises(FrozenInstanceError):
        item.enabled = False  # type: ignore[misc]


@pytest.mark.parametrize(
    "bad_slug",
    ["", "Main_1", "main 1", "main.1", "main/1", "main_1\n", "main@1"],
)
def test_intersection_config_rejects_invalid_slug(bad_slug):
    with pytest.raises(ValueError, match="intersection_id"):
        IntersectionConfig(intersection_id=bad_slug, name="Main", region="central")


@pytest.mark.parametrize("bad_lat", [-90.0001, 90.0001, -120.0, 120.0, math.nan, math.inf, True, "37.0"])
def test_intersection_config_rejects_invalid_latitude(bad_lat):
    with pytest.raises(ValueError, match="latitude"):
        IntersectionConfig(
            intersection_id="int_1",
            name="Main",
            region="central",
            latitude=bad_lat,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_lon", [-180.0001, 180.0001, -200.0, 200.0, math.nan, -math.inf, False, "-122.0"])
def test_intersection_config_rejects_invalid_longitude(bad_lon):
    with pytest.raises(ValueError, match="longitude"):
        IntersectionConfig(
            intersection_id="int_1",
            name="Main",
            region="central",
            longitude=bad_lon,  # type: ignore[arg-type]
        )


def test_intersection_config_accepts_boundary_coordinates():
    south_west = IntersectionConfig(
        intersection_id="sw_corner",
        name="SW",
        region="south",
        latitude=-90.0,
        longitude=-180.0,
    )
    north_east = IntersectionConfig(
        intersection_id="ne_corner",
        name="NE",
        region="north",
        latitude=90.0,
        longitude=180.0,
    )
    assert south_west.latitude == -90.0
    assert south_west.longitude == -180.0
    assert north_east.latitude == 90.0
    assert north_east.longitude == 180.0


def test_intersection_config_rejects_empty_or_duplicate_lanes():
    with pytest.raises(ValueError, match="lanes"):
        IntersectionConfig(intersection_id="int_1", name="Main", region="central", lanes=())

    with pytest.raises(ValueError, match="lanes"):
        IntersectionConfig(
            intersection_id="int_1",
            name="Main",
            region="central",
            lanes="lane_1",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="duplicates"):
        IntersectionConfig(
            intersection_id="int_1",
            name="Main",
            region="central",
            lanes=("north", "north"),
        )


def test_intersection_config_rejects_duplicate_camera_ids():
    cam_a = CameraConfig(camera_id="cam_1", source="rtsp://10.0.0.1/a")
    cam_b = CameraConfig(camera_id="cam_1", source="rtsp://10.0.0.2/b")
    with pytest.raises(ValueError, match="duplicate camera_id"):
        IntersectionConfig(
            intersection_id="int_1",
            name="Main",
            region="central",
            cameras=(cam_a, cam_b),
        )


# ---------------------------------------------------------------------------
# IntersectionRegistry CRUD & filtering
# ---------------------------------------------------------------------------


def test_registry_crud_and_duplicate_rejection():
    registry = IntersectionRegistry()
    item = _sample_intersection("int_alpha")

    assert registry.register(item) == item
    assert len(registry) == 1
    assert "int_alpha" in registry
    assert registry.get("int_alpha") == item
    assert registry.get("nonexistent") is None

    # Duplicate registration must be rejected
    with pytest.raises(ValueError, match="already registered"):
        registry.register(item)

    # Update replaces existing entry
    updated = _sample_intersection("int_alpha", name="Main & 1st (Updated)", enabled=False)
    assert registry.update(updated) == updated
    assert registry.get("int_alpha") == updated

    # Update on missing ID raises KeyError
    with pytest.raises(KeyError):
        registry.update(_sample_intersection("int_missing"))

    # Remove returns removed item and deletes it
    removed = registry.remove("int_alpha")
    assert removed == updated
    assert len(registry) == 0
    assert registry.get("int_alpha") is None

    # Removing again raises KeyError
    with pytest.raises(KeyError):
        registry.remove("int_alpha")


def test_registry_filtering_by_region_tag_and_enabled():
    registry = IntersectionRegistry(
        [
            _sample_intersection("z_east", region="east", tags=("express", "school"), enabled=True),
            _sample_intersection("a_west", region="west", tags=("express",), enabled=False),
            _sample_intersection("m_east", region="east", tags=("downtown",), enabled=True),
            _sample_intersection("b_east", region="east", tags=("express",), enabled=False),
        ]
    )

    # Deterministic sorted order
    assert [i.intersection_id for i in registry.list_all()] == [
        "a_west",
        "b_east",
        "m_east",
        "z_east",
    ]
    assert [i.intersection_id for i in registry.list_all(region="east")] == [
        "b_east",
        "m_east",
        "z_east",
    ]
    assert [i.intersection_id for i in registry.list_all(tag="express")] == [
        "a_west",
        "b_east",
        "z_east",
    ]
    assert [i.intersection_id for i in registry.list_all(enabled_only=True)] == [
        "m_east",
        "z_east",
    ]
    assert [
        i.intersection_id
        for i in registry.list_all(region="east", tag="express", enabled_only=True)
    ] == ["z_east"]


# ---------------------------------------------------------------------------
# Atomic JSON persistence
# ---------------------------------------------------------------------------


def test_atomic_json_round_trip_persistence(tmp_path: Path):
    target = tmp_path / "nested" / "registry.json"
    cam1 = CameraConfig(
        camera_id="cam_1",
        source="rtsp://10.0.1.1:554/stream",
        fps_target=25.0,
        resolution=(1920, 1080),
        enabled=True,
        role="primary",
    )
    cam2 = CameraConfig(
        camera_id="cam_2",
        source=0,
        fps_target=10.0,
        resolution=(640, 480),
        enabled=False,
        role="overview",
    )
    items = [
        _sample_intersection("int_b", region="south", cameras=(cam1, cam2), tags=("brt",)),
        _sample_intersection("int_a", region="north", cameras=(), tags=("school",), enabled=False),
    ]

    registry = IntersectionRegistry(items)
    saved_path = registry.save_json(target)
    assert saved_path == target
    assert target.exists()

    # Ensure atomic write left no stray temporary files behind
    siblings = list(target.parent.iterdir())
    assert siblings == [target]

    loaded = IntersectionRegistry()
    count = loaded.load_json(target)
    assert count == 2
    assert loaded.list_all() == registry.list_all()

    via_classmethod = IntersectionRegistry.from_json(target)
    assert via_classmethod.list_all() == registry.list_all()


def test_save_json_optional_credential_redaction(tmp_path: Path):
    target = tmp_path / "redacted.json"
    registry = IntersectionRegistry([_sample_intersection("int_sec")])
    registry.save_json(target, redact_credentials=True)

    raw_text = target.read_text(encoding="utf-8")
    assert "s3cr3t" not in raw_text
    assert "rtsp://operator:***@10.0.1.10:554/stream1" in raw_text


def test_load_json_rejects_corrupt_or_invalid_without_mutating_state(tmp_path: Path):
    existing = _sample_intersection("int_keep")
    registry = IntersectionRegistry([existing])

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        registry.load_json(corrupt)
    assert registry.list_all() == [existing]

    dup_file = tmp_path / "dup.json"
    dup_payload = {
        "version": 1,
        "intersections": [existing.to_dict(), existing.to_dict()],
    }
    dup_file.write_text(json.dumps(dup_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate intersection_id"):
        registry.load_json(dup_file)
    assert registry.list_all() == [existing]


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_registry_thread_safety_concurrent_crud_and_persistence(tmp_path: Path):
    registry = IntersectionRegistry()
    json_path = tmp_path / "concurrent_registry.json"
    worker_count = 8
    per_worker = 25
    barrier = threading.Barrier(worker_count)

    def worker(worker_id: int) -> None:
        barrier.wait()
        for idx in range(per_worker):
            item_id = f"w{worker_id}_int_{idx}"
            item = _sample_intersection(
                item_id,
                region=f"region_{worker_id % 3}",
                tags=(f"worker_{worker_id}", "shared"),
            )
            registry.register(item)
            assert registry.get(item_id) == item

            updated = _sample_intersection(
                item_id,
                name=f"Updated {item_id}",
                region=f"region_{worker_id % 3}",
                tags=(f"worker_{worker_id}", "shared"),
            )
            registry.update(updated)
            assert registry.get(item_id) == updated

            if idx % 5 == 0:
                _ = registry.list_all(tag="shared")
                registry.save_json(json_path)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(worker, wid) for wid in range(worker_count)]
        for future in futures:
            future.result()

    expected_total = worker_count * per_worker
    assert len(registry) == expected_total
    assert len(registry.list_all(tag="shared")) == expected_total

    # Final save and reload verifies file integrity after concurrent saves
    registry.save_json(json_path)
    reloaded = IntersectionRegistry.from_json(json_path)
    assert len(reloaded) == expected_total

    # Concurrent removals leave registry empty
    all_ids = [item.intersection_id for item in registry.list_all()]
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        removed = list(pool.map(registry.remove, all_ids))
    assert len(removed) == expected_total
    assert len(registry) == 0
