from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import Database  # noqa: E402
from scripts import import_telemetry as importer  # noqa: E402

SCRIPT_PATH = ROOT / "scripts" / "import_telemetry.py"


def _query_all(db_path: Path, sql: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CSV & NDJSON imports for all 3 datasets
# ---------------------------------------------------------------------------


def test_import_violations_csv_auto_initializes_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "traffic.db"
    csv_path = tmp_path / "violations.csv"
    csv_path.write_text(
        "ts,camera_id,lane_id,type,vehicle_class,confidence,bbox,details,snapshot\n"
        '2026-06-01T10:00:00+00:00,cam-1,north,RED_LIGHT,car,0.92,"[10, 20, 30, 40]","{""track_id"": 7}",/tmp/s1.jpg\n'
        "2026-06-01T10:01:00Z,,west,FOOTPATH,motorcycle,,,,\n",
        encoding="utf-8",
    )

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="violations",
        input_path=csv_path,
    )

    assert summary["dataset"] == "violations"
    assert summary["format"] == "csv"
    assert summary["inserted"] == 2
    assert summary["skipped"] == 0
    assert summary["errors"] == 0
    assert summary["dry_run"] is False
    assert summary["batches"] == 1

    rows = _query_all(db_path, "SELECT * FROM violations ORDER BY id")
    assert len(rows) == 2
    assert rows[0]["ts"] == "2026-06-01T10:00:00+00:00"
    assert rows[0]["camera_id"] == "cam-1"
    assert rows[0]["lane_id"] == "north"
    assert rows[0]["type"] == "RED_LIGHT"
    assert rows[0]["vehicle_class"] == "car"
    assert rows[0]["confidence"] == pytest.approx(0.92)
    assert json.loads(rows[0]["bbox"]) == [10, 20, 30, 40]
    assert json.loads(rows[0]["details"]) == {"track_id": 7}
    assert rows[0]["snapshot"] == "/tmp/s1.jpg"

    assert rows[1]["camera_id"] is None
    assert rows[1]["type"] == "FOOTPATH"
    assert rows[1]["confidence"] is None
    assert rows[1]["bbox"] is None
    assert rows[1]["details"] is None


def test_import_violations_ndjson(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    ndjson_path = tmp_path / "violations.ndjson"
    records = [
        {
            "ts": "2026-06-01T11:00:00+00:00",
            "camera_id": "cam-2",
            "lane_id": "south",
            "type": "RED_LIGHT",
            "vehicle_class": "truck",
            "confidence": 0.85,
            "bbox": [1, 2, 3, 4],
            "details": {"track_id": 12, "speed": 42},
            "snapshot": "/tmp/snap2.jpg",
        },
        {
            "ts": "2026-06-01T11:05:00Z",
            "type": "FOOTPATH",
        },
    ]
    ndjson_path.write_text("\n".join(json.dumps(r) for r in records) + "\n\n", encoding="utf-8")

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="violations",
        input_path=ndjson_path,
    )

    assert summary["format"] == "ndjson"
    assert summary["inserted"] == 2
    assert summary["skipped"] == 0
    assert summary["errors"] == 0

    rows = _query_all(db_path, "SELECT * FROM violations ORDER BY id")
    assert len(rows) == 2
    assert json.loads(rows[0]["bbox"]) == [1, 2, 3, 4]
    assert json.loads(rows[0]["details"]) == {"track_id": 12, "speed": 42}
    assert rows[1]["type"] == "FOOTPATH"
    assert rows[1]["lane_id"] is None


def test_import_signal_events_csv_and_jsonl(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    csv_path = tmp_path / "signals.csv"
    csv_path.write_text(
        "ts,lane_id,previous_state,new_state,reason,duration\n"
        "2026-06-01T12:00:00+00:00,north,RED,GREEN,demand,15.5\n"
        "2026-06-01T12:00:15+00:00,north,GREEN,YELLOW,timer,\n",
        encoding="utf-8",
    )
    jsonl_path = tmp_path / "signals.jsonl"
    jsonl_path.write_text(
        json.dumps(
            {
                "ts": "2026-06-01T12:00:18+00:00",
                "lane_id": "north",
                "previous_state": "YELLOW",
                "new_state": "RED",
                "reason": "clearance",
                "duration": 3,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    s1 = importer.import_telemetry(db_path=db_path, dataset="signal_events", input_path=csv_path)
    s2 = importer.import_telemetry(db_path=db_path, dataset="signal_events", input_path=jsonl_path)

    assert s1["inserted"] == 2
    assert s2["format"] == "ndjson"
    assert s2["inserted"] == 1

    rows = _query_all(db_path, "SELECT * FROM signal_events ORDER BY id")
    assert len(rows) == 3
    assert rows[0]["new_state"] == "GREEN"
    assert rows[0]["duration"] == pytest.approx(15.5)
    assert rows[1]["duration"] is None
    assert rows[2]["new_state"] == "RED"
    assert rows[2]["duration"] == pytest.approx(3.0)


def test_import_lane_metrics_csv_and_ndjson(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    csv_path = tmp_path / "metrics.csv"
    csv_path.write_text(
        "ts,lane_id,vehicle_count,density_level\n"
        "2026-06-01T13:00:00+00:00,north,6,MEDIUM\n"
        "2026-06-01T13:00:00+00:00,south,0,CLEAR\n",
        encoding="utf-8",
    )
    ndjson_path = tmp_path / "metrics.ndjson"
    ndjson_path.write_text(
        json.dumps(
            {
                "ts": "2026-06-01T13:01:00+00:00",
                "lane_id": "east",
                "vehicle_count": 12,
                "density_level": "HIGH",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    s1 = importer.import_telemetry(db_path=db_path, dataset="lane_metrics", input_path=csv_path)
    s2 = importer.import_telemetry(db_path=db_path, dataset="lane_metrics", input_path=ndjson_path)

    assert s1["inserted"] == 2
    assert s2["inserted"] == 1

    rows = _query_all(db_path, "SELECT * FROM lane_metrics ORDER BY id")
    assert [(r["lane_id"], r["vehicle_count"], r["density_level"]) for r in rows] == [
        ("north", 6, "MEDIUM"),
        ("south", 0, "CLEAR"),
        ("east", 12, "HIGH"),
    ]


# ---------------------------------------------------------------------------
# --dry-run no-write guarantee
# ---------------------------------------------------------------------------


def test_dry_run_does_not_create_or_modify_database(tmp_path: Path) -> None:
    # 1) Non-existent DB path must not even be created.
    fresh_db = tmp_path / "should_not_exist.db"
    csv_path = tmp_path / "metrics.csv"
    csv_path.write_text(
        "ts,lane_id,vehicle_count,density_level\n"
        "2026-06-01T14:00:00+00:00,north,5,LIGHT\n"
        "2026-06-01T14:01:00+00:00,south,3,LIGHT\n",
        encoding="utf-8",
    )

    summary = importer.import_telemetry(
        db_path=fresh_db,
        dataset="lane_metrics",
        input_path=csv_path,
        dry_run=True,
    )
    assert summary["dry_run"] is True
    assert summary["inserted"] == 0
    assert summary["valid"] == 2
    assert summary["skipped"] == 0
    assert summary["errors"] == 0
    assert summary["batches"] == 0
    assert not fresh_db.exists()

    # 2) Pre-existing DB must not have any rows added.
    existing_db = tmp_path / "existing.db"
    db = Database(existing_db)
    db.log_lane_metrics({"west": 1}, {"west": "CLEAR"})
    db.close()

    summary2 = importer.import_telemetry(
        db_path=existing_db,
        dataset="lane_metrics",
        input_path=csv_path,
        dry_run=True,
    )
    assert summary2["dry_run"] is True
    assert summary2["inserted"] == 0
    assert summary2["valid"] == 2
    assert len(_query_all(existing_db, "SELECT * FROM lane_metrics")) == 1


# ---------------------------------------------------------------------------
# Malformed row handling: fail-fast vs --skip-invalid
# ---------------------------------------------------------------------------


def test_fail_fast_rolls_back_across_batches(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    csv_path = tmp_path / "bad_metrics.csv"
    # Row 1 and 2 form batch 1 (batch_size=2); row 3 is invalid in batch 2.
    csv_path.write_text(
        "ts,lane_id,vehicle_count,density_level\n"
        "2026-06-01T15:00:00+00:00,north,4,LIGHT\n"
        "2026-06-01T15:01:00+00:00,south,2,CLEAR\n"
        "2026-06-01T15:02:00+00:00,east,-5,HIGH\n"
        "2026-06-01T15:03:00+00:00,west,1,CLEAR\n",
        encoding="utf-8",
    )

    with pytest.raises(importer.ImportValidationError) as exc_info:
        importer.import_telemetry(
            db_path=db_path,
            dataset="lane_metrics",
            input_path=csv_path,
            batch_size=2,
            skip_invalid=False,
        )

    assert exc_info.value.line == 4
    assert exc_info.value.summary is not None
    assert exc_info.value.summary["inserted"] == 0
    assert exc_info.value.summary["errors"] == 1
    assert _query_all(db_path, "SELECT * FROM lane_metrics") == []


def test_skip_invalid_csv_imports_valid_rows_and_reports_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    csv_path = tmp_path / "mixed_violations.csv"
    csv_path.write_text(
        "ts,lane_id,type,confidence,bbox,details\n"
        '2026-06-01T16:00:00+00:00,north,RED_LIGHT,0.9,"[1,2,3,4]","{""k"":1}"\n'
        "not-a-timestamp,north,RED_LIGHT,0.5,,\n"
        "2026-06-01T16:01:00+00:00,south,,0.5,,\n"
        "2026-06-01T16:02:00+00:00,east,FOOTPATH,1.5,,\n"
        '2026-06-01T16:03:00+00:00,west,FOOTPATH,0.7,"not-json",\n'
        "2026-06-01T16:04:00+00:00,north,RED_LIGHT,0.8,,,extra_col\n"
        "2026-06-01T16:05:00+00:00,west,FOOTPATH,0.75,,\n",
        encoding="utf-8",
    )

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="violations",
        input_path=csv_path,
        skip_invalid=True,
    )

    assert summary["inserted"] == 2
    assert summary["skipped"] == 5
    assert summary["errors"] == 5
    assert len(summary["error_details"]) == 5
    assert [e["line"] for e in summary["error_details"]] == [3, 4, 5, 6, 7]

    rows = _query_all(db_path, "SELECT ts, type FROM violations ORDER BY id")
    assert rows == [
        {"ts": "2026-06-01T16:00:00+00:00", "type": "RED_LIGHT"},
        {"ts": "2026-06-01T16:05:00+00:00", "type": "FOOTPATH"},
    ]


def test_skip_invalid_ndjson_handles_syntax_and_type_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    ndjson_path = tmp_path / "mixed_metrics.ndjson"
    lines = [
        json.dumps({"ts": "2026-06-01T17:00:00+00:00", "lane_id": "north", "vehicle_count": 3}),
        "{broken json",
        json.dumps([1, 2, 3]),
        json.dumps({"ts": "2026-06-01T17:01:00+00:00", "lane_id": "north", "vehicle_count": True}),
        json.dumps({"ts": "2026-06-01T17:02:00+00:00", "lane_id": "north", "vehicle_count": 2.5}),
        json.dumps({"ts": "2026-06-01T17:03:00+00:00", "lane_id": "south", "vehicle_count": 8, "density_level": "HIGH"}),
    ]
    ndjson_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="lane_metrics",
        input_path=ndjson_path,
        skip_invalid=True,
    )

    assert summary["inserted"] == 2
    assert summary["skipped"] == 4
    assert summary["errors"] == 4
    assert [e["line"] for e in summary["error_details"]] == [2, 3, 4, 5]

    rows = _query_all(db_path, "SELECT lane_id, vehicle_count FROM lane_metrics ORDER BY id")
    assert rows == [
        {"lane_id": "north", "vehicle_count": 3},
        {"lane_id": "south", "vehicle_count": 8},
    ]


# ---------------------------------------------------------------------------
# Batching & format resolution
# ---------------------------------------------------------------------------


def test_batching_splits_inserts_according_to_batch_size(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    ndjson_path = tmp_path / "events.ndjson"
    lines = [
        json.dumps(
            {
                "ts": f"2026-06-01T18:00:0{i}+00:00",
                "lane_id": "north",
                "new_state": "GREEN" if i % 2 == 0 else "RED",
                "duration": i * 2.0,
            }
        )
        for i in range(5)
    ]
    ndjson_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="signal_events",
        input_path=ndjson_path,
        batch_size=2,
    )

    assert summary["inserted"] == 5
    assert summary["batches"] == 3
    assert len(_query_all(db_path, "SELECT id FROM signal_events")) == 5


def test_batching_with_skip_invalid(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    ndjson_path = tmp_path / "events_mixed.ndjson"
    lines = [
        json.dumps({"ts": "2026-06-01T18:00:00+00:00", "lane_id": "north", "new_state": "GREEN"}),
        json.dumps({"ts": "2026-06-01T18:00:01+00:00", "lane_id": "north", "new_state": "YELLOW", "duration": -1}),
        json.dumps({"ts": "2026-06-01T18:00:02+00:00", "lane_id": "north", "new_state": "RED"}),
        json.dumps({"ts": "2026-06-01T18:00:03+00:00", "lane_id": "south", "new_state": "GREEN"}),
        "{invalid",
        json.dumps({"ts": "2026-06-01T18:00:04+00:00", "lane_id": "south", "new_state": "YELLOW"}),
        json.dumps({"ts": "2026-06-01T18:00:05+00:00", "lane_id": "south", "new_state": "RED"}),
    ]
    ndjson_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="signal_events",
        input_path=ndjson_path,
        batch_size=2,
        skip_invalid=True,
    )

    assert summary["inserted"] == 5
    assert summary["skipped"] == 2
    assert summary["errors"] == 2
    assert summary["batches"] == 3
    assert len(_query_all(db_path, "SELECT id FROM signal_events")) == 5


def test_csv_missing_required_header_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    csv_path = tmp_path / "missing_header.csv"
    csv_path.write_text("ts,lane_id\n2026-06-01T18:00:00+00:00,north\n", encoding="utf-8")

    with pytest.raises(importer.TelemetryImportError, match="missing required column"):
        importer.import_telemetry(
            db_path=db_path,
            dataset="lane_metrics",
            input_path=csv_path,
        )


def test_format_override_and_unknown_extension_error(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.db"
    data_path = tmp_path / "telemetry.dat"
    data_path.write_text(
        json.dumps({"ts": "2026-06-01T19:00:00+00:00", "lane_id": "east", "vehicle_count": 1}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(importer.TelemetryImportError, match="cannot infer format"):
        importer.import_telemetry(db_path=db_path, dataset="lane_metrics", input_path=data_path, fmt="auto")

    summary = importer.import_telemetry(
        db_path=db_path,
        dataset="lane_metrics",
        input_path=data_path,
        fmt="ndjson",
    )
    assert summary["format"] == "ndjson"
    assert summary["inserted"] == 1


# ---------------------------------------------------------------------------
# CLI exit codes and output modes
# ---------------------------------------------------------------------------


def test_cli_json_output_and_exit_codes(tmp_path: Path) -> None:
    db_path = tmp_path / "cli.db"
    csv_path = tmp_path / "metrics.csv"
    csv_path.write_text(
        "ts,lane_id,vehicle_count,density_level\n"
        "2026-06-01T20:00:00+00:00,north,7,MEDIUM\n"
        "2026-06-01T20:01:00+00:00,south,bad_int,LIGHT\n",
        encoding="utf-8",
    )

    # 1) Fail-fast returns exit code 1 and writes nothing.
    fail_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--db",
            str(db_path),
            "--dataset",
            "lane_metrics",
            "--input",
            str(csv_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1
    fail_payload = json.loads(fail_proc.stdout)
    assert fail_payload["inserted"] == 0
    assert fail_payload["errors"] == 1
    assert fail_payload["dry_run"] is False

    # 2) --skip-invalid returns exit code 0 and imports valid row.
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--db",
            str(db_path),
            "--dataset",
            "lane_metrics",
            "--input",
            str(csv_path),
            "--skip-invalid",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    ok_payload = json.loads(ok_proc.stdout)
    assert ok_payload["inserted"] == 1
    assert ok_payload["skipped"] == 1
    assert ok_payload["errors"] == 1
    assert ok_payload["dry_run"] is False

    # 3) --dry-run returns exit code 0 and reports dry_run=True, inserted=0.
    dry_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--db",
            str(db_path),
            "--dataset",
            "lane_metrics",
            "--input",
            str(csv_path),
            "--skip-invalid",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_proc.returncode == 0
    dry_payload = json.loads(dry_proc.stdout)
    assert dry_payload["dry_run"] is True
    assert dry_payload["inserted"] == 0
    assert dry_payload["skipped"] == 1

    # 4) Invalid CLI arguments (batch-size <= 0) exit with code 2.
    bad_args_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--db",
            str(db_path),
            "--dataset",
            "lane_metrics",
            "--input",
            str(csv_path),
            "--batch-size",
            "0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_args_proc.returncode == 2

    # 5) Missing input file exits with code 1.
    missing_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--db",
            str(db_path),
            "--dataset",
            "lane_metrics",
            "--input",
            str(tmp_path / "does_not_exist.csv"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_proc.returncode == 1
    assert "does not exist" in missing_proc.stderr


def test_cli_human_summary_via_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "human.db"
    csv_path = tmp_path / "signals.csv"
    csv_path.write_text(
        "ts,lane_id,new_state\n"
        "2026-06-01T21:00:00+00:00,north,GREEN\n",
        encoding="utf-8",
    )

    exit_code = importer.main(
        [
            "--db",
            str(db_path),
            "--dataset",
            "signal_events",
            "--input",
            str(csv_path),
        ]
    )
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "dataset=signal_events" in out
    assert "inserted=1" in out
    assert "skipped=0" in out
    assert "errors=0" in out
    assert "dry_run=False" in out
