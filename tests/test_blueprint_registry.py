"""Self-contained unit tests for ``dashboard.blueprint_registry``."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard.blueprint_registry import (
    DEFAULT_BLUEPRINT_SPECS,
    BlueprintRegistry,
    BlueprintSpec,
    RegistrationResult,
)


class _StubBlueprint:
    def __init__(self, name: str) -> None:
        self.name = name


class _StubRule:
    def __init__(self, rule: str, endpoint: str, methods: set[str] | None) -> None:
        self.rule = rule
        self.endpoint = endpoint
        self.methods = methods


class _StubUrlMap:
    def __init__(self, rules: list[_StubRule]) -> None:
        self._rules = rules

    def iter_rules(self):
        return iter(self._rules)


class _StubApp:
    def __init__(self, *, rules: list[_StubRule] | None = None) -> None:
        self.blueprints: dict[str, Any] = {}
        self.registered_calls: list[tuple[Any, dict[str, Any]]] = []
        if rules is not None:
            self.url_map = _StubUrlMap(rules)

    def register_blueprint(self, bp: Any, **kwargs: Any) -> None:
        self.registered_calls.append((bp, kwargs))
        bp_name = getattr(bp, "name", f"bp_{len(self.blueprints)}")
        self.blueprints[bp_name] = bp


# ---------------------------------------------------------------------------
# BlueprintSpec validation and serialization
# ---------------------------------------------------------------------------


def test_blueprint_spec_defaults_and_to_dict() -> None:
    spec = BlueprintSpec(
        name="ops",
        module_path="dashboard.blueprints.ops",
        url_prefix="/ops",
        description="Operational endpoints",
    )
    assert spec.attribute == "bp"
    assert spec.enabled_by_default is True
    assert spec.to_dict() == {
        "name": "ops",
        "module_path": "dashboard.blueprints.ops",
        "attribute": "bp",
        "url_prefix": "/ops",
        "enabled_by_default": True,
        "description": "Operational endpoints",
    }


def test_blueprint_spec_is_frozen() -> None:
    spec = BlueprintSpec(name="ops", module_path="dashboard.blueprints.ops")
    with pytest.raises(FrozenInstanceError):
        spec.name = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "", "module_path": "dashboard.ops"},
        {"name": "   ", "module_path": "dashboard.ops"},
        {"name": "bad name", "module_path": "dashboard.ops"},
        {"name": "ops", "module_path": ""},
        {"name": "ops", "module_path": "dashboard..ops"},
        {"name": "ops", "module_path": "123invalid.ops"},
        {"name": "ops", "module_path": "dashboard.ops", "attribute": ""},
        {"name": "ops", "module_path": "dashboard.ops", "attribute": "not-valid"},
        {"name": "ops", "module_path": "dashboard.ops", "url_prefix": ""},
        {"name": "ops", "module_path": "dashboard.ops", "url_prefix": "api/ops"},
        {"name": "ops", "module_path": "dashboard.ops", "enabled_by_default": "yes"},
        {"name": "ops", "module_path": "dashboard.ops", "description": 42},
    ],
)
def test_blueprint_spec_rejects_invalid_fields(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        BlueprintSpec(**kwargs)


def test_default_blueprint_specs_cover_expected_domains() -> None:
    assert isinstance(DEFAULT_BLUEPRINT_SPECS, tuple)
    names = [spec.name for spec in DEFAULT_BLUEPRINT_SPECS]
    assert names == [
        "ops",
        "analytics",
        "sse",
        "incidents",
        "intersections",
        "sessions",
        "api_keys",
    ]
    assert len(set(names)) == len(names)


def test_registration_result_to_dict_returns_defensive_copy() -> None:
    res = RegistrationResult(
        registered=["ops"],
        skipped=["sse"],
        failed={"analytics": "RuntimeError: boom"},
    )
    as_dict = res.to_dict()
    assert as_dict == {
        "registered": ["ops"],
        "skipped": ["sse"],
        "failed": {"analytics": "RuntimeError: boom"},
    }
    as_dict["registered"].append("mutated")
    as_dict["failed"]["extra"] = "bad"
    assert res.registered == ["ops"]
    assert "extra" not in res.failed


# ---------------------------------------------------------------------------
# BlueprintRegistry CRUD
# ---------------------------------------------------------------------------


def test_registry_register_list_and_get_spec() -> None:
    reg = BlueprintRegistry()
    ops = BlueprintSpec(name="ops", module_path="dashboard.blueprints.ops")
    sse = BlueprintSpec(name="sse", module_path="dashboard.blueprints.sse")

    reg.register_spec(ops)
    reg.register_spec(sse)

    assert reg.list_specs() == [ops, sse]
    assert reg.get_spec("ops") is ops
    assert reg.get_spec("missing") is None

    with pytest.raises(ValueError, match="already registered"):
        reg.register_spec(ops)

    ops_v2 = BlueprintSpec(name="ops", module_path="dashboard.ops_v2")
    reg.register_spec(ops_v2, replace=True)
    assert reg.get_spec("ops") is ops_v2


def test_registry_register_spec_rejects_non_spec() -> None:
    reg = BlueprintRegistry()
    with pytest.raises(TypeError):
        reg.register_spec("ops")  # type: ignore[arg-type]


def test_registry_with_defaults_skips_uncreated_optional_modules() -> None:
    reg = BlueprintRegistry.with_defaults()
    app = _StubApp()
    result = reg.apply(app)
    assert result.registered == []
    assert result.failed == {}
    assert result.skipped == [spec.name for spec in DEFAULT_BLUEPRINT_SPECS]


# ---------------------------------------------------------------------------
# BlueprintRegistry.apply behavior
# ---------------------------------------------------------------------------


def test_apply_registers_blueprints_and_passes_url_prefix() -> None:
    ops_spec = BlueprintSpec(
        name="ops",
        module_path="fake.ops",
        attribute="ops_bp",
        url_prefix="/ops",
    )
    sse_spec = BlueprintSpec(name="sse", module_path="fake.sse")

    modules = {
        "fake.ops": SimpleNamespace(ops_bp=_StubBlueprint("ops")),
        "fake.sse": SimpleNamespace(bp=_StubBlueprint("sse")),
    }

    reg = BlueprintRegistry([ops_spec, sse_spec])
    app = _StubApp()

    result = reg.apply(app, importer=modules.__getitem__)
    assert result.registered == ["ops", "sse"]
    assert result.skipped == []
    assert result.failed == {}

    assert len(app.registered_calls) == 2
    assert app.registered_calls[0][1] == {"url_prefix": "/ops"}
    assert app.registered_calls[1][1] == {}
    assert set(app.blueprints) == {"ops", "sse"}


def test_apply_is_idempotent_for_duplicate_blueprints() -> None:
    spec_same_name = BlueprintSpec(name="ops", module_path="fake.ops")
    spec_aliased = BlueprintSpec(name="incidents_mod", module_path="fake.incidents")

    modules = {
        "fake.ops": SimpleNamespace(bp=_StubBlueprint("ops")),
        "fake.incidents": SimpleNamespace(bp=_StubBlueprint("incidents")),
    }

    reg = BlueprintRegistry([spec_same_name, spec_aliased])
    app = _StubApp()
    app.blueprints["incidents"] = _StubBlueprint("incidents")

    first = reg.apply(app, importer=modules.__getitem__)
    assert first.registered == ["ops"]
    assert first.skipped == ["incidents_mod"]
    assert first.failed == {}

    # Second apply skips both already-registered blueprints without error.
    second = reg.apply(app, importer=modules.__getitem__)
    assert second.registered == []
    assert second.skipped == ["ops", "incidents_mod"]
    assert second.failed == {}
    assert len(app.registered_calls) == 1


def test_apply_enabled_disabled_and_enabled_by_default_filtering() -> None:
    specs = [
        BlueprintSpec(name="ops", module_path="fake.ops", enabled_by_default=True),
        BlueprintSpec(name="analytics", module_path="fake.analytics", enabled_by_default=True),
        BlueprintSpec(name="experimental", module_path="fake.exp", enabled_by_default=False),
    ]
    modules = {
        "fake.ops": SimpleNamespace(bp=_StubBlueprint("ops")),
        "fake.analytics": SimpleNamespace(bp=_StubBlueprint("analytics")),
        "fake.exp": SimpleNamespace(bp=_StubBlueprint("experimental")),
    }

    reg = BlueprintRegistry(specs)

    # Default run skips enabled_by_default=False and explicitly disabled specs.
    app1 = _StubApp()
    res1 = reg.apply(app1, disabled={"analytics"}, importer=modules.__getitem__)
    assert res1.registered == ["ops"]
    assert res1.skipped == ["analytics", "experimental"]
    assert res1.failed == {}

    # Explicit enabled set can opt-in an enabled_by_default=False spec;
    # disabled still takes precedence over enabled.
    app2 = _StubApp()
    res2 = reg.apply(
        app2,
        enabled={"ops", "experimental"},
        disabled={"ops"},
        importer=modules.__getitem__,
    )
    assert res2.registered == ["experimental"]
    assert res2.skipped == ["ops", "analytics"]
    assert res2.failed == {}

    # Empty enabled set skips everything.
    app3 = _StubApp()
    res3 = reg.apply(app3, enabled=set(), importer=modules.__getitem__)
    assert res3.registered == []
    assert res3.skipped == ["ops", "analytics", "experimental"]


def test_apply_handles_missing_modules_vs_broken_attributes_and_errors() -> None:
    specs = [
        BlueprintSpec(name="missing_opt", module_path="dashboard.blueprints.missing_opt"),
        BlueprintSpec(name="missing_parent", module_path="dashboard.uncreated.sub"),
        BlueprintSpec(name="broken_dep", module_path="dashboard.blueprints.broken_dep"),
        BlueprintSpec(name="missing_attr", module_path="fake.missing_attr", attribute="bp"),
        BlueprintSpec(name="none_attr", module_path="fake.none_attr", attribute="bp"),
        BlueprintSpec(name="import_crash", module_path="fake.crash"),
        BlueprintSpec(name="register_crash", module_path="fake.reg_crash"),
        BlueprintSpec(name="healthy", module_path="fake.healthy"),
    ]

    def fake_importer(module_path: str) -> Any:
        if module_path == "dashboard.blueprints.missing_opt":
            raise ModuleNotFoundError("No module named 'dashboard.blueprints.missing_opt'", name=module_path)
        if module_path == "dashboard.uncreated.sub":
            raise ModuleNotFoundError("No module named 'dashboard.uncreated'", name="dashboard.uncreated")
        if module_path == "dashboard.blueprints.broken_dep":
            raise ModuleNotFoundError("No module named 'third_party_missing'", name="third_party_missing")
        if module_path == "fake.missing_attr":
            return SimpleNamespace(other="not_bp")
        if module_path == "fake.none_attr":
            return SimpleNamespace(bp=None)
        if module_path == "fake.crash":
            raise RuntimeError("syntax or init failure")
        if module_path == "fake.reg_crash":
            return SimpleNamespace(bp=_StubBlueprint("explode"))
        if module_path == "fake.healthy":
            return SimpleNamespace(bp=_StubBlueprint("healthy"))
        raise AssertionError(f"Unexpected module_path: {module_path}")

    class _ExplodingApp(_StubApp):
        def register_blueprint(self, bp: Any, **kwargs: Any) -> None:
            if getattr(bp, "name", None) == "explode":
                raise ValueError("duplicate route collision")
            super().register_blueprint(bp, **kwargs)

    reg = BlueprintRegistry(specs)
    app = _ExplodingApp()
    result = reg.apply(app, importer=fake_importer)

    assert result.registered == ["healthy"]
    assert result.skipped == ["missing_opt", "missing_parent"]
    assert set(result.failed) == {
        "broken_dep",
        "missing_attr",
        "none_attr",
        "import_crash",
        "register_crash",
    }
    assert "ModuleNotFoundError" in result.failed["broken_dep"]
    assert "AttributeError" in result.failed["missing_attr"]
    assert "ValueError" in result.failed["none_attr"]
    assert "RuntimeError" in result.failed["import_crash"]
    assert "ValueError" in result.failed["register_crash"]


# ---------------------------------------------------------------------------
# describe_routes
# ---------------------------------------------------------------------------


def test_describe_routes_returns_empty_for_stub_without_url_map() -> None:
    app = _StubApp()
    assert BlueprintRegistry.describe_routes(app) == []
    assert BlueprintRegistry().describe_routes(app) == []


def test_describe_routes_returns_sorted_metadata() -> None:
    rules = [
        _StubRule("/api/status", "ops.status", {"HEAD", "GET", "OPTIONS"}),
        _StubRule("/healthz", "ops.healthz", {"GET"}),
        _StubRule("/api/incidents", "incidents.list", {"POST", "GET"}),
        _StubRule("/api/incidents", "incidents.export", None),
    ]
    app = _StubApp(rules=rules)

    described = BlueprintRegistry.describe_routes(app)
    assert described == [
        {"rule": "/api/incidents", "endpoint": "incidents.export", "methods": []},
        {"rule": "/api/incidents", "endpoint": "incidents.list", "methods": ["GET", "POST"]},
        {"rule": "/api/status", "endpoint": "ops.status", "methods": ["GET", "HEAD", "OPTIONS"]},
        {"rule": "/healthz", "endpoint": "ops.healthz", "methods": ["GET"]},
    ]
