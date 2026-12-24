"""Deterministic unit tests for core.mqtt_bridge."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest

from core.mqtt_bridge import (
    InMemoryMQTTTransport,
    MQTTBridgeConfig,
    MQTTMessage,
    MQTTTrafficBridge,
    MQTTTransport,
)

FIXED_NOW = datetime(2026, 6, 15, 12, 30, 0, tzinfo=timezone.utc)
FIXED_ISO = "2026-06-15T12:30:00+00:00"


# ---------------------------------------------------------------------------
# Config & Message validation
# ---------------------------------------------------------------------------
def test_config_defaults_and_immutability():
    cfg = MQTTBridgeConfig()
    assert cfg.topic_prefix == "smart-traffic"
    assert cfg.intersection_id == "intersection-1"
    assert cfg.qos == 1
    assert cfg.retain_state is True
    assert cfg.max_buffer_size == 500
    with pytest.raises(FrozenInstanceError):
        cfg.qos = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"topic_prefix": ""},
        {"topic_prefix": "/smart-traffic"},
        {"topic_prefix": "smart-traffic/"},
        {"topic_prefix": "smart-traffic/+"},
        {"topic_prefix": "smart-traffic/#"},
        {"topic_prefix": "smart//traffic"},
        {"topic_prefix": "smart traffic"},
        {"intersection_id": ""},
        {"intersection_id": "/int-1"},
        {"intersection_id": "int-1/"},
        {"intersection_id": "int/1"},
        {"intersection_id": "int+1"},
        {"intersection_id": "int#1"},
        {"qos": -1},
        {"qos": 3},
        {"qos": True},
        {"max_buffer_size": 0},
        {"max_buffer_size": -5},
        {"max_buffer_size": True},
        {"max_command_payload_bytes": 0},
    ],
)
def test_config_rejects_invalid_values(kwargs):
    with pytest.raises(ValueError):
        MQTTBridgeConfig(**kwargs)


def test_config_allows_multilevel_topic_prefix_and_valid_qos():
    for qos in (0, 1, 2):
        cfg = MQTTBridgeConfig(
            topic_prefix="city/district-4/smart-traffic",
            intersection_id="junction-09",
            qos=qos,
            retain_state=False,
            max_buffer_size=10,
        )
        assert cfg.qos == qos
        assert cfg.topic_prefix == "city/district-4/smart-traffic"


def test_message_frozen_and_payload_dict():
    msg = MQTTMessage(
        topic="smart-traffic/intersection-1/signal/state",
        payload=b'{"phase":"GREEN"}',
        qos=2,
        retain=True,
        timestamp=FIXED_ISO,
    )
    assert msg.payload_dict() == {"phase": "GREEN"}
    with pytest.raises(FrozenInstanceError):
        msg.retain = False  # type: ignore[misc]

    with pytest.raises(TypeError):
        MQTTMessage(topic="smart-traffic/x", payload="not-bytes")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        MQTTMessage(topic="smart-traffic/#", payload=b"{}")


def test_in_memory_transport_satisfies_protocol():
    transport = InMemoryMQTTTransport()
    assert isinstance(transport, MQTTTransport)


# ---------------------------------------------------------------------------
# Topic builders
# ---------------------------------------------------------------------------
def test_topic_builders():
    cfg = MQTTBridgeConfig(topic_prefix="metro/traffic", intersection_id="node-42")
    bridge = MQTTTrafficBridge(cfg)
    assert bridge.signal_topic() == "metro/traffic/node-42/signal/state"
    assert bridge.metrics_topic() == "metro/traffic/node-42/metrics/lanes"
    assert bridge.emergency_topic() == "metro/traffic/node-42/emergency"
    assert bridge.command_topic() == "metro/traffic/node-42/command"


# ---------------------------------------------------------------------------
# Publishing & JSON payload schemas
# ---------------------------------------------------------------------------
def test_publish_signal_state_schema_qos_and_retain():
    transport = InMemoryMQTTTransport()
    cfg = MQTTBridgeConfig(qos=2, retain_state=True)
    bridge = MQTTTrafficBridge(cfg, transport=transport)

    status = {
        "phase": "GREEN",
        "green_lane": "north",
        "emergency": False,
        "emergency_lane": None,
        "signals": {
            "north": {"state": "GREEN", "remaining": 12.5, "demand": 7},
            "south": {"state": "RED", "remaining": 0.0, "demand": 2},
        },
    }
    assert bridge.publish_signal_state(status, now=FIXED_NOW) is True
    assert len(transport.published) == 1

    msg = transport.published[0]
    assert msg.topic == "smart-traffic/intersection-1/signal/state"
    assert msg.qos == 2
    assert msg.retain is True
    assert msg.payload_dict() == {
        "event": "signal_state",
        "intersection_id": "intersection-1",
        "timestamp": FIXED_ISO,
        "phase": "GREEN",
        "green_lane": "north",
        "emergency": False,
        "emergency_lane": None,
        "signals": status["signals"],
    }


def test_publish_lane_metrics_is_non_retained_and_computes_total():
    transport = InMemoryMQTTTransport()
    cfg = MQTTBridgeConfig(qos=0, retain_state=True)
    bridge = MQTTTrafficBridge(cfg, transport=transport)

    assert bridge.publish_lane_metrics({"north": 5, "east": 3, "south": 0, "west": 4}, now=FIXED_NOW) is True
    assert len(transport.published) == 1

    msg = transport.published[0]
    assert msg.topic == "smart-traffic/intersection-1/metrics/lanes"
    assert msg.qos == 0
    assert msg.retain is False
    assert msg.payload_dict() == {
        "event": "lane_metrics",
        "intersection_id": "intersection-1",
        "timestamp": FIXED_ISO,
        "lanes": {"north": 5, "east": 3, "south": 0, "west": 4},
        "total_vehicles": 12,
    }

    with pytest.raises(ValueError):
        bridge.publish_lane_metrics({"north": -1}, now=FIXED_NOW)
    with pytest.raises(ValueError):
        bridge.publish_lane_metrics({"north": True}, now=FIXED_NOW)  # type: ignore[dict-item]


def test_publish_emergency_respects_retain_state_setting():
    transport = InMemoryMQTTTransport()
    cfg = MQTTBridgeConfig(qos=1, retain_state=False)
    bridge = MQTTTrafficBridge(cfg, transport=transport)

    assert (
        bridge.publish_emergency("east", True, reason="ambulance approach", now=FIXED_NOW)
        is True
    )
    msg = transport.published[0]
    assert msg.topic == "smart-traffic/intersection-1/emergency"
    assert msg.qos == 1
    assert msg.retain is False
    assert msg.payload_dict() == {
        "event": "emergency",
        "intersection_id": "intersection-1",
        "timestamp": FIXED_ISO,
        "lane": "east",
        "active": True,
        "reason": "ambulance approach",
    }


# ---------------------------------------------------------------------------
# Offline buffering, bounded eviction, and flush recovery
# ---------------------------------------------------------------------------
def test_offline_buffering_when_transport_missing_disconnected_or_raising():
    cfg = MQTTBridgeConfig(max_buffer_size=10)

    # 1. No transport attached
    bridge = MQTTTrafficBridge(cfg, transport=None)
    assert bridge.publish_lane_metrics({"north": 1}, now=FIXED_NOW) is False
    assert bridge.buffered_count == 1
    assert bridge.flush_buffer() == 0

    # 2. Transport returns False (disconnected)
    transport = InMemoryMQTTTransport(connected=False)
    bridge.transport = transport
    assert bridge.publish_lane_metrics({"north": 2}, now=FIXED_NOW) is False
    assert bridge.buffered_count == 2

    # 3. Transport raises exception
    transport.connected = True
    transport.fail_with = ConnectionError("broker unreachable")
    assert bridge.publish_lane_metrics({"north": 3}, now=FIXED_NOW) is False
    assert bridge.buffered_count == 3
    assert len(transport.published) == 0

    # 4. Connectivity resumes -> flush_buffer drains in FIFO order
    transport.fail_with = None
    flushed = bridge.flush_buffer()
    assert flushed == 3
    assert bridge.buffered_count == 0
    assert [m.payload_dict()["lanes"]["north"] for m in transport.published] == [1, 2, 3]


def test_bounded_buffer_evicts_oldest_messages():
    cfg = MQTTBridgeConfig(max_buffer_size=3)
    bridge = MQTTTrafficBridge(cfg, transport=None)

    for count in range(1, 6):
        assert bridge.publish_lane_metrics({"north": count}, now=FIXED_NOW) is False

    assert bridge.buffered_count == 3
    assert bridge.dropped_count == 2
    assert [m.payload_dict()["lanes"]["north"] for m in bridge.pending_messages()] == [3, 4, 5]

    transport = InMemoryMQTTTransport(connected=True)
    bridge.transport = transport
    assert bridge.flush_buffer() == 3
    assert [m.payload_dict()["lanes"]["north"] for m in transport.published] == [3, 4, 5]


def test_flush_buffer_partial_failure_preserves_order():
    class FlakyTransport:
        def __init__(self, fail_after: int) -> None:
            self.fail_after = fail_after
            self.published: list[bytes] = []

        def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> bool:
            if len(self.published) >= self.fail_after:
                return False
            self.published.append(payload)
            return True

    bridge = MQTTTrafficBridge(MQTTBridgeConfig(max_buffer_size=10), transport=None)
    for count in (10, 20, 30, 40):
        bridge.publish_lane_metrics({"south": count}, now=FIXED_NOW)

    flaky = FlakyTransport(fail_after=2)
    bridge.transport = flaky
    assert bridge.flush_buffer() == 2
    assert bridge.buffered_count == 2
    assert [json.loads(p)["lanes"]["south"] for p in flaky.published] == [10, 20]
    assert [m.payload_dict()["lanes"]["south"] for m in bridge.pending_messages()] == [30, 40]

    # Subsequent full recovery flushes the remaining two in order
    healthy = InMemoryMQTTTransport(connected=True)
    bridge.transport = healthy
    assert bridge.flush_buffer() == 2
    assert bridge.buffered_count == 0
    assert [m.payload_dict()["lanes"]["south"] for m in healthy.published] == [30, 40]


# ---------------------------------------------------------------------------
# Inbound command parsing
# ---------------------------------------------------------------------------
def test_parse_command_valid_actions():
    bridge = MQTTTrafficBridge(MQTTBridgeConfig(intersection_id="int-7"))
    topic = bridge.command_topic()

    cmd_green = bridge.parse_command(
        topic,
        json.dumps(
            {
                "action": "force_green",
                "lane": "west",
                "duration": 45,
                "reason": "vip convoy",
                "request_id": "req-001",
            }
        ).encode("utf-8"),
    )
    assert cmd_green == {
        "action": "force_green",
        "intersection_id": "int-7",
        "lane": "west",
        "duration": 45.0,
        "reason": "vip convoy",
        "request_id": "req-001",
    }

    cmd_clear = bridge.parse_command(
        topic,
        json.dumps({"action": "clear_emergency", "intersection_id": "int-7"}).encode("utf-8"),
    )
    assert cmd_clear == {
        "action": "clear_emergency",
        "intersection_id": "int-7",
        "reason": "",
    }

    cmd_failsafe = bridge.parse_command(
        topic,
        json.dumps(
            {"action": "set_failsafe", "enabled": True, "mode": "flashing_red", "reason": "sensor fault"}
        ).encode("utf-8"),
    )
    assert cmd_failsafe == {
        "action": "set_failsafe",
        "intersection_id": "int-7",
        "enabled": True,
        "mode": "flashing_red",
        "reason": "sensor fault",
    }


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"{not valid json",
        b"\xff\xfe",
        b'["not", "an", "object"]',
        json.dumps({"action": "reboot_controller"}).encode("utf-8"),
        json.dumps({"action": "force_green"}).encode("utf-8"),
        json.dumps({"action": "force_green", "lane": "  "}).encode("utf-8"),
        json.dumps({"action": "force_green", "lane": "north", "duration": 0}).encode("utf-8"),
        json.dumps({"action": "force_green", "lane": "north", "duration": 999}).encode("utf-8"),
        json.dumps({"action": "force_green", "lane": "north", "duration": True}).encode("utf-8"),
        json.dumps({"action": "set_failsafe", "mode": "disco"}).encode("utf-8"),
        json.dumps({"action": "set_failsafe", "enabled": "yes"}).encode("utf-8"),
        json.dumps({"action": "clear_emergency", "intersection_id": "other-node"}).encode("utf-8"),
    ],
)
def test_parse_command_rejects_invalid_payloads(payload):
    bridge = MQTTTrafficBridge()
    with pytest.raises(ValueError):
        bridge.parse_command(bridge.command_topic(), payload)


def test_parse_command_rejects_wrong_topic_oversized_and_non_bytes():
    cfg = MQTTBridgeConfig(max_command_payload_bytes=64)
    bridge = MQTTTrafficBridge(cfg)

    with pytest.raises(ValueError, match="unexpected command topic"):
        bridge.parse_command(
            "smart-traffic/intersection-1/signal/state",
            b'{"action":"clear_emergency"}',
        )

    oversized = json.dumps({"action": "clear_emergency", "reason": "x" * 100}).encode("utf-8")
    with pytest.raises(ValueError, match="exceeds maximum size"):
        bridge.parse_command(bridge.command_topic(), oversized)

    with pytest.raises(TypeError):
        bridge.parse_command(bridge.command_topic(), '{"action":"clear_emergency"}')  # type: ignore[arg-type]
