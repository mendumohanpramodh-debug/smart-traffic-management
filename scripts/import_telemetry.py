"""Validated CSV and NDJSON bulk telemetry importer CLI.

Imports ``violations``, ``signal_events``, and ``lane_metrics`` records from
``.csv`` or ``.ndjson``/``.jsonl`` files into the SQLite database (auto-initializing
the schema via ``core.db.Database``).

Examples:
    python scripts/import_telemetry.py \\
        --db data/traffic.db --dataset violations --input violations.csv
    python scripts/import_telemetry.py \\
        --db data/traffic.db --dataset lane_metrics --input metrics.ndjson --dry-run --json
    python scripts/import_telemetry.py \\
        --db data/traffic.db --dataset signal_events --input events.jsonl --skip-invalid
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import Database  # noqa: E402

DATASETS = ("violations", "signal_events", "lane_metrics")
FORMATS = ("auto", "csv", "ndjson")
DEFAULT_DB_PATH = "data/traffic.db"
DEFAULT_BATCH_SIZE = 500


class TelemetryImportError(Exception):
    """Base error for telemetry import failures."""


class ImportValidationError(TelemetryImportError):
    """Raised when a telemetry row fails validation in fail-fast mode."""

    def __init__(self, line: int, message: str, *, summary: dict[str, Any] | None = None) -> None:
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.detail = message
        self.summary = summary


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip() == "":
        return True
    return False


def _parse_required_str(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if _is_missing(value):
        raise ValueError(f"missing required field '{field}'")
    if not isinstance(value, str):
        raise ValueError(f"field '{field}' must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"missing required field '{field}'")
    return cleaned


def _parse_optional_str(record: dict[str, Any], field: str) -> str | None:
    value = record.get(field)
    if _is_missing(value):
        return None
    if not isinstance(value, str):
        raise ValueError(f"field '{field}' must be a string")
    return value.strip()


def _parse_timestamp(record: dict[str, Any], field: str = "ts") -> str:
    raw = _parse_required_str(record, field)
    try:
        datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"field '{field}' is not a valid ISO-8601 timestamp: {raw!r}") from exc
    return raw


def _parse_optional_float(
    record: dict[str, Any],
    field: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    value = record.get(field)
    if _is_missing(value):
        return None
    if isinstance(value, bool):
        raise ValueError(f"field '{field}' must be a number, got boolean")
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError as exc:
            raise ValueError(f"field '{field}' must be a float: {value!r}") from exc
    else:
        raise ValueError(f"field '{field}' must be a number")

    if not math.isfinite(parsed):
        raise ValueError(f"field '{field}' must be a finite number")
    if min_value is not None and parsed < min_value:
        raise ValueError(f"field '{field}' must be >= {min_value}, got {parsed}")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"field '{field}' must be <= {max_value}, got {parsed}")
    return parsed


def _parse_required_int(
    record: dict[str, Any],
    field: str,
    *,
    min_value: int | None = None,
) -> int:
    value = record.get(field)
    if _is_missing(value):
        raise ValueError(f"missing required field '{field}'")
    if isinstance(value, bool):
        raise ValueError(f"field '{field}' must be an integer, got boolean")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            parsed = int(text)
        except ValueError as exc:
            raise ValueError(f"field '{field}' must be an integer: {value!r}") from exc
    else:
        raise ValueError(f"field '{field}' must be an integer")

    if min_value is not None and parsed < min_value:
        raise ValueError(f"field '{field}' must be >= {min_value}, got {parsed}")
    return parsed


def _parse_optional_bbox(record: dict[str, Any], field: str = "bbox") -> str | None:
    value = record.get(field)
    if _is_missing(value):
        return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"field '{field}' contains invalid JSON: {exc.msg}") from exc
    else:
        parsed = value

    if not isinstance(parsed, list):
        raise ValueError(f"field '{field}' must be a JSON array of numbers")
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            raise ValueError(f"field '{field}' must contain only finite numbers")
    return json.dumps(parsed)


def _parse_optional_details(record: dict[str, Any], field: str = "details") -> str | None:
    value = record.get(field)
    if _is_missing(value):
        return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"field '{field}' contains invalid JSON: {exc.msg}") from exc
    else:
        parsed = value

    if not isinstance(parsed, dict):
        raise ValueError(f"field '{field}' must be a JSON object")
    return json.dumps(parsed)


def validate_violation(record: dict[str, Any]) -> tuple[Any, ...]:
    ts = _parse_timestamp(record, "ts")
    camera_id = _parse_optional_str(record, "camera_id")
    lane_id = _parse_optional_str(record, "lane_id")
    violation_type = _parse_required_str(record, "type")
    vehicle_class = _parse_optional_str(record, "vehicle_class")
    confidence = _parse_optional_float(record, "confidence", min_value=0.0, max_value=1.0)
    bbox = _parse_optional_bbox(record, "bbox")
    details = _parse_optional_details(record, "details")
    snapshot = _parse_optional_str(record, "snapshot")
    return (ts, camera_id, lane_id, violation_type, vehicle_class, confidence, bbox, details, snapshot)


def validate_signal_event(record: dict[str, Any]) -> tuple[Any, ...]:
    ts = _parse_timestamp(record, "ts")
    lane_id = _parse_required_str(record, "lane_id")
    previous_state = _parse_optional_str(record, "previous_state")
    new_state = _parse_required_str(record, "new_state")
    reason = _parse_optional_str(record, "reason")
    duration = _parse_optional_float(record, "duration", min_value=0.0)
    return (ts, lane_id, previous_state, new_state, reason, duration)


def validate_lane_metric(record: dict[str, Any]) -> tuple[Any, ...]:
    ts = _parse_timestamp(record, "ts")
    lane_id = _parse_required_str(record, "lane_id")
    vehicle_count = _parse_required_int(record, "vehicle_count", min_value=0)
    density_level = _parse_optional_str(record, "density_level")
    return (ts, lane_id, vehicle_count, density_level)


DATASET_SPECS: dict[str, dict[str, Any]] = {
    "violations": {
        "required_fields": ("ts", "type"),
        "insert_sql": (
            "INSERT INTO violations "
            "(ts, camera_id, lane_id, type, vehicle_class, confidence, bbox, details, snapshot) "
            "VALUES (?,?,?,?,?,?,?,?,?)"
        ),
        "validator": validate_violation,
    },
    "signal_events": {
        "required_fields": ("ts", "lane_id", "new_state"),
        "insert_sql": (
            "INSERT INTO signal_events "
            "(ts, lane_id, previous_state, new_state, reason, duration) "
            "VALUES (?,?,?,?,?,?)"
        ),
        "validator": validate_signal_event,
    },
    "lane_metrics": {
        "required_fields": ("ts", "lane_id", "vehicle_count"),
        "insert_sql": (
            "INSERT INTO lane_metrics "
            "(ts, lane_id, vehicle_count, density_level) "
            "VALUES (?,?,?,?)"
        ),
        "validator": validate_lane_metric,
    },
}


def resolve_format(input_path: Path, fmt: str) -> str:
    if fmt in ("csv", "ndjson"):
        return fmt
    if fmt != "auto":
        raise TelemetryImportError(f"unsupported format: {fmt!r}")
    suffix = input_path.suffix.lower()
    if suffix == ".csv":
        return "csv"
    if suffix in (".ndjson", ".jsonl"):
        return "ndjson"
    raise TelemetryImportError(
        f"cannot infer format from extension {suffix!r} for {input_path}; "
        "specify --format csv or --format ndjson"
    )


def _iter_csv_records(
    input_path: Path,
    required_fields: Sequence[str],
) -> Iterator[tuple[int, dict[str, Any] | None, str | None]]:
    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return
        fieldnames = [name.strip() if name is not None else "" for name in reader.fieldnames]
        reader.fieldnames = fieldnames
        missing_headers = [field for field in required_fields if field not in fieldnames]
        if missing_headers:
            raise TelemetryImportError(
                f"CSV header is missing required column(s): {', '.join(missing_headers)}"
            )
        for line_no, row in enumerate(reader, start=2):
            if None in row:
                yield line_no, None, "row has more columns than the CSV header"
                continue
            # Skip completely blank lines in CSV files.
            if all(_is_missing(val) for val in row.values()):
                continue
            yield line_no, row, None


def _iter_ndjson_records(
    input_path: Path,
) -> Iterator[tuple[int, dict[str, Any] | None, str | None]]:
    with input_path.open("r", encoding="utf-8-sig") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                yield line_no, None, f"malformed JSON: {exc.msg}"
                continue
            if not isinstance(parsed, dict):
                yield line_no, None, "NDJSON line must decode to a JSON object"
                continue
            yield line_no, parsed, None


def import_telemetry(
    *,
    db_path: str | Path,
    dataset: str,
    input_path: str | Path,
    fmt: str = "auto",
    batch_size: int = DEFAULT_BATCH_SIZE,
    dry_run: bool = False,
    skip_invalid: bool = False,
) -> dict[str, Any]:
    """Validate and bulk-import telemetry rows into SQLite.

    Returns a structured summary dictionary containing ``inserted``, ``skipped``,
    ``errors``, ``dry_run`` and supporting metadata.
    """
    if dataset not in DATASET_SPECS:
        raise TelemetryImportError(f"unsupported dataset: {dataset!r}")
    if batch_size < 1:
        raise TelemetryImportError(f"batch_size must be >= 1, got {batch_size}")

    src = Path(input_path)
    if not src.exists():
        raise TelemetryImportError(f"input file does not exist: {src}")
    if not src.is_file():
        raise TelemetryImportError(f"input path is not a file: {src}")

    resolved_format = resolve_format(src, fmt)
    spec = DATASET_SPECS[dataset]
    validator: Callable[[dict[str, Any]], tuple[Any, ...]] = spec["validator"]
    insert_sql: str = spec["insert_sql"]
    required_fields: Sequence[str] = spec["required_fields"]

    summary: dict[str, Any] = {
        "dataset": dataset,
        "format": resolved_format,
        "input": str(src),
        "db": str(db_path),
        "batch_size": batch_size,
        "batches": 0,
        "valid": 0,
        "inserted": 0,
        "skipped": 0,
        "errors": 0,
        "dry_run": bool(dry_run),
        "error_details": [],
    }

    if resolved_format == "csv":
        records = _iter_csv_records(src, required_fields)
    else:
        records = _iter_ndjson_records(src)

    def _validated_rows() -> Iterator[tuple[Any, ...]]:
        for line_no, record, parse_error in records:
            if parse_error is not None:
                summary["errors"] += 1
                summary["error_details"].append({"line": line_no, "error": parse_error})
                if skip_invalid:
                    summary["skipped"] += 1
                    continue
                raise ImportValidationError(line_no, parse_error, summary=summary)

            assert record is not None
            try:
                row = validator(record)
            except ValueError as exc:
                msg = str(exc)
                summary["errors"] += 1
                summary["error_details"].append({"line": line_no, "error": msg})
                if skip_invalid:
                    summary["skipped"] += 1
                    continue
                raise ImportValidationError(line_no, msg, summary=summary) from exc

            summary["valid"] += 1
            yield row

    if dry_run:
        # Strict no-write guarantee: never open or modify the SQLite database.
        for _ in _validated_rows():
            pass
        return summary

    db = Database(db_path)
    try:
        batch: list[tuple[Any, ...]] = []
        if skip_invalid:
            # Commit each batch transactionally so valid batches persist cleanly.
            for row in _validated_rows():
                batch.append(row)
                if len(batch) >= batch_size:
                    with db._connect() as conn:
                        conn.executemany(insert_sql, batch)
                    summary["inserted"] += len(batch)
                    summary["batches"] += 1
                    batch.clear()
            if batch:
                with db._connect() as conn:
                    conn.executemany(insert_sql, batch)
                summary["inserted"] += len(batch)
                summary["batches"] += 1
                batch.clear()
        else:
            # Fail-fast mode: execute in bounded batches inside a single transaction
            # so any mid-file validation error rolls back all prior batches cleanly.
            with db._connect() as conn:
                pending_inserted = 0
                pending_batches = 0
                for row in _validated_rows():
                    batch.append(row)
                    if len(batch) >= batch_size:
                        conn.executemany(insert_sql, batch)
                        pending_inserted += len(batch)
                        pending_batches += 1
                        batch.clear()
                if batch:
                    conn.executemany(insert_sql, batch)
                    pending_inserted += len(batch)
                    pending_batches += 1
                    batch.clear()
            summary["inserted"] = pending_inserted
            summary["batches"] = pending_batches

        if summary["inserted"] > 0:
            db._invalidate_summary_cache()
    except sqlite3.Error as exc:
        raise TelemetryImportError(f"database error: {exc}") from exc
    finally:
        db.close()

    return summary


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import validated CSV or NDJSON telemetry data into SQLite.",
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help=f"Path to SQLite database file (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--dataset",
        required=True,
        choices=DATASETS,
        help="Target telemetry dataset table.",
    )
    parser.add_argument(
        "--input",
        required=True,
        dest="input_path",
        help="Path to input .csv, .ndjson, or .jsonl file.",
    )
    parser.add_argument(
        "--format",
        default="auto",
        choices=FORMATS,
        dest="fmt",
        help="Input file format (default: auto).",
    )
    parser.add_argument(
        "--batch-size",
        type=_positive_int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Number of rows per batched insert (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate input without writing to the database.",
    )
    parser.add_argument(
        "--skip-invalid",
        action="store_true",
        help="Skip malformed rows instead of failing fast.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print structured JSON summary to stdout.",
    )
    return parser


def _format_human_summary(summary: dict[str, Any]) -> str:
    mode = "dry-run" if summary["dry_run"] else "import"
    return (
        f"[{mode}] dataset={summary['dataset']} format={summary['format']} "
        f"inserted={summary['inserted']} skipped={summary['skipped']} "
        f"errors={summary['errors']} batches={summary['batches']} dry_run={summary['dry_run']}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        summary = import_telemetry(
            db_path=args.db,
            dataset=args.dataset,
            input_path=args.input_path,
            fmt=args.fmt,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            skip_invalid=args.skip_invalid,
        )
    except ImportValidationError as exc:
        if args.as_json:
            payload = exc.summary or {
                "dataset": args.dataset,
                "inserted": 0,
                "skipped": 0,
                "errors": 1,
                "dry_run": bool(args.dry_run),
                "error_details": [{"line": exc.line, "error": exc.detail}],
            }
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except (TelemetryImportError, OSError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "dataset": args.dataset,
                        "inserted": 0,
                        "skipped": 0,
                        "errors": 1,
                        "dry_run": bool(args.dry_run),
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(summary, indent=2))
    else:
        print(_format_human_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
