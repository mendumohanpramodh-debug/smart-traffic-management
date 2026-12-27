from __future__ import annotations

import json

import pytest

from core.config import (
    ConfigError,
    load_config,
    redact,
    redact_source,
    resolve_model_path,
)


def test_default_config_is_valid_and_complete():
    config = load_config()
    assert config["resolution"] == [1280, 720]
    assert set(config["lanes"]) == {"north", "east", "south", "west"}
    assert config["signal"]["min_green"] <= config["signal"]["max_green"]
    assert config["models"]["allow_download"] is False


def test_environment_overrides(monkeypatch):
    monkeypatch.setenv("TRAFFIC_CONFIDENCE", "0.61")
    monkeypatch.setenv("TRAFFIC_PORT", "8088")
    monkeypatch.setenv("TRAFFIC_MODEL", "models/yolo11n.pt")
    config = load_config()
    assert config["models"]["confidence"] == pytest.approx(0.61)
    assert config["security"]["port"] == 8088
    assert config["models"]["detector"] == "models/yolo11n.pt"


def test_invalid_environment_value_raises(monkeypatch):
    monkeypatch.setenv("TRAFFIC_CONFIDENCE", "not-a-number")
    with pytest.raises(ConfigError, match="TRAFFIC_CONFIDENCE"):
        load_config()


def test_invalid_lane_polygon_rejected(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"lanes": {"north": {"region": []}}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="north"):
        load_config(path)


def test_signal_timing_is_validated(tmp_path):
    path = tmp_path / "bad_signal.json"
    path.write_text(json.dumps({"signal": {"min_green": 60, "max_green": 10}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="min_green"):
        load_config(path)


def test_redact_hides_secrets():
    config = {
        "camera_source": "rtsp://camuser:super-rtsp-pass@127.0.0.1:554/live",
        "security": {"secret_key": "super-secret", "api_key": "machine-key"},
        "database": {"path": "data/traffic.db"},
    }
    safe = redact(config)
    assert safe["camera_source"] == "rtsp://camuser:***@127.0.0.1:554/live"
    assert "super-rtsp-pass" not in safe["camera_source"]
    assert safe["security"]["secret_key"] == "***"
    assert safe["security"]["api_key"] == "***"
    assert safe["database"]["path"] == "data/traffic.db"
    # the original must not be mutated
    assert config["camera_source"] == "rtsp://camuser:super-rtsp-pass@127.0.0.1:554/live"
    assert config["security"]["secret_key"] == "super-secret"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("rtsp://camuser:secret@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("http://admin:pass123@10.0.0.5:8080/video?subtype=1#main", "http://admin:***@10.0.0.5:8080/video?subtype=1#main"),
        ("https://user:secret@cam.example.com/stream", "https://user:***@cam.example.com/stream"),
        ("rtsp://user:pass@[::1]:554/live", "rtsp://user:***@[::1]:554/live"),
        ("rtsp://user:p@ss@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://user:p:a:s:s@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://user:pa%2Fss%401@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://user:pa/ss@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://camuser:p?CANARY_Q_PASS@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsp://camuser:p#CANARY_H_PASS@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsp://camuser:1234/CANARY_NUM_PASS@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsp://camuser:1234?CANARY_NUM_Q@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsp://camuser:1234#CANARY_NUM_H@127.0.0.1:554/live", "rtsp://camuser:***@127.0.0.1:554/live"),
        ("rtsp://camuser:p?a/b#c@127.0.0.1:554/live?subtype=1#main", "rtsp://camuser:***@127.0.0.1:554/live?subtype=1#main"),
        ("rtsp://user:p?a@b@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://user:p@ss?foo@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
        ("rtsp://camuser:p?secret@[::1]:554/live", "rtsp://camuser:***@[::1]:554/live"),
        ("rtsp://camuser:1234/secret@[::1]:554/live", "rtsp://camuser:***@[::1]:554/live"),
        ("rtsp://camuser:p#secret@cam.example.com/live", "rtsp://camuser:***@cam.example.com/live"),
        ("rtsp://camuser:p?secret@camera/live", "rtsp://camuser:***@camera/live"),
        ("rtsp://:1234/secret@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://:p?secret@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://camuser@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://:secret@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://127.0.0.1:554/live", "rtsp://127.0.0.1:554/live"),
        ("http://127.0.0.1:8080/users/@alice/feed", "http://127.0.0.1:8080/users/@alice/feed"),
        ("http://127.0.0.1:8080/users/@alice/feed?ref=@bob", "http://127.0.0.1:8080/users/@alice/feed?ref=@bob"),
        ("http://127.0.0.1:8080/live?user=@alice#sec@bob", "http://127.0.0.1:8080/live?user=@alice#sec@bob"),
        ("http://cam.example.com:8080/users/@alice/feed?ref=@bob", "http://cam.example.com:8080/users/@alice/feed?ref=@bob"),
        ("http://cam.example.com/users/@alice/feed?ref=@bob#sec@carol", "http://cam.example.com/users/@alice/feed?ref=@bob#sec@carol"),
        ("http://[::1]:8080/users/@alice/feed", "http://[::1]:8080/users/@alice/feed"),
        (0, 0),
        ("0", "0"),
        ("data/demo.mp4", "data/demo.mp4"),
        ("/var/videos/user@host/demo.mp4", "/var/videos/user@host/demo.mp4"),
        (r"C:\videos\demo.mp4", r"C:\videos\demo.mp4"),
        (r"C:\user@host\demo.mp4", r"C:\user@host\demo.mp4"),
    ],
)
def test_redact_source_handles_urls_and_non_urls(raw, expected):
    assert redact_source(raw) == expected


def test_resolve_model_path_prefers_existing_weights():
    config = load_config()
    resolved = resolve_model_path(config)
    assert resolved is not None
    assert resolved.exists()
    assert resolved.suffix == ".pt"
