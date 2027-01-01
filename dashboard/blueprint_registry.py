"""Stdlib-only Flask Blueprint modularization helper and discovery registry.

Enables incremental decomposition of ``dashboard/app.py`` into feature-scoped
blueprints (ops, analytics, SSE, incidents, intersections, sessions, api_keys)
without breaking existing routes or requiring Flask at import time.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BlueprintSpec:
    """Declarative metadata for a modular dashboard Flask Blueprint."""

    name: str
    module_path: str
    attribute: str = "bp"
    url_prefix: str | None = None
    enabled_by_default: bool = True
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name or any(ch.isspace() for ch in self.name):
            raise ValueError("BlueprintSpec.name must be a non-empty string without whitespace")

        if (
            not isinstance(self.module_path, str)
            or not self.module_path
            or not all(part.isidentifier() for part in self.module_path.split("."))
        ):
            raise ValueError(
                "BlueprintSpec.module_path must be a valid dotted Python module path"
            )

        if not isinstance(self.attribute, str) or not self.attribute.isidentifier():
            raise ValueError("BlueprintSpec.attribute must be a valid Python identifier")

        if self.url_prefix is not None:
            if not isinstance(self.url_prefix, str) or not self.url_prefix.startswith("/"):
                raise ValueError("BlueprintSpec.url_prefix must be None or start with '/'")

        if not isinstance(self.enabled_by_default, bool):
            raise ValueError("BlueprintSpec.enabled_by_default must be a bool")

        if not isinstance(self.description, str):
            raise ValueError("BlueprintSpec.description must be a str")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this spec."""
        return {
            "name": self.name,
            "module_path": self.module_path,
            "attribute": self.attribute,
            "url_prefix": self.url_prefix,
            "enabled_by_default": self.enabled_by_default,
            "description": self.description,
        }


@dataclass
class RegistrationResult:
    """Outcome summary returned by :meth:`BlueprintRegistry.apply`."""

    registered: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a plain dictionary copy of the registration result."""
        return {
            "registered": list(self.registered),
            "skipped": list(self.skipped),
            "failed": dict(self.failed),
        }


DEFAULT_BLUEPRINT_SPECS: tuple[BlueprintSpec, ...] = (
    BlueprintSpec(
        name="ops",
        module_path="dashboard.blueprints.ops",
        description="Operational health, readiness, and Prometheus metrics endpoints.",
    ),
    BlueprintSpec(
        name="analytics",
        module_path="dashboard.blueprints.analytics",
        description="Historical traffic analytics, density summaries, and export endpoints.",
    ),
    BlueprintSpec(
        name="sse",
        module_path="dashboard.blueprints.sse",
        description="Server-Sent Events live telemetry streaming endpoints.",
    ),
    BlueprintSpec(
        name="incidents",
        module_path="dashboard.blueprints.incidents",
        description="Violation, incident feed, and review management endpoints.",
    ),
    BlueprintSpec(
        name="intersections",
        module_path="dashboard.blueprints.intersections",
        description="Intersection topology, lane configuration, and signal status endpoints.",
    ),
    BlueprintSpec(
        name="sessions",
        module_path="dashboard.blueprints.sessions",
        description="User session lifecycle, authentication, and revocation endpoints.",
    ),
    BlueprintSpec(
        name="api_keys",
        module_path="dashboard.blueprints.api_keys",
        description="Scoped machine API key management endpoints.",
    ),
)


def _is_missing_target_module(exc: ModuleNotFoundError, module_path: str) -> bool:
    """Return True if *exc* indicates *module_path* (or a parent package) is absent."""
    missing = getattr(exc, "name", None)
    if not missing:
        return True
    return missing == module_path or module_path.startswith(f"{missing}.")


class BlueprintRegistry:
    """Registry that discovers and applies optional Flask Blueprints to an app."""

    def __init__(self, specs: Iterable[BlueprintSpec] | None = None) -> None:
        self._specs: dict[str, BlueprintSpec] = {}
        if specs is not None:
            for spec in specs:
                self.register_spec(spec)

    @classmethod
    def with_defaults(cls) -> BlueprintRegistry:
        """Create a registry pre-populated with :data:`DEFAULT_BLUEPRINT_SPECS`."""
        return cls(DEFAULT_BLUEPRINT_SPECS)

    def register_spec(self, spec: BlueprintSpec, *, replace: bool = False) -> None:
        """Add a :class:`BlueprintSpec` to the registry."""
        if not isinstance(spec, BlueprintSpec):
            raise TypeError("spec must be a BlueprintSpec instance")
        if not replace and spec.name in self._specs:
            raise ValueError(f"Blueprint spec {spec.name!r} is already registered")
        self._specs[spec.name] = spec

    def list_specs(self) -> list[BlueprintSpec]:
        """Return registered blueprint specs in registration order."""
        return list(self._specs.values())

    def get_spec(self, name: str) -> BlueprintSpec | None:
        """Return the spec for *name*, or ``None`` if not registered."""
        return self._specs.get(name)

    def apply(
        self,
        app: Any,
        *,
        enabled: set[str] | None = None,
        disabled: set[str] | None = None,
        importer: Callable[[str], Any] = importlib.import_module,
    ) -> RegistrationResult:
        """Import and register enabled blueprints onto *app* without crashing it.

        Supports both real Flask ``Flask`` instances and lightweight duck-typed
        stubs exposing a ``.blueprints`` mapping and ``.register_blueprint(bp, **kwargs)``.
        """
        result = RegistrationResult()
        existing = getattr(app, "blueprints", None)

        for spec in self._specs.values():
            if disabled is not None and spec.name in disabled:
                result.skipped.append(spec.name)
                continue

            if enabled is not None:
                if spec.name not in enabled:
                    result.skipped.append(spec.name)
                    continue
            elif not spec.enabled_by_default:
                result.skipped.append(spec.name)
                continue

            if isinstance(existing, Mapping) and spec.name in existing:
                result.skipped.append(spec.name)
                continue

            try:
                module = importer(spec.module_path)
            except ModuleNotFoundError as exc:
                if _is_missing_target_module(exc, spec.module_path):
                    result.skipped.append(spec.name)
                else:
                    result.failed[spec.name] = f"{type(exc).__name__}: {exc}"
                continue
            except Exception as exc:  # noqa: BLE001
                result.failed[spec.name] = f"{type(exc).__name__}: {exc}"
                continue

            try:
                blueprint = getattr(module, spec.attribute)
            except AttributeError as exc:
                result.failed[spec.name] = f"{type(exc).__name__}: {exc}"
                continue

            if blueprint is None:
                result.failed[spec.name] = (
                    f"ValueError: attribute {spec.attribute!r} on {spec.module_path!r} is None"
                )
                continue

            bp_name = getattr(blueprint, "name", None)
            if isinstance(existing, Mapping) and isinstance(bp_name, str) and bp_name in existing:
                result.skipped.append(spec.name)
                continue

            kwargs: dict[str, Any] = {}
            if spec.url_prefix is not None:
                kwargs["url_prefix"] = spec.url_prefix

            try:
                app.register_blueprint(blueprint, **kwargs)
            except Exception as exc:  # noqa: BLE001
                result.failed[spec.name] = f"{type(exc).__name__}: {exc}"
                continue

            result.registered.append(spec.name)

        return result

    @staticmethod
    def describe_routes(app: Any) -> list[dict[str, Any]]:
        """Return sorted route metadata for *app*, or ``[]`` for stubs without ``url_map``."""
        url_map = getattr(app, "url_map", None)
        if url_map is None or not hasattr(url_map, "iter_rules"):
            return []

        routes: list[dict[str, Any]] = []
        for rule in url_map.iter_rules():
            raw_methods = getattr(rule, "methods", None) or ()
            routes.append(
                {
                    "rule": str(getattr(rule, "rule", "")),
                    "endpoint": str(getattr(rule, "endpoint", "")),
                    "methods": sorted(str(m) for m in raw_methods),
                }
            )

        routes.sort(key=lambda item: (item["rule"], item["endpoint"]))
        return routes


__all__ = [
    "BlueprintRegistry",
    "BlueprintSpec",
    "DEFAULT_BLUEPRINT_SPECS",
    "RegistrationResult",
]
