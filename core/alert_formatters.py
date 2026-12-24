"""Standalone, stdlib-only alert payload formatters for Slack, Teams, and PagerDuty.

This module intentionally uses only the Python standard library so it can be
imported and executed in lightweight webhook workers, CLI tools, or unit tests
without requiring PyYAML, OpenCV, Flask, or YOLO model weights.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Mapping
from urllib.parse import urlsplit

VALID_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "high", "critical"})
VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "emergency_preemption",
        "congestion_spike",
        "violation_burst",
        "camera_offline",
        "system_health",
    }
)
VALID_TARGETS: frozenset[str] = frozenset({"slack", "teams", "pagerduty"})
VALID_PAGERDUTY_ACTIONS: frozenset[str] = frozenset({"trigger", "acknowledge", "resolve"})

_PAGERDUTY_SEVERITY_MAP: dict[str, str] = {
    "info": "info",
    "warning": "warning",
    "high": "error",
    "critical": "critical",
}

_TEAMS_SEVERITY_STYLE: dict[str, tuple[str, str]] = {
    "info": ("accent", "Accent"),
    "warning": ("warning", "Warning"),
    "high": ("attention", "Attention"),
    "critical": ("attention", "Attention"),
}

_SLACK_SEVERITY_BADGE: dict[str, str] = {
    "info": "INFO",
    "warning": "WARNING",
    "high": "HIGH",
    "critical": "CRITICAL",
}

_SLACK_MAX_HEADER_LEN = 150
_SLACK_MAX_SECTION_TEXT_LEN = 3000
_SLACK_MAX_FIELDS_PER_SECTION = 10
_PAGERDUTY_MAX_SUMMARY_LEN = 1024
_PAGERDUTY_MAX_DEDUP_KEY_LEN = 255

_SLACK_SPECIAL_MENTION_RE = re.compile(
    r"<!(?:channel|here|everyone|subteam\^[^>]*)(?:\|[^>]*)?>",
    re.IGNORECASE,
)
_AT_MASS_MENTION_RE = re.compile(
    r"(?<!\w)@(?:channel|here|everyone)\b",
    re.IGNORECASE,
)
_TEAMS_AT_TAG_RE = re.compile(r"</?at>", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _validate_iso_timestamp(value: Any) -> str:
    ts = _require_non_empty_str(value, "timestamp")
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"timestamp must be a valid ISO-8601 string: {ts!r}") from exc
    return ts


def _validate_dashboard_url(dashboard_url: str | None) -> str | None:
    if dashboard_url is None:
        return None
    if not isinstance(dashboard_url, str) or not dashboard_url.strip():
        raise ValueError("dashboard_url must be a non-empty http(s) URL")
    cleaned = dashboard_url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"dashboard_url must be a valid http(s) URL: {dashboard_url!r}")
    return cleaned


def _strip_mass_mentions(text: str) -> str:
    """Remove Slack/Teams mass-mention tokens and control characters."""
    cleaned = _CONTROL_CHARS_RE.sub("", text)
    cleaned = _SLACK_SPECIAL_MENTION_RE.sub("", cleaned)
    cleaned = _AT_MASS_MENTION_RE.sub("", cleaned)
    cleaned = _TEAMS_AT_TAG_RE.sub("", cleaned)
    # Collapse repeated horizontal spaces introduced by removals while keeping newlines.
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(lines).strip()


def _sanitize_plain(text: str, *, fallback: str = "[redacted]") -> str:
    cleaned = _strip_mass_mentions(text)
    return cleaned if cleaned else fallback


def _sanitize_slack_mrkdwn(text: str, *, fallback: str = "[redacted]") -> str:
    cleaned = _strip_mass_mentions(text)
    cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return cleaned if cleaned else fallback


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _to_json_safe(value: Any) -> Any:
    """Recursively convert values into JSON-serializable, mention-safe primitives."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _strip_mass_mentions(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, Mapping):
        return {_strip_mass_mentions(str(k)): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(item) for item in value]
    return _strip_mass_mentions(str(value))


def _resolve_timestamp(alert: TrafficAlert) -> str:
    if alert.timestamp is not None:
        return alert.timestamp
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class TrafficAlert:
    """Immutable, validated alert event emitted by the traffic management pipeline."""

    event_type: str
    severity: str
    title: str
    message: str
    intersection_id: str = "default"
    lane: str | None = None
    timestamp: str | None = None
    details: Mapping[str, Any] | None = None
    dedup_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, str) or self.event_type not in VALID_EVENT_TYPES:
            raise ValueError(
                f"Invalid event_type {self.event_type!r}; expected one of {sorted(VALID_EVENT_TYPES)}"
            )
        if not isinstance(self.severity, str) or self.severity not in VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity {self.severity!r}; expected one of {sorted(VALID_SEVERITIES)}"
            )

        object.__setattr__(self, "title", _require_non_empty_str(self.title, "title"))
        object.__setattr__(self, "message", _require_non_empty_str(self.message, "message"))
        object.__setattr__(
            self,
            "intersection_id",
            _require_non_empty_str(self.intersection_id, "intersection_id"),
        )

        if self.lane is not None:
            object.__setattr__(self, "lane", _require_non_empty_str(self.lane, "lane"))

        if self.timestamp is not None:
            object.__setattr__(self, "timestamp", _validate_iso_timestamp(self.timestamp))

        if self.details is not None:
            if not isinstance(self.details, Mapping):
                raise ValueError("details must be a mapping when provided")
            object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

        if self.dedup_key is not None:
            cleaned_key = _require_non_empty_str(self.dedup_key, "dedup_key")
            if len(cleaned_key) > _PAGERDUTY_MAX_DEDUP_KEY_LEN:
                raise ValueError(
                    f"dedup_key length must be <= {_PAGERDUTY_MAX_DEDUP_KEY_LEN} characters"
                )
            object.__setattr__(self, "dedup_key", cleaned_key)


def _require_alert(alert: Any) -> TrafficAlert:
    if not isinstance(alert, TrafficAlert):
        raise TypeError(f"alert must be a TrafficAlert instance, got {type(alert).__name__}")
    return alert


def compute_dedup_key(alert: TrafficAlert) -> str:
    """Return an explicit or deterministic deduplication key for an alert.

    The derived key is intentionally independent of ``timestamp`` and ``message``
    so repeated triggers and subsequent resolve events for the same intersection,
    event type, and lane correlate cleanly.
    """
    _require_alert(alert)
    if alert.dedup_key is not None:
        return alert.dedup_key
    canonical = f"{alert.intersection_id}\x00{alert.event_type}\x00{alert.lane or ''}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"stm:{digest}"


def format_slack_payload(
    alert: TrafficAlert,
    *,
    dashboard_url: str | None = None,
) -> dict[str, Any]:
    """Format a ``TrafficAlert`` as a Slack Block Kit webhook payload."""
    _require_alert(alert)
    url = _validate_dashboard_url(dashboard_url)

    badge = _SLACK_SEVERITY_BADGE[alert.severity]
    plain_title = _sanitize_plain(alert.title, fallback=alert.event_type)
    plain_message = _sanitize_plain(alert.message, fallback=alert.event_type)
    mrkdwn_message = _truncate(
        _sanitize_slack_mrkdwn(alert.message, fallback=alert.event_type),
        _SLACK_MAX_SECTION_TEXT_LEN,
    )
    intersection_mrkdwn = _sanitize_slack_mrkdwn(alert.intersection_id)
    lane_mrkdwn = _sanitize_slack_mrkdwn(alert.lane) if alert.lane else "N/A"
    timestamp = _resolve_timestamp(alert)
    dedup_key = compute_dedup_key(alert)

    header_text = _truncate(f"[{badge}] {plain_title}", _SLACK_MAX_HEADER_LEN)
    fallback_text = _truncate(f"[{badge}] {plain_title} — {plain_message}", _SLACK_MAX_SECTION_TEXT_LEN)

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": header_text,
                "emoji": True,
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": mrkdwn_message,
            },
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Severity:*\n{badge}"},
                {"type": "mrkdwn", "text": f"*Event Type:*\n`{alert.event_type}`"},
                {"type": "mrkdwn", "text": f"*Intersection:*\n`{intersection_mrkdwn}`"},
                {"type": "mrkdwn", "text": f"*Lane:*\n`{lane_mrkdwn}`"},
            ],
        },
    ]

    if alert.details:
        detail_fields = [
            {
                "type": "mrkdwn",
                "text": (
                    f"*{_sanitize_slack_mrkdwn(str(key))}:*\n"
                    f"{_sanitize_slack_mrkdwn(str(_to_json_safe(val)))}"
                ),
            }
            for key, val in alert.details.items()
        ]
        for idx in range(0, len(detail_fields), _SLACK_MAX_FIELDS_PER_SECTION):
            blocks.append(
                {
                    "type": "section",
                    "fields": detail_fields[idx : idx + _SLACK_MAX_FIELDS_PER_SECTION],
                }
            )

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"Timestamp: `{_sanitize_slack_mrkdwn(timestamp)}` | "
                        f"Dedup Key: `{_sanitize_slack_mrkdwn(dedup_key)}`"
                    ),
                }
            ],
        }
    )

    if url is not None:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "Open Dashboard",
                            "emoji": True,
                        },
                        "url": url,
                        "action_id": "open_traffic_dashboard",
                    }
                ],
            }
        )

    return {
        "text": fallback_text,
        "blocks": blocks,
    }


def format_teams_payload(
    alert: TrafficAlert,
    *,
    dashboard_url: str | None = None,
) -> dict[str, Any]:
    """Format a ``TrafficAlert`` as a Microsoft Teams Adaptive Card v1.4 envelope."""
    _require_alert(alert)
    url = _validate_dashboard_url(dashboard_url)

    container_style, text_color = _TEAMS_SEVERITY_STYLE[alert.severity]
    plain_title = _sanitize_plain(alert.title, fallback=alert.event_type)
    plain_message = _sanitize_plain(alert.message, fallback=alert.event_type)
    plain_intersection = _sanitize_plain(alert.intersection_id)
    plain_lane = _sanitize_plain(alert.lane) if alert.lane else "N/A"
    timestamp = _resolve_timestamp(alert)
    dedup_key = compute_dedup_key(alert)

    facts: list[dict[str, str]] = [
        {"title": "Severity", "value": alert.severity.upper()},
        {"title": "Event Type", "value": alert.event_type},
        {"title": "Intersection", "value": plain_intersection},
        {"title": "Lane", "value": plain_lane},
        {"title": "Timestamp", "value": timestamp},
        {"title": "Dedup Key", "value": dedup_key},
    ]

    if alert.details:
        for key, val in alert.details.items():
            facts.append(
                {
                    "title": _sanitize_plain(str(key), fallback="detail"),
                    "value": str(_to_json_safe(val)),
                }
            )

    card_content: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
            {
                "type": "Container",
                "style": container_style,
                "bleed": True,
                "items": [
                    {
                        "type": "TextBlock",
                        "text": f"[{alert.severity.upper()}] {plain_title}",
                        "weight": "Bolder",
                        "size": "Large",
                        "wrap": True,
                        "color": text_color,
                    }
                ],
            },
            {
                "type": "TextBlock",
                "text": plain_message,
                "wrap": True,
            },
            {
                "type": "FactSet",
                "facts": facts,
            },
        ],
    }

    if url is not None:
        card_content["actions"] = [
            {
                "type": "Action.OpenUrl",
                "title": "Open Dashboard",
                "url": url,
            }
        ]

    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": card_content,
            }
        ],
    }


def format_pagerduty_payload(
    alert: TrafficAlert,
    *,
    routing_key: str,
    action: str = "trigger",
    dashboard_url: str | None = None,
) -> dict[str, Any]:
    """Format a ``TrafficAlert`` as a PagerDuty Events API v2 payload."""
    _require_alert(alert)
    cleaned_routing_key = _require_non_empty_str(routing_key, "routing_key")
    if not isinstance(action, str) or action not in VALID_PAGERDUTY_ACTIONS:
        raise ValueError(
            f"Invalid PagerDuty action {action!r}; expected one of {sorted(VALID_PAGERDUTY_ACTIONS)}"
        )
    url = _validate_dashboard_url(dashboard_url)

    plain_title = _sanitize_plain(alert.title, fallback=alert.event_type)
    plain_message = _sanitize_plain(alert.message, fallback=alert.event_type)
    plain_intersection = _sanitize_plain(alert.intersection_id)
    plain_lane = _sanitize_plain(alert.lane) if alert.lane else None
    timestamp = _resolve_timestamp(alert)
    dedup_key = compute_dedup_key(alert)

    summary = _truncate(
        f"[{alert.severity.upper()}] {plain_title}: {plain_message}",
        _PAGERDUTY_MAX_SUMMARY_LEN,
    )
    source = (
        f"smart-traffic-management:{plain_intersection}:{plain_lane}"
        if plain_lane
        else f"smart-traffic-management:{plain_intersection}"
    )

    custom_details: dict[str, Any] = {
        "event_type": alert.event_type,
        "severity": alert.severity,
        "intersection_id": plain_intersection,
        "lane": plain_lane,
        "message": plain_message,
    }
    if alert.details:
        custom_details["details"] = _to_json_safe(alert.details)

    event_payload: dict[str, Any] = {
        "routing_key": cleaned_routing_key,
        "event_action": action,
        "dedup_key": dedup_key,
        "payload": {
            "summary": summary,
            "source": source,
            "severity": _PAGERDUTY_SEVERITY_MAP[alert.severity],
            "timestamp": timestamp,
            "component": plain_lane or plain_intersection,
            "group": plain_intersection,
            "class": alert.event_type,
            "custom_details": custom_details,
        },
    }

    if url is not None:
        event_payload["links"] = [
            {
                "href": url,
                "text": "Open Smart Traffic Dashboard",
            }
        ]

    return event_payload


def format_alert(target: str, alert: TrafficAlert, **kwargs: Any) -> dict[str, Any]:
    """Dispatch alert formatting to ``slack``, ``teams``, or ``pagerduty``."""
    _require_alert(alert)
    if not isinstance(target, str):
        raise ValueError(
            f"Unsupported alert target {target!r}; expected one of {sorted(VALID_TARGETS)}"
        )
    normalized = target.strip().lower()
    if normalized == "slack":
        return format_slack_payload(alert, **kwargs)
    if normalized == "teams":
        return format_teams_payload(alert, **kwargs)
    if normalized == "pagerduty":
        return format_pagerduty_payload(alert, **kwargs)
    raise ValueError(
        f"Unsupported alert target {target!r}; expected one of {sorted(VALID_TARGETS)}"
    )


__all__ = [
    "TrafficAlert",
    "VALID_EVENT_TYPES",
    "VALID_PAGERDUTY_ACTIONS",
    "VALID_SEVERITIES",
    "VALID_TARGETS",
    "compute_dedup_key",
    "format_alert",
    "format_pagerduty_payload",
    "format_slack_payload",
    "format_teams_payload",
]
