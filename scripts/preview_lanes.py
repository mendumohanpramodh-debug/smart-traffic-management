"""Render the configured lane polygons and stop lines on a still frame.

Lane calibration is the single most common deployment mistake: polygons drawn
against a different camera, resolution or zoom will silently produce zero
vehicles per lane.  Run this after editing ``config/system_config.json``:

    python scripts/preview_lanes.py                  # first frame of camera_source
    python scripts/preview_lanes.py --image frame.jpg
    python scripts/preview_lanes.py --at 12.5        # seconds into the video

The annotated frame is written to ``output/lane_preview.jpg`` and the resolved
pixel coordinates are printed so they can be reviewed in a change ticket.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import load_config, project_path, redact_source  # noqa: E402


def _open_source(source, at: float):
    if isinstance(source, str) and source not in ("0", "") and "://" not in source:
        source = str(project_path(source))
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise SystemExit(f"could not open source: {redact_source(source)!r}")
    if at > 0:
        cap.set(cv2.CAP_PROP_POS_MSEC, at * 1000.0)
    ok, frame = cap.read()
    cap.release()
    if not ok:
        raise SystemExit("source opened but no frame could be read")
    return frame


def _resolve_points(region: list, width: int, height: int) -> list[tuple[int, int]]:
    normalized = all(0 <= float(v) <= 1 for point in region for v in point)
    return [
        (int(float(x) * width), int(float(y) * height)) if normalized else (int(float(x)), int(float(y)))
        for x, y in region
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Preview lane polygons on a frame")
    parser.add_argument("--config", default=None, help="path to system_config.json")
    parser.add_argument("--image", default=None, help="still image instead of the camera source")
    parser.add_argument("--at", type=float, default=0.0, help="seek position in seconds")
    parser.add_argument("--out", default="output/lane_preview.jpg")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.image:
        frame = cv2.imread(str(project_path(args.image)))
        if frame is None:
            raise SystemExit(f"could not read image: {args.image}")
    else:
        frame = _open_source(config.get("camera_source", 0), args.at)

    height, width = frame.shape[:2]
    palette = [(80, 200, 120), (0, 200, 255), (60, 60, 230), (255, 160, 60), (200, 80, 230)]
    resolved = {}
    for index, (lane, info) in enumerate(config.get("lanes", {}).items()):
        region = info.get("region", [])
        enabled = info.get("enabled", True) if isinstance(info, dict) else True
        points = _resolve_points(region, width, height)
        resolved[lane] = points
        color = palette[index % len(palette)] if enabled else (130, 130, 130)
        if len(points) >= 3:
            overlay = frame.copy()
            cv2.fillPoly(overlay, [np.array(points, dtype="int32")], color)
            alpha = 0.15 if enabled else 0.08
            cv2.addWeighted(overlay, alpha, frame, 1.0 - alpha, 0, frame)
            cv2.polylines(frame, [np.array(points, dtype="int32")], True, color, 2 if enabled else 1)
        anchor = points[0] if points else (10, 30)
        label = lane.upper() if enabled else f"{lane.upper()} (DISABLED)"
        cv2.putText(frame, label, anchor, cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(frame, label, anchor, cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 1, cv2.LINE_AA)

    resolved_footpaths = {}
    for name, entry in (config.get("footpath_regions") or {}).items():
        if isinstance(entry, dict):
            region = entry.get("region", [])
            enabled = entry.get("enabled", True)
        elif isinstance(entry, list):
            region = entry
            enabled = True
        else:
            continue
        points = _resolve_points(region, width, height)
        resolved_footpaths[name] = points
        color = (180, 60, 230) if enabled else (130, 130, 130)
        if len(points) >= 3:
            overlay = frame.copy()
            cv2.fillPoly(overlay, [np.array(points, dtype="int32")], color)
            alpha = 0.18 if enabled else 0.08
            cv2.addWeighted(overlay, alpha, frame, 1.0 - alpha, 0, frame)
            cv2.polylines(frame, [np.array(points, dtype="int32")], True, color, 2 if enabled else 1)
        anchor = points[0] if points else (10, 60)
        label = f"FOOTPATH {name.upper()}" if enabled else f"FOOTPATH {name.upper()} (DISABLED)"
        cv2.putText(frame, label, anchor, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(frame, label, anchor, cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 1, cv2.LINE_AA)

    stopline = config.get("stopline", {})
    if stopline.get("enabled", True):
        default_y = float(stopline.get("y", 0.6))
        lines = stopline.get("y_by_lane") or {stopline.get("lane", "south"): default_y}
        for lane, value in lines.items():
            value = float(value)
            y = int(value * height) if 0 <= value <= 1 else int(value)
            cv2.line(frame, (0, y), (width, y), (0, 200, 255), 2)
            cv2.putText(
                frame,
                f"STOP {lane.upper()} y={value:g}",
                (width - 260, max(16, y - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 200, 255),
                2,
                cv2.LINE_AA,
            )

    out = project_path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), frame)
    print(
        json.dumps(
            {
                "frame": [width, height],
                "lanes": resolved,
                "footpath_regions": resolved_footpaths,
                "output": str(out),
            },
            indent=2,
        )
    )
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
