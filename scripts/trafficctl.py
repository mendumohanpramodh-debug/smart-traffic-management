#!/usr/bin/env python3
"""Unified operator & developer CLI for the Smart Traffic Management server.

Uses Python standard library modules only so it can be run on any operator
workstation or container without installing OpenCV, PyYAML, or ML weights.

Examples:
    python scripts/trafficctl.py health
    python scripts/trafficctl.py --base-url http://127.0.0.1:5000 status
    python scripts/trafficctl.py stats --compact
    python scripts/trafficctl.py violations --limit 20 --lane north --type red_light
    python scripts/trafficctl.py override --lane north --duration 30 --reason "ambulance"
    python scripts/trafficctl.py export --dataset violations --format csv --output out.csv
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:5000"
DEFAULT_TIMEOUT = 10.0
ENV_BASE_URL = "TRAFFIC_BASE_URL"
ENV_API_KEY = "TRAFFIC_API_KEY"
USER_AGENT = "trafficctl/1.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


class CLIError(Exception):
    """Actionable CLI error that should be reported cleanly to stderr."""

    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def _redact_secret(text: str, secret: str | None) -> str:
    """Ensure API keys never appear in stdout or stderr messages."""
    if not text or not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _normalize_base_url(base_url: str) -> str:
    """Validate and normalize the server base URL."""
    cleaned = base_url.strip()
    if not cleaned:
        raise CLIError("Base URL must not be empty.", exit_code=EXIT_USAGE)
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise CLIError(
            f"Invalid --base-url {cleaned!r}: expected an http:// or https:// URL.",
            exit_code=EXIT_USAGE,
        )
    return cleaned.rstrip("/")


def _resolve_timeout(timeout: float) -> float:
    if timeout <= 0:
        raise CLIError(
            f"Invalid --timeout {timeout!r}: must be a positive number of seconds.",
            exit_code=EXIT_USAGE,
        )
    return float(timeout)


def _resolve_opener(opener: Any) -> Callable[..., Any]:
    if opener is None:
        return urllib.request.urlopen
    if hasattr(opener, "open") and callable(opener.open):
        return opener.open
    if callable(opener):
        return opener
    raise CLIError("Invalid opener supplied to run_command.", exit_code=EXIT_ERROR)


def _extract_error_detail(body: bytes) -> str:
    if not body:
        return ""
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:300]
    if isinstance(parsed, dict):
        for key in ("error", "message", "detail"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return text[:300]


def _request_bytes(
    *,
    base_url: str,
    method: str,
    path: str,
    api_key: str | None,
    timeout: float,
    opener: Callable[..., Any],
    query: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    accept: str = "application/json",
) -> tuple[int, bytes, str]:
    """Perform an HTTP request and return (status_code, body_bytes, content_type)."""
    url = f"{base_url}{path}"
    if query:
        filtered = {k: str(v) for k, v in query.items() if v is not None and str(v) != ""}
        if filtered:
            url = f"{url}?{urllib.parse.urlencode(filtered)}"

    headers: dict[str, str] = {
        "Accept": accept,
        "User-Agent": USER_AGENT,
    }
    if api_key:
        headers["X-API-Key"] = api_key

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with opener(req, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None and hasattr(response, "getcode"):
                status = response.getcode()
            body = response.read()
            resp_headers = getattr(response, "headers", None)
            content_type = ""
            if resp_headers is not None and hasattr(resp_headers, "get"):
                content_type = resp_headers.get("Content-Type", "") or ""
            return int(status or 200), body, content_type
    except urllib.error.HTTPError as exc:
        err_body = b""
        try:
            err_body = exc.read()
        except Exception:
            err_body = b""
        detail = _extract_error_detail(err_body)
        reason = getattr(exc, "reason", "") or ""
        msg = f"HTTP {exc.code} {reason} for {method} {path}".strip()
        if detail:
            msg = f"{msg}: {detail}"
        raise CLIError(_redact_secret(msg, api_key), exit_code=EXIT_ERROR) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        msg = f"Connection error for {method} {url}: {reason}"
        raise CLIError(_redact_secret(msg, api_key), exit_code=EXIT_ERROR) from exc
    except TimeoutError as exc:
        msg = f"Request timed out after {timeout:.1f}s for {method} {url}"
        raise CLIError(_redact_secret(msg, api_key), exit_code=EXIT_ERROR) from exc
    except OSError as exc:
        msg = f"Network error for {method} {url}: {exc}"
        raise CLIError(_redact_secret(msg, api_key), exit_code=EXIT_ERROR) from exc


def _request_json(
    *,
    base_url: str,
    method: str,
    path: str,
    api_key: str | None,
    timeout: float,
    opener: Callable[..., Any],
    query: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
) -> Any:
    _, body, _ = _request_bytes(
        base_url=base_url,
        method=method,
        path=path,
        api_key=api_key,
        timeout=timeout,
        opener=opener,
        query=query,
        json_body=json_body,
        accept="application/json",
    )
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CLIError(
            f"Server returned invalid JSON for {method} {path}: {exc}",
            exit_code=EXIT_ERROR,
        ) from exc


def _dump_json(payload: Any, *, compact: bool = False) -> str:
    if compact:
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return json.dumps(payload, indent=2, sort_keys=True)


def _format_health(data: Any) -> str:
    if not isinstance(data, Mapping):
        return str(data)
    status = data.get("status", "unknown")
    parts = [f"Health: {status}"]
    if "version" in data:
        parts.append(f"version={data['version']}")
    if "uptime" in data:
        parts.append(f"uptime={data['uptime']}s")
    lines = [" ".join(parts)]
    for key in sorted(data):
        if key in {"status", "version", "uptime"}:
            continue
        lines.append(f"  {key}: {data[key]}")
    return "\n".join(lines)


def _format_status(data: Any) -> str:
    if not isinstance(data, Mapping):
        return str(data)
    lines: list[str] = []
    phase = data.get("phase")
    green_lane = data.get("green_lane")
    emergency = data.get("emergency")
    header_parts = ["Signal Status"]
    if phase is not None:
        header_parts.append(f"phase={phase}")
    if green_lane is not None:
        header_parts.append(f"green={green_lane}")
    if emergency is not None:
        header_parts.append(f"emergency={emergency}")
    lines.append(" | ".join(header_parts))

    signals = data.get("signals")
    if not isinstance(signals, Mapping):
        signals = data.get("lanes") if isinstance(data.get("lanes"), Mapping) else None
    if signals is None:
        candidate = {
            k: v for k, v in data.items() if isinstance(v, Mapping) and "state" in v
        }
        if candidate:
            signals = candidate

    if isinstance(signals, Mapping) and signals:
        for lane in sorted(signals):
            info = signals[lane]
            if isinstance(info, Mapping):
                state = info.get("state", "UNKNOWN")
                extra = []
                if "remaining" in info:
                    extra.append(f"remaining={info['remaining']}s")
                if "demand" in info:
                    extra.append(f"demand={info['demand']}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                lines.append(f"  {lane}: {state}{suffix}")
            else:
                lines.append(f"  {lane}: {info}")
    elif len(lines) == 1:
        for key in sorted(data):
            lines.append(f"  {key}: {data[key]}")
    return "\n".join(lines)


def _format_stats(data: Any, *, compact: bool = False) -> str:
    if not isinstance(data, Mapping):
        return str(data)

    phase = data.get("phase", "-")
    green = data.get("green_lane", "-")
    current = data.get("vehicles_current_frame", data.get("vehicles_current", "-"))
    total = data.get("vehicles_total", "-")
    fps = data.get("fps", "-")
    lane_counts = data.get("lane_counts")

    if compact:
        parts = [
            f"phase={phase}",
            f"green={green}",
            f"vehicles={current}",
            f"total={total}",
            f"fps={fps}",
        ]
        if isinstance(lane_counts, Mapping) and lane_counts:
            lanes_str = ",".join(f"{k}:{lane_counts[k]}" for k in sorted(lane_counts))
            parts.append(f"lanes={lanes_str}")
        return " ".join(parts)

    lines = [
        "Traffic Stats",
        f"  phase: {phase}",
        f"  green_lane: {green}",
        f"  vehicles_current_frame: {current}",
        f"  vehicles_total: {total}",
        f"  fps: {fps}",
    ]
    if isinstance(lane_counts, Mapping) and lane_counts:
        lines.append("  lane_counts:")
        for lane in sorted(lane_counts):
            lines.append(f"    {lane}: {lane_counts[lane]}")
    return "\n".join(lines)


def _extract_violations_list(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in ("violations", "items", "recent", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _format_violations(data: Any) -> str:
    items = _extract_violations_list(data)
    if not items:
        return "No violations found."
    lines = [f"Violations ({len(items)}):"]
    for item in items:
        if isinstance(item, Mapping):
            vid = item.get("id", "-")
            vtype = item.get("type", item.get("violation_type", "unknown"))
            lane = item.get("lane", "-")
            ts = item.get("timestamp", item.get("created_at", "-"))
            lines.append(f"  [{vid}] {ts} lane={lane} type={vtype}")
        else:
            lines.append(f"  {item}")
    return "\n".join(lines)


def _format_override(data: Any, *, lane: str, duration: int, reason: str) -> str:
    if isinstance(data, Mapping):
        status = data.get("status", "ok")
        applied_lane = data.get("lane", lane)
        applied_duration = data.get("duration", duration)
        return (
            f"Signal override applied: status={status} lane={applied_lane} "
            f"duration={applied_duration}s reason={reason}"
        )
    return f"Signal override applied: lane={lane} duration={duration}s reason={reason}"


def _add_global_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    if suppress_defaults:
        base_default: Any = argparse.SUPPRESS
        api_key_default: Any = argparse.SUPPRESS
        timeout_default: Any = argparse.SUPPRESS
        json_default: Any = argparse.SUPPRESS
    else:
        base_default = os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL
        api_key_default = os.environ.get(ENV_API_KEY) or None
        timeout_default = DEFAULT_TIMEOUT
        json_default = False

    parser.add_argument(
        "--base-url",
        default=base_default,
        help=(
            f"Server base URL (default: ${ENV_BASE_URL} env var or {DEFAULT_BASE_URL})"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=api_key_default,
        help=f"API key sent via X-API-Key header (default: ${ENV_API_KEY} env var)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=timeout_default,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=json_default,
        help="Emit machine-readable JSON output",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build and return the argument parser for trafficctl."""
    parser = argparse.ArgumentParser(
        prog="trafficctl",
        description="Unified operator & developer CLI for Smart Traffic Management.",
    )
    _add_global_flags(parser, suppress_defaults=False)

    common_parent = argparse.ArgumentParser(add_help=False)
    _add_global_flags(common_parent, suppress_defaults=True)

    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    subparsers.add_parser(
        "health",
        parents=[common_parent],
        help="Check server health (GET /health)",
    )

    subparsers.add_parser(
        "status",
        parents=[common_parent],
        help="Inspect live signal status (GET /api/signals)",
    )

    stats_parser = subparsers.add_parser(
        "stats",
        parents=[common_parent],
        help="Inspect traffic statistics (GET /api/stats)",
    )
    stats_parser.add_argument(
        "--compact",
        action="store_true",
        help="Display a compact single-line summary (or compact JSON with --json)",
    )

    violations_parser = subparsers.add_parser(
        "violations",
        parents=[common_parent],
        help="List traffic violations (GET /api/violations)",
    )
    violations_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of violations to return",
    )
    violations_parser.add_argument(
        "--lane",
        default=None,
        help="Filter violations by lane name",
    )
    violations_parser.add_argument(
        "--type",
        dest="violation_type",
        default=None,
        help="Filter violations by violation type",
    )

    override_parser = subparsers.add_parser(
        "override",
        parents=[common_parent],
        help="Force a signal green override (POST /api/signal/override)",
    )
    override_parser.add_argument(
        "--lane",
        required=True,
        help="Target lane to prioritize (required)",
    )
    override_parser.add_argument(
        "--duration",
        type=int,
        required=True,
        help="Override duration in seconds (required, positive integer)",
    )
    override_parser.add_argument(
        "--reason",
        required=True,
        help="Operator audit reason for the override (required for safety)",
    )

    export_parser = subparsers.add_parser(
        "export",
        parents=[common_parent],
        help="Export stats or violations (GET /api/export/{dataset})",
    )
    export_parser.add_argument(
        "--dataset",
        choices=("stats", "violations"),
        default="stats",
        help="Dataset to export (default: stats)",
    )
    export_parser.add_argument(
        "--format",
        dest="export_format",
        choices=("csv", "json"),
        default="json",
        help="Export format (default: json)",
    )
    export_parser.add_argument(
        "--output",
        default=None,
        help="Write exported data to a file path instead of stdout",
    )

    return parser


def _execute(args: argparse.Namespace, opener: Callable[..., Any]) -> int:
    raw_base_url = getattr(args, "base_url", None)
    if raw_base_url is None:
        raw_base_url = os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL
    base_url = _normalize_base_url(str(raw_base_url))

    api_key = getattr(args, "api_key", None)
    if api_key is None:
        api_key = os.environ.get(ENV_API_KEY) or None
    elif isinstance(api_key, str) and not api_key.strip():
        api_key = None

    timeout = _resolve_timeout(getattr(args, "timeout", DEFAULT_TIMEOUT))
    as_json = bool(getattr(args, "as_json", False))
    command = getattr(args, "command", None)

    if command == "health":
        payload = _request_json(
            base_url=base_url,
            method="GET",
            path="/health",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
        )
        print(_dump_json(payload) if as_json else _format_health(payload))
        return EXIT_OK

    if command == "status":
        payload = _request_json(
            base_url=base_url,
            method="GET",
            path="/api/signals",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
        )
        print(_dump_json(payload) if as_json else _format_status(payload))
        return EXIT_OK

    if command == "stats":
        compact = bool(getattr(args, "compact", False))
        payload = _request_json(
            base_url=base_url,
            method="GET",
            path="/api/stats",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
        )
        if as_json:
            print(_dump_json(payload, compact=compact))
        else:
            print(_format_stats(payload, compact=compact))
        return EXIT_OK

    if command == "violations":
        limit = getattr(args, "limit", None)
        if limit is not None and limit <= 0:
            raise CLIError(
                f"Invalid --limit {limit!r}: must be a positive integer.",
                exit_code=EXIT_USAGE,
            )
        query = {
            "limit": limit,
            "lane": getattr(args, "lane", None),
            "type": getattr(args, "violation_type", None),
        }
        payload = _request_json(
            base_url=base_url,
            method="GET",
            path="/api/violations",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
            query=query,
        )
        print(_dump_json(payload) if as_json else _format_violations(payload))
        return EXIT_OK

    if command == "override":
        lane = str(getattr(args, "lane", "") or "").strip()
        duration = getattr(args, "duration", None)
        reason = str(getattr(args, "reason", "") or "").strip()

        if not lane:
            raise CLIError("Invalid --lane: must not be empty.", exit_code=EXIT_USAGE)
        if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
            raise CLIError(
                f"Invalid --duration {duration!r}: must be a positive integer.",
                exit_code=EXIT_USAGE,
            )
        if not reason:
            raise CLIError(
                "Invalid --reason: a non-empty audit reason is required for signal overrides.",
                exit_code=EXIT_USAGE,
            )

        payload = _request_json(
            base_url=base_url,
            method="POST",
            path="/api/signal/override",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
            json_body={"lane": lane, "duration": duration, "reason": reason},
        )
        if as_json:
            print(_dump_json(payload))
        else:
            print(_format_override(payload, lane=lane, duration=duration, reason=reason))
        return EXIT_OK

    if command == "export":
        dataset = getattr(args, "dataset", "stats")
        export_format = getattr(args, "export_format", "json")
        output_path = getattr(args, "output", None)
        if dataset not in {"stats", "violations"}:
            raise CLIError(
                f"Invalid --dataset {dataset!r}: expected 'stats' or 'violations'.",
                exit_code=EXIT_USAGE,
            )
        if export_format not in {"csv", "json"}:
            raise CLIError(
                f"Invalid --format {export_format!r}: expected 'csv' or 'json'.",
                exit_code=EXIT_USAGE,
            )

        accept = "text/csv" if export_format == "csv" else "application/json"
        _, body, _ = _request_bytes(
            base_url=base_url,
            method="GET",
            path=f"/api/export/{dataset}",
            api_key=api_key,
            timeout=timeout,
            opener=opener,
            query={"format": export_format},
            accept=accept,
        )

        if output_path:
            dest = Path(output_path)
            try:
                if dest.parent and str(dest.parent) not in {"", "."}:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
            except OSError as exc:
                raise CLIError(
                    f"Failed to write export output to {dest}: {exc}",
                    exit_code=EXIT_ERROR,
                ) from exc
            summary = {
                "dataset": dataset,
                "format": export_format,
                "output": str(dest),
                "bytes": len(body),
            }
            if as_json:
                print(_dump_json(summary))
            else:
                print(
                    f"Exported {dataset} ({export_format}, {len(body)} bytes) to {dest}"
                )
            return EXIT_OK

        text = body.decode("utf-8", errors="replace")
        if export_format == "json":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise CLIError(
                    f"Server returned invalid JSON for export {dataset}: {exc}",
                    exit_code=EXIT_ERROR,
                ) from exc
            print(_dump_json(parsed))
        elif as_json:
            print(
                _dump_json(
                    {"dataset": dataset, "format": export_format, "content": text}
                )
            )
        else:
            sys.stdout.write(text)
            if text and not text.endswith("\n"):
                sys.stdout.write("\n")
        return EXIT_OK

    raise CLIError(f"Unknown command: {command!r}", exit_code=EXIT_USAGE)


def run_command(args: argparse.Namespace, *, opener: Any = None) -> int:
    """Execute a parsed CLI command and return a process exit code."""
    api_key = getattr(args, "api_key", None) or os.environ.get(ENV_API_KEY) or None
    try:
        resolved_opener = _resolve_opener(opener)
        return _execute(args, resolved_opener)
    except CLIError as exc:
        print(f"error: {_redact_secret(exc.message, api_key)}", file=sys.stderr)
        return exc.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning an integer exit status."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else EXIT_ERROR
    return run_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
