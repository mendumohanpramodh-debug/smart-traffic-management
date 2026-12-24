from __future__ import annotations

import json

import pytest

from core.config import ConfigError, load_config, redact, resolve_model_path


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
        "security": {"secret_key": "super-secret", "api_key": "machine-key"},
        "database": {"path": "data/traffic.db"},
    }
    safe = redact(config)
    assert safe["security"]["secret_key"] == "***"
    assert safe["security"]["api_key"] == "***"
    assert safe["database"]["path"] == "data/traffic.db"
    # the original must not be mutated
    assert config["security"]["secret_key"] == "super-secret"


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
