"""Blueprint helper that preserves unprefixed Flask endpoint names."""

from __future__ import annotations

from typing import Any

from flask import Blueprint
from flask.blueprints import BlueprintSetupState
from flask.sansio.scaffold import _endpoint_from_view_func


class _UnprefixedBlueprintSetupState(BlueprintSetupState):
    """Registers blueprint URL rules without prepending ``<blueprint>.`` to endpoints."""

    def add_url_rule(
        self,
        rule: str,
        endpoint: str | None = None,
        view_func: Any = None,
        **options: Any,
    ) -> None:
        if self.url_prefix is not None:
            if rule:
                rule = "/".join((self.url_prefix.rstrip("/"), rule.lstrip("/")))
            else:
                rule = self.url_prefix
        options.setdefault("subdomain", self.subdomain)
        if endpoint is None:
            endpoint = _endpoint_from_view_func(view_func)
        defaults = self.url_defaults
        if "defaults" in options:
            defaults = dict(defaults, **options.pop("defaults"))

        self.app.add_url_rule(
            rule,
            endpoint,
            view_func,
            defaults=defaults,
            **options,
        )


class UnprefixedBlueprint(Blueprint):
    """Flask Blueprint that preserves top-level unprefixed endpoint names."""

    def make_setup_state(
        self, app: Any, options: dict[str, Any], first_registration: bool = False
    ) -> BlueprintSetupState:
        return _UnprefixedBlueprintSetupState(self, app, options, first_registration)
