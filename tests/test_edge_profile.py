"""Pure-Python validation tests for low-memory edge profile and env template."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EDGE_PROFILE_PATH = REPO_ROOT / "config" / "edge_profile.json"
EDGE_ENV_PATH = REPO_ROOT / "deploy" / "edge" / "edge.env.example"

ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

REQUIRED_ENV_KEYS = {
    "TRAFFIC_ENV": "edge",
    "TRAFFIC_WORKERS": "1",
    "TRAFFIC_THREADS": "2",
    "TRAFFIC_MAX_UPLOAD_MB": "50",
    "TRAFFIC_FRAME_SKIP": "2",
    "TRAFFIC_TARGET_FPS": "10",
    "TRAFFIC_SQLITE_CACHE_KB": "8192",
    "TRAFFIC_RETENTION_DAYS": "7",
    "TRAFFIC_SECRET_KEY": "REPLACE_WITH_RANDOM_32_BYTE_SECRET",
    "TRAFFIC_ADMIN_PASSWORD": "REPLACE_WITH_STRONG_PASSWORD",
}

SECRET_ENV_KEYS = ("TRAFFIC_SECRET_KEY", "TRAFFIC_ADMIN_PASSWORD")


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_env_file(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert "=" in stripped, f"Line {line_no} is missing '=': {raw_line!r}"
        key, value = stripped.split("=", 1)
        assert ENV_KEY_RE.match(key), f"Line {line_no} has invalid env key: {key!r}"
        assert key not in entries, f"Line {line_no} defines duplicate env key: {key!r}"
        assert value != "", f"Line {line_no} has empty value for key: {key!r}"
        entries[key] = value
    return entries


@pytest.fixture(scope="module")
def edge_profile() -> dict:
    assert EDGE_PROFILE_PATH.is_file(), f"Missing edge profile: {EDGE_PROFILE_PATH}"
    raw = EDGE_PROFILE_PATH.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


@pytest.fixture(scope="module")
def edge_env() -> dict[str, str]:
    assert EDGE_ENV_PATH.is_file(), f"Missing edge env template: {EDGE_ENV_PATH}"
    return _parse_env_file(EDGE_ENV_PATH)


def test_edge_profile_parses_cleanly_and_has_expected_sections(edge_profile: dict) -> None:
    assert edge_profile["profile_name"] == "edge-low-memory"
    for section in ("inference", "storage", "watchdog"):
        assert section in edge_profile, f"Missing section {section!r}"
        assert isinstance(edge_profile[section], dict)


def test_edge_profile_inference_bounds(edge_profile: dict) -> None:
    inference = edge_profile["inference"]

    assert _is_strict_int(inference["imgsz"])
    assert 0 < inference["imgsz"] <= 640
    assert inference["imgsz"] == 416

    assert inference["device"] == "cpu"
    assert inference["half"] is False

    assert _is_strict_int(inference["max_det"])
    assert 0 < inference["max_det"] <= 100
    assert inference["max_det"] == 50

    assert _is_strict_int(inference["frame_skip"])
    assert inference["frame_skip"] >= 1
    assert inference["frame_skip"] == 2

    assert _is_strict_int(inference["target_fps"])
    assert 0 < inference["target_fps"] <= 30
    assert inference["target_fps"] == 10


def test_edge_profile_storage_settings(edge_profile: dict) -> None:
    storage = edge_profile["storage"]

    assert storage["sqlite_journal_mode"] == "WAL"

    assert _is_strict_int(storage["retention_days"])
    assert 1 <= storage["retention_days"] <= 30
    assert storage["retention_days"] == 7

    assert _is_strict_int(storage["max_snapshot_mb"])
    assert 0 < storage["max_snapshot_mb"] <= 512
    assert storage["max_snapshot_mb"] == 256


def test_edge_profile_watchdog_bounds(edge_profile: dict) -> None:
    watchdog = edge_profile["watchdog"]

    assert _is_strict_int(watchdog["max_rss_mb"])
    assert 0 < watchdog["max_rss_mb"] <= 1024
    assert watchdog["max_rss_mb"] == 512

    assert _is_strict_int(watchdog["max_open_fds"])
    assert 64 <= watchdog["max_open_fds"] <= 1024
    assert watchdog["max_open_fds"] == 256

    assert _is_strict_number(watchdog["thermal_throttle_c"])
    assert 50.0 <= float(watchdog["thermal_throttle_c"]) <= 90.0
    assert float(watchdog["thermal_throttle_c"]) == pytest.approx(75.0)


def test_edge_env_required_keys_and_values(edge_env: dict[str, str]) -> None:
    for key, expected_value in REQUIRED_ENV_KEYS.items():
        assert key in edge_env, f"Missing required key {key!r} in {EDGE_ENV_PATH}"
        assert edge_env[key] == expected_value


def test_edge_env_secrets_are_placeholders_only(edge_env: dict[str, str]) -> None:
    for key in SECRET_ENV_KEYS:
        value = edge_env[key]
        assert value.startswith("REPLACE_WITH_"), (
            f"Secret key {key!r} must use a REPLACE_WITH_* placeholder, got {value!r}"
        )
        assert not re.fullmatch(r"[0-9a-fA-F]{32,}", value), (
            f"Secret key {key!r} looks like a real hex secret"
        )


def test_edge_env_and_profile_consistency(
    edge_profile: dict, edge_env: dict[str, str]
) -> None:
    assert int(edge_env["TRAFFIC_FRAME_SKIP"]) == edge_profile["inference"]["frame_skip"]
    assert int(edge_env["TRAFFIC_TARGET_FPS"]) == edge_profile["inference"]["target_fps"]
    assert int(edge_env["TRAFFIC_RETENTION_DAYS"]) == edge_profile["storage"]["retention_days"]
    assert int(edge_env["TRAFFIC_WORKERS"]) == 1
    assert int(edge_env["TRAFFIC_THREADS"]) <= 4
    assert int(edge_env["TRAFFIC_MAX_UPLOAD_MB"]) <= 100
    assert int(edge_env["TRAFFIC_SQLITE_CACHE_KB"]) <= 16384
