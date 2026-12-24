"""Shared pytest fixtures.

Tests are split into fast unit tests (no model inference) and a small number of
integration tests that skip automatically when the model weights are absent.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_config  # noqa: E402

SAMPLE_VIDEO = ROOT / "tests" / "sample_videos" / "demo.mp4"
MODEL = ROOT / "models" / "yolo11n.pt"


def base_config(tmp_path: Path) -> dict:
    config = load_config(ROOT / "config" / "system_config.json")
    config["database"]["path"] = str(tmp_path / "test.db")
    config["logging"]["dir"] = str(tmp_path / "logs")
    config["uploads"]["dir"] = str(tmp_path / "uploads")
    config["uploads"]["output_dir"] = str(tmp_path / "output")
    config["security"]["secret_key"] = "test-secret-key"
    config["security"]["api_key"] = "test-api-key"
    config["camera_source"] = str(SAMPLE_VIDEO)
    config["models"]["detector"] = str(MODEL)
    config["models"]["fallback"] = ""
    config["models"]["allow_download"] = False
    config["models"]["device"] = "cpu"
    config["processing"]["max_fps"] = 5.0
    return config


@pytest.fixture
def config_dict(tmp_path):
    return base_config(tmp_path)


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(base_config(tmp_path)), encoding="utf-8")
    return path


@pytest.fixture
def system(config_dict):
    from main import SmartTrafficManagementSystem

    return SmartTrafficManagementSystem(config=config_dict, setup_logs=False)


@pytest.fixture
def app(config_file, monkeypatch):
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")
    monkeypatch.delenv("TRAFFIC_DISABLE_WORKER", raising=False)
    from dashboard.app import create_app

    application = create_app(config_path=str(config_file), start_worker=False)
    application.config.update(TESTING=True)
    yield application
    application.extensions["traffic"]["worker"].stop()


@pytest.fixture
def client(app):
    return app.test_client()


def _csrf_from_login(client) -> str:
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "login form is missing a CSRF token"
    return match.group(1)


def login(client, username: str = "admin", password: str = "ChangeMe!123"):
    response = client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": _csrf_from_login(client),
        },
    )
    assert response.status_code == 302, response.get_data(as_text=True)
    return client


def page_csrf(client) -> str:
    html = client.get("/").get_data(as_text=True)
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "page is missing a CSRF meta tag"
    return match.group(1)


@pytest.fixture
def admin_client(client):
    return login(client)


@pytest.fixture
def tiny_video(tmp_path):
    """A short, valid MP4 used to exercise upload → job → output end to end."""
    path = tmp_path / "tiny.mp4"
    width, height = 320, 240
    writer = cv2.VideoWriter(
        str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (width, height)
    )
    assert writer.isOpened(), "video writer unavailable"
    for index in range(8):
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        cv2.rectangle(
            frame, (10 + index * 12, 80), (70 + index * 12, 160), (230, 230, 230), -1
        )
        writer.write(frame)
    writer.release()
    return path


def pytest_configure(config):
    config.addinivalue_line("markers", "ml: requires model weights and sample video")
