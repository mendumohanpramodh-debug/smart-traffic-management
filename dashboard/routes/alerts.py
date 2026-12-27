"""Webhook alert rules and delivery log routes."""

from __future__ import annotations

from urllib.parse import urlsplit

from flask import current_app, jsonify, request

from core.alerts import (
    ALERT_EVENT_LABELS,
    ALERT_EVENTS,
    WebhookURLError,
    serialize_webhook_rule,
    validate_webhook_url,
)
from core.security import client_ip, current_user, login_required, require_csrf
from dashboard.routes._blueprint import UnprefixedBlueprint

bp = UnprefixedBlueprint("alerts", __name__)


def _parse_webhook_events(raw_events) -> tuple[list[str], str | None]:
    if isinstance(raw_events, str):
        raw_list = [part.strip() for part in raw_events.split(",") if part.strip()]
    elif isinstance(raw_events, list):
        raw_list = [str(item).strip() for item in raw_events if str(item).strip()]
    else:
        return [], "events must be a non-empty list of event types"
    valid_set = set(ALERT_EVENTS)
    cleaned: list[str] = []
    for item in raw_list:
        if item not in valid_set:
            return [], f"unknown event type {item!r}; allowed: {', '.join(ALERT_EVENTS)}"
        if item not in cleaned:
            cleaned.append(item)
    if not cleaned:
        return [], "at least one trigger event is required"
    return cleaned, None


@bp.route("/api/alerts/rules", methods=["GET"])
@login_required("admin")
def api_alert_rules_list():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]
    rules = [serialize_webhook_rule(r) for r in system.db.list_webhook_rules()]
    return jsonify(
        {
            "rules": rules,
            "event_types": [{"id": key, "label": ALERT_EVENT_LABELS[key]} for key in ALERT_EVENTS],
            "dispatcher": alerts.stats(),
        }
    )


@bp.route("/api/alerts/rules", methods=["POST"])
@login_required("admin")
@require_csrf
def api_alert_rules_create():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]

    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form
    if not isinstance(payload, dict) and not hasattr(payload, "get"):
        return jsonify({"error": "invalid payload"}), 400

    raw_url = (payload.get("url") or "").strip()
    try:
        clean_url = validate_webhook_url(
            raw_url,
            allow_private=alerts.allow_private_urls,
            require_dns=False,
            resolver=alerts._resolver,
        )
    except WebhookURLError as exc:
        return jsonify({"error": str(exc)}), 400

    events, err = _parse_webhook_events(payload.get("events"))
    if err:
        return jsonify({"error": err}), 400

    raw_name = (payload.get("name") or "").strip()
    if not raw_name:
        raw_name = (urlsplit(clean_url).hostname or "Webhook rule")[:80]
    else:
        raw_name = raw_name[:80]

    try:
        cooldown = int(payload.get("cooldown_seconds", 60))
    except (TypeError, ValueError):
        return jsonify({"error": "cooldown_seconds must be an integer"}), 400
    if cooldown < 0 or cooldown > 86400:
        return jsonify({"error": "cooldown_seconds must be between 0 and 86400"}), 400

    raw_secret = payload.get("secret")
    if raw_secret is None:
        secret = ""
    elif not isinstance(raw_secret, str):
        return jsonify({"error": "secret must be a string"}), 400
    else:
        secret = raw_secret.strip()[:256]

    raw_enabled = payload.get("enabled", True)
    if isinstance(raw_enabled, bool):
        enabled = raw_enabled
    elif isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() not in ("0", "false", "no", "off")
    else:
        enabled = bool(raw_enabled)

    rule = system.db.create_webhook_rule(
        raw_name,
        clean_url,
        events,
        secret=secret,
        cooldown_seconds=cooldown,
        enabled=enabled,
    )
    user = current_user()
    system.db.audit(
        user["username"],
        user["role"],
        "webhook_rule_create",
        f"id={rule['id']} name={rule['name']} events={','.join(events)} cooldown={cooldown}s",
        client_ip(),
    )
    return jsonify({"status": "created", "rule": serialize_webhook_rule(rule)}), 201


@bp.route("/api/alerts/rules/<int:rule_id>", methods=["PATCH", "PUT"])
@login_required("admin")
@require_csrf
def api_alert_rules_update(rule_id: int):
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]

    existing = system.db.get_webhook_rule(rule_id)
    if not existing:
        return jsonify({"error": "webhook rule not found"}), 404
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form

    update_kwargs: dict = {}
    if "name" in payload:
        raw_name = (payload.get("name") or "").strip()
        if not raw_name:
            return jsonify({"error": "name must not be empty"}), 400
        update_kwargs["name"] = raw_name[:80]

    if "url" in payload:
        raw_url = (payload.get("url") or "").strip()
        try:
            update_kwargs["url"] = validate_webhook_url(
                raw_url,
                allow_private=alerts.allow_private_urls,
                require_dns=False,
                resolver=alerts._resolver,
            )
        except WebhookURLError as exc:
            return jsonify({"error": str(exc)}), 400

    if "events" in payload:
        events, err = _parse_webhook_events(payload.get("events"))
        if err:
            return jsonify({"error": err}), 400
        update_kwargs["events"] = events

    if "cooldown_seconds" in payload:
        try:
            cooldown = int(payload.get("cooldown_seconds"))
        except (TypeError, ValueError):
            return jsonify({"error": "cooldown_seconds must be an integer"}), 400
        if cooldown < 0 or cooldown > 86400:
            return jsonify({"error": "cooldown_seconds must be between 0 and 86400"}), 400
        update_kwargs["cooldown_seconds"] = cooldown

    if "secret" in payload and payload.get("secret") is not None:
        raw_secret = payload.get("secret")
        if not isinstance(raw_secret, str):
            return jsonify({"error": "secret must be a string"}), 400
        cleaned_secret = raw_secret.strip()[:256]
        if cleaned_secret != "***":
            update_kwargs["secret"] = cleaned_secret

    if "enabled" in payload:
        raw_enabled = payload.get("enabled")
        if isinstance(raw_enabled, bool):
            update_kwargs["enabled"] = raw_enabled
        elif isinstance(raw_enabled, str):
            update_kwargs["enabled"] = raw_enabled.strip().lower() not in ("0", "false", "no", "off")
        else:
            update_kwargs["enabled"] = bool(raw_enabled)

    updated = system.db.update_webhook_rule(rule_id, **update_kwargs)
    if not updated:
        return jsonify({"error": "webhook rule not found"}), 404
    user = current_user()
    changed_keys = ",".join(sorted(update_kwargs.keys())) or "none"
    system.db.audit(
        user["username"],
        user["role"],
        "webhook_rule_update",
        f"id={rule_id} fields={changed_keys} enabled={updated['enabled']}",
        client_ip(),
    )
    return jsonify({"status": "ok", "rule": serialize_webhook_rule(updated)})


@bp.route("/api/alerts/rules/<int:rule_id>", methods=["DELETE"])
@login_required("admin")
@require_csrf
def api_alert_rules_delete(rule_id: int):
    system = current_app.extensions["traffic"]["system"]
    existing = system.db.get_webhook_rule(rule_id)
    if not existing:
        return jsonify({"error": "webhook rule not found"}), 404
    system.db.delete_webhook_rule(rule_id)
    user = current_user()
    system.db.audit(
        user["username"],
        user["role"],
        "webhook_rule_delete",
        f"id={rule_id} name={existing['name']}",
        client_ip(),
    )
    return jsonify({"status": "deleted", "id": rule_id})


@bp.route("/api/alerts/rules/<int:rule_id>/test", methods=["POST"])
@login_required("admin")
@require_csrf
def api_alert_rules_test(rule_id: int):
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]
    rule = system.db.get_webhook_rule(rule_id)
    if not rule:
        return jsonify({"error": "webhook rule not found"}), 404
    delivery = alerts.send_test(rule)
    user = current_user()
    system.db.audit(
        user["username"],
        user["role"],
        "webhook_rule_test",
        f"id={rule_id} status={delivery['status']} http={delivery['http_status']}",
        client_ip(),
    )
    return jsonify({"status": "ok", "delivery": delivery})


@bp.route("/api/alerts/deliveries", methods=["GET"])
@login_required("admin")
def api_alert_deliveries():
    ext = current_app.extensions["traffic"]
    system = ext["system"]
    alerts = ext["alerts"]

    raw_limit = request.args.get("limit")
    if raw_limit is None or raw_limit == "":
        limit = 25
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be an integer"}), 400
        limit = max(1, min(limit, 100))

    raw_rule_id = request.args.get("rule_id")
    rule_id = None
    if raw_rule_id not in (None, ""):
        try:
            rule_id = int(raw_rule_id)
        except (TypeError, ValueError):
            return jsonify({"error": "rule_id must be an integer"}), 400

    return jsonify(
        {
            "recent": system.db.recent_webhook_deliveries(limit=limit, rule_id=rule_id),
            "dispatcher": alerts.stats(),
        }
    )
