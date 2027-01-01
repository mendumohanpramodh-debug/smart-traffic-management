"""Self-contained SRE & observability contract tests.

Inspects repository source files via stdlib AST, regex, and JSON parsing
without importing heavy runtime dependencies (no OpenCV, PyYAML, Flask,
or YOLO weights required).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIRS = ("core", "detection", "signal_control", "dashboard")

LOGGER_METHODS = frozenset(
    {
        "debug",
        "info",
        "warning",
        "warn",
        "error",
        "exception",
        "critical",
        "fatal",
        "log",
    }
)

SENSITIVE_SECRET_NAMES = frozenset(
    {
        "SECRET_KEY",
        "ADMIN_PASSWORD",
        "TRAFFIC_API_KEY",
        "TRAFFIC_SECRET_KEY",
        "TRAFFIC_ADMIN_PASSWORD",
    }
)


def _iter_python_files(dirs: tuple[str, ...] = SOURCE_DIRS) -> list[Path]:
    """Return sorted Python source files under the given repository directories."""
    files: list[Path] = []
    for rel_dir in dirs:
        base = REPO_ROOT / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" not in path.parts:
                files.append(path)
    return files


def _parse_ast(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _is_logger_call(node: ast.Call) -> bool:
    """Return True if *node* is a call to a logger/logging method."""
    if not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr not in LOGGER_METHODS:
        return False
    receiver = node.func.value
    if isinstance(receiver, ast.Name) and receiver.id in {"logger", "logging", "log"}:
        return True
    if isinstance(receiver, ast.Attribute) and receiver.attr in {"logger", "log"}:
        return True
    return False


def _find_secret_leak_in_expr(expr: ast.AST) -> str | None:
    """Return a description if *expr* references a raw secret value, else None."""
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Name) and sub.id in SENSITIVE_SECRET_NAMES:
            return f"variable '{sub.id}'"
        if isinstance(sub, ast.Attribute) and sub.attr in SENSITIVE_SECRET_NAMES:
            return f"attribute '.{sub.attr}'"
        if isinstance(sub, ast.Subscript):
            key = sub.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                if key.value in SENSITIVE_SECRET_NAMES:
                    return f"subscript ['{key.value}']"
        if isinstance(sub, ast.Call):
            is_getter = (
                (isinstance(sub.func, ast.Attribute) and sub.func.attr in {"get", "getenv"})
                or (isinstance(sub.func, ast.Name) and sub.func.id == "getenv")
            )
            if is_getter and sub.args:
                first_arg = sub.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    if first_arg.value in SENSITIVE_SECRET_NAMES:
                        return f"lookup ('{first_arg.value}')"
    return None


def _scan_source_for_logged_secrets(source: str, filename: str = "<string>") -> list[str]:
    """Scan Python source for logger.* calls that pass raw secret expressions."""
    tree = ast.parse(source, filename=filename)
    findings: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_logger_call(node):
            continue
        exprs: list[ast.AST] = list(node.args) + [kw.value for kw in node.keywords]
        for expr in exprs:
            # Plain string constants (e.g. "TRAFFIC_SECRET_KEY is not set") are diagnostic
            # text rather than raw secret values; inspect dynamic expressions and f-string
            # formatted values instead.
            if isinstance(expr, ast.Constant):
                continue
            if isinstance(expr, ast.JoinedStr):
                for part in expr.values:
                    if isinstance(part, ast.FormattedValue):
                        leak = _find_secret_leak_in_expr(part.value)
                        if leak:
                            findings.append(f"{filename}:{node.lineno}: logged {leak}")
                continue
            leak = _find_secret_leak_in_expr(expr)
            if leak:
                findings.append(f"{filename}:{node.lineno}: logged {leak}")
    return findings


def _extract_flask_routes(path: Path) -> set[str]:
    """Extract string route paths registered via @*.route(...) decorators."""
    tree = _parse_ast(path)
    routes: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "route"
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                routes.add(dec.args[0].value)
    return routes


def test_no_bare_print_in_except_blocks() -> None:
    """Modules in core/detection/signal_control/dashboard must not use print() in except blocks."""
    py_files = _iter_python_files(SOURCE_DIRS)
    assert py_files, "Expected Python source files under core/detection/signal_control/dashboard"

    violations: list[str] = []
    for path in py_files:
        tree = _parse_ast(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "print"
                ):
                    rel = path.relative_to(REPO_ROOT)
                    violations.append(f"{rel}:{sub.lineno}")

    assert not violations, (
        "Found bare print() inside except block(s); use structured logging instead: "
        + ", ".join(violations)
    )


def test_core_uses_structured_logging() -> None:
    """Verify core/ configures and uses Python's standard logging module."""
    logging_setup = REPO_ROOT / "core" / "logging_setup.py"
    assert logging_setup.is_file(), "core/logging_setup.py must exist"

    setup_tree = _parse_ast(logging_setup)
    imported_modules: set[str] = set()
    for node in ast.walk(setup_tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    assert "logging" in imported_modules, "core/logging_setup.py must import logging"

    core_files_using_logging = []
    for path in _iter_python_files(("core",)):
        tree = _parse_ast(path)
        uses_logging = any(
            (isinstance(n, ast.Import) and any(a.name == "logging" for a in n.names))
            or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("logging"))
            for n in ast.walk(tree)
        )
        if uses_logging:
            core_files_using_logging.append(path.name)

    assert core_files_using_logging, "At least one module in core/ must use logging"


def test_health_endpoint_defined_in_dashboard_app() -> None:
    """Verify a health check endpoint (/health or /healthz) is defined in dashboard/app.py."""
    app_py = REPO_ROOT / "dashboard" / "app.py"
    assert app_py.is_file(), "dashboard/app.py must exist"

    routes = _extract_flask_routes(app_py)
    health_routes = {r for r in routes if r in {"/health", "/healthz"}}
    assert health_routes, (
        f"Expected /health or /healthz route in dashboard/app.py; found routes: {sorted(routes)}"
    )


def test_readiness_and_metrics_endpoints_defined_in_dashboard_app() -> None:
    """Verify readiness (/readyz) and Prometheus metrics (/metrics) endpoints exist."""
    app_py = REPO_ROOT / "dashboard" / "app.py"
    routes = _extract_flask_routes(app_py)
    assert "/readyz" in routes, "Expected /readyz readiness endpoint in dashboard/app.py"
    assert "/metrics" in routes, "Expected /metrics observability endpoint in dashboard/app.py"


def test_no_raw_secrets_logged_in_source() -> None:
    """Verify no module logs raw SECRET_KEY, ADMIN_PASSWORD, or TRAFFIC_API_KEY values."""
    py_files = _iter_python_files(SOURCE_DIRS)
    assert py_files, "Expected Python source files to scan"

    findings: list[str] = []
    for path in py_files:
        rel = str(path.relative_to(REPO_ROOT))
        findings.extend(_scan_source_for_logged_secrets(path.read_text(encoding="utf-8"), rel))

    assert not findings, (
        "Potential raw secret value logged in logger.* call(s):\n  " + "\n  ".join(findings)
    )


def test_secret_leak_scanner_detects_synthetic_leaks() -> None:
    """Sanity-check that the AST secret-leak scanner flags real leaks and allows safe warnings."""
    leaky_samples = [
        'logger.info("key=%s", SECRET_KEY)',
        'logger.warning(f"api={os.environ[\'TRAFFIC_API_KEY\']}")',
        'logger.error("pw=%s", os.getenv("ADMIN_PASSWORD"))',
        'logging.debug("secret=%s", app.config["SECRET_KEY"])',
    ]
    for sample in leaky_samples:
        assert _scan_source_for_logged_secrets(sample), f"Scanner missed leak: {sample}"

    safe_sample = 'logger.warning("TRAFFIC_SECRET_KEY is not set; using an ephemeral key")'
    assert not _scan_source_for_logged_secrets(safe_sample)


def test_config_json_files_parse_cleanly() -> None:
    """Verify all JSON files under config/ parse cleanly with json.loads."""
    config_dir = REPO_ROOT / "config"
    assert config_dir.is_dir(), "config/ directory must exist"

    json_files = sorted(config_dir.rglob("*.json"))
    assert json_files, "Expected at least one JSON file under config/"

    for path in json_files:
        raw = path.read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            pytest.fail(f"{path.relative_to(REPO_ROOT)} failed to parse as JSON: {exc}")
        assert isinstance(parsed, (dict, list)), (
            f"{path.relative_to(REPO_ROOT)} must decode to a JSON object or array"
        )


def test_dockerfile_defines_healthcheck() -> None:
    """Verify Dockerfile defines an active HEALTHCHECK instruction when present."""
    dockerfile = REPO_ROOT / "Dockerfile"
    if not dockerfile.is_file():
        pytest.skip("Dockerfile not present in repository")

    content = dockerfile.read_text(encoding="utf-8")
    matches = re.findall(r"^\s*HEALTHCHECK\s+(.+)$", content, flags=re.MULTILINE | re.IGNORECASE)
    active_healthchecks = [m for m in matches if not m.strip().upper().startswith("NONE")]
    assert active_healthchecks, "Dockerfile must define an active HEALTHCHECK instruction"
