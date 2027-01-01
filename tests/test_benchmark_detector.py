from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.benchmark_detector import compute_latency_stats, run_benchmark

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "benchmark_detector.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_synthetic_json_output():
    proc = _run_cli("--synthetic", "--frames", "15", "--warmup", "2", "--json")
    assert proc.returncode == 0, f"stderr: {proc.stderr}"

    payload = json.loads(proc.stdout)
    assert payload["mode"] == "synthetic"
    assert payload["model"] is None
    assert payload["frames"] == 15
    assert payload["warmup"] == 2
    assert payload["width"] == 640
    assert payload["height"] == 360
    assert payload["fps"] > 0
    assert payload["total_ms"] > 0

    latency = payload["latency_ms"]
    for key in ("mean_ms", "p50_ms", "p95_ms", "p99_ms", "min_ms", "max_ms"):
        assert key in latency
        assert isinstance(latency[key], (int, float))
        assert latency[key] >= 0

    assert (
        latency["min_ms"]
        <= latency["p50_ms"]
        <= latency["p95_ms"]
        <= latency["p99_ms"]
        <= latency["max_ms"]
    )
    assert latency["min_ms"] <= latency["mean_ms"] <= latency["max_ms"]

    hardware = payload["hardware"]
    assert isinstance(hardware["cpu_count"], int) and hardware["cpu_count"] >= 1
    assert isinstance(hardware["python_version"], str) and hardware["python_version"]


def test_cli_synthetic_human_readable_output():
    proc = _run_cli("--synthetic", "--frames", "5", "--warmup", "1", "--width", "320", "--height", "240")
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    assert "synthetic" in proc.stdout
    assert "320x240" in proc.stdout
    assert "FPS" in proc.stdout
    assert "Python" in proc.stdout


def test_cli_missing_model_path_errors(tmp_path):
    missing = tmp_path / "does_not_exist.pt"
    proc = _run_cli("--model", str(missing), "--frames", "5", "--warmup", "0", "--json")
    assert proc.returncode != 0
    assert "not found" in proc.stderr.lower()


def test_cli_invalid_frames_zero_errors():
    proc = _run_cli("--synthetic", "--frames", "0", "--json")
    assert proc.returncode != 0
    assert "--frames" in proc.stderr


def test_cli_invalid_negative_warmup_and_dimensions():
    proc_warmup = _run_cli("--synthetic", "--frames", "5", "--warmup", "-1")
    assert proc_warmup.returncode != 0
    assert "--warmup" in proc_warmup.stderr

    proc_width = _run_cli("--synthetic", "--frames", "5", "--width", "0")
    assert proc_width.returncode != 0
    assert "--width" in proc_width.stderr

    proc_height = _run_cli("--synthetic", "--frames", "5", "--height", "0")
    assert proc_height.returncode != 0
    assert "--height" in proc_height.stderr


def test_cli_synthetic_and_model_mutually_exclusive(tmp_path):
    dummy = tmp_path / "model.pt"
    dummy.write_bytes(b"")
    proc = _run_cli("--synthetic", "--model", str(dummy))
    assert proc.returncode != 0
    assert "not allowed with" in proc.stderr


def test_compute_latency_stats_ordering():
    stats = compute_latency_stats([1.0, 2.0, 3.0, 4.0, 10.0])
    assert stats["min_ms"] == 1.0
    assert stats["max_ms"] == 10.0
    assert stats["mean_ms"] == 4.0
    assert stats["min_ms"] <= stats["p50_ms"] <= stats["p95_ms"] <= stats["p99_ms"] <= stats["max_ms"]

    with pytest.raises(ValueError):
        compute_latency_stats([])


def test_run_benchmark_validates_arguments():
    with pytest.raises(ValueError, match="frames"):
        run_benchmark(frames=0)
    with pytest.raises(ValueError, match="width"):
        run_benchmark(frames=5, width=0)
    with pytest.raises(ValueError, match="warmup"):
        run_benchmark(frames=5, warmup=-1)
