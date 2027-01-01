"""Stdlib-only AST & static route/config contract verification suite.

Inspects ``dashboard/app.py`` via Python's ``ast`` module and validates
``config/system_config.json`` without importing Flask, OpenCV, PyYAML, or
loading any model weights.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_PATH = REPO_ROOT / "dashboard" / "app.py"
CONFIG_PATH = REPO_ROOT / "config" / "system_config.json"

HTTP_SHORTHAND_METHODS = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
}
VALID_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
AUTH_DECORATORS = {"login_required", "api_auth"}

# Flask URL rule segment pattern: literal path characters or <name> / <converter:name>
ROUTE_PATH_RE = re.compile(
    r"^/(?:(?:[A-Za-z0-9._~-]+|<[A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z_][A-Za-z0-9_]*)?>)"
    r"(?:/(?:[A-Za-z0-9._~-]+|<[A-Za-z_][A-Za-z0-9_]*(?::[A-Za-z_][A-Za-z0-9_]*)?>))*)?$"
)


@dataclass(frozen=True)
class RouteSpec:
    path: str
    methods: tuple[str, ...]
    function: str
    lineno: int
    decorators: tuple[str, ...]


def _decorator_name(node: ast.expr) -> str | None:
    """Return the unqualified decorator identifier name for a decorator AST node."""
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _extract_string_literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_methods_kwarg(call: ast.Call) -> tuple[str, ...]:
    for kw in call.keywords:
        if kw.arg == "methods":
            val = kw.value
            if isinstance(val, (ast.List, ast.Tuple, ast.Set)):
                extracted: list[str] = []
                for elt in val.elts:
                    method = _extract_string_literal(elt)
                    if method is not None:
                        extracted.append(method.upper())
                if extracted:
                    return tuple(extracted)
    return ("GET",)


def _extract_routes(source_path: Path) -> list[RouteSpec]:
    """Parse a Flask module with AST and extract all route decorator registrations."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    routes: list[RouteSpec] = []

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        all_decorators = tuple(
            name for dec in node.decorator_list if (name := _decorator_name(dec)) is not None
        )

        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            if not isinstance(dec.func, ast.Attribute):
                continue

            attr = dec.func.attr
            if attr == "route":
                methods = _extract_methods_kwarg(dec)
            elif attr in HTTP_SHORTHAND_METHODS:
                methods = (HTTP_SHORTHAND_METHODS[attr],)
            else:
                continue

            path_node: ast.expr | None = dec.args[0] if dec.args else None
            if path_node is None:
                for kw in dec.keywords:
                    if kw.arg == "rule":
                        path_node = kw.value
                        break

            path = _extract_string_literal(path_node)
            if path is None:
                continue

            routes.append(
                RouteSpec(
                    path=path,
                    methods=methods,
                    function=node.name,
                    lineno=node.lineno,
                    decorators=all_decorators,
                )
            )

    routes.sort(key=lambda r: (r.lineno, r.path))
    return routes


@pytest.fixture(scope="module")
def app_routes() -> list[RouteSpec]:
    assert APP_PATH.is_file(), f"Expected Flask app module at {APP_PATH}"
    return _extract_routes(APP_PATH)


@pytest.fixture(scope="module")
def system_config() -> dict:
    assert CONFIG_PATH.is_file(), f"Expected config file at {CONFIG_PATH}"
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "system_config.json root must be a JSON object"
    return data


def test_dashboard_app_defines_valid_routes(app_routes: list[RouteSpec]) -> None:
    assert app_routes, "No Flask routes were extracted from dashboard/app.py"
    for route in app_routes:
        assert route.path.startswith("/"), f"Route {route.path!r} ({route.function}) must start with '/'"
        assert ROUTE_PATH_RE.match(route.path), (
            f"Route {route.path!r} ({route.function}:{route.lineno}) violates URL path conventions"
        )
        assert route.methods, f"Route {route.path!r} ({route.function}) has no HTTP methods"
        for method in route.methods:
            assert method in VALID_HTTP_METHODS, (
                f"Invalid HTTP method {method!r} on {route.path!r} ({route.function}:{route.lineno})"
            )


@pytest.mark.parametrize(
    ("path", "expected_method"),
    [
        ("/healthz", "GET"),
        ("/readyz", "GET"),
        ("/metrics", "GET"),
        ("/login", "GET"),
        ("/login", "POST"),
        ("/logout", "POST"),
        ("/account/password", "POST"),
        ("/api/status", "GET"),
        ("/api/stats", "GET"),
        ("/api/violations", "GET"),
        ("/api/signals", "GET"),
        ("/api/override", "POST"),
        ("/api/override/clear", "POST"),
        ("/api/audit", "GET"),
        ("/api/users", "GET"),
        ("/api/users", "POST"),
        ("/api/jobs/<job_id>", "GET"),
        ("/api/purge", "POST"),
    ],
)
def test_critical_core_routes_exist(
    app_routes: list[RouteSpec], path: str, expected_method: str
) -> None:
    registered = {(route.path, method) for route in app_routes for method in route.methods}
    assert (path, expected_method) in registered, (
        f"Missing required route contract: {expected_method} {path}"
    )


def test_no_duplicate_route_method_registrations(app_routes: list[RouteSpec]) -> None:
    seen: dict[tuple[str, str], RouteSpec] = {}
    duplicates: list[str] = []
    for route in app_routes:
        for method in route.methods:
            key = (route.path, method)
            if key in seen:
                prev = seen[key]
                duplicates.append(
                    f"{method} {route.path} registered in both "
                    f"{prev.function}:{prev.lineno} and {route.function}:{route.lineno}"
                )
            else:
                seen[key] = route
    assert not duplicates, "Duplicate route/method registrations found:\n" + "\n".join(duplicates)


def test_state_mutating_api_routes_require_auth_and_csrf(app_routes: list[RouteSpec]) -> None:
    mutating_api_routes = [
        route
        for route in app_routes
        if route.path.startswith("/api/") and any(m in MUTATING_METHODS for m in route.methods)
    ]
    assert mutating_api_routes, "Expected at least one state-mutating /api/ route"

    for route in mutating_api_routes:
        dec_set = set(route.decorators)
        assert dec_set & AUTH_DECORATORS, (
            f"Mutating API route {route.methods} {route.path} ({route.function}:{route.lineno}) "
            f"must be protected by one of {sorted(AUTH_DECORATORS)}, found {route.decorators}"
        )
        assert "require_csrf" in dec_set, (
            f"Mutating API route {route.methods} {route.path} ({route.function}:{route.lineno}) "
            f"must be protected by @require_csrf, found {route.decorators}"
        )


def test_all_api_routes_require_authentication(app_routes: list[RouteSpec]) -> None:
    api_routes = [route for route in app_routes if route.path.startswith("/api/")]
    assert api_routes, "Expected /api/ routes in dashboard/app.py"
    for route in api_routes:
        assert set(route.decorators) & AUTH_DECORATORS, (
            f"API route {route.methods} {route.path} ({route.function}:{route.lineno}) "
            f"is missing an auth decorator ({sorted(AUTH_DECORATORS)})"
        )


def test_health_probes_are_public_get_routes(app_routes: list[RouteSpec]) -> None:
    by_path = {route.path: route for route in app_routes}
    for probe in ("/healthz", "/readyz"):
        assert probe in by_path, f"Health probe {probe} must be registered"
        route = by_path[probe]
        assert route.methods == ("GET",), f"Health probe {probe} must only allow GET"
        assert not (set(route.decorators) & AUTH_DECORATORS), (
            f"Health probe {probe} must remain public, found decorators {route.decorators}"
        )


def test_system_config_has_required_top_level_sections(system_config: dict) -> None:
    required_sections = {
        "camera_source",
        "resolution",
        "fps",
        "processing",
        "models",
        "lanes",
        "stopline",
        "signal",
        "violations",
        "database",
        "retention",
        "logging",
        "uploads",
        "security",
    }
    missing = required_sections - set(system_config.keys())
    assert not missing, f"config/system_config.json missing required top-level keys: {sorted(missing)}"


def test_system_config_section_invariants(system_config: dict) -> None:
    resolution = system_config["resolution"]
    assert isinstance(resolution, list) and len(resolution) == 2
    assert all(isinstance(dim, int) and dim > 0 for dim in resolution)

    lanes = system_config["lanes"]
    assert isinstance(lanes, dict) and set(lanes.keys()) == {"north", "east", "south", "west"}
    for lane_name, lane_cfg in lanes.items():
        assert isinstance(lane_cfg, dict), f"Lane {lane_name!r} config must be an object"
        region = lane_cfg.get("region")
        assert isinstance(region, list) and len(region) >= 3, (
            f"Lane {lane_name!r} must define a polygon with at least 3 points"
        )
        for pt in region:
            assert isinstance(pt, list) and len(pt) == 2, f"Invalid polygon point {pt!r} in lane {lane_name!r}"
            assert all(isinstance(coord, (int, float)) for coord in pt)

    signal = system_config["signal"]
    assert isinstance(signal, dict)
    assert 0 < signal["min_green"] <= signal["max_green"]
    assert signal["yellow"] > 0
    assert signal["all_red"] >= 0
    assert isinstance(signal["adaptive"], bool)

    models = system_config["models"]
    assert isinstance(models, dict)
    assert isinstance(models.get("detector"), str) and models["detector"].endswith(".pt")
    assert models.get("allow_download") is False
    assert isinstance(models.get("vehicle_classes"), list) and len(models["vehicle_classes"]) > 0

    security = system_config["security"]
    assert isinstance(security, dict)
    assert isinstance(security.get("port"), int) and 1 <= security["port"] <= 65535
