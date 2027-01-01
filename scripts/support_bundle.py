"""Diagnostic support-bundle exporter CLI for customer and SRE troubleshooting.

Collects safe, redacted diagnostic artifacts into a ``.tar.gz`` archive (or a
``--dry-run`` manifest JSON) using only the Python standard library:

- ``manifest.json``: UTC timestamp, bundle version, included files, and skipped inputs
- ``system_info.json``: Python version, OS/platform, CPU count, redacted ``TRAFFIC_*`` env
- ``config_redacted.json``: ``--config`` JSON (if present) with secrets/credentials redacted
- ``db_summary.json``: read-only SQLite table names, row counts, journal mode, quick_check, size
- ``logs/<name>``: scrubbed tail of last ``--max-log-lines`` lines from optional ``--log-file``

Usage::

    python scripts/support_bundle.py --output bundle.tar.gz \\
        --config config/system_config.json \\
        --db data/traffic.db \\
        --log-file logs/traffic.log

    python scripts/support_bundle.py --dry-run --json \\
        --config config/system_config.json
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import re
import sqlite3
import sys
import tarfile
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BUNDLE_VERSION = "1.0"
REDACTED = "[REDACTED]"
DEFAULT_MAX_LOG_LINES = 200

# Matches key/variable names that hold secrets or credentials while avoiding
# non-secret boolean/config flags such as TRAFFIC_COOKIE_SECURE.
_SECRET_KEY_RE = re.compile(
    r"(?i)"
    r"(?:secret|pass(?:word|wd)?|pwd|token|api[_-]?key|private[_-]?key|"
    r"access[_-]?key|signing[_-]?key|auth(?:orization)?|credential|bearer|jwt|"
    r"dsn|connection[_-]?string|(?:^|[_-])key(?:s)?$)"
)

# URLs with embedded userinfo credentials, e.g. rtsp://admin:pass@10.0.0.1:554/stream
_URL_CREDENTIALS_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s]+)@"
)

# HTTP Authorization-style schemes in free text / headers
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(Bearer|Basic|Token)\s+([A-Za-z0-9._~+/=-]{4,})"
)

# Header-style secrets such as X-API-Key: <val> or X-CSRF-Token: <val>
_HEADER_SECRET_RE = re.compile(
    r"(?i)(\b(?:X-API-Key|X-Auth-Token|X-CSRF-Token)\s*:\s*)([^\s,;\"']+)"
)

# Query-string secret parameters such as ?api_key=abc&token=xyz
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|token|secret|password|passwd|pwd|auth|key)=)([^&\s\"']+)"
)

# Quoted key-value secret assignments in logs or serialized payloads
_QUOTED_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"([\"']?[A-Za-z0-9_.-]*(?:secret|pass(?:word|wd)?|pwd|token|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|signing[_-]?key|auth(?:orization)?|credential)"
    r"[A-Za-z0-9_.-]*[\"']?\s*[:=]\s*)"
    r"([\"'])(?:\\.|[^\"'\\])*\2"
)

# Unquoted key-value secret assignments in logs (e.g. password=abc, TRAFFIC_API_KEY=xyz)
_UNQUOTED_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"(\b[A-Za-z0-9_.-]*(?:secret|pass(?:word|wd)?|pwd|token|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|signing[_-]?key|auth(?:orization)?|credential)"
    r"[A-Za-z0-9_.-]*\s*[:=]\s*)"
    r"(?!\[REDACTED\]|(?:Bearer|Basic|Token)\s+\[REDACTED\])"
    r"([^\s,;\"'}\]]+)"
)


def scrub_text(text: str) -> str:
    """Scrub embedded credentials, tokens, and secret assignments from text."""
    if not text:
        return text
    result = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}@", text)
    result = _AUTH_SCHEME_RE.sub(rf"\1 {REDACTED}", result)
    result = _HEADER_SECRET_RE.sub(rf"\1{REDACTED}", result)
    result = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", result)
    result = _QUOTED_KV_SECRET_RE.sub(rf"\1\2{REDACTED}\2", result)
    result = _UNQUOTED_KV_SECRET_RE.sub(rf"\1{REDACTED}", result)
    return result


def redact_value(key: str, val: Any) -> Any:
    """Recursively redact sensitive configuration, environment, or structured values.

    - Dicts and lists are traversed recursively.
    - Non-empty values associated with secret-like keys are replaced with ``[REDACTED]``.
    - String values are scrubbed for embedded URL credentials, tokens, and secret assignments.
    """
    if isinstance(val, Mapping):
        return {str(k): redact_value(str(k), v) for k, v in val.items()}
    if isinstance(val, list):
        return [redact_value(key, item) for item in val]
    if isinstance(val, tuple):
        return [redact_value(key, item) for item in val]

    if key and _SECRET_KEY_RE.search(str(key)):
        if val is None or val == "":
            return val
        return REDACTED

    if isinstance(val, str):
        return scrub_text(val)

    return val


def _collect_system_info(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Collect runtime/platform metadata and redacted ``TRAFFIC_*`` environment variables."""
    source_env = os.environ if env is None else env
    traffic_env: dict[str, Any] = {}
    for key in sorted(source_env):
        if key.startswith("TRAFFIC_"):
            traffic_env[key] = redact_value(key, source_env[key])

    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "env": traffic_env,
    }


def _collect_config_redacted(config_path: Path) -> dict[str, Any]:
    """Load a JSON config file and redact all sensitive keys and embedded credentials."""
    try:
        raw = config_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "source": config_path.name,
            "error": f"failed to load config: {exc}",
        }

    if isinstance(parsed, Mapping):
        return redact_value("", parsed)
    return {"value": redact_value("", parsed)}


def _quote_sqlite_ident(name: str) -> str:
    """Quote a SQLite identifier safely for PRAGMA/COUNT queries."""
    return '"' + name.replace('"', '""') + '"'


def _collect_db_summary(db_path: Path) -> dict[str, Any]:
    """Collect read-only SQLite diagnostics without reading or dumping any row data."""
    file_size = db_path.stat().st_size
    summary: dict[str, Any] = {
        "file_name": db_path.name,
        "file_size_bytes": file_size,
    }

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        cur = conn.cursor()

        jm_row = cur.execute("PRAGMA journal_mode").fetchone()
        summary["journal_mode"] = jm_row[0] if jm_row else None

        qc_rows = cur.execute("PRAGMA quick_check").fetchall()
        summary["quick_check"] = [row[0] for row in qc_rows]

        table_rows = cur.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        tables = [row[0] for row in table_rows]
        row_counts: dict[str, int] = {}
        for table in tables:
            quoted = _quote_sqlite_ident(table)
            count_row = cur.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            row_counts[table] = int(count_row[0]) if count_row else 0

        summary["tables"] = tables
        summary["row_counts"] = row_counts
    except sqlite3.Error as exc:
        summary["error"] = f"sqlite diagnostic failed: {exc}"
    finally:
        if conn is not None:
            conn.close()

    return summary


def _collect_log_tail(log_path: Path, max_log_lines: int) -> str:
    """Return the scrubbed tail of up to ``max_log_lines`` lines from ``log_path``."""
    limit = max(0, int(max_log_lines))
    if limit == 0:
        return ""
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        tail_lines = deque(fh, maxlen=limit)
    return "".join(scrub_text(line) for line in tail_lines)


def _normalize_log_paths(
    log_file: str | Path | Sequence[str | Path] | None,
) -> list[Path]:
    """Normalize single or multiple log file arguments into a list of Paths."""
    if log_file is None:
        return []
    if isinstance(log_file, (str, Path)):
        return [Path(log_file)]
    return [Path(p) for p in log_file if p is not None]


def _encode_json(payload: Any) -> bytes:
    """Serialize a JSON payload deterministically as UTF-8 bytes."""
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def collect_bundle_files(
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    log_file: str | Path | Sequence[str | Path] | None = None,
    max_log_lines: int = DEFAULT_MAX_LOG_LINES,
    env: Mapping[str, str] | None = None,
) -> dict[str, bytes]:
    """Collect all diagnostic bundle files as a mapping of archive path to bytes.

    Always includes ``manifest.json`` and ``system_info.json``. Optional inputs
    (``config_path``, ``db_path``, ``log_file``) are included when present and
    recorded under ``skipped`` in ``manifest.json`` when omitted or missing.
    """
    files: dict[str, bytes] = {}
    skipped: list[dict[str, str]] = []

    files["system_info.json"] = _encode_json(_collect_system_info(env=env))

    if config_path is not None:
        cfg = Path(config_path)
        if cfg.is_file():
            files["config_redacted.json"] = _encode_json(_collect_config_redacted(cfg))
        else:
            skipped.append({"artifact": "config_redacted.json", "reason": "not_found"})

    if db_path is not None:
        db = Path(db_path)
        if db.is_file():
            files["db_summary.json"] = _encode_json(_collect_db_summary(db))
        else:
            skipped.append({"artifact": "db_summary.json", "reason": "not_found"})

    used_log_names: set[str] = set()
    for lp in _normalize_log_paths(log_file):
        safe_name = lp.name or "log.txt"
        if not lp.is_file():
            skipped.append({"artifact": f"logs/{safe_name}", "reason": "not_found"})
            continue

        arcname = f"logs/{safe_name}"
        if arcname in used_log_names:
            stem = lp.stem or "log"
            suffix = lp.suffix
            idx = 2
            while f"logs/{stem}_{idx}{suffix}" in used_log_names:
                idx += 1
            arcname = f"logs/{stem}_{idx}{suffix}"
        used_log_names.add(arcname)

        try:
            tail = _collect_log_tail(lp, max_log_lines=max_log_lines)
            files[arcname] = tail.encode("utf-8")
        except OSError as exc:
            skipped.append({"artifact": arcname, "reason": f"read_error: {exc}"})

    included_files = sorted([*files.keys(), "manifest.json"])
    manifest: dict[str, Any] = {
        "bundle_version": BUNDLE_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "included_files": included_files,
        "skipped": skipped,
    }
    files["manifest.json"] = _encode_json(manifest)

    return dict(sorted(files.items()))


def write_support_bundle(
    output_path: str | Path,
    files: Mapping[str, bytes],
) -> Path:
    """Write collected bundle files into a gzip-compressed tar archive."""
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    mtime = int(datetime.now(timezone.utc).timestamp())

    with tarfile.open(destination, mode="w:gz") as tar:
        for arcname in sorted(files):
            payload = files[arcname]
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(payload))

    return destination


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="support_bundle",
        description="Export a redacted diagnostic support bundle (.tar.gz) for troubleshooting.",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=str,
        default=None,
        help="Path to write the .tar.gz support bundle (required unless --dry-run).",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Optional path to system_config.json to redact and include.",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Optional path to SQLite database to inspect read-only.",
    )
    parser.add_argument(
        "--log-file",
        action="append",
        default=None,
        help="Optional path to a log file to tail and scrub (may be repeated).",
    )
    parser.add_argument(
        "--max-log-lines",
        type=int,
        default=DEFAULT_MAX_LOG_LINES,
        help=f"Maximum number of tail lines per log file (default: {DEFAULT_MAX_LOG_LINES}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect diagnostics and print manifest without writing a .tar.gz archive.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the diagnostic support-bundle exporter."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.max_log_lines < 0:
        print("error: --max-log-lines must be >= 0", file=sys.stderr)
        return 2

    if not args.dry_run and not args.output:
        print("error: --output is required unless --dry-run is specified", file=sys.stderr)
        return 2

    files = collect_bundle_files(
        config_path=args.config,
        db_path=args.db,
        log_file=args.log_file,
        max_log_lines=args.max_log_lines,
    )
    manifest = json.loads(files["manifest.json"].decode("utf-8"))

    if args.dry_run:
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0

    out_path = write_support_bundle(args.output, files)
    if args.as_json:
        result = {
            "output": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "manifest": manifest,
        }
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"Support bundle written to {out_path} "
            f"({len(manifest['included_files'])} files, {out_path.stat().st_size} bytes)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
