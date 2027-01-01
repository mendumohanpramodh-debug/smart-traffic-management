"""Benchmark CLI for the vehicle detector and frame-processing pipeline.

Measures per-frame latency distribution and throughput (FPS) for either:
- ``--synthetic``: weight-free synthetic detections fed through
  ``SimpleTracker``, ``TrafficDensityDetector``, and ``ViolationDetector``
  (suitable for CI and CPU profiling without model weights).
- ``--model <path>``: real YOLO inference via ``TrafficDensityDetector``
  followed by tracking, density analysis, and violation detection.

Examples:
    python scripts/benchmark_detector.py --synthetic --frames 50 --warmup 5
    python scripts/benchmark_detector.py --synthetic --frames 15 --warmup 2 --json
    python scripts/benchmark_detector.py --model models/yolo11n.pt --frames 30
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import platform
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import load_config, project_path  # noqa: E402
from detection.tracker import SimpleTracker  # noqa: E402
from detection.traffic_density import TrafficDensityDetector  # noqa: E402
from detection.violations import ViolationDetector  # noqa: E402

_SYNTHETIC_CLASSES = ("car", "truck", "bus", "motorcycle")


def _positive_int(name: str):
    def _parse(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be an integer, got {value!r}") from exc
        if parsed < 1:
            raise argparse.ArgumentTypeError(f"{name} must be >= 1, got {parsed}")
        return parsed

    return _parse


def _non_negative_int(name: str):
    def _parse(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be an integer, got {value!r}") from exc
        if parsed < 0:
            raise argparse.ArgumentTypeError(f"{name} must be >= 0, got {parsed}")
        return parsed

    return _parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark the detector and frame-processing pipeline."
    )
    parser.add_argument(
        "--frames",
        type=_positive_int("--frames"),
        default=50,
        help="Number of measured frames (default: 50, must be >= 1).",
    )
    parser.add_argument(
        "--width",
        type=_positive_int("--width"),
        default=640,
        help="Synthetic frame width in pixels (default: 640).",
    )
    parser.add_argument(
        "--height",
        type=_positive_int("--height"),
        default=360,
        help="Synthetic frame height in pixels (default: 360).",
    )
    parser.add_argument(
        "--warmup",
        type=_non_negative_int("--warmup"),
        default=5,
        help="Number of unmeasured warmup frames (default: 5).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--synthetic",
        action="store_true",
        help="Run weight-free synthetic detection + tracker + density + violation benchmark.",
    )
    mode_group.add_argument(
        "--model",
        type=str,
        default=None,
        help="Path to a real YOLO model weights file to benchmark.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def generate_synthetic_detections(frame_index: int, width: int, height: int) -> list[dict[str, Any]]:
    """Generate deterministic moving vehicle detections across all four lanes."""
    box_w = max(20, int(width * 0.08))
    box_h = max(16, int(height * 0.09))
    step = frame_index % 20

    # Anchor points placed across north, east, south, and west approaches,
    # including trajectories that cross the default stop line.
    anchors = [
        (0.32, 0.45 + 0.01 * step),
        (0.42, 0.50 + 0.008 * step),
        (0.80, 0.48 + 0.012 * step),
        (0.86, 0.55 + 0.01 * step),
        (0.48, 0.52 + 0.015 * step),
        (0.60, 0.54 + 0.014 * step),
        (0.08, 0.46 + 0.01 * step),
        (0.14, 0.52 + 0.01 * step),
    ]

    detections: list[dict[str, Any]] = []
    for idx, (fx, fy) in enumerate(anchors):
        cx = int(fx * width)
        cy = int(fy * height)
        x1 = max(0, min(width - 2, cx - box_w // 2))
        y1 = max(0, min(height - 2, cy - box_h // 2))
        x2 = max(x1 + 1, min(width - 1, x1 + box_w))
        y2 = max(y1 + 1, min(height - 1, y1 + box_h))
        name = _SYNTHETIC_CLASSES[idx % len(_SYNTHETIC_CLASSES)]
        detections.append(
            {
                "bbox": [x1, y1, x2, y2],
                "class_id": idx % len(_SYNTHETIC_CLASSES),
                "name": name,
                "confidence": round(0.75 + 0.03 * (idx % 6), 4),
            }
        )
    return detections


def compute_latency_stats(latencies_ms: list[float]) -> dict[str, float]:
    """Compute latency distribution statistics in milliseconds."""
    if not latencies_ms:
        raise ValueError("latencies_ms must be non-empty")

    arr = np.asarray(latencies_ms, dtype=np.float64)
    p50, p95, p99 = np.percentile(arr, [50, 95, 99])
    return {
        "mean_ms": round(float(arr.mean()), 4),
        "p50_ms": round(float(p50), 4),
        "p95_ms": round(float(p95), 4),
        "p99_ms": round(float(p99), 4),
        "min_ms": round(float(arr.min()), 4),
        "max_ms": round(float(arr.max()), 4),
    }


def _resolve_model_file(model_arg: str) -> Path:
    raw = Path(model_arg).expanduser()
    if raw.is_file():
        return raw.resolve()
    from_root = project_path(model_arg)
    if from_root.is_file():
        return from_root.resolve()
    raise FileNotFoundError(f"Model file not found: {model_arg}")


def _hardware_summary() -> dict[str, Any]:
    return {
        "cpu_count": os.cpu_count() or 1,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
    }


def run_benchmark(
    *,
    frames: int = 50,
    width: int = 640,
    height: int = 360,
    warmup: int = 5,
    synthetic: bool = True,
    model_path: str | None = None,
) -> dict[str, Any]:
    """Run the detector + frame-pipeline benchmark and return structured metrics."""
    if frames < 1:
        raise ValueError(f"frames must be >= 1, got {frames}")
    if width < 1 or height < 1:
        raise ValueError(f"width and height must be >= 1, got {width}x{height}")
    if warmup < 0:
        raise ValueError(f"warmup must be >= 0, got {warmup}")

    mode = "model" if model_path is not None else "synthetic"
    resolved_model: Path | None = None
    if mode == "model":
        resolved_model = _resolve_model_file(model_path)  # type: ignore[arg-type]

    config = copy.deepcopy(load_config())
    config["resolution"] = [width, height]
    config.setdefault("models", {})["allow_download"] = False

    if mode == "synthetic":
        config["models"]["detector"] = ""
        config["models"]["fallback"] = ""
        detector_logger = logging.getLogger("traffic.detector")
        previous_level = detector_logger.level
        detector_logger.setLevel(logging.CRITICAL)
        try:
            density_detector = TrafficDensityDetector(config)
        finally:
            detector_logger.setLevel(previous_level)
    else:
        config["models"]["detector"] = str(resolved_model)
        config["models"]["fallback"] = ""
        density_detector = TrafficDensityDetector(config)
        if not density_detector.available:
            detail = density_detector.load_error or "unknown detector load failure"
            raise RuntimeError(f"Failed to load model {resolved_model}: {detail}")

    tracker = SimpleTracker()
    rng = np.random.default_rng(42)
    frame = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    signal_states = {"north": "GREEN", "east": "RED", "south": "RED", "west": "RED"}

    def _lane_for_point(point: tuple[float, float]) -> str | None:
        return density_detector.lane_for_point(point, width, height)

    with tempfile.TemporaryDirectory(prefix="traffic-bench-") as tmp_dir:
        violation_detector = ViolationDetector(config, snapshot_dir=tmp_dir)

        def _step(idx: int) -> None:
            if mode == "synthetic":
                detections = generate_synthetic_detections(idx, width, height)
            else:
                detections = density_detector.detect(frame)
            tracks = tracker.update(detections)
            density_detector.process_frame(frame, detections)
            violation_detector.analyze(
                frame,
                tracks,
                signal_states,
                lane_for_point=_lane_for_point,
                now=float(idx) * 0.1,
            )

        for warmup_idx in range(warmup):
            _step(warmup_idx)

        tracker.reset()

        latencies_ms: list[float] = []
        for frame_idx in range(frames):
            started = time.perf_counter()
            _step(frame_idx)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            latencies_ms.append(elapsed_ms)

    total_ms = sum(latencies_ms)
    total_seconds = max(total_ms / 1000.0, 1e-9)
    fps = round(frames / total_seconds, 2)
    latency = compute_latency_stats(latencies_ms)

    return {
        "mode": mode,
        "model": str(resolved_model) if resolved_model is not None else None,
        "frames": frames,
        "warmup": warmup,
        "width": width,
        "height": height,
        "fps": fps,
        "total_ms": round(total_ms, 4),
        "latency_ms": latency,
        "hardware": _hardware_summary(),
    }


def format_report(report: dict[str, Any]) -> str:
    latency = report["latency_ms"]
    hw = report["hardware"]
    lines = [
        "Detector & Frame-Pipeline Benchmark",
        f"  Mode:        {report['mode']}"
        + (f" ({report['model']})" if report.get("model") else ""),
        f"  Frame size:  {report['width']}x{report['height']}",
        f"  Frames:      {report['frames']} (warmup: {report['warmup']})",
        f"  Throughput:  {report['fps']:.2f} FPS (total: {report['total_ms']:.2f} ms)",
        "  Latency (ms): "
        f"mean={latency['mean_ms']:.3f}  p50={latency['p50_ms']:.3f}  "
        f"p95={latency['p95_ms']:.3f}  p99={latency['p99_ms']:.3f}  "
        f"min={latency['min_ms']:.3f}  max={latency['max_ms']:.3f}",
        f"  Hardware:    {hw['cpu_count']} CPUs, Python {hw['python_version']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    use_synthetic = args.synthetic or args.model is None
    try:
        report = run_benchmark(
            frames=args.frames,
            width=args.width,
            height=args.height,
            warmup=args.warmup,
            synthetic=use_synthetic,
            model_path=args.model,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
