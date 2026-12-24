"""Self-contained pytest suite for scripts/quantize_model.py.

Runs cleanly with ``pytest --noconftest tests/test_quantize_model.py -v``
without requiring cv2, PyYAML, onnxruntime, ultralytics, or YOLO weights.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import quantize_model as qm  # noqa: E402

SCRIPT_PATH = ROOT / "scripts" / "quantize_model.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_help_exits_zero() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0
    for flag in (
        "--model",
        "--target",
        "--precision",
        "--imgsz",
        "--calibration-dir",
        "--output-dir",
        "--dry-run",
        "--list-targets",
        "--json",
    ):
        assert flag in proc.stdout


def test_list_targets_json() -> None:
    proc = _run_cli("--list-targets", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert set(payload.keys()) == {"cpu", "rpi", "jetson", "tensorrt"}

    for target_name, meta in payload.items():
        assert meta["recommended_precision"] in qm.SUPPORTED_PRECISIONS, target_name
        assert meta["output_format"] in {"onnx", "engine"}, target_name
        assert isinstance(meta["default_imgsz"], int)
        assert meta["default_imgsz"] > 0 and meta["default_imgsz"] % 32 == 0
        assert isinstance(meta["runtime_dependencies"], list)
        assert len(meta["runtime_dependencies"]) >= 1


def test_list_targets_text() -> None:
    proc = _run_cli("--list-targets")
    assert proc.returncode == 0, proc.stderr
    for target_name in ("cpu", "rpi", "jetson", "tensorrt"):
        assert target_name in proc.stdout


@pytest.mark.parametrize("target", ["cpu", "rpi", "jetson", "tensorrt"])
@pytest.mark.parametrize("precision", [None, "fp16", "int8", "dynamic_int8"])
def test_dry_run_json_all_targets_and_precisions(
    target: str, precision: str | None, tmp_path: Path
) -> None:
    model_path = tmp_path / "yolo11n.pt"
    out_dir = tmp_path / "out"
    cmd = [
        "--model",
        str(model_path),
        "--target",
        target,
        "--output-dir",
        str(out_dir),
        "--dry-run",
        "--json",
    ]
    if precision is not None:
        cmd.extend(["--precision", precision])

    proc = _run_cli(*cmd)
    assert proc.returncode == 0, proc.stderr

    plan = json.loads(proc.stdout)
    expected_precision = (
        qm.QUANTIZATION_TARGETS[target]["recommended_precision"]
        if precision is None
        else precision
    )
    expected_format = qm.QUANTIZATION_TARGETS[target]["output_format"]

    assert plan["target"] == target
    assert plan["precision"] == expected_precision
    assert plan["output_format"] == expected_format
    assert plan["imgsz"] == 640
    assert plan["model_exists"] is False
    assert plan["model_sha256"] is None
    assert plan["output_path"].endswith(f".{expected_format}")
    assert plan["runtime_dependencies"] == qm.QUANTIZATION_TARGETS[target]["runtime_dependencies"]
    assert isinstance(plan["steps"], list) and len(plan["steps"]) >= 3


def test_dry_run_text_output(tmp_path: Path) -> None:
    proc = _run_cli(
        "--model",
        str(tmp_path / "yolo11m.pt"),
        "--target",
        "jetson",
        "--imgsz",
        "320",
        "--dry-run",
    )
    assert proc.returncode == 0, proc.stderr
    assert "Quantization plan (dry-run):" in proc.stdout
    assert "jetson" in proc.stdout
    assert "320" in proc.stdout


def test_build_plan_computes_sha256_and_calibration_count(tmp_path: Path) -> None:
    model_file = tmp_path / "dummy.pt"
    model_bytes = b"fake-yolo-weights-for-sha256-test"
    model_file.write_bytes(model_bytes)

    calib_dir = tmp_path / "calib"
    calib_dir.mkdir()
    (calib_dir / "frame_001.jpg").write_bytes(b"jpg1")
    (calib_dir / "frame_002.png").write_bytes(b"png2")
    (calib_dir / "notes.txt").write_text("ignored", encoding="utf-8")

    plan = qm.build_quantization_plan(
        model_file,
        target="tensorrt",
        precision="int8",
        imgsz=640,
        calibration_dir=calib_dir,
        output_dir=tmp_path / "artifacts",
    )
    assert plan["model_exists"] is True
    assert plan["model_sha256"] == hashlib.sha256(model_bytes).hexdigest()
    assert plan["calibration_images"] == 2
    assert plan["warnings"] == []
    # Must be JSON-serializable cleanly
    roundtrip = json.loads(json.dumps(plan))
    assert roundtrip == plan


@pytest.mark.parametrize("bad_imgsz", [0, -32, 1, 31, 100, 641, True, False, "640"])
def test_build_plan_invalid_imgsz(bad_imgsz: object) -> None:
    with pytest.raises(ValueError, match="multiple of 32"):
        qm.build_quantization_plan("models/yolo11m.pt", imgsz=bad_imgsz)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_target", ["", "tpu", "cuda", "CPU"])
def test_build_plan_invalid_target(bad_target: str) -> None:
    with pytest.raises(ValueError, match="Unsupported target"):
        qm.build_quantization_plan("models/yolo11m.pt", target=bad_target)


@pytest.mark.parametrize("bad_precision", ["", "fp32", "int4", "FP16"])
def test_build_plan_invalid_precision(bad_precision: str) -> None:
    with pytest.raises(ValueError, match="Unsupported precision"):
        qm.build_quantization_plan("models/yolo11m.pt", precision=bad_precision)


def test_build_plan_empty_model_path() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        qm.build_quantization_plan("   ")


def test_cli_invalid_imgsz_exits_nonzero() -> None:
    proc = _run_cli("--model", "models/yolo11m.pt", "--imgsz", "300", "--dry-run")
    assert proc.returncode != 0
    assert "multiple of 32" in proc.stderr


def test_cli_invalid_target_exits_nonzero() -> None:
    proc = _run_cli("--model", "models/yolo11m.pt", "--target", "tpu", "--dry-run")
    assert proc.returncode != 0
    assert "invalid choice" in proc.stderr


def test_cli_invalid_precision_exits_nonzero() -> None:
    proc = _run_cli("--model", "models/yolo11m.pt", "--precision", "fp32", "--dry-run")
    assert proc.returncode != 0
    assert "invalid choice" in proc.stderr


def test_cli_missing_model_flag_exits_nonzero() -> None:
    proc = _run_cli("--dry-run")
    assert proc.returncode != 0
    assert "--model is required" in proc.stderr


def test_non_dry_run_missing_model_error_handling(tmp_path: Path) -> None:
    missing_model = tmp_path / "does_not_exist.pt"
    proc = _run_cli("--model", str(missing_model), "--target", "cpu")
    assert proc.returncode != 0
    assert "Model file not found" in proc.stderr
    assert "Traceback" not in proc.stderr

    proc_json = _run_cli("--model", str(missing_model), "--target", "cpu", "--json")
    assert proc_json.returncode != 0
    err_payload = json.loads(proc_json.stderr)
    assert err_payload["ok"] is False
    assert "Model file not found" in err_payload["error"]
    assert "Traceback" not in proc_json.stderr


def test_non_dry_run_missing_runtime_exporter_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    model_file = tmp_path / "yolo11m.pt"
    model_file.write_bytes(b"placeholder-weights")

    monkeypatch.setattr(
        qm,
        "check_runtime_dependencies",
        lambda deps: {dep: False for dep in deps},
    )

    rc = qm.main(["--model", str(model_file), "--target", "tensorrt", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.err
    err_payload = json.loads(captured.err)
    assert err_payload["ok"] is False
    assert "Missing runtime exporter dependencies" in err_payload["error"]
    assert "ultralytics" in err_payload["error"]
    assert "tensorrt" in err_payload["error"]
