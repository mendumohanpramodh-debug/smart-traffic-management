"""Deterministic unit tests for core.alert_formatters."""

from __future__ import annotations

import ast
import json
import sys
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.alert_formatters import (  # noqa: E402
    VALID_EVENT_TYPES,
    VALID_PAGERDUTY_ACTIONS,
    VALID_SEVERITIES,
    VALID_TARGETS,
    TrafficAlert,
    compute_dedup_key,
    format_alert,
    format_pagerduty_payload,
    format_slack_payload,
    format_teams_payload,
)

FIXED_TS = "2026-12-24T12:00:00Z"
SAMPLE_URL = "https://traffic.example.gov/intersections/main-1st"
SAMPLE_ROUTING_KEY = "pd-routing-key-0123456789abcdef"


def _make_alert(**overrides) -> TrafficAlert:
    defaults = {
        "event_type": "congestion_spike",
        "severity": "warning",
        "title": "Northbound congestion spike",
        "message": "Vehicle queue exceeded threshold on north approach.",
        "intersection_id": "int-042",
        "lane": "north",
        "timestamp": FIXED_TS,
        "details": {"vehicle_count": 28, "density": "high"},
    }
    defaults.update(overrides)
    return TrafficAlert(**defaults)


def test_module_is_stdlib_only():
    source_path = ROOT / "core" / "alert_formatters.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    stdlib_names = set(sys.stdlib_module_names)
    non_stdlib = imported_roots - stdlib_names
    assert not non_stdlib, f"Non-stdlib imports found: {sorted(non_stdlib)}"


@pytest.mark.parametrize("event_type", sorted(VALID_EVENT_TYPES))
@pytest.mark.parametrize("severity", sorted(VALID_SEVERITIES))
def test_slack_payload_schema_and_serializability(event_type: str, severity: str):
    alert = _make_alert(event_type=event_type, severity=severity)
    payload = format_slack_payload(alert, dashboard_url=SAMPLE_URL)

    serialized = json.dumps(payload)
    roundtripped = json.loads(serialized)

    assert isinstance(roundtripped["text"], str) and roundtripped["text"]
    blocks = roundtripped["blocks"]
    assert isinstance(blocks, list) and len(blocks) >= 4

    block_types = [block["type"] for block in blocks]
    assert block_types[0] == "header"
    assert "section" in block_types
    assert "context" in block_types
    assert block_types[-1] == "actions"

    header = blocks[0]
    assert header["text"]["type"] == "plain_text"
    assert len(header["text"]["text"]) <= 150

    field_sections = [b for b in blocks if b["type"] == "section" and "fields" in b]
    assert field_sections
    for sec in field_sections:
        assert 1 <= len(sec["fields"]) <= 10

    actions_block = blocks[-1]
    assert actions_block["elements"][0]["type"] == "button"
    assert actions_block["elements"][0]["url"] == SAMPLE_URL


def test_slack_payload_omits_actions_without_dashboard_url():
    payload = format_slack_payload(_make_alert())
    assert all(block["type"] != "actions" for block in payload["blocks"])


def test_slack_payload_chunks_large_details_within_field_limit():
    many_details = {f"metric_{i}": i for i in range(15)}
    payload = format_slack_payload(_make_alert(details=many_details))
    field_sections = [b for b in payload["blocks"] if b["type"] == "section" and "fields" in b]
    assert len(field_sections) == 3  # 1 core section + 2 chunked detail sections (10 + 5)
    assert all(len(sec["fields"]) <= 10 for sec in field_sections)


@pytest.mark.parametrize("event_type", sorted(VALID_EVENT_TYPES))
@pytest.mark.parametrize("severity", sorted(VALID_SEVERITIES))
def test_teams_payload_schema_and_serializability(event_type: str, severity: str):
    alert = _make_alert(event_type=event_type, severity=severity)
    payload = format_teams_payload(alert, dashboard_url=SAMPLE_URL)

    serialized = json.dumps(payload)
    roundtripped = json.loads(serialized)

    assert roundtripped["type"] == "message"
    attachments = roundtripped["attachments"]
    assert isinstance(attachments, list) and len(attachments) == 1

    attachment = attachments[0]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    card = attachment["content"]
    assert card["type"] == "AdaptiveCard"
    assert card["version"] == "1.4"
    assert card["$schema"] == "http://adaptivecards.io/schemas/adaptive-card.json"

    body = card["body"]
    header_container = body[0]
    assert header_container["type"] == "Container"
    expected_style = {
        "info": "accent",
        "warning": "warning",
        "high": "attention",
        "critical": "attention",
    }[severity]
    assert header_container["style"] == expected_style

    fact_sets = [item for item in body if item["type"] == "FactSet"]
    assert len(fact_sets) == 1
    fact_titles = {fact["title"] for fact in fact_sets[0]["facts"]}
    assert {"Severity", "Event Type", "Intersection", "Lane", "Timestamp", "Dedup Key"} <= fact_titles

    assert card["actions"] == [
        {
            "type": "Action.OpenUrl",
            "title": "Open Dashboard",
            "url": SAMPLE_URL,
        }
    ]


def test_teams_payload_omits_actions_without_dashboard_url():
    payload = format_teams_payload(_make_alert())
    card = payload["attachments"][0]["content"]
    assert "actions" not in card


@pytest.mark.parametrize("event_type", sorted(VALID_EVENT_TYPES))
@pytest.mark.parametrize("severity", sorted(VALID_SEVERITIES))
def test_pagerduty_payload_schema_and_serializability(event_type: str, severity: str):
    alert = _make_alert(event_type=event_type, severity=severity)
    payload = format_pagerduty_payload(
        alert,
        routing_key=SAMPLE_ROUTING_KEY,
        action="trigger",
        dashboard_url=SAMPLE_URL,
    )

    serialized = json.dumps(payload)
    roundtripped = json.loads(serialized)

    assert roundtripped["routing_key"] == SAMPLE_ROUTING_KEY
    assert roundtripped["event_action"] == "trigger"
    assert roundtripped["dedup_key"] == compute_dedup_key(alert)

    pd_body = roundtripped["payload"]
    assert isinstance(pd_body["summary"], str) and 1 <= len(pd_body["summary"]) <= 1024
    assert pd_body["source"] == "smart-traffic-management:int-042:north"
    expected_pd_severity = "error" if severity == "high" else severity
    assert pd_body["severity"] == expected_pd_severity
    assert pd_body["timestamp"] == FIXED_TS
    assert pd_body["custom_details"]["event_type"] == event_type
    assert pd_body["custom_details"]["severity"] == severity
    assert pd_body["custom_details"]["intersection_id"] == "int-042"
    assert pd_body["custom_details"]["lane"] == "north"
    assert pd_body["custom_details"]["details"] == {"vehicle_count": 28, "density": "high"}

    assert roundtripped["links"] == [
        {
            "href": SAMPLE_URL,
            "text": "Open Smart Traffic Dashboard",
        }
    ]


@pytest.mark.parametrize("action", sorted(VALID_PAGERDUTY_ACTIONS))
def test_pagerduty_supports_all_valid_actions_and_optional_links(action: str):
    alert = _make_alert(lane=None)
    payload = format_pagerduty_payload(alert, routing_key=SAMPLE_ROUTING_KEY, action=action)
    assert payload["event_action"] == action
    assert payload["payload"]["source"] == "smart-traffic-management:int-042"
    assert "links" not in payload


@pytest.mark.parametrize("target", sorted(VALID_TARGETS))
def test_format_alert_dispatcher(target: str):
    alert = _make_alert()
    kwargs = {"dashboard_url": SAMPLE_URL}
    if target == "pagerduty":
        kwargs["routing_key"] = SAMPLE_ROUTING_KEY

    dispatched = format_alert(target, alert, **kwargs)
    dispatched_upper = format_alert(f"  {target.upper()}  ", alert, **kwargs)
    assert dispatched == dispatched_upper

    if target == "slack":
        assert dispatched == format_slack_payload(alert, dashboard_url=SAMPLE_URL)
    elif target == "teams":
        assert dispatched == format_teams_payload(alert, dashboard_url=SAMPLE_URL)
    else:
        assert dispatched == format_pagerduty_payload(
            alert, routing_key=SAMPLE_ROUTING_KEY, dashboard_url=SAMPLE_URL
        )


def test_mass_mentions_are_sanitized_across_all_targets():
    hostile_alert = TrafficAlert(
        event_type="emergency_preemption",
        severity="critical",
        title="<!channel> <!HERE> Ambulance on @everyone approach",
        message="<!everyone> <!subteam^S12345|@oncall> @channel @here <at>All</at> clear lane now",
        intersection_id="int-<!channel>-1",
        lane="north-<!here>",
        timestamp=FIXED_TS,
        details={
            "note_<!channel>": "notify <!here> and @everyone immediately",
            "nested": ["<!everyone>", {"deep": "@channel"}],
        },
    )

    forbidden_tokens = [
        "<!channel>",
        "<!here>",
        "<!everyone>",
        "<!subteam^",
        "@channel",
        "@here",
        "@everyone",
        "<at>",
        "</at>",
    ]

    for target, kwargs in [
        ("slack", {"dashboard_url": SAMPLE_URL}),
        ("teams", {"dashboard_url": SAMPLE_URL}),
        ("pagerduty", {"routing_key": SAMPLE_ROUTING_KEY, "dashboard_url": SAMPLE_URL}),
    ]:
        serialized = json.dumps(format_alert(target, hostile_alert, **kwargs)).lower()
        for token in forbidden_tokens:
            assert token not in serialized, f"{token!r} leaked into {target} payload: {serialized}"


def test_mention_only_title_and_message_still_produce_valid_non_empty_text():
    alert = _make_alert(title="<!channel>", message="<!here> @everyone")
    slack = format_slack_payload(alert)
    assert slack["text"].strip()
    assert slack["blocks"][0]["text"]["text"].strip()
    assert slack["blocks"][1]["text"]["text"].strip()
    assert "<!channel>" not in json.dumps(slack)
    assert "<!here>" not in json.dumps(slack)


def test_dedup_key_is_deterministic_and_incident_scoped():
    a1 = _make_alert(
        timestamp="2026-12-24T12:00:00Z",
        title="Queue spike 1",
        message="25 vehicles",
        details={"count": 25},
    )
    a2 = _make_alert(
        timestamp="2026-12-24T12:05:00Z",
        title="Queue spike 2",
        message="32 vehicles",
        details={"count": 32},
    )
    assert compute_dedup_key(a1) == compute_dedup_key(a2)
    assert format_pagerduty_payload(a1, routing_key=SAMPLE_ROUTING_KEY)["dedup_key"] == (
        format_pagerduty_payload(a2, routing_key=SAMPLE_ROUTING_KEY)["dedup_key"]
    )

    diff_intersection = _make_alert(intersection_id="int-999")
    diff_event = _make_alert(event_type="camera_offline")
    diff_lane = _make_alert(lane="south")
    no_lane = _make_alert(lane=None)

    keys = {
        compute_dedup_key(a1),
        compute_dedup_key(diff_intersection),
        compute_dedup_key(diff_event),
        compute_dedup_key(diff_lane),
        compute_dedup_key(no_lane),
    }
    assert len(keys) == 5

    explicit = _make_alert(dedup_key="custom-incident-key-123")
    assert compute_dedup_key(explicit) == "custom-incident-key-123"


def test_traffic_alert_is_frozen_and_protects_details_from_mutation():
    raw_details = {"count": 12}
    alert = _make_alert(details=raw_details)
    raw_details["count"] = 999
    assert alert.details["count"] == 12

    with pytest.raises(FrozenInstanceError):
        alert.severity = "critical"  # type: ignore[misc]

    with pytest.raises(TypeError):
        alert.details["count"] = 0  # type: ignore[index]


def test_non_primitive_details_values_serialize_cleanly():
    alert = _make_alert(
        details={
            "captured_at": datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc),
            "path": Path("/tmp/frame.jpg"),
            "coords": (10, 20),
        }
    )
    for target, kwargs in [
        ("slack", {}),
        ("teams", {}),
        ("pagerduty", {"routing_key": SAMPLE_ROUTING_KEY}),
    ]:
        payload = format_alert(target, alert, **kwargs)
        assert json.loads(json.dumps(payload)) == payload


def test_default_timestamp_is_valid_utc_iso8601():
    alert = _make_alert(timestamp=None)
    assert alert.timestamp is None
    pd = format_pagerduty_payload(alert, routing_key=SAMPLE_ROUTING_KEY)
    ts = pd["payload"]["timestamp"]
    assert ts.endswith("Z")
    datetime.fromisoformat(ts.replace("Z", "+00:00"))


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"severity": "urgent"},
        {"severity": "ERROR"},
        {"severity": ""},
        {"severity": None},
        {"event_type": "unknown_event"},
        {"event_type": ""},
        {"event_type": None},
        {"title": ""},
        {"title": "   "},
        {"message": ""},
        {"message": "   "},
        {"intersection_id": ""},
        {"intersection_id": "   "},
        {"lane": ""},
        {"lane": "   "},
        {"timestamp": "not-a-date"},
        {"timestamp": ""},
        {"details": ["not", "a", "mapping"]},
        {"dedup_key": ""},
        {"dedup_key": "   "},
        {"dedup_key": "x" * 256},
    ],
)
def test_traffic_alert_rejects_invalid_inputs(bad_kwargs: dict):
    with pytest.raises(ValueError):
        _make_alert(**bad_kwargs)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "javascript:alert(1)",
        "ftp://example.com/dashboard",
        "https://",
        "/relative/path",
    ],
)
def test_invalid_dashboard_url_rejected_across_targets(bad_url: str):
    alert = _make_alert()
    with pytest.raises(ValueError):
        format_slack_payload(alert, dashboard_url=bad_url)
    with pytest.raises(ValueError):
        format_teams_payload(alert, dashboard_url=bad_url)
    with pytest.raises(ValueError):
        format_pagerduty_payload(alert, routing_key=SAMPLE_ROUTING_KEY, dashboard_url=bad_url)


def test_invalid_formatter_arguments_rejected():
    alert = _make_alert()

    with pytest.raises(ValueError):
        format_alert("email", alert)

    with pytest.raises(ValueError):
        format_alert(123, alert)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        format_alert("slack", {"title": "not an alert"})  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        format_slack_payload("not an alert")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        format_pagerduty_payload(alert, routing_key="")

    with pytest.raises(ValueError):
        format_pagerduty_payload(alert, routing_key="   ")

    with pytest.raises(ValueError):
        format_pagerduty_payload(alert, routing_key=SAMPLE_ROUTING_KEY, action="snooze")
