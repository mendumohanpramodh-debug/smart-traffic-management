"""Stdlib-first ONNX / INT8 / FP16 / TensorRT model quantization & calibration CLI.

Plan and execute edge-deployment quantization for YOLO detector weights across
CPU, Raspberry Pi, NVIDIA Jetson, and discrete TensorRT targets.

Examples:
    python scripts/quantize_model.py --list-targets --json
    python scripts/quantize_model.py --model models/yolo11m.pt --target cpu --dry-run --json
    python scripts/quantize_model.py --model models/yolo11n.pt --target rpi --imgsz 416 --dry-run
    python scripts/quantize_model.py --model models/yolo11m.pt --target tensorrt --precision int8 --calibration-dir data/calib
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Sequence

SUPPORTED_PRECISIONS: tuple[str, ...] = ("fp16", "int8", "dynamic_int8")

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
)

QUANTIZATION_TARGETS: dict[str, dict[str, Any]] = {
    "cpu": {
        "description": "x86_64 / ARM64 server or workstation CPU via ONNX Runtime",
        "recommended_precision": "dynamic_int8",
        "output_format": "onnx",
        "default_imgsz": 640,
        "runtime_dependencies": ["ultralytics", "onnx", "onnxruntime"],
        "notes": (
            "Dynamic INT8 weight quantization provides a strong CPU speedup "
            "without requiring a calibration dataset."
        ),
    },
    "rpi": {
        "description": "Raspberry Pi / low-power ARM edge host via ONNX Runtime",
        "recommended_precision": "dynamic_int8",
        "output_format": "onnx",
        "default_imgsz": 416,
        "runtime_dependencies": ["ultralytics", "onnx", "onnxruntime"],
        "notes": (
            "Lower input resolution (416) with dynamic INT8 balances detection "
            "accuracy and memory bandwidth on ARM single-board computers."
        ),
    },
    "jetson": {
        "description": "NVIDIA Jetson (Orin / Xavier / Nano) via TensorRT engine",
        "recommended_precision": "fp16",
        "output_format": "engine",
        "default_imgsz": 640,
        "runtime_dependencies": ["ultralytics", "tensorrt"],
        "notes": (
            "FP16 TensorRT engines deliver high throughput on Jetson GPUs "
            "without INT8 calibration overhead."
        ),
    },
    "tensorrt": {
        "description": "Discrete NVIDIA GPU via TensorRT engine",
        "recommended_precision": "int8",
        "output_format": "engine",
        "default_imgsz": 640,
        "runtime_dependencies": ["ultralytics", "tensorrt"],
        "notes": (
            "Static INT8 TensorRT engines maximize throughput on Tensor Core GPUs; "
            "provide --calibration-dir with representative intersection frames."
        ),
    },
}


class QuantizationError(RuntimeError):
    """Actionable error raised when quantization preflight or export fails."""


@dataclasses.dataclass(frozen=True)
class QuantizationPlan:
    """Structured, JSON-serializable model quantization plan."""

    model_path: str
    model_exists: bool
    model_sha256: str | None
    target: str
    precision: str
    output_format: str
    imgsz: int
    calibration_dir: str | None
    calibration_images: int
    output_dir: str
    output_path: str
    runtime_dependencies: list[str]
    steps: list[str]
    warnings: list[str]
    exporter_args: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _count_calibration_images(calibration_dir: Path) -> int:
    if not calibration_dir.is_dir():
        return 0
    return sum(
        1
        for entry in calibration_dir.rglob("*")
        if entry.is_file() and entry.suffix.lower() in IMAGE_EXTENSIONS
    )


def _validate_imgsz(imgsz: Any) -> int:
    if isinstance(imgsz, bool) or not isinstance(imgsz, int):
        raise ValueError(f"imgsz must be an integer positive multiple of 32, got {imgsz!r}")
    if imgsz <= 0 or imgsz % 32 != 0:
        raise ValueError(f"imgsz must be a positive multiple of 32, got {imgsz}")
    return imgsz


def check_runtime_dependencies(dependencies: Sequence[str]) -> dict[str, bool]:
    """Lazily check whether required exporter packages are importable."""
    return {dep: importlib.util.find_spec(dep) is not None for dep in dependencies}


def build_quantization_plan(
    model_path: str | Path,
    *,
    target: str = "cpu",
    precision: str | None = None,
    imgsz: int = 640,
    calibration_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate arguments and build a JSON-serializable quantization plan.

    This function performs pure planning and never requires YOLO weights or
    third-party ML runtimes (``ultralytics``, ``onnxruntime``, ``tensorrt``) to
    be installed.
    """
    if not isinstance(model_path, (str, Path)) or not str(model_path).strip():
        raise ValueError("model_path must be a non-empty path")

    if target not in QUANTIZATION_TARGETS:
        allowed = ", ".join(QUANTIZATION_TARGETS)
        raise ValueError(f"Unsupported target {target!r}. Expected one of: {allowed}")

    target_meta = QUANTIZATION_TARGETS[target]
    resolved_precision = (
        target_meta["recommended_precision"] if precision is None else precision
    )
    if resolved_precision not in SUPPORTED_PRECISIONS:
        allowed = ", ".join(SUPPORTED_PRECISIONS)
        raise ValueError(
            f"Unsupported precision {resolved_precision!r}. Expected one of: {allowed}"
        )

    validated_imgsz = _validate_imgsz(imgsz)

    model_p = Path(model_path)
    model_exists = model_p.is_file()
    model_sha256 = _sha256_file(model_p) if model_exists else None

    calib_p = Path(calibration_dir) if calibration_dir is not None else None
    calib_count = _count_calibration_images(calib_p) if calib_p is not None else 0

    out_dir_p = (
        Path(output_dir) if output_dir is not None else model_p.parent / "quantized"
    )
    output_format = str(target_meta["output_format"])
    output_filename = (
        f"{model_p.stem}_{target}_{resolved_precision}_{validated_imgsz}.{output_format}"
    )
    output_path = out_dir_p / output_filename

    warnings: list[str] = []
    if resolved_precision == "int8":
        if calib_p is None:
            warnings.append(
                "Static INT8 quantization benefits from representative calibration "
                "frames; pass --calibration-dir for accurate activation scaling."
            )
        elif not calib_p.is_dir():
            warnings.append(
                f"Calibration directory does not exist yet: {calib_p}"
            )
        elif calib_count == 0:
            warnings.append(
                f"Calibration directory contains no image files: {calib_p}"
            )

    if output_format == "engine" and resolved_precision == "dynamic_int8":
        warnings.append(
            "TensorRT engines do not natively use ONNX dynamic INT8; export will "
            "fall back to TensorRT INT8 calibration or an intermediate ONNX pass."
        )

    exporter_args: dict[str, Any] = {
        "format": output_format,
        "imgsz": validated_imgsz,
        "half": resolved_precision == "fp16",
        "int8": resolved_precision == "int8",
        "dynamic": output_format == "onnx",
        "simplify": output_format == "onnx",
    }
    if calib_p is not None:
        exporter_args["data"] = str(calib_p)

    steps = _build_steps(
        model_path=str(model_p),
        output_path=str(output_path),
        target=target,
        precision=resolved_precision,
        output_format=output_format,
        imgsz=validated_imgsz,
        calibration_dir=str(calib_p) if calib_p is not None else None,
    )

    plan = QuantizationPlan(
        model_path=str(model_p),
        model_exists=model_exists,
        model_sha256=model_sha256,
        target=target,
        precision=resolved_precision,
        output_format=output_format,
        imgsz=validated_imgsz,
        calibration_dir=str(calib_p) if calib_p is not None else None,
        calibration_images=calib_count,
        output_dir=str(out_dir_p),
        output_path=str(output_path),
        runtime_dependencies=list(target_meta["runtime_dependencies"]),
        steps=steps,
        warnings=warnings,
        exporter_args=exporter_args,
    )
    return plan.to_dict()


def _build_steps(
    *,
    model_path: str,
    output_path: str,
    target: str,
    precision: str,
    output_format: str,
    imgsz: int,
    calibration_dir: str | None,
) -> list[str]:
    steps = [
        f"Verify source model weights exist at {model_path}",
        f"Export {model_path} to {output_format.upper()} at imgsz={imgsz} for target '{target}'",
    ]
    if precision == "dynamic_int8" and output_format == "onnx":
        steps.append(
            "Apply ONNX Runtime dynamic INT8 weight quantization (QUInt8) to exported graph"
        )
    elif precision == "int8":
        if calibration_dir:
            steps.append(
                f"Run INT8 calibration using frames from {calibration_dir}"
            )
        else:
            steps.append("Run INT8 quantization with default calibration settings")
    elif precision == "fp16":
        steps.append("Cast model weights and activations to FP16")
    steps.append(f"Write quantized artifact to {output_path}")
    return steps


def execute_quantization(plan: dict[str, Any]) -> dict[str, Any]:
    """Validate model & runtime availability, then execute the quantization plan.

    Raises ``QuantizationError`` with a clear, actionable message if the model
    file is missing, the calibration directory is invalid, or required runtime
    exporter packages are not installed.
    """
    model_path = Path(plan["model_path"])
    if not model_path.is_file():
        raise QuantizationError(
            f"Model file not found: {model_path}. "
            "Download weights first (e.g., `python scripts/download_models.py --model yolo11m`) "
            "or pass --dry-run to inspect the plan without weights."
        )

    calibration_dir = plan.get("calibration_dir")
    if calibration_dir is not None and not Path(calibration_dir).is_dir():
        raise QuantizationError(
            f"Calibration directory not found: {calibration_dir}. "
            "Provide an existing directory of representative frames or omit --calibration-dir."
        )

    dependencies = plan["runtime_dependencies"]
    availability = check_runtime_dependencies(dependencies)
    missing = [dep for dep, available in availability.items() if not available]
    if missing:
        install_cmd = f"pip install {' '.join(missing)}"
        raise QuantizationError(
            f"Missing runtime exporter dependencies for target '{plan['target']}': "
            f"{', '.join(missing)}. Install them with `{install_cmd}` or re-run with "
            "--dry-run to inspect the quantization plan."
        )

    try:
        from ultralytics import YOLO  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - guarded by find_spec above
        raise QuantizationError(
            f"Failed to import ultralytics exporter: {exc}"
        ) from exc

    output_dir = Path(plan["output_dir"])
    output_path = Path(plan["output_path"])
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        model = YOLO(str(model_path))
        exported = Path(model.export(**plan["exporter_args"]))

        if (
            plan["output_format"] == "onnx"
            and plan["precision"] == "dynamic_int8"
        ):
            from onnxruntime.quantization import (  # type: ignore[import-not-found]
                QuantType,
                quantize_dynamic,
            )

            quantize_dynamic(
                model_input=str(exported),
                model_output=str(output_path),
                weight_type=QuantType.QUInt8,
            )
        elif exported.resolve() != output_path.resolve():
            exported.replace(output_path)
    except QuantizationError:
        raise
    except Exception as exc:
        raise QuantizationError(
            f"Quantization export failed for {model_path} "
            f"(target={plan['target']}, precision={plan['precision']}): {exc}"
        ) from exc

    return {
        "ok": True,
        "output_path": str(output_path),
        "output_sha256": _sha256_file(output_path) if output_path.is_file() else None,
        "plan": plan,
    }


def _format_targets_text() -> str:
    lines = ["Supported quantization targets:"]
    for name, meta in QUANTIZATION_TARGETS.items():
        deps = ", ".join(meta["runtime_dependencies"])
        lines.append(
            f"  {name:<10} format={meta['output_format']:<6} "
            f"precision={meta['recommended_precision']:<12} "
            f"default_imgsz={meta['default_imgsz']:<4} deps=[{deps}]"
        )
        lines.append(f"             {meta['description']}")
    return "\n".join(lines)


def _format_plan_text(plan: dict[str, Any], *, dry_run: bool) -> str:
    header = "Quantization plan (dry-run):" if dry_run else "Quantization plan:"
    lines = [
        header,
        f"  model:        {plan['model_path']} (exists={plan['model_exists']})",
        f"  target:       {plan['target']}",
        f"  precision:    {plan['precision']}",
        f"  format:       {plan['output_format']}",
        f"  imgsz:        {plan['imgsz']}",
        f"  output_path:  {plan['output_path']}",
        f"  dependencies: {', '.join(plan['runtime_dependencies'])}",
    ]
    if plan["calibration_dir"] is not None:
        lines.append(
            f"  calibration:  {plan['calibration_dir']} "
            f"({plan['calibration_images']} images)"
        )
    if plan["warnings"]:
        lines.append("  warnings:")
        for warning in plan["warnings"]:
            lines.append(f"    - {warning}")
    lines.append("  steps:")
    for idx, step in enumerate(plan["steps"], start=1):
        lines.append(f"    {idx}. {step}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quantize_model.py",
        description=(
            "Plan and run ONNX / INT8 / FP16 / TensorRT model quantization "
            "for edge deployment targets."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Path to source model weights (e.g., models/yolo11m.pt).",
    )
    parser.add_argument(
        "--target",
        choices=list(QUANTIZATION_TARGETS),
        default="cpu",
        help="Deployment hardware target (default: cpu).",
    )
    parser.add_argument(
        "--precision",
        choices=list(SUPPORTED_PRECISIONS),
        default=None,
        help=(
            "Quantization precision (default: target's recommended precision)."
        ),
    )
    parser.add_argument(
        "--imgsz",
        type=int,
        default=640,
        help="Square inference image size, positive multiple of 32 (default: 640).",
    )
    parser.add_argument(
        "--calibration-dir",
        default=None,
        help="Optional directory of representative images for static INT8 calibration.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Directory for quantized model artifacts (default: <model_dir>/quantized).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and print the quantization plan without requiring weights or exporters.",
    )
    parser.add_argument(
        "--list-targets",
        action="store_true",
        help="List supported quantization targets and exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _emit_error(message: str, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2), file=sys.stderr)
    else:
        print(f"error: {message}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_targets:
        if args.json:
            print(json.dumps(QUANTIZATION_TARGETS, indent=2))
        else:
            print(_format_targets_text())
        return 0

    if not args.model:
        _emit_error(
            "--model is required unless --list-targets is specified.",
            as_json=args.json,
        )
        return 2

    try:
        plan = build_quantization_plan(
            args.model,
            target=args.target,
            precision=args.precision,
            imgsz=args.imgsz,
            calibration_dir=args.calibration_dir,
            output_dir=args.output_dir,
        )
    except ValueError as exc:
        _emit_error(str(exc), as_json=args.json)
        return 2

    if args.dry_run:
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print(_format_plan_text(plan, dry_run=True))
        return 0

    try:
        result = execute_quantization(plan)
    except QuantizationError as exc:
        _emit_error(str(exc), as_json=args.json)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_plan_text(plan, dry_run=False))
        print(f"wrote {result['output_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
