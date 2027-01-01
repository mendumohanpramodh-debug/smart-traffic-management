#!/usr/bin/env python3
"""One-command turnkey demo launcher for Smart Traffic Management.

Seeds synthetic multi-lane traffic telemetry into a temporary (or configured)
SQLite database and launches the live dashboard without requiring a physical
camera, GPU, or downloaded YOLO weights.

Examples::

    python3 scripts/run_demo.py
    python3 scripts/run_demo.py --port 5050 --seed 42
    python3 scripts/run_demo.py --dry-run --steps 5 --seed 42
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

# Support running directly via `python3 scripts/run_demo.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import load_config  # noqa: E402
from core.db import Database  # noqa: E402
from core.demo_simulator import SyntheticTrafficSimulator  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Launch a turnkey synthetic live traffic demo without a camera or YOLO weights.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for the dashboard server (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=5000, help="Bind port for the dashboard server (default: 5000)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42)")
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database (defaults to a temporary database cleaned up on exit)",
    )
    parser.add_argument("--config", default=None, help="Optional path to system_config.json")
    parser.add_argument(
        "--seed-steps",
        type=int,
        default=15,
        help="Initial simulation steps to seed into SQLite before serving (default: 15)",
    )
    parser.add_argument(
        "--step-interval",
        type=float,
        default=1.0,
        help="Seconds between live simulation ticks (default: 1.0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run simulation steps, seed SQLite, print JSON summary, and exit without starting the web server",
    )
    parser.add_argument(
        "--steps",
        type=int,
        default=None,
        help="Number of simulation steps to run in --dry-run mode (default: 10 when --dry-run is set)",
    )
    parser.add_argument(
        "--no-frames",
        action="store_true",
        help="Disable synthetic OpenCV/JPEG frame generation",
    )
    parser.add_argument(
        "--admin-user",
        default=os.environ.get("TRAFFIC_ADMIN_USER", "admin"),
        help="Bootstrap admin username for the demo dashboard (default: admin)",
    )
    parser.add_argument(
        "--admin-password",
        default=os.environ.get("TRAFFIC_ADMIN_PASSWORD", "DemoAdmin!123"),
        help="Bootstrap admin password for the demo dashboard (default: DemoAdmin!123)",
    )
    return parser


def _prepare_demo_config(config_path: str | None, db_path: Path, work_dir: Path) -> dict[str, Any]:
    config = load_config(config_path)
    config["database"]["path"] = str(db_path)
    config["logging"]["dir"] = str(work_dir / "logs")
    config["uploads"]["dir"] = str(work_dir / "uploads")
    config["uploads"]["output_dir"] = str(work_dir / "output")
    if not config.get("security", {}).get("secret_key"):
        config.setdefault("security", {})["secret_key"] = os.environ.get("TRAFFIC_SECRET_KEY") or secrets.token_hex(32)
    return config


def run_dry_run(args: argparse.Namespace) -> dict[str, Any]:
    """Execute deterministic simulation steps, persist to SQLite, and return summary."""
    steps = args.steps if args.steps is not None else 10
    if steps < 1:
        raise SystemExit("--steps must be >= 1")
    if args.step_interval <= 0:
        raise SystemExit("--step-interval must be > 0")

    temp_ctx = tempfile.TemporaryDirectory(prefix="smart_traffic_demo_")
    try:
        work_dir = Path(temp_ctx.name)
        db_path = Path(args.db).expanduser().resolve() if args.db else (work_dir / "demo_traffic.db")
        config = _prepare_demo_config(args.config, db_path, work_dir)
        db = Database(db_path)
        sim = SyntheticTrafficSimulator(
            config=config,
            db=db,
            seed=args.seed,
            render_frames=not args.no_frames,
            realtime=False,
        )
        history = sim.run_steps(steps, dt=args.step_interval, persist=True)
        last = history[-1]
        db_summary = db.summary(hours=24)
        summary = {
            "mode": "dry-run",
            "seed": args.seed,
            "steps": steps,
            "db_path": str(db_path),
            "temporary_db": args.db is None,
            "frame_rendered": sim.latest_frame_jpeg is not None,
            "frame_bytes": len(sim.latest_frame_jpeg) if sim.latest_frame_jpeg else 0,
            "last_step": {
                "step": last["step"],
                "sim_time": last["sim_time"],
                "lane_counts": last["lane_counts"],
                "density_scores": last["density_scores"],
                "phase": last["signals"]["phase"],
                "green_lane": last["signals"]["green_lane"],
                "emergency": last["signals"]["emergency"],
            },
            "stats": sim.stats(),
            "db_summary": db_summary,
        }
        return summary
    finally:
        temp_ctx.cleanup()


class _DemoTicker:
    """Background thread that advances the synthetic simulator in real time."""

    def __init__(self, sim: SyntheticTrafficSimulator, worker: Any, interval: float):
        self.sim = sim
        self.worker = worker
        self.interval = max(0.1, float(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.worker.running = True
        self.worker.source_label = "synthetic-demo"
        self.worker.started_at = time.time()
        self.worker.frames_read = self.sim.step_index
        self.worker.frames_processed = self.sim.step_index
        self.worker.last_frame_at = time.time()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="traffic-demo-ticker", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                now = time.monotonic()
                dt = max(0.1, now - self.sim.sim_time)
                self.sim.step(dt=dt, persist=True)
                self.worker.frames_read = self.sim.step_index
                self.worker.frames_processed = self.sim.step_index
                self.worker.last_frame_at = time.time()
            except Exception as exc:  # pragma: no cover - defensive
                self.worker.last_error = str(exc)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self.worker.running = False


def run_server(args: argparse.Namespace) -> None:
    """Seed initial demo telemetry and launch the Flask dashboard."""
    if args.step_interval <= 0:
        raise SystemExit("--step-interval must be > 0")

    from dashboard.app import create_app

    temp_ctx = tempfile.TemporaryDirectory(prefix="smart_traffic_demo_")
    try:
        work_dir = Path(temp_ctx.name)
        db_path = Path(args.db).expanduser().resolve() if args.db else (work_dir / "demo_traffic.db")
        config = _prepare_demo_config(args.config, db_path, work_dir)
        config_file = work_dir / "demo_config.json"
        config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")

        os.environ.setdefault("TRAFFIC_ADMIN_USER", args.admin_user)
        os.environ.setdefault("TRAFFIC_ADMIN_PASSWORD", args.admin_password)

        db = Database(db_path)
        seed_steps = max(1, int(args.seed_steps))
        # Align the end of pre-seeding with current time.monotonic() so live
        # countdowns and dashboard operator overrides stay synchronized.
        start_mono = time.monotonic() - (seed_steps - 1) * args.step_interval
        sim = SyntheticTrafficSimulator(
            config=config,
            db=db,
            seed=args.seed,
            render_frames=not args.no_frames,
            start_time=start_mono,
            realtime=True,
        )
        sim.run_steps(seed_steps, dt=args.step_interval, persist=True)

        app = create_app(config_path=str(config_file), processor=sim, start_worker=False)
        worker = app.extensions["traffic"]["worker"]
        ticker = _DemoTicker(sim, worker, interval=args.step_interval)
        ticker.start()

        print("=" * 64)
        print("Smart Traffic Management — Synthetic Live Demo")
        print("=" * 64)
        print(f"Dashboard URL : http://{args.host}:{args.port}")
        print(f"Login         : {args.admin_user} / {args.admin_password}")
        print(f"Seed          : {args.seed}")
        print(f"Database      : {db_path}{' (temporary)' if args.db is None else ''}")
        print(f"Seeded steps  : {seed_steps}")
        print("Press Ctrl+C to stop.")
        print("=" * 64, flush=True)

        try:
            app.run(host=args.host, port=args.port, debug=False, threaded=True, use_reloader=False)
        except KeyboardInterrupt:
            pass
        finally:
            ticker.stop()
    finally:
        temp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.dry_run:
        summary = run_dry_run(args)
        print(json.dumps(summary, indent=2))
        return 0
    run_server(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
