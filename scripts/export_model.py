"""Export and verify YOLO detection models for ONNX, OpenVINO, and TorchScript.

Examples::

    python scripts/export_model.py --list-formats
    python scripts/export_model.py --list-formats --json
    python scripts/export_model.py --model models/yolo11n.pt --format onnx --dry-run --json
    python scripts/export_model.py --model models/yolo11n.pt --format openvino --output-dir models/exported

When executed without ``--dry-run``, ``ultralytics.YOLO`` is imported lazily,
``model.export(...)`` is invoked with the validated parameters, the exported
artifact is hashed with SHA-256, and a JSON manifest sidecar is written next to
the artifact for integrity verification in production deployments.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = "1.0"
CHUNK_SIZE_BYTES = 1024 * 1024
YOLO_STRIDE = 32


@dataclass(frozen=True)
class ExportFormatSpec:
    """Metadata, recommended export flags, and hardware guidance for a target."""

    name: str
    display_name: str
    artifact_suffix: str
    is_directory: bool
    description: str
    recommended_flags: dict[str, Any]
    hardware_guidance: str
    runtime_packages: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["runtime_packages"] = list(self.runtime_packages)
        return payload


EXPORT_FORMATS: dict[str, ExportFormatSpec] = {
    "onnx": ExportFormatSpec(
        name="onnx",
        display_name="ONNX",
        artifact_suffix=".onnx",
        is_directory=False,
        description="Cross-platform Open Neural Network Exchange graph for ONNX Runtime and TensorRT.",
        recommended_flags={
            "imgsz": 640,
            "half": False,
            "dynamic": False,
            "simplify": True,
            "opset": 17,
        },
        hardware_guidance=(
            "Best general-purpose target for x86_64/ARM64 CPUs via onnxruntime and "
            "NVIDIA GPUs via onnxruntime-gpu or TensorRT execution providers. "
            "Enable --half only when deploying on FP16-capable GPUs."
        ),
        runtime_packages=("onnx", "onnxslim", "onnxruntime"),
    ),
    "openvino": ExportFormatSpec(
        name="openvino",
        display_name="OpenVINO",
        artifact_suffix="_openvino_model",
        is_directory=True,
        description="Intel OpenVINO IR directory (.xml/.bin) optimized for Intel edge and server hardware.",
        recommended_flags={
            "imgsz": 640,
            "half": True,
            "dynamic": False,
            "simplify": False,
            "opset": None,
        },
        hardware_guidance=(
            "Recommended for Intel Xeon/Core CPUs, integrated GPUs, and Intel NPU/VPU edge boxes. "
            "FP16 (--half) reduces memory bandwidth on Intel iGPU/NPU; keep FP32 if targeting older CPUs."
        ),
        runtime_packages=("openvino",),
    ),
    "torchscript": ExportFormatSpec(
        name="torchscript",
        display_name="TorchScript",
        artifact_suffix=".torchscript",
        is_directory=False,
        description="Serialized PyTorch TorchScript archive for Python-free LibTorch or PyTorch deployments.",
        recommended_flags={
            "imgsz": 640,
            "half": False,
            "dynamic": False,
            "simplify": False,
            "opset": None,
        },
        hardware_guidance=(
            "Best when staying within the PyTorch / LibTorch C++ ecosystem on CUDA GPUs or CPUs "
            "without adding third-party inference runtimes. Use --half only on CUDA devices."
        ),
        runtime_packages=("torch",),
    ),
}


def validate_format(fmt: str) -> ExportFormatSpec:
    """Validate and return the export target specification."""
    normalized = fmt.strip().lower() if isinstance(fmt, str) else ""
    if normalized not in EXPORT_FORMATS:
        supported = ", ".join(sorted(EXPORT_FORMATS))
        raise ValueError(f"Unsupported export format {fmt!r}. Supported formats: {supported}.")
    return EXPORT_FORMATS[normalized]


def validate_imgsz(imgsz: int) -> int:
    """Validate YOLO input image size (must be a positive multiple of 32)."""
    if isinstance(imgsz, bool) or not isinstance(imgsz, int):
        raise TypeError(f"Invalid imgsz {imgsz!r}: must be a positive integer multiple of {YOLO_STRIDE}.")
    if imgsz <= 0 or imgsz % YOLO_STRIDE != 0:
        raise ValueError(
            f"Invalid imgsz {imgsz}: must be a positive integer multiple of {YOLO_STRIDE} (e.g. 320, 640, 1280)."
        )
    return imgsz


def expected_artifact_path(model_path: Path, spec: ExportFormatSpec, output_dir: Path | None = None) -> Path:
    """Compute the expected exported artifact path."""
    parent = output_dir if output_dir is not None else model_path.parent
    return parent / f"{model_path.stem}{spec.artifact_suffix}"


def manifest_path_for(artifact_path: Path) -> Path:
    """Return the JSON manifest sidecar path for an exported artifact."""
    return artifact_path.parent / f"{artifact_path.name}.manifest.json"


def build_export_plan(
    model_path: str | Path,
    fmt: str,
    *,
    imgsz: int = 640,
    half: bool = False,
    dynamic: bool = False,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate export options and return an executable export plan."""
    spec = validate_format(fmt)
    validated_imgsz = validate_imgsz(imgsz)

    source_path = Path(model_path)
    target_dir = Path(output_dir) if output_dir is not None else None
    artifact_path = expected_artifact_path(source_path, spec, target_dir)
    sidecar_path = manifest_path_for(artifact_path)

    export_kwargs: dict[str, Any] = {
        "format": spec.name,
        "imgsz": validated_imgsz,
        "half": bool(half),
        "dynamic": bool(dynamic),
    }
    if spec.name == "onnx":
        export_kwargs["simplify"] = bool(spec.recommended_flags["simplify"])
        export_kwargs["opset"] = int(spec.recommended_flags["opset"])

    return {
        "dry_run": True,
        "model": str(source_path),
        "model_exists": source_path.is_file(),
        "format": spec.name,
        "format_metadata": spec.to_dict(),
        "export_kwargs": export_kwargs,
        "output_dir": str(target_dir) if target_dir is not None else str(source_path.parent),
        "expected_artifact": str(artifact_path),
        "expected_manifest": str(sidecar_path),
    }


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE_BYTES), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def compute_artifact_checksum(path: Path) -> dict[str, Any]:
    """Compute SHA-256 and size metadata for a single-file or directory artifact."""
    if not path.exists():
        raise FileNotFoundError(f"Exported artifact not found: {path}")

    if path.is_file():
        digest, size = _sha256_file(path)
        return {
            "path": str(path),
            "name": path.name,
            "is_directory": False,
            "size_bytes": size,
            "sha256": digest,
        }

    aggregate = hashlib.sha256()
    total_size = 0
    file_hashes: dict[str, str] = {}
    for file_path in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = file_path.relative_to(path).as_posix()
        file_digest, file_size = _sha256_file(file_path)
        file_hashes[rel] = file_digest
        total_size += file_size
        aggregate.update(rel.encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(file_digest.encode("ascii"))
        aggregate.update(b"\n")

    return {
        "path": str(path),
        "name": path.name,
        "is_directory": True,
        "size_bytes": total_size,
        "sha256": aggregate.hexdigest(),
        "files": file_hashes,
    }


def _load_yolo_class():
    """Lazily import ``ultralytics.YOLO`` only when performing an actual export."""
    try:
        from ultralytics import YOLO
    except ImportError as exc:
        raise ImportError(
            "ultralytics is required to export models. Install it or run with --dry-run to inspect the export plan."
        ) from exc
    return YOLO


def _relocate_artifact(exported_path: Path, output_dir: Path | None) -> Path:
    """Move the exported artifact into ``output_dir`` when requested."""
    if output_dir is None:
        return exported_path

    output_dir.mkdir(parents=True, exist_ok=True)
    destination = (output_dir / exported_path.name).resolve()
    source = exported_path.resolve()
    if source == destination:
        return destination

    if destination.exists():
        if destination.is_dir():
            shutil.rmtree(destination)
        else:
            destination.unlink()

    moved = Path(shutil.move(str(source), str(destination)))
    return moved.resolve()


def export_model(
    model_path: str | Path,
    fmt: str,
    *,
    imgsz: int = 640,
    half: bool = False,
    dynamic: bool = False,
    output_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate parameters and either return a dry-run plan or export & verify the model."""
    plan = build_export_plan(
        model_path=model_path,
        fmt=fmt,
        imgsz=imgsz,
        half=half,
        dynamic=dynamic,
        output_dir=output_dir,
    )
    if dry_run:
        return plan

    source_path = Path(model_path)
    if not source_path.is_file():
        raise FileNotFoundError(f"Model file not found: {source_path}")

    source_sha256, source_size = _sha256_file(source_path)

    yolo_cls = _load_yolo_class()
    model = yolo_cls(str(source_path))
    exported_raw = model.export(**plan["export_kwargs"])
    if not exported_raw:
        raise RuntimeError(f"YOLO export for format {plan['format']!r} returned an empty artifact path.")

    exported_path = Path(exported_raw)
    if not exported_path.exists():
        raise FileNotFoundError(f"Exported artifact not found at: {exported_path}")

    target_dir = Path(output_dir) if output_dir is not None else None
    final_artifact = _relocate_artifact(exported_path, target_dir)
    artifact_info = compute_artifact_checksum(final_artifact)
    manifest_file = manifest_path_for(final_artifact)

    spec = EXPORT_FORMATS[plan["format"]]
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "source_model": {
            "path": str(source_path.resolve()),
            "name": source_path.name,
            "size_bytes": source_size,
            "sha256": source_sha256,
        },
        "format": spec.name,
        "export_kwargs": plan["export_kwargs"],
        "artifact": artifact_info,
        "hardware_guidance": spec.hardware_guidance,
        "manifest_path": str(manifest_file),
    }

    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    return {
        "dry_run": False,
        "format": spec.name,
        "model": str(source_path.resolve()),
        "export_kwargs": plan["export_kwargs"],
        "artifact": artifact_info,
        "manifest_path": str(manifest_file),
        "manifest": manifest,
    }


def list_formats_payload() -> dict[str, Any]:
    """Return structured metadata for all supported export formats."""
    return {
        "formats": {name: spec.to_dict() for name, spec in EXPORT_FORMATS.items()},
    }


def _format_human_list() -> str:
    lines: list[str] = ["Supported model export formats:"]
    for name, spec in EXPORT_FORMATS.items():
        flags = ", ".join(f"{k}={v}" for k, v in spec.recommended_flags.items() if v is not None)
        lines.append(f"\n- {name} ({spec.display_name})")
        lines.append(f"  Description : {spec.description}")
        lines.append(f"  Artifact    : *{spec.artifact_suffix} ({'directory' if spec.is_directory else 'file'})")
        lines.append(f"  Recommended : {flags}")
        lines.append(f"  Hardware    : {spec.hardware_guidance}")
    return "\n".join(lines)


def _format_human_result(result: dict[str, Any]) -> str:
    if result.get("dry_run"):
        lines = [
            f"Dry-run export plan ({result['format']}):",
            f"  Model             : {result['model']} (exists={result['model_exists']})",
            f"  Export kwargs     : {json.dumps(result['export_kwargs'], sort_keys=True)}",
            f"  Expected artifact : {result['expected_artifact']}",
            f"  Expected manifest : {result['expected_manifest']}",
            f"  Hardware guidance : {result['format_metadata']['hardware_guidance']}",
        ]
        return "\n".join(lines)

    artifact = result["artifact"]
    lines = [
        f"Exported {result['format']} artifact successfully:",
        f"  Source model : {result['model']}",
        f"  Artifact     : {artifact['path']} ({artifact['size_bytes']} bytes)",
        f"  SHA-256      : {artifact['sha256']}",
        f"  Manifest     : {result['manifest_path']}",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Export YOLO .pt weights to ONNX, OpenVINO, or TorchScript with SHA-256 verification.",
    )
    parser.add_argument("--model", default=None, help="Path to source YOLO PyTorch weights (.pt).")
    parser.add_argument(
        "--format",
        dest="export_format",
        choices=tuple(EXPORT_FORMATS),
        default=None,
        help="Target export format.",
    )
    parser.add_argument(
        "--imgsz",
        type=int,
        default=640,
        help="Square input image size (positive multiple of 32, default: 640).",
    )
    parser.add_argument("--half", action="store_true", help="Enable FP16 half-precision export.")
    parser.add_argument("--dynamic", action="store_true", help="Enable dynamic input shapes.")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional directory where the exported artifact and manifest JSON will be placed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate arguments and print the exact export plan without loading weights or backends.",
    )
    parser.add_argument(
        "--list-formats",
        action="store_true",
        help="List supported export formats, recommended flags, and hardware guidance.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning a POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_formats:
        payload = list_formats_payload()
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(_format_human_list())
        return 0

    if not args.model:
        parser.error("--model is required unless --list-formats is specified.")
    if not args.export_format:
        parser.error("--format is required unless --list-formats is specified.")

    try:
        result = export_model(
            model_path=args.model,
            fmt=args.export_format,
            imgsz=args.imgsz,
            half=args.half,
            dynamic=args.dynamic,
            output_dir=args.output_dir,
            dry_run=args.dry_run,
        )
    except (TypeError, ValueError, FileNotFoundError, ImportError, RuntimeError) as exc:
        if args.as_json:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_human_result(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
