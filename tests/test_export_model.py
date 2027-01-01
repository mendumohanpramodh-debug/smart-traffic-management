"""Unit tests for scripts/export_model.py."""

from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import export_model


def test_list_formats_json(capsys):
    exit_code = export_model.main(["--list-formats", "--json"])
    assert exit_code == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload["formats"].keys()) == {"onnx", "openvino", "torchscript"}

    for fmt_name, spec in payload["formats"].items():
        assert spec["name"] == fmt_name
        assert spec["description"]
        assert spec["hardware_guidance"]
        flags = spec["recommended_flags"]
        assert set(flags.keys()) == {"imgsz", "half", "dynamic", "simplify", "opset"}
        assert flags["imgsz"] == 640

    assert payload["formats"]["onnx"]["recommended_flags"]["simplify"] is True
    assert payload["formats"]["onnx"]["recommended_flags"]["opset"] == 17


def test_list_formats_human_readable(capsys):
    exit_code = export_model.main(["--list-formats"])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "onnx" in out
    assert "openvino" in out
    assert "torchscript" in out
    assert "Hardware" in out


def test_dry_run_json_plan_without_weights_or_ultralytics(tmp_path, capsys, monkeypatch):
    # Ensure ultralytics is not imported during dry-run.
    monkeypatch.setitem(sys.modules, "ultralytics", None)

    missing_model = tmp_path / "yolo11n.pt"
    out_dir = tmp_path / "exported"
    exit_code = export_model.main(
        [
            "--model",
            str(missing_model),
            "--format",
            "onnx",
            "--imgsz",
            "1280",
            "--half",
            "--dynamic",
            "--output-dir",
            str(out_dir),
            "--dry-run",
            "--json",
        ]
    )
    assert exit_code == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["model"] == str(missing_model)
    assert plan["model_exists"] is False
    assert plan["format"] == "onnx"
    assert plan["export_kwargs"] == {
        "format": "onnx",
        "imgsz": 1280,
        "half": True,
        "dynamic": True,
        "simplify": True,
        "opset": 17,
    }
    assert plan["expected_artifact"] == str(out_dir / "yolo11n.onnx")
    assert plan["expected_manifest"] == str(out_dir / "yolo11n.onnx.manifest.json")


def test_missing_model_file_error_handling(tmp_path, capsys):
    missing_model = tmp_path / "does_not_exist.pt"

    with pytest.raises(FileNotFoundError, match="Model file not found"):
        export_model.export_model(missing_model, "onnx")

    exit_code = export_model.main(["--model", str(missing_model), "--format", "onnx"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Model file not found" in captured.err
    assert captured.out == ""


def test_mocked_yolo_onnx_export_creates_artifact_and_sha256_manifest(tmp_path, capsys, monkeypatch):
    weights = tmp_path / "yolo11n.pt"
    weights.write_bytes(b"fake-pytorch-weights-payload")
    out_dir = tmp_path / "dist"
    calls: list[dict] = []

    class FakeYOLO:
        def __init__(self, model_arg: str):
            self.model_arg = model_arg

        def export(self, **kwargs):
            calls.append({"model": self.model_arg, "kwargs": kwargs})
            exported = Path(self.model_arg).with_suffix(".onnx")
            exported.write_bytes(b"fake-onnx-binary-graph-v1")
            return str(exported)

    fake_ultralytics = types.ModuleType("ultralytics")
    fake_ultralytics.YOLO = FakeYOLO
    monkeypatch.setitem(sys.modules, "ultralytics", fake_ultralytics)

    exit_code = export_model.main(
        [
            "--model",
            str(weights),
            "--format",
            "onnx",
            "--imgsz",
            "640",
            "--output-dir",
            str(out_dir),
            "--json",
        ]
    )
    assert exit_code == 0

    result = json.loads(capsys.readouterr().out)
    assert result["dry_run"] is False
    assert len(calls) == 1
    assert calls[0]["model"] == str(weights)
    assert calls[0]["kwargs"] == {
        "format": "onnx",
        "imgsz": 640,
        "half": False,
        "dynamic": False,
        "simplify": True,
        "opset": 17,
    }

    artifact_path = Path(result["artifact"]["path"])
    assert artifact_path.parent == out_dir.resolve()
    assert artifact_path.is_file()

    expected_artifact_sha = hashlib.sha256(b"fake-onnx-binary-graph-v1").hexdigest()
    expected_source_sha = hashlib.sha256(b"fake-pytorch-weights-payload").hexdigest()
    assert result["artifact"]["sha256"] == expected_artifact_sha
    assert result["artifact"]["size_bytes"] == len(b"fake-onnx-binary-graph-v1")

    manifest_path = Path(result["manifest_path"])
    assert manifest_path.is_file()
    assert manifest_path == out_dir.resolve() / "yolo11n.onnx.manifest.json"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == export_model.MANIFEST_SCHEMA_VERSION
    assert manifest["format"] == "onnx"
    assert manifest["source_model"]["sha256"] == expected_source_sha
    assert manifest["artifact"]["sha256"] == expected_artifact_sha
    assert manifest["hardware_guidance"] == export_model.EXPORT_FORMATS["onnx"].hardware_guidance


def test_mocked_yolo_openvino_directory_export_hashes_directory(tmp_path, monkeypatch):
    weights = tmp_path / "yolo11m.pt"
    weights.write_bytes(b"fake-yolo11m-weights")

    class FakeYOLO:
        def __init__(self, model_arg: str):
            self.model_arg = model_arg

        def export(self, **kwargs):
            export_dir = Path(self.model_arg).parent / f"{Path(self.model_arg).stem}_openvino_model"
            export_dir.mkdir(parents=True, exist_ok=True)
            (export_dir / "yolo11m.xml").write_text("<net/>", encoding="utf-8")
            (export_dir / "yolo11m.bin").write_bytes(b"\x01\x02\x03\x04")
            return str(export_dir)

    fake_ultralytics = types.ModuleType("ultralytics")
    fake_ultralytics.YOLO = FakeYOLO
    monkeypatch.setitem(sys.modules, "ultralytics", fake_ultralytics)

    result = export_model.export_model(weights, "openvino", imgsz=640, half=True)
    artifact = result["artifact"]
    assert artifact["is_directory"] is True
    assert artifact["size_bytes"] == len(b"<net/>") + 4
    assert set(artifact["files"].keys()) == {"yolo11m.xml", "yolo11m.bin"}
    assert artifact["files"]["yolo11m.xml"] == hashlib.sha256(b"<net/>").hexdigest()
    assert artifact["files"]["yolo11m.bin"] == hashlib.sha256(b"\x01\x02\x03\x04").hexdigest()
    assert Path(result["manifest_path"]).is_file()


@pytest.mark.parametrize("bad_format", ["tensorrt", "coreml", "", "ONNX_INVALID"])
def test_invalid_format_rejected(bad_format):
    with pytest.raises(ValueError, match="Unsupported export format"):
        export_model.validate_format(bad_format)


def test_cli_invalid_format_exits_with_error():
    with pytest.raises(SystemExit) as exc_info:
        export_model.main(["--model", "models/yolo11n.pt", "--format", "tensorrt", "--dry-run"])
    assert exc_info.value.code == 2


@pytest.mark.parametrize("bad_imgsz", [0, -32, -640, 100, 641])
def test_invalid_imgsz_rejected(bad_imgsz):
    with pytest.raises(ValueError, match="Invalid imgsz"):
        export_model.validate_imgsz(bad_imgsz)


@pytest.mark.parametrize("bad_imgsz", [True, "640", 640.0])
def test_invalid_imgsz_type_rejected(bad_imgsz):
    with pytest.raises(TypeError, match="Invalid imgsz"):
        export_model.validate_imgsz(bad_imgsz)


@pytest.mark.parametrize("bad_imgsz", ["0", "-64", "100"])
def test_cli_invalid_imgsz_returns_nonzero(bad_imgsz, capsys):
    exit_code = export_model.main(
        ["--model", "models/yolo11n.pt", "--format", "torchscript", "--imgsz", bad_imgsz, "--dry-run"]
    )
    assert exit_code == 1
    assert "Invalid imgsz" in capsys.readouterr().err


def test_cli_requires_model_and_format_without_list_formats():
    with pytest.raises(SystemExit) as exc_missing_model:
        export_model.main(["--format", "onnx", "--dry-run"])
    assert exc_missing_model.value.code == 2

    with pytest.raises(SystemExit) as exc_missing_format:
        export_model.main(["--model", "models/yolo11n.pt", "--dry-run"])
    assert exc_missing_format.value.code == 2
