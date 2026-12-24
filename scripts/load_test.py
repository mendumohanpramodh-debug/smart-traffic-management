"""Zero-dependency concurrent HTTP load-testing harness.

Usage examples:
    python3 scripts/load_test.py --url http://127.0.0.1:5000/health
    python3 scripts/load_test.py --url http://127.0.0.1:5000/api/status --api-key secret --requests 100 --concurrency 10 --json
    python3 scripts/load_test.py --url http://127.0.0.1:5000/health --max-p95-ms 250 --max-error-rate 0.01
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any

DEFAULT_URL = "http://127.0.0.1:5000/health"
DEFAULT_REQUESTS = 50
DEFAULT_CONCURRENCY = 5
DEFAULT_TIMEOUT = 5.0
DEFAULT_METHOD = "GET"
SLA_VIOLATION_EXIT_CODE = 2


@dataclass(frozen=True)
class LoadTestReport:
    """Structured summary of an HTTP load-test run."""

    total_requests: int
    succeeded: int
    failed: int
    error_rate: float
    duration_seconds: float
    rps: float
    latency_ms: dict[str, float]
    status_counts: dict[str, int]
    sla_passed: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def compute_percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute a linear-interpolated percentile from a pre-sorted sequence.

    Args:
        sorted_values: Ascending sequence of numeric values.
        pct: Target percentile in the inclusive range ``[0, 100]``.

    Returns:
        Interpolated percentile value as a ``float``, or ``0.0`` if empty.
    """
    if pct < 0.0 or pct > 100.0:
        raise ValueError(f"pct must be between 0 and 100, got {pct}")
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])

    rank = (len(sorted_values) - 1) * (pct / 100.0)
    lower_index = math.floor(rank)
    upper_index = math.ceil(rank)
    if lower_index == upper_index:
        return float(sorted_values[lower_index])

    lower_val = float(sorted_values[lower_index])
    upper_val = float(sorted_values[upper_index])
    return lower_val + (upper_val - lower_val) * (rank - lower_index)


def summarize_results(
    latencies_ms: Sequence[float],
    status_codes: Sequence[int | None],
    duration_seconds: float,
    *,
    max_p95_ms: float | None = None,
    max_error_rate: float | None = None,
) -> LoadTestReport:
    """Aggregate raw request latencies and status codes into a ``LoadTestReport``.

    HTTP status codes in ``200..399`` count as successes; ``4xx``/``5xx`` and
    network/timeout errors (``None`` or non-positive codes) count as failures.
    """
    total_requests = len(status_codes)
    succeeded = 0
    raw_counts: dict[str, int] = {}

    for code in status_codes:
        if isinstance(code, int) and code > 0:
            key = str(code)
            if 200 <= code < 400:
                succeeded += 1
        else:
            key = "error"
        raw_counts[key] = raw_counts.get(key, 0) + 1

    status_counts = dict(sorted(raw_counts.items()))
    failed = total_requests - succeeded
    error_rate = (failed / total_requests) if total_requests > 0 else 0.0
    safe_duration = max(float(duration_seconds), 0.0)
    rps = (total_requests / safe_duration) if safe_duration > 0.0 else 0.0

    if latencies_ms:
        ordered = sorted(float(v) for v in latencies_ms)
        latency_summary = {
            "min": ordered[0],
            "mean": float(statistics.fmean(ordered)),
            "p50": compute_percentile(ordered, 50.0),
            "p95": compute_percentile(ordered, 95.0),
            "p99": compute_percentile(ordered, 99.0),
            "max": ordered[-1],
        }
    else:
        latency_summary = {
            "min": 0.0,
            "mean": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
        }

    sla_passed = True
    if max_p95_ms is not None and latency_summary["p95"] > max_p95_ms:
        sla_passed = False
    if max_error_rate is not None and error_rate > max_error_rate:
        sla_passed = False

    return LoadTestReport(
        total_requests=total_requests,
        succeeded=succeeded,
        failed=failed,
        error_rate=error_rate,
        duration_seconds=safe_duration,
        rps=rps,
        latency_ms=latency_summary,
        status_counts=status_counts,
        sla_passed=sla_passed,
    )


def send_request(
    url: str,
    *,
    method: str = DEFAULT_METHOD,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
) -> tuple[float, int | None]:
    """Execute one HTTP request and return ``(elapsed_ms, status_code_or_none)``."""
    request = urllib.request.Request(
        url,
        method=method.upper(),
        headers=headers or {},
    )
    start = time.perf_counter()
    status_code: int | None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
            status_code = int(response.status)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except OSError:
            pass
        finally:
            exc.close()
        status_code = int(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError):
        status_code = None

    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return elapsed_ms, status_code


def _validate_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"URL must be an absolute http:// or https:// URL, got: {url!r}")


def run_load_test(
    url: str,
    *,
    total_requests: int = DEFAULT_REQUESTS,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout: float = DEFAULT_TIMEOUT,
    method: str = DEFAULT_METHOD,
    api_key: str | None = None,
    max_p95_ms: float | None = None,
    max_error_rate: float | None = None,
) -> LoadTestReport:
    """Run concurrent HTTP requests against ``url`` and return a ``LoadTestReport``."""
    _validate_url(url)
    if total_requests < 1:
        raise ValueError(f"total_requests must be >= 1, got {total_requests}")
    if concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    if timeout <= 0.0:
        raise ValueError(f"timeout must be > 0, got {timeout}")
    if max_p95_ms is not None and max_p95_ms < 0.0:
        raise ValueError(f"max_p95_ms must be >= 0, got {max_p95_ms}")
    if max_error_rate is not None and not (0.0 <= max_error_rate <= 1.0):
        raise ValueError(f"max_error_rate must be in 0.0..1.0, got {max_error_rate}")

    headers: dict[str, str] = {"User-Agent": "smart-traffic-load-test/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    worker_count = min(concurrency, total_requests)
    latencies_ms: list[float] = []
    status_codes: list[int | None] = []

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(
                send_request,
                url,
                method=method,
                timeout=timeout,
                headers=headers,
            )
            for _ in range(total_requests)
        ]
        for future in futures:
            elapsed_ms, status_code = future.result()
            latencies_ms.append(elapsed_ms)
            status_codes.append(status_code)
    duration_seconds = time.perf_counter() - wall_start

    return summarize_results(
        latencies_ms,
        status_codes,
        duration_seconds,
        max_p95_ms=max_p95_ms,
        max_error_rate=max_error_rate,
    )


def format_report(report: LoadTestReport) -> str:
    """Format a ``LoadTestReport`` as a concise human-readable summary."""
    lat = report.latency_ms
    status_line = ", ".join(f"{k}={v}" for k, v in report.status_counts.items()) or "none"
    sla_text = "PASS" if report.sla_passed else "FAIL"
    lines = [
        f"Requests:   {report.total_requests} total ({report.succeeded} succeeded, {report.failed} failed)",
        f"Error rate: {report.error_rate * 100.0:.2f}%",
        f"Duration:   {report.duration_seconds:.3f}s ({report.rps:.2f} req/s)",
        (
            "Latency ms: "
            f"min={lat['min']:.2f} mean={lat['mean']:.2f} "
            f"p50={lat['p50']:.2f} p95={lat['p95']:.2f} "
            f"p99={lat['p99']:.2f} max={lat['max']:.2f}"
        ),
        f"Statuses:   {status_line}",
        f"SLA:        {sla_text}",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Zero-dependency concurrent HTTP load-testing harness.",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Target HTTP/HTTPS URL (default: {DEFAULT_URL}).",
    )
    parser.add_argument(
        "--requests",
        type=int,
        default=DEFAULT_REQUESTS,
        help=f"Total number of requests to send (default: {DEFAULT_REQUESTS}).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Maximum concurrent worker threads (default: {DEFAULT_CONCURRENCY}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--method",
        default=DEFAULT_METHOD,
        help=f"HTTP method to use (default: {DEFAULT_METHOD}).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional API key sent via the X-API-Key header.",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=None,
        help="Optional SLA threshold for p95 latency in milliseconds.",
    )
    parser.add_argument(
        "--max-error-rate",
        type=float,
        default=None,
        help="Optional SLA threshold for error rate in 0.0..1.0.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit the report as JSON instead of human-readable text.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning 0 on SLA pass and 2 on SLA violation."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        report = run_load_test(
            args.url,
            total_requests=args.requests,
            concurrency=args.concurrency,
            timeout=args.timeout,
            method=args.method,
            api_key=args.api_key,
            max_p95_ms=args.max_p95_ms,
            max_error_rate=args.max_error_rate,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_report(report))

    return 0 if report.sla_passed else SLA_VIOLATION_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
