"""Standalone, stdlib-only MQTT / IoT traffic-controller bridge adapter.

This module defines a zero-dependency MQTT integration layer for publishing
intersection signal state, per-lane vehicle counts, and emergency events, as
well as safely parsing inbound IoT controller commands.  Any broker client
(such as ``paho-mqtt``, ``aiomqtt``, or a custom hardware gateway) can be
plugged in by implementing :class:`MQTTTransport`.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, runtime_checkable

logger = logging.getLogger("traffic.mqtt")

VALID_QOS: frozenset[int] = frozenset({0, 1, 2})
SUPPORTED_COMMAND_ACTIONS: frozenset[str] = frozenset(
    {"force_green", "clear_emergency", "set_failsafe"}
)
VALID_FAILSAFE_MODES: frozenset[str] = frozenset(
    {"all_red", "flashing_red", "flashing_yellow"}
)
DEFAULT_MAX_COMMAND_PAYLOAD_BYTES = 4096
DEFAULT_FORCE_GREEN_DURATION_SECONDS = 30.0
MIN_FORCE_GREEN_DURATION_SECONDS = 1.0
MAX_FORCE_GREEN_DURATION_SECONDS = 300.0
MAX_REASON_LENGTH = 256
MAX_REQUEST_ID_LENGTH = 128


def _utc_iso(now: datetime | float | int | str | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string (second precision)."""
    if now is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    if isinstance(now, datetime):
        dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        return dt.isoformat(timespec="seconds")
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        ts = float(now)
        if not math.isfinite(ts):
            raise ValueError("timestamp must be a finite number")
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
    if isinstance(now, str):
        cleaned = now.strip()
        if not cleaned:
            raise ValueError("timestamp string must not be empty")
        return cleaned
    raise TypeError(f"unsupported timestamp type: {type(now).__name__}")


def _validate_topic_segment(value: str, field_name: str, *, allow_slash: bool = False) -> None:
    """Validate an MQTT topic segment or prefix (no wildcards, no leading/trailing slashes)."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value or any(ch.isspace() for ch in value):
        raise ValueError(f"{field_name} must be a non-empty string without whitespace")
    if value.startswith("/") or value.endswith("/"):
        raise ValueError(f"{field_name} must not have leading or trailing slashes")
    if "+" in value or "#" in value:
        raise ValueError(f"{field_name} must not contain MQTT wildcards ('+' or '#')")
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain null characters")
    if "//" in value:
        raise ValueError(f"{field_name} must not contain empty topic segments")
    if not allow_slash and "/" in value:
        raise ValueError(f"{field_name} must be a single topic segment without '/'")


def _validate_qos(qos: int) -> None:
    if isinstance(qos, bool) or not isinstance(qos, int) or qos not in VALID_QOS:
        raise ValueError(f"qos must be one of {sorted(VALID_QOS)}, got {qos!r}")


@dataclass(frozen=True)
class MQTTBridgeConfig:
    """Immutable configuration for :class:`MQTTTrafficBridge`."""

    topic_prefix: str = "smart-traffic"
    intersection_id: str = "intersection-1"
    qos: int = 1
    retain_state: bool = True
    max_buffer_size: int = 500
    max_command_payload_bytes: int = DEFAULT_MAX_COMMAND_PAYLOAD_BYTES

    def __post_init__(self) -> None:
        _validate_topic_segment(self.topic_prefix, "topic_prefix", allow_slash=True)
        _validate_topic_segment(self.intersection_id, "intersection_id", allow_slash=False)
        _validate_qos(self.qos)
        if not isinstance(self.retain_state, bool):
            raise ValueError("retain_state must be a bool")
        if (
            isinstance(self.max_buffer_size, bool)
            or not isinstance(self.max_buffer_size, int)
            or self.max_buffer_size < 1
        ):
            raise ValueError("max_buffer_size must be a positive integer")
        if (
            isinstance(self.max_command_payload_bytes, bool)
            or not isinstance(self.max_command_payload_bytes, int)
            or self.max_command_payload_bytes < 1
        ):
            raise ValueError("max_command_payload_bytes must be a positive integer")


@dataclass(frozen=True)
class MQTTMessage:
    """Immutable representation of an outbound MQTT message."""

    topic: str
    payload: bytes
    qos: int = 1
    retain: bool = False
    timestamp: str = field(default_factory=_utc_iso)

    def __post_init__(self) -> None:
        _validate_topic_segment(self.topic, "topic", allow_slash=True)
        if not isinstance(self.payload, bytes):
            raise TypeError("payload must be bytes")
        _validate_qos(self.qos)
        if not isinstance(self.retain, bool):
            raise ValueError("retain must be a bool")
        if not isinstance(self.timestamp, str) or not self.timestamp.strip():
            raise ValueError("timestamp must be a non-empty string")

    def payload_dict(self) -> dict[str, Any]:
        """Decode the UTF-8 JSON payload into a dictionary."""
        data = json.loads(self.payload.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("MQTT message payload is not a JSON object")
        return data


@runtime_checkable
class MQTTTransport(Protocol):
    """Minimal transport protocol for publishing MQTT messages."""

    def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> bool:
        """Publish a message to the broker. Return ``True`` on success."""
        ...


class InMemoryMQTTTransport:
    """In-memory :class:`MQTTTransport` implementation for deterministic testing."""

    def __init__(self, *, connected: bool = True, fail_with: Exception | None = None) -> None:
        self.connected = connected
        self.fail_with = fail_with
        self.published: list[MQTTMessage] = []

    def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> bool:
        if self.fail_with is not None:
            raise self.fail_with
        if not self.connected:
            return False
        self.published.append(
            MQTTMessage(topic=topic, payload=payload, qos=qos, retain=retain)
        )
        return True

    def clear(self) -> None:
        """Remove all recorded messages."""
        self.published.clear()


class MQTTTrafficBridge:
    """Bridge adapter between traffic control events and an MQTT transport."""

    def __init__(
        self,
        config: MQTTBridgeConfig | None = None,
        *,
        transport: MQTTTransport | None = None,
    ) -> None:
        self.config = config if config is not None else MQTTBridgeConfig()
        self._transport: MQTTTransport | None = transport
        self._buffer: deque[MQTTMessage] = deque(maxlen=self.config.max_buffer_size)
        self._lock = threading.RLock()
        self._dropped_count = 0

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    @property
    def transport(self) -> MQTTTransport | None:
        with self._lock:
            return self._transport

    @transport.setter
    def transport(self, value: MQTTTransport | None) -> None:
        with self._lock:
            self._transport = value

    @property
    def buffered_count(self) -> int:
        with self._lock:
            return len(self._buffer)

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped_count

    def pending_messages(self) -> tuple[MQTTMessage, ...]:
        """Return a read-only snapshot of buffered offline messages in FIFO order."""
        with self._lock:
            return tuple(self._buffer)

    # ------------------------------------------------------------------
    # Topic builders
    # ------------------------------------------------------------------
    def _base_topic(self) -> str:
        return f"{self.config.topic_prefix}/{self.config.intersection_id}"

    def signal_topic(self) -> str:
        return f"{self._base_topic()}/signal/state"

    def metrics_topic(self) -> str:
        return f"{self._base_topic()}/metrics/lanes"

    def emergency_topic(self) -> str:
        return f"{self._base_topic()}/emergency"

    def command_topic(self) -> str:
        return f"{self._base_topic()}/command"

    # ------------------------------------------------------------------
    # Publishing & offline buffering
    # ------------------------------------------------------------------
    @staticmethod
    def _encode_json(payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def _enqueue(self, message: MQTTMessage) -> None:
        if self._buffer.maxlen is not None and len(self._buffer) >= self._buffer.maxlen:
            self._dropped_count += 1
        self._buffer.append(message)

    def _send(self, message: MQTTMessage) -> bool:
        with self._lock:
            transport = self._transport
            if transport is None:
                self._enqueue(message)
                return False
            try:
                ok = bool(
                    transport.publish(
                        message.topic,
                        message.payload,
                        message.qos,
                        message.retain,
                    )
                )
            except Exception as exc:
                logger.warning("MQTT publish failed on topic %s: %s", message.topic, exc)
                ok = False
            if not ok:
                self._enqueue(message)
                return False
            return True

    def publish_signal_state(
        self,
        signal_status: Mapping[str, Any],
        *,
        now: datetime | float | int | str | None = None,
    ) -> bool:
        """Publish the current intersection signal phase snapshot."""
        if not isinstance(signal_status, Mapping):
            raise TypeError("signal_status must be a mapping")
        ts = _utc_iso(now)
        raw_signals = signal_status.get("signals", {})
        if not isinstance(raw_signals, Mapping):
            raise ValueError("signal_status['signals'] must be a mapping")
        payload_obj: dict[str, Any] = {
            "event": "signal_state",
            "intersection_id": self.config.intersection_id,
            "timestamp": ts,
            "phase": signal_status.get("phase"),
            "green_lane": signal_status.get("green_lane"),
            "emergency": bool(signal_status.get("emergency", False)),
            "emergency_lane": signal_status.get("emergency_lane"),
            "signals": dict(raw_signals),
        }
        message = MQTTMessage(
            topic=self.signal_topic(),
            payload=self._encode_json(payload_obj),
            qos=self.config.qos,
            retain=self.config.retain_state,
            timestamp=ts,
        )
        return self._send(message)

    def publish_lane_metrics(
        self,
        counts: Mapping[str, int],
        *,
        now: datetime | float | int | str | None = None,
    ) -> bool:
        """Publish per-lane vehicle counts as non-retained telemetry."""
        if not isinstance(counts, Mapping):
            raise TypeError("counts must be a mapping of lane -> non-negative int")
        normalized: dict[str, int] = {}
        for lane, count in counts.items():
            if not isinstance(lane, str) or not lane.strip():
                raise ValueError(f"lane name must be a non-empty string, got {lane!r}")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError(
                    f"lane count for {lane!r} must be a non-negative integer, got {count!r}"
                )
            normalized[lane.strip()] = count
        ts = _utc_iso(now)
        payload_obj: dict[str, Any] = {
            "event": "lane_metrics",
            "intersection_id": self.config.intersection_id,
            "timestamp": ts,
            "lanes": normalized,
            "total_vehicles": sum(normalized.values()),
        }
        message = MQTTMessage(
            topic=self.metrics_topic(),
            payload=self._encode_json(payload_obj),
            qos=self.config.qos,
            retain=False,
            timestamp=ts,
        )
        return self._send(message)

    def publish_emergency(
        self,
        lane: str,
        active: bool,
        *,
        reason: str = "",
        now: datetime | float | int | str | None = None,
    ) -> bool:
        """Publish an emergency priority activation or clearance event."""
        if not isinstance(lane, str) or not lane.strip():
            raise ValueError("lane must be a non-empty string")
        if not isinstance(active, bool):
            raise ValueError("active must be a bool")
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        ts = _utc_iso(now)
        payload_obj: dict[str, Any] = {
            "event": "emergency",
            "intersection_id": self.config.intersection_id,
            "timestamp": ts,
            "lane": lane.strip(),
            "active": active,
            "reason": reason.strip(),
        }
        message = MQTTMessage(
            topic=self.emergency_topic(),
            payload=self._encode_json(payload_obj),
            qos=self.config.qos,
            retain=self.config.retain_state,
            timestamp=ts,
        )
        return self._send(message)

    def flush_buffer(self) -> int:
        """Attempt to flush buffered messages in FIFO order.

        Stops at the first delivery failure and keeps unsent messages in order.
        Returns the number of messages successfully published.
        """
        with self._lock:
            transport = self._transport
            if transport is None or not self._buffer:
                return 0
            flushed = 0
            while self._buffer:
                message = self._buffer.popleft()
                try:
                    ok = bool(
                        transport.publish(
                            message.topic,
                            message.payload,
                            message.qos,
                            message.retain,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "MQTT flush failed on topic %s: %s", message.topic, exc
                    )
                    ok = False
                if not ok:
                    self._buffer.appendleft(message)
                    break
                flushed += 1
            return flushed

    # ------------------------------------------------------------------
    # Inbound command validation
    # ------------------------------------------------------------------
    def parse_command(self, topic: str, payload_bytes: bytes) -> dict[str, Any]:
        """Validate and normalize an inbound IoT controller command payload.

        Supported actions:
        - ``force_green``: requires ``lane`` (non-empty str); optional ``duration``
          (float in ``[1.0, 300.0]``, default ``30.0``) and ``reason`` (str).
        - ``clear_emergency``: optional ``reason`` (str).
        - ``set_failsafe``: optional ``enabled`` (bool, default ``True``),
          ``mode`` (``"all_red" | "flashing_red" | "flashing_yellow"``, default
          ``"all_red"``), and ``reason`` (str).
        """
        expected_topic = self.command_topic()
        if not isinstance(topic, str) or topic != expected_topic:
            raise ValueError(
                f"unexpected command topic {topic!r}; expected {expected_topic!r}"
            )
        if not isinstance(payload_bytes, (bytes, bytearray)):
            raise TypeError("payload_bytes must be bytes")
        if len(payload_bytes) == 0:
            raise ValueError("command payload must not be empty")
        if len(payload_bytes) > self.config.max_command_payload_bytes:
            raise ValueError(
                f"command payload exceeds maximum size of {self.config.max_command_payload_bytes} bytes"
            )

        try:
            text = bytes(payload_bytes).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("command payload must be valid UTF-8") from exc

        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"malformed JSON command payload: {exc.msg}") from exc

        if not isinstance(raw, dict):
            raise ValueError("command payload must be a JSON object")

        if "intersection_id" in raw:
            if raw["intersection_id"] != self.config.intersection_id:
                raise ValueError(
                    f"command intersection_id {raw['intersection_id']!r} does not match "
                    f"{self.config.intersection_id!r}"
                )

        action = raw.get("action")
        if not isinstance(action, str) or action not in SUPPORTED_COMMAND_ACTIONS:
            raise ValueError(f"unsupported command action: {action!r}")

        reason = raw.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("command 'reason' must be a string")
        reason = reason.strip()
        if len(reason) > MAX_REASON_LENGTH:
            raise ValueError(f"command 'reason' exceeds {MAX_REASON_LENGTH} characters")

        parsed: dict[str, Any] = {
            "action": action,
            "intersection_id": self.config.intersection_id,
            "reason": reason,
        }

        if "request_id" in raw:
            request_id = raw["request_id"]
            if (
                not isinstance(request_id, str)
                or not request_id.strip()
                or len(request_id.strip()) > MAX_REQUEST_ID_LENGTH
            ):
                raise ValueError(
                    f"command 'request_id' must be a non-empty string up to {MAX_REQUEST_ID_LENGTH} chars"
                )
            parsed["request_id"] = request_id.strip()

        if action == "force_green":
            lane = raw.get("lane")
            if not isinstance(lane, str) or not lane.strip():
                raise ValueError("force_green command requires a non-empty 'lane' string")
            duration = raw.get("duration", DEFAULT_FORCE_GREEN_DURATION_SECONDS)
            if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                raise ValueError("force_green 'duration' must be a number")
            duration_f = float(duration)
            if (
                not math.isfinite(duration_f)
                or duration_f < MIN_FORCE_GREEN_DURATION_SECONDS
                or duration_f > MAX_FORCE_GREEN_DURATION_SECONDS
            ):
                raise ValueError(
                    f"force_green 'duration' must be between "
                    f"{MIN_FORCE_GREEN_DURATION_SECONDS} and {MAX_FORCE_GREEN_DURATION_SECONDS} seconds"
                )
            parsed["lane"] = lane.strip()
            parsed["duration"] = duration_f
        elif action == "set_failsafe":
            enabled = raw.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError("set_failsafe 'enabled' must be a bool")
            mode = raw.get("mode", "all_red")
            if not isinstance(mode, str) or mode not in VALID_FAILSAFE_MODES:
                raise ValueError(
                    f"set_failsafe 'mode' must be one of {sorted(VALID_FAILSAFE_MODES)}, got {mode!r}"
                )
            parsed["enabled"] = enabled
            parsed["mode"] = mode

        return parsed


__all__ = [
    "DEFAULT_FORCE_GREEN_DURATION_SECONDS",
    "DEFAULT_MAX_COMMAND_PAYLOAD_BYTES",
    "InMemoryMQTTTransport",
    "MAX_FORCE_GREEN_DURATION_SECONDS",
    "MIN_FORCE_GREEN_DURATION_SECONDS",
    "MQTTBridgeConfig",
    "MQTTMessage",
    "MQTTTrafficBridge",
    "MQTTTransport",
    "SUPPORTED_COMMAND_ACTIONS",
    "VALID_FAILSAFE_MODES",
    "VALID_QOS",
]
