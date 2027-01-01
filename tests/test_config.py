from __future__ import annotations

import json

import pytest

from core.config import ConfigError, load_config, redact, redact_source, resolve_model_path


def test_default_config_is_valid_and_complete():
    config = load_config()
    assert config["resolution"] == [1280, 720]
    assert set(config["lanes"]) == {"north", "east", "south", "west"}
    assert config["signal"]["min_green"] <= config["signal"]["max_green"]
    assert config["models"]["allow_download"] is False
    assert config["uploads"]["max_workers"] == 1


def test_environment_overrides(monkeypatch):
    monkeypatch.setenv("TRAFFIC_CONFIDENCE", "0.61")
    monkeypatch.setenv("TRAFFIC_PORT", "8088")
    monkeypatch.setenv("TRAFFIC_MODEL", "models/yolo11n.pt")
    monkeypatch.setenv("TRAFFIC_UPLOAD_MAX_WORKERS", "3")
    config = load_config()
    assert config["models"]["confidence"] == pytest.approx(0.61)
    assert config["security"]["port"] == 8088
    assert config["models"]["detector"] == "models/yolo11n.pt"
    assert config["uploads"]["max_workers"] == 3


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
        ("rtsp://camuser@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://:secret@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
        ("rtsp://127.0.0.1:554/live", "rtsp://127.0.0.1:554/live"),
        ("http://127.0.0.1:8080/users/@alice/feed", "http://127.0.0.1:8080/users/@alice/feed"),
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


def test_invalid_upload_max_workers_rejected(tmp_path):
    path = tmp_path / "bad_uploads.json"
    path.write_text(json.dumps({"uploads": {"max_workers": 0}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="max_workers"):
        load_config(path)


def test_stream_limit_defaults_and_env_overrides(monkeypatch):
    default_cfg = load_config()
    proc = default_cfg["processing"]
    assert proc["max_concurrent_streams"] == 4
    assert proc["max_stream_clients"] == 4
    assert proc["max_streams_per_user"] == 2
    assert proc["max_stream_seconds"] == pytest.approx(600.0)
    assert proc["stream_idle_seconds"] == pytest.approx(30.0)

    monkeypatch.setenv("TRAFFIC_MAX_CONCURRENT_STREAMS", "6")
    monkeypatch.setenv("TRAFFIC_MAX_STREAMS_PER_USER", "3")
    monkeypatch.setenv("TRAFFIC_MAX_STREAM_SECONDS", "120")
    monkeypatch.setenv("TRAFFIC_STREAM_IDLE_SECONDS", "10")
    overridden = load_config()
    assert overridden["processing"]["max_concurrent_streams"] == 6
    assert overridden["processing"]["max_stream_clients"] == 6
    assert overridden["processing"]["max_streams_per_user"] == 3
    assert overridden["processing"]["max_stream_seconds"] == pytest.approx(120.0)
    assert overridden["processing"]["stream_idle_seconds"] == pytest.approx(10.0)


def test_max_stream_clients_backward_compatible_alias(tmp_path):
    # Legacy config using only processing.max_stream_clients continues to work.
    legacy_path = tmp_path / "legacy_stream.json"
    legacy_path.write_text(json.dumps({"processing": {"max_stream_clients": 7}}), encoding="utf-8")
    legacy_cfg = load_config(legacy_path)
    assert legacy_cfg["processing"]["max_concurrent_streams"] == 7
    assert legacy_cfg["processing"]["max_stream_clients"] == 7

    # Explicit max_concurrent_streams takes precedence over legacy alias.
    both_path = tmp_path / "both_stream.json"
    both_path.write_text(
        json.dumps({"processing": {"max_stream_clients": 7, "max_concurrent_streams": 5}}),
        encoding="utf-8",
    )
    both_cfg = load_config(both_path)
    assert both_cfg["processing"]["max_concurrent_streams"] == 5
    assert both_cfg["processing"]["max_stream_clients"] == 5


@pytest.mark.parametrize(
    ("processing_override", "match"),
    [
        ({"max_concurrent_streams": 0}, "max_concurrent_streams"),
        ({"max_streams_per_user": 0}, "max_streams_per_user"),
        ({"max_concurrent_streams": 2, "max_streams_per_user": 3}, "max_streams_per_user"),
        ({"max_stream_seconds": 0}, "max_stream_seconds"),
        ({"stream_idle_seconds": -1}, "stream_idle_seconds"),
    ],
)
def test_invalid_stream_limits_rejected(tmp_path, processing_override, match):
    path = tmp_path / "bad_stream.json"
    path.write_text(json.dumps({"processing": processing_override}), encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(path)
