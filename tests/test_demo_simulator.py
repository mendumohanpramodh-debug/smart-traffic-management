"""Tests for the synthetic live traffic demo simulator and CLI launcher."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from core import demo_simulator
from core.db import Database
from core.demo_simulator import SyntheticTrafficSimulator, categorize_density, density_score

ROOT = Path(__file__).resolve().parent.parent


def _fast_signal_config() -> dict:
    return {
        "resolution": [640, 360],
        "lanes": {
            "north": {"name": "North", "region": [[0.25, 0.0], [0.75, 0.0], [0.75, 0.5], [0.25, 0.5]]},
            "east": {"name": "East", "region": [[0.75, 0.25], [1.0, 0.25], [1.0, 0.75], [0.75, 0.75]]},
            "south": {"name": "South", "region": [[0.25, 0.5], [0.75, 0.5], [0.75, 1.0], [0.25, 1.0]]},
            "west": {"name": "West", "region": [[0.0, 0.25], [0.25, 0.25], [0.25, 0.75], [0.0, 0.75]]},
        },
        "signal": {
            "min_green": 4,
            "max_green": 10,
            "yellow": 2,
            "all_red": 1,
            "adaptive": True,
        },
        "models": {"vehicle_classes": ["car", "bus", "truck", "motorcycle"]},
    }


def test_deterministic_seeded_output():
    cfg = _fast_signal_config()
    sim_a = SyntheticTrafficSimulator(config=cfg, seed=42, render_frames=False)
    sim_b = SyntheticTrafficSimulator(config=cfg, seed=42, render_frames=False)
    sim_c = SyntheticTrafficSimulator(config=cfg, seed=99, render_frames=False)

    seq_a = sim_a.run_steps(12, dt=1.0, persist=False)
    seq_b = sim_b.run_steps(12, dt=1.0, persist=False)
    seq_c = sim_c.run_steps(12, dt=1.0, persist=False)

    assert seq_a == seq_b
    assert [s["lane_counts"] for s in seq_a] != [s["lane_counts"] for s in seq_c]

    for state in seq_a:
        assert set(state["lane_counts"].keys()) == {"north", "east", "south", "west"}
        for lane, count in state["lane_counts"].items():
            assert count >= 0
            assert 0.0 <= state["density_scores"][lane] <= 1.0
            assert state["density"]["density_levels"][lane]["level"] == categorize_density(count)
            assert state["density"]["density_levels"][lane]["score"] == density_score(count, sim_a.max_lane_capacity)


def test_signal_phase_progression_and_countdowns(tmp_path):
    db = Database(tmp_path / "signals.db")
    cfg = _fast_signal_config()
    sim = SyntheticTrafficSimulator(
        config=cfg,
        db=db,
        seed=7,
        emergency_probability=0.0,
        violation_probability=0.0,
        render_frames=False,
    )

    history = sim.run_steps(20, dt=1.0, persist=True)
    phases = [step["signals"]["phase"] for step in history]
    green_lanes = [step["signals"]["green_lane"] for step in history if step["signals"]["phase"] == "GREEN"]

    assert "GREEN" in phases
    assert "YELLOW" in phases
    assert "ALL_RED" in phases
    assert len(set(green_lanes)) >= 2

    # Countdown decreases within consecutive steps of the same GREEN phase.
    green_runs = [
        (history[i]["signals"]["signals"][history[i]["signals"]["green_lane"]]["remaining"],
         history[i + 1]["signals"]["signals"][history[i + 1]["signals"]["green_lane"]]["remaining"])
        for i in range(len(history) - 1)
        if history[i]["signals"]["phase"] == "GREEN"
        and history[i + 1]["signals"]["phase"] == "GREEN"
        and history[i]["signals"]["green_lane"] == history[i + 1]["signals"]["green_lane"]
    ]
    assert any(after < before for before, after in green_runs)

    # Signal transitions were persisted to SQLite.
    recent_signals = db.recent_signals(50)
    assert len(recent_signals) >= 3
    recorded_states = {row["new_state"] for row in recent_signals}
    assert {"GREEN", "YELLOW", "RED"}.issubset(recorded_states)


def test_emergency_event_generation_and_recovery():
    cfg = _fast_signal_config()
    sim = SyntheticTrafficSimulator(
        config=cfg,
        seed=123,
        emergency_probability=1.0,
        emergency_duration=4.0,
        violation_probability=0.0,
        render_frames=False,
    )

    # First step triggers an emergency vehicle priority override.
    first = sim.step(dt=1.0, persist=False)
    assert first["signals"]["emergency"] is True
    assert first["signals"]["emergency_lane"] == first["signals"]["green_lane"]
    assert first["emergencies"]["triggered"] is True
    assert len(first["emergencies"]["emergency_vehicles"]) == 1
    assert sim.stats()["emergency_events"] == 1

    # Emergency stays active for its duration, then transitions to YELLOW on expiry.
    sim.emergency_probability = 0.0
    for _ in range(3):
        mid = sim.step(dt=1.0, persist=False)
        assert mid["signals"]["emergency"] is True

    expired = sim.step(dt=1.0, persist=False)
    assert expired["signals"]["emergency"] is False
    assert expired["signals"]["phase"] == "YELLOW"


def test_sample_violations_and_db_persistence(tmp_path):
    db = Database(tmp_path / "violations.db")
    cfg = _fast_signal_config()
    sim = SyntheticTrafficSimulator(
        config=cfg,
        db=db,
        seed=42,
        emergency_probability=0.0,
        violation_probability=1.0,
        render_frames=False,
    )

    history = sim.run_steps(6, dt=1.0, persist=True)
    assert all(step["violations"]["total_violations"] == 1 for step in history)
    assert sim.stats()["total_violations"] == 6

    recent = db.recent_violations(20)
    assert len(recent) == 6
    assert {row["type"] for row in recent}.issubset({"RED_LIGHT", "FOOTPATH"})

    summary = db.summary(hours=24)
    assert summary["violations"] == 6
    assert summary["signal_changes"] >= 1
    assert len(summary["average_lane_counts"]) == 4


def test_frame_synthesis_and_graceful_degradation(monkeypatch):
    cfg = _fast_signal_config()
    sim = SyntheticTrafficSimulator(config=cfg, seed=42, render_frames=True)
    sim.step(dt=1.0, persist=False)

    # When cv2/numpy are installed, a valid JPEG is synthesized.
    cv2_mod, np_mod = demo_simulator._import_cv_stack()
    if cv2_mod is not None and np_mod is not None:
        jpeg = sim.latest_frame_jpeg
        assert isinstance(jpeg, bytes)
        assert jpeg.startswith(b"\xff\xd8")
        assert jpeg.endswith(b"\xff\xd9")

    # When cv2/numpy are unavailable, frame synthesis gracefully degrades to None.
    monkeypatch.setattr(demo_simulator, "_import_cv_stack", lambda: (None, None))
    assert sim.render_frame() is None
    assert sim.render_frame_jpeg() is None


def test_invalid_arguments_rejected():
    sim = SyntheticTrafficSimulator(config=_fast_signal_config(), seed=42, render_frames=False)
    with pytest.raises(ValueError, match="dt must be positive"):
        sim.step(dt=0.0, persist=False)
    with pytest.raises(ValueError, match="steps must be non-negative"):
        sim.run_steps(-1, persist=False)


def test_run_demo_cli_dry_run_steps(tmp_path):
    db_path = tmp_path / "cli_demo.db"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "run_demo.py"),
            "--dry-run",
            "--steps",
            "5",
            "--seed",
            "42",
            "--db",
            str(db_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "dry-run"
    assert payload["seed"] == 42
    assert payload["steps"] == 5
    assert payload["last_step"]["step"] == 5
    assert payload["stats"]["frames_processed"] == 5
    assert payload["db_summary"]["signal_changes"] >= 1
    assert len(payload["db_summary"]["average_lane_counts"]) == 4

    # Verify the SQLite database actually received persisted rows.
    db = Database(db_path)
    assert db.ping()
    assert len(db.recent_signals(20)) >= 1


def test_dashboard_integration_with_synthetic_simulator(config_file, monkeypatch):
    monkeypatch.setenv("TRAFFIC_ADMIN_USER", "admin")
    monkeypatch.setenv("TRAFFIC_ADMIN_PASSWORD", "ChangeMe!123")

    from core.config import load_config
    from dashboard.app import create_app

    cfg = load_config(config_file)
    db = Database(cfg["database"]["path"])
    sim = SyntheticTrafficSimulator(config=cfg, db=db, seed=42, render_frames=True)
    sim.run_steps(5, dt=1.0, persist=True)

    app = create_app(config_path=str(config_file), processor=sim, start_worker=False)
    app.config.update(TESTING=True)
    client = app.test_client()
    headers = {"X-API-Key": cfg["security"]["api_key"]}

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json["status"] == "ready"
    assert ready.json["detector"] is True
    assert ready.json["database"] is True

    stats = client.get("/api/stats", headers=headers)
    assert stats.status_code == 200
    assert stats.json["detector"]["name"] == "synthetic-demo"
    assert set(stats.json["lane_counts"].keys()) == set(sim.lanes)
    assert stats.json["phase"] in {"GREEN", "YELLOW", "ALL_RED"}

    signals = client.get("/api/signals", headers=headers)
    assert signals.status_code == 200
    assert len(signals.json["recent"]) >= 1
