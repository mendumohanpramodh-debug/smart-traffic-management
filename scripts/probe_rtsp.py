"""Standalone, stdlib-only RTSP / video stream probe & diagnostics CLI.

Examples:
    python3 scripts/probe_rtsp.py --source rtsp://user:pass@192.168.1.10:554/stream1
    python3 scripts/probe_rtsp.py --source rtsp://127.0.0.1:8554/cam1 --source data/demo.mp4 --json
    python3 scripts/probe_rtsp.py --source rtsp://192.168.1.10/live --timeout 2.0 --ffprobe --json

This utility is intentionally dependency-free (Python standard library only) so
operators can validate camera endpoints, local video files, and camera device
indices before starting the detection pipeline without requiring OpenCV,
PyYAML, YOLO weights, or ffprobe.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

REDACTABLE_SCHEMES = frozenset({"rtsp", "rtsps", "http", "https"})

DEFAULT_PORTS: dict[str, int] = {
    "rtsp": 554,
    "rtsps": 322,
    "http": 80,
    "https": 443,
}

_URL_IN_TEXT_RE = re.compile(r"(?:rtsps?|https?)://[^\s'\"<>]+", re.IGNORECASE)
_INT_RE = re.compile(r"^[+-]?\d+$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def redact_stream_url(url: str) -> str:
    """Mask embedded ``user:pass@`` or ``user@`` credentials in stream URLs.

    Applies to ``rtsp://``, ``rtsps://``, ``http://``, and ``https://`` URLs
    (case-insensitive). Local file paths, device indices, and URLs without
    embedded credentials are returned unchanged.
    """
    if not isinstance(url, str) or not url:
        return "" if url is None else str(url)

    parsed = urlsplit(url)
    if parsed.scheme.lower() not in REDACTABLE_SCHEMES:
        return url
    if "@" not in parsed.netloc:
        return url

    userinfo, _, hostport = parsed.netloc.rpartition("@")
    masked_userinfo = "***:***" if ":" in userinfo else "***"
    redacted_netloc = f"{masked_userinfo}@{hostport}"
    return urlunsplit((parsed.scheme, redacted_netloc, parsed.path, parsed.query, parsed.fragment))


def _redact_text(text: str, raw_source: str | None = None) -> str:
    """Redact any embedded credentials in arbitrary diagnostic/error text."""
    if not text:
        return text
    result = text
    if raw_source:
        redacted_source = redact_stream_url(raw_source)
        if redacted_source != raw_source:
            result = result.replace(raw_source, redacted_source)
    return _URL_IN_TEXT_RE.sub(lambda match: redact_stream_url(match.group(0)), result)


def parse_stream_target(source: str) -> dict[str, Any]:
    """Classify and validate a camera/video stream target.

    Classifies *source* as ``"rtsp"``, ``"http"``, ``"file"``, ``"device"``
    (integer camera index), or ``"unknown"`` (for empty or unsupported schemes).
    Extracts host and port (default 554 for ``rtsp``, 322 for ``rtsps``, 80 for
    ``http``, 443 for ``https``) and validates syntax.

    Returned dictionaries always contain a redacted ``"source"`` value so
    embedded credentials are never exposed.
    """
    if isinstance(source, bool):
        return {
            "source": str(source),
            "kind": "unknown",
            "scheme": None,
            "host": None,
            "port": None,
            "path": None,
            "device_index": None,
            "has_credentials": False,
            "valid": False,
            "error": "Invalid stream source type: bool",
        }

    raw = str(source).strip() if source is not None else ""
    redacted = redact_stream_url(raw)

    base: dict[str, Any] = {
        "source": redacted,
        "kind": "unknown",
        "scheme": None,
        "host": None,
        "port": None,
        "path": None,
        "device_index": None,
        "has_credentials": False,
        "valid": False,
        "error": None,
    }

    if not raw:
        base["error"] = "Empty stream source"
        return base

    # Integer camera index (e.g. "0", "1", or negative invalid index "-1")
    if _INT_RE.fullmatch(raw):
        index = int(raw)
        base["kind"] = "device"
        base["device_index"] = index
        if index < 0:
            base["error"] = f"Camera device index must be non-negative: {index}"
            return base
        base["valid"] = True
        return base

    # Network or file URI with explicit "://" scheme
    if "://" in raw:
        if _CONTROL_OR_SPACE_RE.search(raw):
            parsed_scheme = raw.split("://", 1)[0].lower()
            base["scheme"] = parsed_scheme or None
            if parsed_scheme in ("rtsp", "rtsps"):
                base["kind"] = "rtsp"
            elif parsed_scheme in ("http", "https"):
                base["kind"] = "http"
            elif parsed_scheme == "file":
                base["kind"] = "file"
            base["error"] = "URL contains whitespace or control characters"
            return base

        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        base["scheme"] = scheme

        if scheme == "file":
            file_path = unquote(parsed.path)
            base["kind"] = "file"
            base["path"] = file_path
            if not file_path:
                base["error"] = "Empty path in file:// URI"
                return base
            base["valid"] = True
            return base

        if scheme not in REDACTABLE_SCHEMES:
            base["error"] = f"Unsupported stream scheme: {scheme}"
            return base

        base["kind"] = "rtsp" if scheme in ("rtsp", "rtsps") else "http"
        base["has_credentials"] = "@" in parsed.netloc
        base["path"] = parsed.path or "/"

        _, _, hostport = parsed.netloc.rpartition("@")
        if not hostport:
            base["error"] = "Missing host in URL"
            return base

        # Detect trailing colon with missing port number (e.g. "rtsp://host:/live")
        if hostport.endswith(":"):
            base["error"] = "Invalid port in URL"
            return base

        try:
            port = parsed.port
        except ValueError:
            base["error"] = "Invalid port in URL"
            return base

        host = parsed.hostname
        if not host:
            base["error"] = "Missing host in URL"
            return base

        if port is None:
            port = DEFAULT_PORTS[scheme]
        elif port < 1 or port > 65535:
            base["error"] = f"Port out of range (1-65535): {port}"
            return base

        base["host"] = host
        base["port"] = port
        base["valid"] = True
        return base

    # Local file path
    base["kind"] = "file"
    base["path"] = raw
    base["valid"] = True
    return base


def probe_tcp(host: str, port: int, *, timeout_s: float = 3.0) -> dict[str, Any]:
    """Measure TCP connect reachability and latency in milliseconds.

    Returns ``{"reachable": bool, "latency_ms": float | None, "error": str | None}``.
    """
    if not isinstance(host, str) or not host.strip():
        return {"reachable": False, "latency_ms": None, "error": "Host must be a non-empty string"}
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return {"reachable": False, "latency_ms": None, "error": f"Invalid TCP port: {port}"}
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        return {"reachable": False, "latency_ms": None, "error": "timeout_s must be positive"}

    start = time.perf_counter()
    try:
        with socket.create_connection((host.strip(), port), timeout=float(timeout_s)):
            latency_ms = round((time.perf_counter() - start) * 1000.0, 3)
            return {"reachable": True, "latency_ms": latency_ms, "error": None}
    except (socket.timeout, TimeoutError):
        return {
            "reachable": False,
            "latency_ms": None,
            "error": f"Connection timed out after {timeout_s}s",
        }
    except OSError as exc:
        return {"reachable": False, "latency_ms": None, "error": str(exc)}


def _run_ffprobe(source: str, *, timeout_s: float = 3.0) -> dict[str, Any]:
    """Run ``ffprobe`` to extract stream metadata if installed."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return {
            "available": False,
            "ok": False,
            "streams": [],
            "format": None,
            "error": "ffprobe not found in PATH",
        }

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        source,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=float(timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "available": True,
            "ok": False,
            "streams": [],
            "format": None,
            "error": f"ffprobe timed out after {timeout_s}s",
        }
    except OSError as exc:
        return {
            "available": True,
            "ok": False,
            "streams": [],
            "format": None,
            "error": _redact_text(str(exc), source),
        }

    if proc.returncode != 0:
        err_msg = _redact_text((proc.stderr or "").strip(), source) or f"ffprobe exited with code {proc.returncode}"
        return {
            "available": True,
            "ok": False,
            "streams": [],
            "format": None,
            "error": err_msg,
        }

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        return {
            "available": True,
            "ok": False,
            "streams": [],
            "format": None,
            "error": f"Invalid ffprobe JSON output: {exc}",
        }

    raw_streams = payload.get("streams") or []
    streams = [
        {
            "codec_type": s.get("codec_type"),
            "codec_name": s.get("codec_name"),
            "width": s.get("width"),
            "height": s.get("height"),
            "avg_frame_rate": s.get("avg_frame_rate"),
        }
        for s in raw_streams
        if isinstance(s, dict)
    ]

    raw_fmt = payload.get("format")
    fmt_info: dict[str, Any] | None = None
    if isinstance(raw_fmt, dict):
        fmt_info = {
            "format_name": raw_fmt.get("format_name"),
            "duration": raw_fmt.get("duration"),
            "bit_rate": raw_fmt.get("bit_rate"),
            "filename": redact_stream_url(str(raw_fmt["filename"])) if raw_fmt.get("filename") else None,
        }

    return {
        "available": True,
        "ok": True,
        "streams": streams,
        "format": fmt_info,
        "error": None,
    }


def probe_source(source: str, *, timeout_s: float = 3.0, check_ffprobe: bool = False) -> dict[str, Any]:
    """Validate and probe a stream source, returning a JSON-serializable report.

    Performs URL/target syntax validation, TCP reachability check (for RTSP/HTTP),
    local file existence/size check (for files), or camera index validation (for
    device indices), plus optional ``ffprobe`` metadata inspection when requested
    and installed. All URLs in the returned report have credentials redacted.
    """
    target = parse_stream_target(source)
    report: dict[str, Any] = {
        "source": target["source"],
        "kind": target["kind"],
        "scheme": target["scheme"],
        "host": target["host"],
        "port": target["port"],
        "valid": target["valid"],
        "reachable": False,
        "latency_ms": None,
        "file_size_bytes": None,
        "ffprobe": None,
        "error": target["error"],
    }

    if not target["valid"]:
        return report

    kind = target["kind"]

    if kind in ("rtsp", "http"):
        tcp = probe_tcp(target["host"], target["port"], timeout_s=timeout_s)
        report["reachable"] = tcp["reachable"]
        report["latency_ms"] = tcp["latency_ms"]
        report["error"] = _redact_text(tcp["error"], str(source)) if tcp["error"] else None
        if check_ffprobe:
            if tcp["reachable"]:
                report["ffprobe"] = _run_ffprobe(str(source).strip(), timeout_s=timeout_s)
            else:
                report["ffprobe"] = {
                    "available": bool(shutil.which("ffprobe")),
                    "ok": False,
                    "skipped": True,
                    "streams": [],
                    "format": None,
                    "error": "Skipped because host is unreachable",
                }
        return report

    if kind == "file":
        file_path = Path(target["path"])
        if not file_path.exists():
            report["reachable"] = False
            report["error"] = f"File not found: {target['path']}"
            return report
        if file_path.is_dir():
            report["reachable"] = False
            report["error"] = f"Path is a directory, not a file: {target['path']}"
            return report
        if not os.access(file_path, os.R_OK):
            report["reachable"] = False
            report["error"] = f"File is not readable: {target['path']}"
            return report

        report["file_size_bytes"] = file_path.stat().st_size
        report["reachable"] = True
        report["error"] = None
        if check_ffprobe:
            report["ffprobe"] = _run_ffprobe(str(file_path), timeout_s=timeout_s)
        return report

    if kind == "device":
        report["device_index"] = target["device_index"]
        report["reachable"] = True
        report["error"] = None
        if check_ffprobe:
            report["ffprobe"] = {
                "available": bool(shutil.which("ffprobe")),
                "ok": False,
                "skipped": True,
                "streams": [],
                "format": None,
                "error": "ffprobe is not applicable to integer camera device indices",
            }
        return report

    return report


def _format_human_report(results: list[dict[str, Any]]) -> str:
    """Format probe results as a concise human-readable report."""
    lines: list[str] = []
    for item in results:
        ok = bool(item["valid"] and item["reachable"])
        status = "OK" if ok else "FAIL"
        details: list[str] = [f"kind={item['kind']}"]
        if item["latency_ms"] is not None:
            details.append(f"latency={item['latency_ms']:.2f}ms")
        if item["file_size_bytes"] is not None:
            details.append(f"size={item['file_size_bytes']}B")
        if item.get("ffprobe") is not None:
            ff = item["ffprobe"]
            if ff.get("ok"):
                details.append(f"ffprobe=ok({len(ff.get('streams', []))} streams)")
            elif ff.get("skipped"):
                details.append("ffprobe=skipped")
            elif not ff.get("available"):
                details.append("ffprobe=unavailable")
            else:
                details.append("ffprobe=failed")
        if item["error"]:
            details.append(f"error={item['error']}")
        lines.append(f"[{status}] {item['source']} ({', '.join(details)})")
    return "\n".join(lines)


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid timeout value: {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("Timeout must be a positive number")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe RTSP/HTTP streams, local video files, or camera device indices.",
    )
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        dest="sources",
        help="Stream URL, file path, or integer camera index to probe (repeatable).",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=3.0,
        help="TCP / ffprobe timeout in seconds (default: 3.0).",
    )
    parser.add_argument(
        "--ffprobe",
        action="store_true",
        help="Optionally inspect stream metadata with ffprobe if installed.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON diagnostics to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    results = [
        probe_source(src, timeout_s=args.timeout, check_ffprobe=args.ffprobe)
        for src in args.sources
    ]
    reachable_count = sum(1 for r in results if r["valid"] and r["reachable"])
    all_ok = reachable_count == len(results)

    if args.json_output:
        payload = {
            "ok": all_ok,
            "total": len(results),
            "reachable": reachable_count,
            "unreachable": len(results) - reachable_count,
            "results": results,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(_format_human_report(results))

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
