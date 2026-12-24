"""Stdlib-only live HTTP / Docker Compose end-to-end smoke test CLI.

Usage:
    python scripts/compose_e2e_smoke.py --base-url http://127.0.0.1:5000
    python scripts/compose_e2e_smoke.py --base-url http://127.0.0.1:5000 --api-key secret --json
    python scripts/compose_e2e_smoke.py --dry-run --json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import http.cookiejar
import json
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.request


@dataclass(frozen=True)
class SmokeCheckResult:
    """Outcome of a single HTTP smoke probe."""

    name: str
    passed: bool
    status_code: int | None
    latency_ms: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "status_code": self.status_code,
            "latency_ms": self.latency_ms,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SmokeReport:
    """Aggregated report for an end-to-end smoke test run."""

    base_url: str
    passed: bool
    total: int
    failed: int
    checks: list[SmokeCheckResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "passed": self.passed,
            "total": self.total,
            "failed": self.failed,
            "checks": [check.to_dict() for check in self.checks],
        }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from automatically following HTTP redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass(frozen=True)
class _ProbeSpec:
    name: str
    path: str
    headers: dict[str, str]
    description: str
    validator: Callable[[int, bytes], tuple[bool, str]]


def _parse_json_object(body: bytes) -> tuple[bool, str]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"invalid JSON response: {exc}"
    if not isinstance(payload, dict):
        return False, f"expected JSON object, got {type(payload).__name__}"
    return True, "valid JSON"


def _validate_healthz(status_code: int, _body: bytes) -> tuple[bool, str]:
    if status_code == 200:
        return True, "HTTP 200 OK"
    return False, f"expected HTTP 200, got {status_code}"


def _validate_readyz(status_code: int, body: bytes) -> tuple[bool, str]:
    if status_code not in (200, 503):
        return False, f"expected HTTP 200 or 503 JSON, got {status_code}"
    ok, msg = _parse_json_object(body)
    if not ok:
        return False, f"HTTP {status_code} but {msg}"
    return True, f"HTTP {status_code} ({msg})"


def _validate_stats_unauth(status_code: int, _body: bytes) -> tuple[bool, str]:
    if status_code == 401:
        return True, "HTTP 401 Unauthorized (auth guard active)"
    if status_code == 302:
        return True, "HTTP 302 login redirect (auth guard active)"
    return False, f"expected HTTP 401 or 302, got {status_code}"


def _validate_stats_auth(status_code: int, body: bytes) -> tuple[bool, str]:
    if status_code != 200:
        return False, f"expected HTTP 200 JSON, got {status_code}"
    ok, msg = _parse_json_object(body)
    if not ok:
        return False, f"HTTP 200 but {msg}"
    return True, f"HTTP 200 ({msg})"


def _build_probes(api_key: str | None) -> list[_ProbeSpec]:
    probes = [
        _ProbeSpec(
            name="healthz",
            path="/healthz",
            headers={},
            description="GET /healthz (expect 200)",
            validator=_validate_healthz,
        ),
        _ProbeSpec(
            name="readyz",
            path="/readyz",
            headers={},
            description="GET /readyz (expect 200 or 503 JSON)",
            validator=_validate_readyz,
        ),
        _ProbeSpec(
            name="api_stats_unauthenticated",
            path="/api/stats",
            headers={},
            description="GET /api/stats without auth (expect 401 or 302)",
            validator=_validate_stats_unauth,
        ),
    ]
    if api_key:
        probes.append(
            _ProbeSpec(
                name="api_stats_authenticated",
                path="/api/stats",
                headers={"X-API-Key": api_key},
                description="GET /api/stats with X-API-Key (expect 200 JSON)",
                validator=_validate_stats_auth,
            )
        )
    return probes


def _execute_probe(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    probe: _ProbeSpec,
    timeout_s: float,
) -> SmokeCheckResult:
    url = f"{base_url}{probe.path}"
    request = urllib.request.Request(url, headers=probe.headers, method="GET")
    started = time.perf_counter()
    status_code: int | None = None
    body = b""

    try:
        with opener.open(request, timeout=timeout_s) as response:
            status_code = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        try:
            body = exc.read()
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return SmokeCheckResult(
            name=probe.name,
            passed=False,
            status_code=None,
            latency_ms=latency_ms,
            detail=f"request error: {exc}",
        )

    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
    passed, detail = probe.validator(status_code, body)
    return SmokeCheckResult(
        name=probe.name,
        passed=passed,
        status_code=status_code,
        latency_ms=latency_ms,
        detail=detail,
    )


def run_smoke_suite(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout_s: float = 5.0,
    dry_run: bool = False,
) -> SmokeReport:
    """Execute (or plan in dry-run mode) the end-to-end HTTP smoke test suite."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")

    normalized_base = base_url.rstrip("/")
    probes = _build_probes(api_key)

    if dry_run:
        checks = [
            SmokeCheckResult(
                name=probe.name,
                passed=True,
                status_code=None,
                latency_ms=0.0,
                detail=f"dry-run: {probe.description}",
            )
            for probe in probes
        ]
        return SmokeReport(
            base_url=normalized_base,
            passed=True,
            total=len(checks),
            failed=0,
            checks=checks,
        )

    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.HTTPCookieProcessor(cookie_jar),
    )

    checks = [
        _execute_probe(opener, normalized_base, probe, timeout_s)
        for probe in probes
    ]
    failed = sum(1 for check in checks if not check.passed)
    return SmokeReport(
        base_url=normalized_base,
        passed=(failed == 0),
        total=len(checks),
        failed=failed,
        checks=checks,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Live HTTP / Docker Compose end-to-end smoke test for Smart Traffic Management.",
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:5000",
        help="Target service base URL (default: http://127.0.0.1:5000)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional X-API-Key value to verify authenticated /api/stats access",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Per-request timeout in seconds (default: 5.0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Return planned smoke probes without making any network requests",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the smoke test report as formatted JSON",
    )
    return parser


def _format_human_report(report: SmokeReport) -> str:
    lines = [f"Smoke test target: {report.base_url}"]
    for check in report.checks:
        marker = "PASS" if check.passed else "FAIL"
        status_text = str(check.status_code) if check.status_code is not None else "-"
        lines.append(
            f"[{marker}] {check.name} (status={status_text}, {check.latency_ms:.2f}ms): {check.detail}"
        )
    summary = "PASSED" if report.passed else "FAILED"
    lines.append(
        f"Result: {summary} ({report.total - report.failed}/{report.total} checks passed)"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    report = run_smoke_suite(
        args.base_url,
        api_key=args.api_key,
        timeout_s=args.timeout,
        dry_run=args.dry_run,
    )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(_format_human_report(report))

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
