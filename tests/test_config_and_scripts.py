"""Comprehensive unit tests for configuration, logging setup, and lane preview utilities."""

from __future__ import annotations

import importlib
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys

import cv2
import numpy as np
import pytest

from core import logging_setup
from core.config import (
    DEFAULTS,
    PROJECT_ROOT,
    ConfigError,
    load_config,
    project_path,
    redact,
    redact_source,
    resolve_model_path,
)

ALL_TRAFFIC_ENV_VARS = (
    "TRAFFIC_CONFIG",
    "TRAFFIC_CAMERA_SOURCE",
    "TRAFFIC_DETECTION_INTERVAL",
    "TRAFFIC_MODEL",
    "TRAFFIC_CONFIDENCE",
    "TRAFFIC_DEVICE",
    "TRAFFIC_HOST",
    "TRAFFIC_PORT",
    "TRAFFIC_SECRET_KEY",
    "TRAFFIC_API_KEY",
    "TRAFFIC_DB_PATH",
    "TRAFFIC_LOG_LEVEL",
)


@pytest.fixture
def clean_traffic_env(monkeypatch):
    """Ensure no TRAFFIC_* environment variables leak into config tests."""
    for name in ALL_TRAFFIC_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def isolated_logging():
    """Isolate root logger, third-party logger levels, and logging_setup._CONFIGURED."""
    root = logging.getLogger()
    noisy_names = ("ultralytics", "urllib3", "werkzeug")

    saved_configured = logging_setup._CONFIGURED
    saved_root_level = root.level
    saved_root_handlers = list(root.handlers)
    saved_noisy_levels = {name: logging.getLogger(name).level for name in noisy_names}

    logging_setup._CONFIGURED = False
    root.handlers.clear()
    try:
        yield root
    finally:
        for handler in list(root.handlers):
            if handler not in saved_root_handlers:
                handler.flush()
                handler.close()
        root.handlers[:] = saved_root_handlers
        root.setLevel(saved_root_level)
        for name, level in saved_noisy_levels.items():
            logging.getLogger(name).setLevel(level)
        logging_setup._CONFIGURED = saved_configured


def _write_synthetic_video(path: Path, *, width: int = 160, height: int = 120, frames: int = 6) -> Path:
    """Create a small synthetic MP4 video without external assets."""
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (width, height))
    assert writer.isOpened(), "OpenCV VideoWriter unavailable"
    for idx in range(frames):
        frame = np.full((height, width, 3), fill_value=20 + idx * 15, dtype=np.uint8)
        cv2.rectangle(frame, (10 + idx * 5, 20), (50 + idx * 5, 60), (0, 255, 0), -1)
        writer.write(frame)
    writer.release()
    return path


# ---------------------------------------------------------------------------
# core/config.py tests
# ---------------------------------------------------------------------------


class TestConfigLoadingAndDefaults:
    def test_load_defaults_when_config_file_missing(self, tmp_path, clean_traffic_env):
        missing_path = tmp_path / "does_not_exist.json"
        config = load_config(missing_path)

        assert config["camera_source"] == DEFAULTS["camera_source"]
        assert config["resolution"] == [1280, 720]
        assert config["fps"] == 25
        assert config["detection_interval"] == 1
        assert config["database"]["path"] == "data/traffic.db"
        assert config["logging"] == {"level": "INFO", "dir": "logs"}
        assert set(config["lanes"]) == {"north", "east", "south", "west"}
        assert config["models"]["allow_download"] is False

    def test_load_repo_default_config(self, clean_traffic_env):
        config = load_config()
        assert config["resolution"] == [1280, 720]
        assert isinstance(config["fps"], int)
        assert isinstance(config["detection_interval"], int)
        assert set(config["lanes"]) == {"north", "east", "south", "west"}

    def test_custom_config_path_deep_merges_without_mutating_defaults(self, tmp_path, clean_traffic_env):
        custom_path = tmp_path / "custom.json"
        custom_payload = {
            "camera_source": "rtsp://10.0.0.10:554/stream",
            "fps": "30",
            "detection_interval": "3",
            "resolution": ["640", "480"],
            "models": {"confidence": 0.55},
            "logging": {"level": "DEBUG"},
        }
        custom_path.write_text(json.dumps(custom_payload), encoding="utf-8")

        config = load_config(custom_path)

        assert config["camera_source"] == "rtsp://10.0.0.10:554/stream"
        # Numeric normalization
        assert config["fps"] == 30 and isinstance(config["fps"], int)
        assert config["detection_interval"] == 3 and isinstance(config["detection_interval"], int)
        assert config["resolution"] == [640, 480]
        assert all(isinstance(dim, int) for dim in config["resolution"])
        # Nested deep merge preserves sibling defaults
        assert config["models"]["confidence"] == pytest.approx(0.55)
        assert config["models"]["detector"] == DEFAULTS["models"]["detector"]
        assert config["logging"]["level"] == "DEBUG"
        assert config["logging"]["dir"] == DEFAULTS["logging"]["dir"]
        # DEFAULTS itself must remain untouched
        assert DEFAULTS["models"]["confidence"] == 0.35
        assert DEFAULTS["logging"]["level"] == "INFO"

    def test_traffic_config_env_selects_custom_file(self, tmp_path, clean_traffic_env, monkeypatch):
        custom_path = tmp_path / "env_config.json"
        custom_path.write_text(json.dumps({"fps": 18, "database": {"path": "custom.db"}}), encoding="utf-8")
        monkeypatch.setenv("TRAFFIC_CONFIG", str(custom_path))

        config = load_config()
        assert config["fps"] == 18
        assert config["database"]["path"] == "custom.db"

    def test_invalid_json_raises_config_error(self, tmp_path, clean_traffic_env):
        bad_path = tmp_path / "broken.json"
        bad_path.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(ConfigError, match="invalid JSON"):
            load_config(bad_path)

    @pytest.mark.parametrize("payload", ["[]", '"string"', "42", "true"])
    def test_non_object_json_raises_config_error(self, tmp_path, clean_traffic_env, payload):
        bad_path = tmp_path / "non_object.json"
        bad_path.write_text(payload, encoding="utf-8")
        with pytest.raises(ConfigError, match="must contain a JSON object"):
            load_config(bad_path)


class TestConfigValidation:
    @pytest.mark.parametrize(
        ("override", "error_pattern"),
        [
            ({"resolution": [1280]}, "resolution must be"),
            ({"resolution": [0, 720]}, "resolution values must be positive"),
            ({"resolution": [1280, -1]}, "resolution values must be positive"),
            ({"fps": 0}, "fps must be positive"),
            ({"detection_interval": 0}, "detection_interval must be >= 1"),
            ({"lanes": []}, "lanes must be a non-empty object"),
            ({"lanes": {"north": {"region": [[0, 0], [1, 1]]}}}, "at least 3 points"),
            ({"lanes": {"north": {"region": [[0, 0], [1, 1], [1]]}}}, "invalid point"),
            ({"signal": {"min_green": 0, "max_green": 30}}, "min_green"),
            ({"signal": {"min_green": 50, "max_green": 20}}, "min_green"),
            ({"signal": {"yellow": 0}}, "yellow"),
            ({"signal": {"all_red": -1}}, "all_red"),
            ({"models": {"detector": ""}}, "models.detector"),
        ],
    )
    def test_invalid_config_values_raise_config_error(self, tmp_path, clean_traffic_env, override, error_pattern):
        path = tmp_path / "invalid.json"
        path.write_text(json.dumps(override), encoding="utf-8")
        with pytest.raises(ConfigError, match=error_pattern):
            load_config(path)


class TestConfigEnvironmentOverrides:
    def test_all_environment_overrides(self, tmp_path, clean_traffic_env, monkeypatch):
        missing = tmp_path / "no_file.json"
        monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", "rtsp://cam.local:554/main")
        monkeypatch.setenv("TRAFFIC_DETECTION_INTERVAL", "4")
        monkeypatch.setenv("TRAFFIC_MODEL", "models/custom.pt")
        monkeypatch.setenv("TRAFFIC_CONFIDENCE", "0.72")
        monkeypatch.setenv("TRAFFIC_DEVICE", "cpu")
        monkeypatch.setenv("TRAFFIC_HOST", "0.0.0.0")
        monkeypatch.setenv("TRAFFIC_PORT", "9090")
        monkeypatch.setenv("TRAFFIC_SECRET_KEY", "s3cr3t")
        monkeypatch.setenv("TRAFFIC_API_KEY", "api-token-123")
        monkeypatch.setenv("TRAFFIC_DB_PATH", str(tmp_path / "override.db"))
        monkeypatch.setenv("TRAFFIC_LOG_LEVEL", "DEBUG")

        config = load_config(missing)

        assert config["camera_source"] == "rtsp://cam.local:554/main"
        assert config["detection_interval"] == 4
        assert config["models"]["detector"] == "models/custom.pt"
        assert config["models"]["confidence"] == pytest.approx(0.72)
        assert config["models"]["device"] == "cpu"
        assert config["security"]["host"] == "0.0.0.0"
        assert config["security"]["port"] == 9090
        assert config["security"]["secret_key"] == "s3cr3t"
        assert config["security"]["api_key"] == "api-token-123"
        assert config["database"]["path"] == str(tmp_path / "override.db")
        assert config["logging"]["level"] == "DEBUG"

    def test_empty_env_vars_are_ignored(self, tmp_path, clean_traffic_env, monkeypatch):
        missing = tmp_path / "no_file.json"
        monkeypatch.setenv("TRAFFIC_CAMERA_SOURCE", "")
        monkeypatch.setenv("TRAFFIC_PORT", "")
        monkeypatch.setenv("TRAFFIC_MODEL", "")
        monkeypatch.setenv("TRAFFIC_DB_PATH", "")

        config = load_config(missing)

        assert config["camera_source"] == DEFAULTS["camera_source"]
        assert config["security"]["port"] == DEFAULTS["security"]["port"]
        assert config["models"]["detector"] == DEFAULTS["models"]["detector"]
        assert config["database"]["path"] == DEFAULTS["database"]["path"]

    @pytest.mark.parametrize(
        ("env_name", "bad_value"),
        [
            ("TRAFFIC_DETECTION_INTERVAL", "two"),
            ("TRAFFIC_CONFIDENCE", "high"),
            ("TRAFFIC_PORT", "not-a-port"),
        ],
    )
    def test_invalid_typed_env_raises_config_error(self, tmp_path, clean_traffic_env, monkeypatch, env_name, bad_value):
        monkeypatch.setenv(env_name, bad_value)
        with pytest.raises(ConfigError, match=env_name):
            load_config(tmp_path / "no_file.json")


class TestRedactSourceAndConfig:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # RTSP with credentials, port, path, query, fragment
            ("rtsp://camuser:secret@192.168.1.20:554/h264?ch=1#main", "rtsp://camuser:***@192.168.1.20:554/h264?ch=1#main"),
            # RTSP without port
            ("rtsp://camuser:secret@cam.example.com/live", "rtsp://camuser:***@cam.example.com/live"),
            # RTSP without credentials
            ("rtsp://192.168.1.20:554/live", "rtsp://192.168.1.20:554/live"),
            # HTTP & HTTPS with/without credentials and ports
            ("http://admin:pass123@10.0.0.5:8080/mjpeg?fps=15", "http://admin:***@10.0.0.5:8080/mjpeg?fps=15"),
            ("http://10.0.0.5:8080/mjpeg", "http://10.0.0.5:8080/mjpeg"),
            ("https://ops:p@ss!word@cam.example.com/feed", "https://ops:***@cam.example.com/feed"),
            ("https://cam.example.com/users/@operator/feed", "https://cam.example.com/users/@operator/feed"),
            # RTMP & RTMPS with/without credentials, ports, and special chars
            ("rtmp://streamer:s3cr3t@live.example.com:1935/app/key", "rtmp://streamer:***@live.example.com:1935/app/key"),
            ("rtmp://streamer:s3cr3t@live.example.com/app/key", "rtmp://streamer:***@live.example.com/app/key"),
            ("rtmp://live.example.com:1935/app/key", "rtmp://live.example.com:1935/app/key"),
            ("rtmps://user:pa/ss@live.example.com:443/app/key?token=1", "rtmps://user:***@live.example.com:443/app/key?token=1"),
            # Special characters in passwords: @, :, %, /, symbols
            ("rtsp://user:p@ss@word@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
            ("rtsp://user:a:b:c@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
            ("rtsp://user:pa%2Fss%401@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
            ("rtsp://user:pa/ss@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
            ("rtsp://user:a/b/c@127.0.0.1:554", "rtsp://user:***@127.0.0.1:554"),
            ("rtsp://user:p$!^*()-_+=@127.0.0.1:554/live", "rtsp://user:***@127.0.0.1:554/live"),
            # IPv6 host with credentials
            ("rtsp://admin:secret@[::1]:554/live", "rtsp://admin:***@[::1]:554/live"),
            # Username-only or password-only userinfo
            ("rtsp://tokenonly@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
            ("rtsp://:onlypass@127.0.0.1:554/live", "rtsp://***@127.0.0.1:554/live"),
            # Non-URLs pass through untouched
            (0, 0),
            (None, None),
            ("0", "0"),
            ("data/demo.mp4", "data/demo.mp4"),
            ("/var/media/user@host/clip.mp4", "/var/media/user@host/clip.mp4"),
            (r"C:\videos\user@host\clip.mp4", r"C:\videos\user@host\clip.mp4"),
            ("://missing-scheme", "://missing-scheme"),
        ],
    )
    def test_redact_source_variants(self, raw, expected):
        assert redact_source(raw) == expected

    def test_redact_masks_secrets_without_mutating_original(self):
        original = {
            "camera_source": "rtmp://alice:topsecret@stream.local:1935/live",
            "security": {"secret_key": "flask-secret", "api_key": ""},
            "database": {"path": "data/traffic.db"},
        }
        redacted = redact(original)

        assert redacted["camera_source"] == "rtmp://alice:***@stream.local:1935/live"
        assert redacted["security"]["secret_key"] == "***"
        assert redacted["security"]["api_key"] == ""
        # Original dictionary must not be mutated
        assert original["camera_source"] == "rtmp://alice:topsecret@stream.local:1935/live"
        assert original["security"]["secret_key"] == "flask-secret"


class TestProjectPathAndModelResolution:
    def test_project_path_resolves_relative_and_preserves_absolute(self, tmp_path):
        assert project_path("data/demo.mp4") == PROJECT_ROOT / "data/demo.mp4"
        assert project_path(Path("config/system_config.json")) == PROJECT_ROOT / "config/system_config.json"

        abs_path = tmp_path / "video.mp4"
        assert project_path(abs_path) == abs_path
        assert project_path(str(abs_path)) == abs_path

    def test_project_path_expands_user_home(self):
        expanded = project_path("~/traffic.db")
        assert expanded.is_absolute()
        assert expanded == Path("~/traffic.db").expanduser()

    def test_resolve_model_path_with_temp_files(self, tmp_path):
        primary = tmp_path / "primary.pt"
        fallback = tmp_path / "fallback.pt"
        fallback.write_bytes(b"dummy")

        # Falls back when primary does not exist
        cfg = {"models": {"detector": str(primary), "fallback": str(fallback)}}
        assert resolve_model_path(cfg) == fallback

        # Prefers primary when both exist
        primary.write_bytes(b"dummy")
        assert resolve_model_path(cfg) == primary

        # Returns None when neither exists
        cfg_missing = {"models": {"detector": str(tmp_path / "a.pt"), "fallback": str(tmp_path / "b.pt")}}
        assert resolve_model_path(cfg_missing) is None


# ---------------------------------------------------------------------------
# core/logging_setup.py tests
# ---------------------------------------------------------------------------


class TestLoggingSetup:
    def test_setup_logging_creates_handlers_and_log_file_in_temp_dir(self, tmp_path, isolated_logging):
        before = list(isolated_logging.handlers)
        log_dir = tmp_path / "nested" / "logs"
        logger = logging_setup.setup_logging(level="INFO", log_dir=log_dir)

        assert logger.name == "traffic"
        assert logging_setup._CONFIGURED is True
        assert isolated_logging.level == logging.INFO

        # Expect one console StreamHandler and one RotatingFileHandler added by setup_logging
        added = [h for h in isolated_logging.handlers if h not in before]
        assert len(added) == 2
        file_handlers = [h for h in added if isinstance(h, RotatingFileHandler)]
        stream_handlers = [h for h in added if type(h) is logging.StreamHandler]
        assert len(file_handlers) == 1
        assert len(stream_handlers) == 1
        assert file_handlers[0].maxBytes == 10 * 1024 * 1024
        assert file_handlers[0].backupCount == 5

        # Noisy third-party loggers are quieted to WARNING
        for noisy in ("ultralytics", "urllib3", "werkzeug"):
            assert logging.getLogger(noisy).level == logging.WARNING

        log_file = log_dir / "traffic.log"
        assert log_file.exists()
        logger.info("sentinel message")
        file_handlers[0].flush()

        contents = log_file.read_text(encoding="utf-8")
        assert "logging initialised (level=INFO" in contents
        assert "| INFO    | traffic | sentinel message" in contents

    @pytest.mark.parametrize(
        ("level_arg", "expected_level"),
        [
            ("DEBUG", logging.DEBUG),
            ("warning", logging.WARNING),
            ("ERROR", logging.ERROR),
            ("NOT_A_REAL_LEVEL", logging.INFO),
        ],
    )
    def test_log_level_configuration_via_args(self, tmp_path, isolated_logging, level_arg, expected_level):
        logging_setup.setup_logging(level=level_arg, log_dir=tmp_path / "logs")
        assert isolated_logging.level == expected_level

    def test_log_level_configuration_via_env_and_config(self, tmp_path, clean_traffic_env, monkeypatch, isolated_logging):
        monkeypatch.setenv("TRAFFIC_LOG_LEVEL", "DEBUG")
        config = load_config(tmp_path / "missing.json")
        log_dir = tmp_path / "env_logs"

        logger = logging_setup.setup_logging(level=config["logging"]["level"], log_dir=log_dir)
        assert isolated_logging.level == logging.DEBUG

        logger.debug("debug-level-entry")
        for handler in isolated_logging.handlers:
            handler.flush()

        contents = (log_dir / "traffic.log").read_text(encoding="utf-8")
        assert "debug-level-entry" in contents

    def test_handler_deduplication_when_called_twice(self, tmp_path, isolated_logging):
        log_dir = tmp_path / "dedup_logs"
        first = logging_setup.setup_logging(level="INFO", log_dir=log_dir)
        initial_handler_count = len(isolated_logging.handlers)

        second = logging_setup.setup_logging(level="DEBUG", log_dir=tmp_path / "other_logs")

        assert second is first
        assert len(isolated_logging.handlers) == initial_handler_count
        # Second call is a no-op so the second directory is not created and level is unchanged
        assert not (tmp_path / "other_logs").exists()
        assert isolated_logging.level == logging.INFO

        marker = "unique-dedup-marker-42"
        first.info(marker)
        for handler in isolated_logging.handlers:
            handler.flush()

        contents = (log_dir / "traffic.log").read_text(encoding="utf-8")
        assert contents.count(marker) == 1


# ---------------------------------------------------------------------------
# scripts/preview_lanes.py tests
# ---------------------------------------------------------------------------


class TestPreviewLanesScript:
    def test_module_importable_and_exposes_helpers(self):
        module = importlib.import_module("scripts.preview_lanes")
        assert callable(module._open_source)
        assert callable(module.main)

    def test_open_source_reads_synthetic_video_frame(self, tmp_path):
        preview_lanes = importlib.import_module("scripts.preview_lanes")
        video_path = _write_synthetic_video(tmp_path / "sample.mp4", width=160, height=120, frames=6)

        frame = preview_lanes._open_source(str(video_path), at=0.0)
        assert isinstance(frame, np.ndarray)
        assert frame.shape == (120, 160, 3)

        frame_seek = preview_lanes._open_source(str(video_path), at=0.2)
        assert isinstance(frame_seek, np.ndarray)
        assert frame_seek.shape == (120, 160, 3)

    def test_open_source_raises_system_exit_for_missing_file(self, tmp_path):
        preview_lanes = importlib.import_module("scripts.preview_lanes")
        with pytest.raises(SystemExit, match="could not open source"):
            preview_lanes._open_source(str(tmp_path / "missing.mp4"), at=0.0)

    def test_open_source_seeks_and_handles_unreadable_frame(self, monkeypatch):
        preview_lanes = importlib.import_module("scripts.preview_lanes")
        calls: dict[str, object] = {}

        class FakeCapture:
            def __init__(self, src):
                calls["src"] = src
                calls["released"] = False

            def isOpened(self):
                return True

            def set(self, prop, value):
                calls["set"] = (prop, value)

            def read(self):
                return False, None

            def release(self):
                calls["released"] = True

        monkeypatch.setattr(preview_lanes.cv2, "VideoCapture", FakeCapture)
        with pytest.raises(SystemExit, match="no frame could be read"):
            preview_lanes._open_source("0", at=2.5)

        assert calls["src"] == "0"
        assert calls["set"] == (cv2.CAP_PROP_POS_MSEC, 2500.0)
        assert calls["released"] is True

    def test_main_renders_normalized_lanes_and_stopline_on_synthetic_image(
        self, tmp_path, clean_traffic_env, monkeypatch, capsys
    ):
        preview_lanes = importlib.import_module("scripts.preview_lanes")

        image_path = tmp_path / "frame.png"
        blank = np.zeros((200, 400, 3), dtype=np.uint8)
        assert cv2.imwrite(str(image_path), blank)

        config_path = tmp_path / "lanes.json"
        config_path.write_text(
            json.dumps(
                {
                    "lanes": {
                        "north": {"name": "North", "region": [[0.25, 0.0], [0.75, 0.0], [0.75, 0.5], [0.25, 0.5]]},
                        "south": {"name": "South", "region": [[0.25, 0.5], [0.75, 0.5], [0.75, 1.0], [0.25, 1.0]]},
                    },
                    "stopline": {"enabled": True, "y": 0.6, "lane": "south", "y_by_lane": {}},
                }
            ),
            encoding="utf-8",
        )
        out_path = tmp_path / "nested_out" / "preview.png"

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "preview_lanes.py",
                "--config",
                str(config_path),
                "--image",
                str(image_path),
                "--out",
                str(out_path),
            ],
        )

        preview_lanes.main()

        captured = capsys.readouterr()
        summary, _ = json.JSONDecoder().raw_decode(captured.out.lstrip())
        assert summary["frame"] == [400, 200]
        assert summary["output"] == str(out_path)
        assert summary["lanes"]["north"] == [[100, 0], [300, 0], [300, 100], [100, 100]]
        assert summary["lanes"]["south"] == [[100, 100], [300, 100], [300, 200], [100, 200]]
        assert f"wrote {out_path}" in captured.out

        assert out_path.exists()
        rendered = cv2.imread(str(out_path))
        assert rendered is not None
        assert rendered.shape == (200, 400, 3)
        # Drawing polygons, labels, and stopline should modify the blank image
        assert int(rendered.sum()) > 0

    def test_main_supports_pixel_coordinates_and_per_lane_stoplines(
        self, tmp_path, clean_traffic_env, monkeypatch, capsys
    ):
        preview_lanes = importlib.import_module("scripts.preview_lanes")

        image_path = tmp_path / "frame_px.png"
        assert cv2.imwrite(str(image_path), np.zeros((240, 320, 3), dtype=np.uint8))

        config_path = tmp_path / "pixel_lanes.json"
        config_path.write_text(
            json.dumps(
                {
                    "lanes": {
                        "west": {"name": "West", "region": [[10, 20], [150, 20], [150, 200], [10, 200]]},
                    },
                    "stopline": {"enabled": True, "y": 0.5, "y_by_lane": {"west": 120, "east": 0.75}},
                }
            ),
            encoding="utf-8",
        )
        out_path = tmp_path / "preview_px.png"

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "preview_lanes.py",
                "--config",
                str(config_path),
                "--image",
                str(image_path),
                "--out",
                str(out_path),
            ],
        )

        preview_lanes.main()
        summary, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out.lstrip())
        assert summary["lanes"]["west"] == [[10, 20], [150, 20], [150, 200], [10, 200]]
        assert out_path.exists()

    def test_main_with_video_source_and_stopline_disabled(
        self, tmp_path, clean_traffic_env, monkeypatch, capsys
    ):
        preview_lanes = importlib.import_module("scripts.preview_lanes")
        video_path = _write_synthetic_video(tmp_path / "cam.mp4", width=160, height=120, frames=4)

        config_path = tmp_path / "video_cfg.json"
        config_path.write_text(
            json.dumps(
                {
                    "camera_source": str(video_path),
                    "stopline": {"enabled": False},
                }
            ),
            encoding="utf-8",
        )
        out_path = tmp_path / "video_preview.jpg"

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "preview_lanes.py",
                "--config",
                str(config_path),
                "--at",
                "0.1",
                "--out",
                str(out_path),
            ],
        )

        preview_lanes.main()
        summary, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out.lstrip())
        assert summary["frame"] == [160, 120]
        assert out_path.exists() and out_path.stat().st_size > 0

    def test_main_raises_system_exit_for_unreadable_image(self, tmp_path, clean_traffic_env, monkeypatch):
        preview_lanes = importlib.import_module("scripts.preview_lanes")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "preview_lanes.py",
                "--config",
                str(tmp_path / "missing.json"),
                "--image",
                str(tmp_path / "nope.png"),
            ],
        )
        with pytest.raises(SystemExit, match="could not read image"):
            preview_lanes.main()
