from __future__ import annotations

import json
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from core.config import ConfigValidationError, load_config, save_zone_config, validate_zones
from core.security import hash_password
from detection.tracker import SimpleTracker
from main import SmartTrafficManagementSystem
from tests.conftest import login, page_csrf


def _sample_lanes():
    return {
        "north": {"name": "North", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]], "enabled": True},
        "south": {"name": "South", "region": [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]], "enabled": True},
    }


def test_validate_zones_rejects_invalid_payloads():
    # Fewer than 3 vertices
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_zones({"north": {"region": [[0.1, 0.1], [0.2, 0.2]]}})
    assert any("lanes.north.region" in e["field"] for e in exc_info.value.field_errors)

    # Out-of-range coordinates
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_zones({"north": {"region": [[0.0, 0.0], [1.2, 0.0], [0.5, 0.5]]}})
    assert any("lanes.north.region" in e["field"] for e in exc_info.value.field_errors)

    # Boolean coordinate rejected
    with pytest.raises(ConfigValidationError):
        validate_zones({"north": {"region": [[True, 0.0], [0.5, 0.0], [0.5, 0.5]]}})

    # Zero active lanes rejected
    with pytest.raises(ConfigValidationError, match="at least one lane must be enabled"):
        validate_zones(
            {"north": {"region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5]], "enabled": False}},
        )

    # Invalid stopline y
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_zones(_sample_lanes(), stopline={"enabled": True, "y": 1.5, "lane": "south", "y_by_lane": {}})
    assert any(e["field"] == "stopline.y" for e in exc_info.value.field_errors)

    # Invalid footpath region
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_zones(
            _sample_lanes(),
            footpath_regions={"sidewalk": {"region": [[0.0, 0.0], [0.5, 0.5]], "enabled": True}},
        )
    assert any("footpath_regions.sidewalk" in e["field"] for e in exc_info.value.field_errors)


def test_save_zone_config_atomic_and_preserves_secrets(tmp_path):
    cfg_path = tmp_path / "system_config.json"
    initial = {
        "camera_source": "rtsp://admin:SuperSecretPass!@10.0.0.5:554/stream1",
        "resolution": [1280, 720],
        "fps": 25,
        "detection_interval": 1,
        "lanes": _sample_lanes(),
        "stopline": {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {}},
        "footpath_regions": {},
        "signal": {"min_green": 8, "max_green": 45, "yellow": 3, "all_red": 1, "adaptive": True},
        "models": {"detector": "models/yolo11n.pt"},
        "security": {"secret_key": "raw-secret-key-value", "api_key": "raw-api-key-value"},
    }
    cfg_path.write_text(json.dumps(initial), encoding="utf-8")

    updated_lanes = _sample_lanes()
    updated_lanes["south"]["enabled"] = False
    saved = save_zone_config(
        {
            "lanes": updated_lanes,
            "stopline": {"enabled": True, "y": 0.525, "lane": "north", "y_by_lane": {"north": 0.45}},
            "footpath_regions": {
                "west_walk": {"name": "West walk", "region": [[0.0, 0.5], [0.2, 0.5], [0.2, 1.0], [0.0, 1.0]], "enabled": True}
            },
        },
        path=cfg_path,
    )
    assert saved["lanes"]["south"]["enabled"] is False
    assert saved["stopline"]["y"] == pytest.approx(0.525)
    assert "west_walk" in saved["footpath_regions"]

    # Secrets and unrelated settings on disk must be completely untouched
    raw_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw_disk["camera_source"] == "rtsp://admin:SuperSecretPass!@10.0.0.5:554/stream1"
    assert raw_disk["security"]["secret_key"] == "raw-secret-key-value"
    assert raw_disk["security"]["api_key"] == "raw-api-key-value"
    assert raw_disk["lanes"]["south"]["enabled"] is False
    assert raw_disk["lanes"]["south"]["region"] == [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]

    # Reload via load_config succeeds
    reloaded = load_config(cfg_path)
    assert reloaded["stopline"]["y"] == pytest.approx(0.525)
    assert reloaded["footpath_regions"]["west_walk"]["enabled"] is True


def test_reload_zones_updates_detectors_and_signal_controller(config_dict, tmp_path):
    config_dict["lanes"] = _sample_lanes()
    config_dict["stopline"] = {"enabled": True, "y": 0.5, "lane": "south", "y_by_lane": {}}
    config_dict["footpath_regions"] = {
        "sidewalk": {"name": "Sidewalk", "region": [[0.0, 0.0], [0.4, 0.0], [0.4, 0.4], [0.0, 0.4]], "enabled": True}
    }
    system = SmartTrafficManagementSystem(config=config_dict, setup_logs=False)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    # Populate caches
    dets = [
        {"bbox": [10, 10, 30, 30], "class_id": 2, "name": "car", "confidence": 0.9},  # (20,30) in north & sidewalk
        {"bbox": [60, 60, 80, 80], "class_id": 2, "name": "car", "confidence": 0.9},  # (70,80) in south
    ]
    res_before = system.density_detector.process_frame(frame, dets)
    assert res_before["lane_counts"] == {"north": 1, "south": 1}
    assert system.density_detector._poly_cache
    system.signal_controller.force_green("south", 30.0, now=10.0)
    assert system.signal_controller.green_lane == "south"

    tracker = SimpleTracker(iou_threshold=0.3, max_age=5)
    tracks = tracker.update([dets[0]])
    viol_before = system.violation_detector.analyze(frame, tracks, {"north": "GREEN"}, now=10.0)
    assert viol_before["counts"]["footpath"] == 1
    assert system.violation_detector._poly_cache

    # Now disable south lane and disable sidewalk footpath, and move stopline
    new_cfg = {
        "lanes": {
            "north": {"name": "North", "region": [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]], "enabled": True},
            "south": {"name": "South", "region": [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]], "enabled": False},
        },
        "stopline": {"enabled": True, "y": 0.35, "lane": "north", "y_by_lane": {}},
        "footpath_regions": {
            "sidewalk": {"name": "Sidewalk", "region": [[0.0, 0.0], [0.4, 0.0], [0.4, 0.4], [0.0, 0.4]], "enabled": False}
        },
    }
    system.reload_zones(new_cfg)

    # Caches cleared
    assert system.density_detector._poly_cache == {}
    assert system.density_detector._pts_cache == {}
    assert system.violation_detector._poly_cache == {}

    # Disabled lane excluded from counting and signal controller, but coordinates preserved in config
    assert system.config["lanes"]["south"]["region"] == [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]
    assert system.signal_controller.lanes == ["north"]
    assert system.signal_controller.green_lane is None
    res_after = system.density_detector.process_frame(frame, dets)
    assert res_after["lane_counts"] == {"north": 1}
    assert system.density_detector.lane_for_point((70, 80), 100, 100) is None

    # Signal controller recovers cleanly on next update
    system.signal_controller.update(res_after, now=11.0)
    assert system.signal_controller.green_lane == "north"

    # Disabled footpath stops triggering violations
    tracker2 = SimpleTracker(iou_threshold=0.3, max_age=5)
    tracks2 = tracker2.update([dets[0]])
    viol_after = system.violation_detector.analyze(frame, tracks2, {"north": "GREEN"}, now=20.0)
    assert viol_after["counts"]["footpath"] == 0
    assert system.violation_detector._line_y(100, "north") == pytest.approx(35.0)


def test_calibration_routes_rbac_csrf_save_and_audit(app, admin_client, config_file):
    db = app.extensions["traffic"]["system"].db
    db.create_user("viewer1", hash_password("ViewerPass!123"), "viewer")
    db.create_user("operator1", hash_password("OperatorPass!123"), "operator")

    viewer = login(app.test_client(), "viewer1", "ViewerPass!123")
    operator = login(app.test_client(), "operator1", "OperatorPass!123")

    # /calibration is admin-only
    assert viewer.get("/calibration").status_code == 403
    assert operator.get("/calibration").status_code == 403
    cal_page = admin_client.get("/calibration")
    assert cal_page.status_code == 200
    html = cal_page.get_data(as_text=True)
    assert 'id="zone-canvas"' in html
    assert "calibration.js" in html
    assert "script-src 'self'" in cal_page.headers["Content-Security-Policy"]
    assert "https://" not in html and "http://" not in html

    # Navigation links
    admin_index = admin_client.get("/").get_data(as_text=True)
    assert "/calibration" in admin_index
    assert "Calibrate zones" in admin_index
    operator_index = operator.get("/").get_data(as_text=True)
    assert "/calibration" not in operator_index

    # GET /api/config/zones: viewer denied, operator & admin allowed, no secrets exposed
    assert viewer.get("/api/config/zones").status_code == 403
    op_get = operator.get("/api/config/zones")
    assert op_get.status_code == 200
    assert "lanes" in op_get.json and "stopline" in op_get.json and "footpath_regions" in op_get.json
    assert "security" not in op_get.json
    assert "camera_source" not in op_get.json

    # PUT /api/config/zones: operator denied (403)
    op_put = operator.put(
        "/api/config/zones",
        json={"lanes": _sample_lanes()},
        headers={"X-CSRF-Token": page_csrf(operator)},
    )
    assert op_put.status_code == 403

    # PUT /api/config/zones: admin without CSRF denied (403)
    no_csrf = admin_client.put("/api/config/zones", json={"lanes": _sample_lanes()})
    assert no_csrf.status_code == 403

    token = page_csrf(admin_client)

    # PUT /api/config/zones: invalid payload returns 400 with field errors
    bad = admin_client.put(
        "/api/config/zones",
        json={"lanes": {"north": {"region": [[0.1, 0.1], [0.2, 0.2]], "enabled": True}}},
        headers={"X-CSRF-Token": token},
    )
    assert bad.status_code == 400
    assert bad.json["errors"]

    # PUT /api/config/zones: valid payload saves to disk, hot-reloads pipeline, and writes audit entry
    new_lanes = _sample_lanes()
    new_lanes["south"]["enabled"] = False
    ok = admin_client.put(
        "/api/config/zones",
        json={
            "lanes": new_lanes,
            "stopline": {"enabled": True, "y": 0.42, "lane": "north", "y_by_lane": {}},
            "footpath_regions": {
                "east_walk": {"name": "East walk", "region": [[0.8, 0.1], [0.95, 0.1], [0.95, 0.9], [0.8, 0.9]], "enabled": True}
            },
        },
        headers={"X-CSRF-Token": token},
    )
    assert ok.status_code == 200
    assert ok.json["active_lanes"] == ["north"]

    # Immediately applied to live /api/stats without restart
    stats = admin_client.get("/api/stats").json
    assert list(stats["signal"].keys()) == ["north"]

    # Persisted to disk while keeping secrets intact
    on_disk = json.loads(config_file.read_text(encoding="utf-8"))
    assert on_disk["security"]["secret_key"] == "test-secret-key"
    assert on_disk["security"]["api_key"] == "test-api-key"
    assert on_disk["lanes"]["south"]["enabled"] is False
    assert on_disk["lanes"]["south"]["region"] == [[0.5, 0.5], [1.0, 0.5], [1.0, 1.0], [0.5, 1.0]]
    assert on_disk["stopline"]["y"] == pytest.approx(0.42)
    assert "east_walk" in on_disk["footpath_regions"]

    # Audit trail recorded
    audits = db.recent_audit(10)
    zone_audits = [a for a in audits if a["action"] == "zones_update"]
    assert zone_audits
    assert zone_audits[0]["username"] == "admin"
    assert zone_audits[0]["role"] == "admin"
    assert zone_audits[0]["ip"]


def test_snapshot_raw_and_annotated(admin_client, app):
    system = app.extensions["traffic"]["system"]
    assert admin_client.get("/snapshot.jpg").status_code == 404
    assert admin_client.get("/snapshot.jpg?raw=1").status_code == 404

    system.set_latest_jpeg(b"annotated-jpeg-bytes", raw_jpeg=b"raw-jpeg-bytes")

    annotated = admin_client.get("/snapshot.jpg")
    assert annotated.status_code == 200
    assert annotated.data == b"annotated-jpeg-bytes"

    raw = admin_client.get("/snapshot.jpg?raw=1")
    assert raw.status_code == 200
    assert raw.data == b"raw-jpeg-bytes"


def test_preview_lanes_preserves_stream_urls_and_renders_footpaths(tmp_path, monkeypatch, capsys):
    import scripts.preview_lanes as preview_mod

    captured_sources = []

    class DummyCap:
        def __init__(self, source):
            captured_sources.append(source)

        def isOpened(self):
            return True

        def set(self, *_args):
            return True

        def read(self):
            return True, np.zeros((100, 100, 3), dtype=np.uint8)

        def release(self):
            pass

    monkeypatch.setattr(preview_mod.cv2, "VideoCapture", DummyCap)
    preview_mod._open_source("rtsp://cam:secret@10.0.0.10:554/stream", 0.0)
    preview_mod._open_source("http://10.0.0.10:8080/video", 0.0)
    assert captured_sources == [
        "rtsp://cam:secret@10.0.0.10:554/stream",
        "http://10.0.0.10:8080/video",
    ]

    # Render image with footpath_regions and verify output file & JSON summary
    img_path = tmp_path / "frame.jpg"
    blank = np.zeros((200, 300, 3), dtype=np.uint8)
    cv2.imwrite(str(img_path), blank)

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "lanes": _sample_lanes(),
                "stopline": {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {}},
                "footpath_regions": {
                    "west_walk": {"name": "West walk", "region": [[0.05, 0.55], [0.25, 0.55], [0.25, 0.95], [0.05, 0.95]], "enabled": True}
                },
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "lane_preview.jpg"
    monkeypatch.setattr(
        sys,
        "argv",
        ["preview_lanes.py", "--config", str(cfg_path), "--image", str(img_path), "--out", str(out_path)],
    )
    preview_mod.main()
    stdout = capsys.readouterr().out
    assert out_path.exists()
    assert "footpath_regions" in stdout
    assert "west_walk" in stdout

    rendered = cv2.imread(str(out_path))
    assert rendered is not None
    # Pixels inside the footpath region (x ~ 15..75, y ~ 110..190) should be non-black
    assert int(rendered[150, 45].sum()) > 0


def test_live_worker_caches_raw_and_annotated_jpegs(config_dict, tiny_video):
    import time
    from dashboard.worker import LiveWorker

    config_dict["camera_source"] = str(tiny_video)
    config_dict["lanes"] = _sample_lanes()
    system = SmartTrafficManagementSystem(config=config_dict, setup_logs=False)
    worker = LiveWorker(system, source=str(tiny_video), max_process_fps=10.0, stream_fps=20.0)
    worker.start()
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if system.latest_frame_jpeg and system.latest_raw_frame_jpeg and worker.frames_processed >= 1:
                break
            time.sleep(0.05)
    finally:
        worker.stop()

    assert system.latest_frame_jpeg is not None
    assert system.latest_raw_frame_jpeg is not None
    # Annotated frame has lane/signal overlays, so it differs from the clean raw frame
    assert system.latest_frame_jpeg != system.latest_raw_frame_jpeg

