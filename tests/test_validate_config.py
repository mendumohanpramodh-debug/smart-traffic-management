from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.validate_config import (
    REQUIRED_SECTIONS,
    main,
    validate_config_dict,
    validate_config_file,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "system_config.json"
CLI_SCRIPT = PROJECT_ROOT / "scripts" / "validate_config.py"


def _load_valid_config() -> dict:
    return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def _write_config(tmp_path: Path, data: dict, name: str = "system_config.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Valid configuration & CLI exit codes
# ---------------------------------------------------------------------------


def test_default_system_config_is_valid_normal_and_strict():
    result = validate_config_file(DEFAULT_CONFIG_PATH)
    assert result.errors == []
    assert result.warnings == []
    assert result.is_valid(strict=False)
    assert result.is_valid(strict=True)


def test_cli_exits_zero_on_default_config():
    proc = subprocess.run(
        [sys.executable, str(CLI_SCRIPT), "--config", str(DEFAULT_CONFIG_PATH), "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK:" in proc.stdout


def test_cli_default_path_without_args():
    assert main([]) == 0
    assert main(["--strict"]) == 0


# ---------------------------------------------------------------------------
# Missing file, malformed JSON, and required sections
# ---------------------------------------------------------------------------


def test_missing_config_file_exits_one(tmp_path, capsys):
    missing = tmp_path / "does_not_exist.json"
    code = main(["--config", str(missing)])
    captured = capsys.readouterr()
    assert code == 1
    assert "ERROR [file]" in captured.err
    assert "not found" in captured.err


def test_malformed_json_exits_one_with_line_info(tmp_path, capsys):
    bad_file = tmp_path / "broken.json"
    bad_file.write_text('{\n  "camera_source": "data/demo.mp4",\n  bad\n}', encoding="utf-8")
    code = main(["--config", str(bad_file)])
    captured = capsys.readouterr()
    assert code == 1
    assert "ERROR [json]" in captured.err
    assert "line 3" in captured.err


def test_non_object_json_root_rejected(tmp_path):
    bad_file = tmp_path / "list.json"
    bad_file.write_text("[1, 2, 3]", encoding="utf-8")
    result = validate_config_file(bad_file)
    assert not result.is_valid()
    assert any(issue.field == "$" for issue in result.errors)


@pytest.mark.parametrize("missing_section", REQUIRED_SECTIONS)
def test_missing_required_section_rejected(missing_section):
    cfg = _load_valid_config()
    cfg.pop(missing_section)
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == missing_section for issue in result.errors)


# ---------------------------------------------------------------------------
# Lane polygon geometry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_region",
    [
        [],
        [[0.1, 0.1], [0.5, 0.5]],  # fewer than 3 vertices
        "not-a-list",
    ],
)
def test_polygon_fewer_than_three_vertices_rejected(bad_region):
    cfg = _load_valid_config()
    cfg["lanes"]["north"]["region"] = bad_region
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == "lanes.north.region" for issue in result.errors)


@pytest.mark.parametrize(
    "bad_vertex",
    [
        [0.1],  # wrong length
        [0.1, 0.2, 0.3],  # wrong length
        ["0.1", 0.2],  # non-numeric
        [True, 0.2],  # bool is not a coordinate
        [float("nan"), 0.2],  # non-finite NaN
        [0.1, float("inf")],  # non-finite Inf
        [0.1, float("-inf")],  # non-finite -Inf
        [-0.1, 0.2],  # negative coordinate
        [0.1, -5.0],  # negative coordinate
    ],
)
def test_polygon_invalid_vertex_coordinates_rejected(bad_vertex):
    cfg = _load_valid_config()
    cfg["lanes"]["east"]["region"] = [bad_vertex, [0.5, 0.2], [0.5, 0.6]]
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field.startswith("lanes.east.region") for issue in result.errors)


@pytest.mark.parametrize(
    "degenerate_region",
    [
        # Collinear points along a horizontal line
        [[0.1, 0.5], [0.5, 0.5], [0.9, 0.5]],
        # Collinear points along a diagonal
        [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]],
        # Duplicate points forming zero area
        [[0.2, 0.2], [0.2, 0.2], [0.2, 0.2]],
        # Back-and-forth line segment
        [[0.1, 0.1], [0.4, 0.4], [0.1, 0.1]],
    ],
)
def test_polygon_degenerate_zero_area_rejected(degenerate_region):
    cfg = _load_valid_config()
    cfg["lanes"]["south"]["region"] = degenerate_region
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(
        issue.field == "lanes.south.region" and "degenerate" in issue.message.lower()
        for issue in result.errors
    )


def test_pixel_polygon_within_resolution_is_valid():
    cfg = _load_valid_config()
    cfg["lanes"]["north"]["region"] = [[100, 100], [500, 100], [500, 400], [100, 400]]
    result = validate_config_dict(cfg)
    assert result.is_valid(strict=True)


def test_pixel_polygon_exceeding_resolution_warns():
    cfg = _load_valid_config()
    cfg["lanes"]["north"]["region"] = [[100, 100], [1500, 100], [1500, 400], [100, 400]]
    result = validate_config_dict(cfg)
    assert result.is_valid(strict=False)
    assert not result.is_valid(strict=True)
    assert any(issue.field == "lanes.north.region" for issue in result.warnings)


def test_footpath_region_polygon_validated():
    cfg = _load_valid_config()
    cfg["footpath_regions"] = {"sidewalk": [[0.0, 0.0], [0.5, 0.0], [1.0, 0.0]]}
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == "footpath_regions.sidewalk" for issue in result.errors)


# ---------------------------------------------------------------------------
# Signal timing invariants
# ---------------------------------------------------------------------------


def test_signal_min_green_greater_than_max_green_rejected():
    cfg = _load_valid_config()
    cfg["signal"]["min_green"] = 60
    cfg["signal"]["max_green"] = 20
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == "signal.min_green" for issue in result.errors)


@pytest.mark.parametrize(
    ("overrides", "expected_field"),
    [
        ({"min_green": 0}, "signal.min_green"),
        ({"min_green": -5}, "signal.min_green"),
        ({"max_green": 0}, "signal.max_green"),
        ({"max_green": -1}, "signal.max_green"),
        ({"yellow": 0}, "signal.yellow"),
        ({"yellow": -2}, "signal.yellow"),
        ({"all_red": 0}, "signal.all_red"),
        ({"all_red": -1}, "signal.all_red"),
        ({"yellow": True}, "signal.yellow"),
        ({"all_red": "1"}, "signal.all_red"),
    ],
)
def test_signal_non_positive_or_invalid_timings_rejected(overrides, expected_field):
    cfg = _load_valid_config()
    cfg["signal"].update(overrides)
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == expected_field for issue in result.errors)


def test_signal_yellow_time_and_all_red_time_aliases_validated():
    cfg = _load_valid_config()
    cfg["signal"] = {"min_green": 10, "max_green": 40, "yellow_time": 3, "all_red_time": 2}
    assert validate_config_dict(cfg).is_valid()

    bad = copy.deepcopy(cfg)
    bad["signal"]["yellow_time"] = 0
    bad["signal"]["all_red_time"] = -1
    result = validate_config_dict(bad)
    assert not result.is_valid()
    fields = {issue.field for issue in result.errors}
    assert "signal.yellow_time" in fields
    assert "signal.all_red_time" in fields


# ---------------------------------------------------------------------------
# Confidence & IoU thresholds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [0, 0.0, -0.2, 1.01, 2, float("nan"), float("inf"), True, "0.5"])
@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("models", "confidence"),
        ("models", "iou"),
        ("violations", "min_confidence"),
    ],
)
def test_invalid_thresholds_rejected(section, key, bad_value):
    cfg = _load_valid_config()
    cfg[section][key] = bad_value
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == f"{section}.{key}" for issue in result.errors)


def test_threshold_upper_bound_one_is_valid():
    cfg = _load_valid_config()
    cfg["models"]["confidence"] = 1.0
    cfg["models"]["iou"] = 1.0
    cfg["violations"]["min_confidence"] = 1.0
    assert validate_config_dict(cfg).is_valid(strict=True)


# ---------------------------------------------------------------------------
# Camera source format
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "valid_source",
    [
        0,
        1,
        "0",
        "2",
        "data/demo.mp4",
        "rtsp://127.0.0.1:554/live",
        "rtsp://camuser:secret@192.168.1.50:554/stream1",
        "https://cam.example.com/feed.mjpg",
    ],
)
def test_valid_camera_sources_accepted(valid_source):
    cfg = _load_valid_config()
    cfg["camera_source"] = valid_source
    result = validate_config_dict(cfg)
    assert result.is_valid(strict=True), result.errors + result.warnings


@pytest.mark.parametrize(
    "invalid_source",
    [
        "",
        "   ",
        -1,
        "-1",
        True,
        1.5,
        None,
        "rtsp://",
        "ftp://example.com/video.mp4",
        "data/demo\x00.mp4",
    ],
)
def test_invalid_camera_sources_rejected(invalid_source):
    cfg = _load_valid_config()
    cfg["camera_source"] = invalid_source
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    assert any(issue.field == "camera_source" for issue in result.errors)


def test_camera_source_error_redacts_credentials():
    cfg = _load_valid_config()
    cfg["camera_source"] = "ftp://camuser:super-secret-pass@10.0.0.5/stream"
    result = validate_config_dict(cfg)
    assert not result.is_valid()
    combined = "\n".join(issue.format() for issue in result.errors)
    assert "super-secret-pass" not in combined
    assert "camuser:***" in combined


# ---------------------------------------------------------------------------
# Strict mode & warnings
# ---------------------------------------------------------------------------


def test_strict_mode_fails_on_warnings(tmp_path, capsys):
    cfg = _load_valid_config()
    cfg["models"]["allow_download"] = True
    cfg["unexpected_key"] = 123
    path = _write_config(tmp_path, cfg)

    assert main(["--config", str(path)]) == 0
    out_normal = capsys.readouterr()
    assert "WARNING [models.allow_download]" in out_normal.err
    assert "WARNING [unexpected_key]" in out_normal.err
    assert "OK:" in out_normal.out

    assert main(["--config", str(path), "--strict"]) == 1
    out_strict = capsys.readouterr()
    assert "FAILED:" in out_strict.err
    assert "strict mode" in out_strict.err


def test_cli_exits_one_on_invalid_config_subprocess(tmp_path):
    cfg = _load_valid_config()
    cfg["signal"]["min_green"] = 50
    cfg["signal"]["max_green"] = 10
    cfg["models"]["confidence"] = 1.5
    path = _write_config(tmp_path, cfg, "invalid.json")

    proc = subprocess.run(
        [sys.executable, str(CLI_SCRIPT), "--config", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "ERROR [signal.min_green]" in proc.stderr
    assert "ERROR [models.confidence]" in proc.stderr
