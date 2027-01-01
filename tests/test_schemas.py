"""Self-contained unit tests for ``core.schemas``."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import math

import pytest

from core.schemas import (
    LaneMetricPayload,
    OverrideRequest,
    SchemaValidationError,
    SignalStatePayload,
    SystemHealthPayload,
    ViolationPayload,
)


class TestSchemaValidationError:
    def test_inherits_value_error_and_exposes_attributes(self) -> None:
        err = SchemaValidationError("lane", "must be a non-empty string")
        assert isinstance(err, ValueError)
        assert err.field == "lane"
        assert err.message == "must be a non-empty string"
        assert "lane" in str(err)
        assert "must be a non-empty string" in str(err)


class TestLaneMetricPayload:
    def test_valid_defaults_and_roundtrip(self) -> None:
        payload = LaneMetricPayload(lane="north", vehicle_count=12)
        assert payload.queue_length == 0
        assert payload.avg_speed_kmh is None
        assert payload.occupancy_pct == 0.0
        assert payload.timestamp == ""
        assert LaneMetricPayload.from_dict(payload.to_dict()) == payload

    def test_valid_explicit_values_and_int_to_float_normalization(self) -> None:
        payload = LaneMetricPayload(
            lane="south",
            vehicle_count=7,
            queue_length=3,
            avg_speed_kmh=42,
            occupancy_pct=55,
            timestamp="2026-12-24T08:00:00Z",
        )
        assert isinstance(payload.avg_speed_kmh, float)
        assert isinstance(payload.occupancy_pct, float)
        assert payload.avg_speed_kmh == 42.0
        assert payload.occupancy_pct == 55.0
        assert LaneMetricPayload.from_dict(payload.to_dict()) == payload

    def test_from_dict_uses_defaults(self) -> None:
        payload = LaneMetricPayload.from_dict({"lane": "east", "vehicle_count": 0})
        assert payload == LaneMetricPayload(lane="east", vehicle_count=0)

    def test_from_dict_missing_required_field(self) -> None:
        with pytest.raises(SchemaValidationError) as exc_info:
            LaneMetricPayload.from_dict({"lane": "north"})
        assert exc_info.value.field == "vehicle_count"

    def test_from_dict_non_mapping_rejected(self) -> None:
        with pytest.raises(SchemaValidationError) as exc_info:
            LaneMetricPayload.from_dict(["north", 5])  # type: ignore[arg-type]
        assert exc_info.value.field == "LaneMetricPayload"

    @pytest.mark.parametrize(
        ("kwargs", "expected_field"),
        [
            ({"lane": "", "vehicle_count": 1}, "lane"),
            ({"lane": "   ", "vehicle_count": 1}, "lane"),
            ({"lane": 123, "vehicle_count": 1}, "lane"),
            ({"lane": "north", "vehicle_count": True}, "vehicle_count"),
            ({"lane": "north", "vehicle_count": False}, "vehicle_count"),
            ({"lane": "north", "vehicle_count": -1}, "vehicle_count"),
            ({"lane": "north", "vehicle_count": 1.5}, "vehicle_count"),
            ({"lane": "north", "vehicle_count": 1, "queue_length": True}, "queue_length"),
            ({"lane": "north", "vehicle_count": 1, "queue_length": -2}, "queue_length"),
            (
                {"lane": "north", "vehicle_count": 1, "avg_speed_kmh": True},
                "avg_speed_kmh",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "avg_speed_kmh": math.nan},
                "avg_speed_kmh",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "avg_speed_kmh": math.inf},
                "avg_speed_kmh",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "avg_speed_kmh": -0.1},
                "avg_speed_kmh",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "occupancy_pct": False},
                "occupancy_pct",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "occupancy_pct": math.nan},
                "occupancy_pct",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "occupancy_pct": -1.0},
                "occupancy_pct",
            ),
            (
                {"lane": "north", "vehicle_count": 1, "occupancy_pct": 100.1},
                "occupancy_pct",
            ),
            ({"lane": "north", "vehicle_count": 1, "timestamp": 12345}, "timestamp"),
        ],
    )
    def test_invalid_fields_raise(self, kwargs: dict, expected_field: str) -> None:
        with pytest.raises(SchemaValidationError) as exc_info:
            LaneMetricPayload(**kwargs)
        assert exc_info.value.field == expected_field

    def test_frozen_immutability(self) -> None:
        payload = LaneMetricPayload(lane="north", vehicle_count=4)
        with pytest.raises(FrozenInstanceError):
            payload.vehicle_count = 5  # type: ignore[misc]


class TestViolationPayload:
    def test_valid_defaults_and_roundtrip(self) -> None:
        payload = ViolationPayload(
            violation_id="v-001",
            lane="south",
            violation_type="red_light",
            timestamp="2026-12-24T08:05:00Z",
        )
        assert payload.confidence == 1.0
        assert payload.snapshot_path is None
        assert payload.vehicle_class == "vehicle"
        assert ViolationPayload.from_dict(payload.to_dict()) == payload

    def test_valid_explicit_values_and_roundtrip(self) -> None:
        payload = ViolationPayload(
            violation_id="v-002",
            lane="west",
            violation_type="footpath",
            timestamp="2026-12-24T08:06:00Z",
            confidence=0.87,
            snapshot_path="output/v-002.jpg",
            vehicle_class="motorcycle",
        )
        assert ViolationPayload.from_dict(payload.to_dict()) == payload

    def test_from_dict_missing_required_field(self) -> None:
        with pytest.raises(SchemaValidationError) as exc_info:
            ViolationPayload.from_dict(
                {"violation_id": "v-001", "lane": "south", "violation_type": "red_light"}
            )
        assert exc_info.value.field == "timestamp"

    @pytest.mark.parametrize(
        ("overrides", "expected_field"),
        [
            ({"violation_id": ""}, "violation_id"),
            ({"lane": " "}, "lane"),
            ({"violation_type": ""}, "violation_type"),
            ({"timestamp": ""}, "timestamp"),
            ({"confidence": True}, "confidence"),
            ({"confidence": math.nan}, "confidence"),
            ({"confidence": math.inf}, "confidence"),
            ({"confidence": -0.01}, "confidence"),
            ({"confidence": 1.01}, "confidence"),
            ({"snapshot_path": ""}, "snapshot_path"),
            ({"snapshot_path": 99}, "snapshot_path"),
            ({"vehicle_class": ""}, "vehicle_class"),
        ],
    )
    def test_invalid_fields_raise(self, overrides: dict, expected_field: str) -> None:
        base = {
            "violation_id": "v-001",
            "lane": "north",
            "violation_type": "red_light",
            "timestamp": "2026-12-24T08:05:00Z",
        }
        base.update(overrides)
        with pytest.raises(SchemaValidationError) as exc_info:
            ViolationPayload(**base)
        assert exc_info.value.field == expected_field

    def test_frozen_immutability(self) -> None:
        payload = ViolationPayload(
            violation_id="v-001",
            lane="north",
            violation_type="red_light",
            timestamp="2026-12-24T08:05:00Z",
        )
        with pytest.raises(FrozenInstanceError):
            payload.confidence = 0.5  # type: ignore[misc]


class TestSignalStatePayload:
    @pytest.mark.parametrize("state", ["RED", "YELLOW", "GREEN", "FLASHING_RED"])
    @pytest.mark.parametrize("mode", ["AUTO", "MANUAL", "EMERGENCY", "FAILSAFE"])
    def test_valid_states_modes_and_roundtrip(self, state: str, mode: str) -> None:
        payload = SignalStatePayload(
            lane="north",
            state=state,
            remaining_s=12.5,
            mode=mode,
            emergency_active=(mode == "EMERGENCY"),
        )
        assert SignalStatePayload.from_dict(payload.to_dict()) == payload

    def test_defaults(self) -> None:
        payload = SignalStatePayload(lane="east", state="GREEN", remaining_s=0)
        assert payload.mode == "AUTO"
        assert payload.emergency_active is False
        assert isinstance(payload.remaining_s, float)
        assert SignalStatePayload.from_dict(payload.to_dict()) == payload

    @pytest.mark.parametrize(
        ("overrides", "expected_field"),
        [
            ({"lane": ""}, "lane"),
            ({"state": "BLUE"}, "state"),
            ({"state": "green"}, "state"),
            ({"state": 1}, "state"),
            ({"remaining_s": -0.1}, "remaining_s"),
            ({"remaining_s": True}, "remaining_s"),
            ({"remaining_s": math.nan}, "remaining_s"),
            ({"remaining_s": math.inf}, "remaining_s"),
            ({"remaining_s": -math.inf}, "remaining_s"),
            ({"mode": "UNKNOWN"}, "mode"),
            ({"mode": "auto"}, "mode"),
            ({"emergency_active": 1}, "emergency_active"),
            ({"emergency_active": "false"}, "emergency_active"),
        ],
    )
    def test_invalid_fields_raise(self, overrides: dict, expected_field: str) -> None:
        base = {"lane": "north", "state": "RED", "remaining_s": 10.0}
        base.update(overrides)
        with pytest.raises(SchemaValidationError) as exc_info:
            SignalStatePayload(**base)
        assert exc_info.value.field == expected_field

    def test_frozen_immutability(self) -> None:
        payload = SignalStatePayload(lane="north", state="RED", remaining_s=15.0)
        with pytest.raises(FrozenInstanceError):
            payload.state = "GREEN"  # type: ignore[misc]


class TestOverrideRequest:
    @pytest.mark.parametrize("duration_s", [5, 30, 300])
    def test_valid_bounds_and_roundtrip(self, duration_s: int) -> None:
        req = OverrideRequest(
            lane="north",
            duration_s=duration_s,
            operator="alice",
            reason="Ambulance approaching",
        )
        assert OverrideRequest.from_dict(req.to_dict()) == req

    def test_from_dict_missing_required_field(self) -> None:
        with pytest.raises(SchemaValidationError) as exc_info:
            OverrideRequest.from_dict(
                {"lane": "north", "duration_s": 30, "operator": "alice"}
            )
        assert exc_info.value.field == "reason"

    @pytest.mark.parametrize(
        ("overrides", "expected_field"),
        [
            ({"lane": ""}, "lane"),
            ({"lane": "   "}, "lane"),
            ({"operator": ""}, "operator"),
            ({"operator": "\t\n"}, "operator"),
            ({"reason": ""}, "reason"),
            ({"reason": "  "}, "reason"),
            ({"duration_s": 4}, "duration_s"),
            ({"duration_s": 301}, "duration_s"),
            ({"duration_s": -10}, "duration_s"),
            ({"duration_s": True}, "duration_s"),
            ({"duration_s": False}, "duration_s"),
            ({"duration_s": 30.0}, "duration_s"),
            ({"duration_s": "30"}, "duration_s"),
        ],
    )
    def test_invalid_fields_raise(self, overrides: dict, expected_field: str) -> None:
        base = {
            "lane": "north",
            "duration_s": 30,
            "operator": "alice",
            "reason": "Priority clearance",
        }
        base.update(overrides)
        with pytest.raises(SchemaValidationError) as exc_info:
            OverrideRequest(**base)
        assert exc_info.value.field == expected_field

    def test_frozen_immutability(self) -> None:
        req = OverrideRequest(
            lane="north",
            duration_s=30,
            operator="alice",
            reason="Emergency",
        )
        with pytest.raises(FrozenInstanceError):
            req.duration_s = 60  # type: ignore[misc]


class TestSystemHealthPayload:
    @pytest.mark.parametrize("status", ["ok", "degraded", "unhealthy"])
    def test_valid_statuses_and_roundtrip(self, status: str) -> None:
        payload = SystemHealthPayload(
            status=status,
            uptime_s=1234.5,
            db_ok=(status != "unhealthy"),
            active_cameras=2,
            version="1.2.3",
        )
        assert SystemHealthPayload.from_dict(payload.to_dict()) == payload

    def test_defaults_and_zero_uptime(self) -> None:
        payload = SystemHealthPayload(status="ok", uptime_s=0, db_ok=True)
        assert payload.active_cameras == 0
        assert payload.version == "unknown"
        assert isinstance(payload.uptime_s, float)
        assert SystemHealthPayload.from_dict(payload.to_dict()) == payload

    @pytest.mark.parametrize(
        ("overrides", "expected_field"),
        [
            ({"status": "healthy"}, "status"),
            ({"status": "OK"}, "status"),
            ({"status": 200}, "status"),
            ({"uptime_s": -1.0}, "uptime_s"),
            ({"uptime_s": True}, "uptime_s"),
            ({"uptime_s": False}, "uptime_s"),
            ({"uptime_s": math.nan}, "uptime_s"),
            ({"uptime_s": math.inf}, "uptime_s"),
            ({"uptime_s": -math.inf}, "uptime_s"),
            ({"db_ok": 1}, "db_ok"),
            ({"db_ok": "true"}, "db_ok"),
            ({"active_cameras": -1}, "active_cameras"),
            ({"active_cameras": True}, "active_cameras"),
            ({"active_cameras": 1.0}, "active_cameras"),
            ({"version": ""}, "version"),
            ({"version": 1}, "version"),
        ],
    )
    def test_invalid_fields_raise(self, overrides: dict, expected_field: str) -> None:
        base = {"status": "ok", "uptime_s": 10.0, "db_ok": True}
        base.update(overrides)
        with pytest.raises(SchemaValidationError) as exc_info:
            SystemHealthPayload(**base)
        assert exc_info.value.field == expected_field

    def test_frozen_immutability(self) -> None:
        payload = SystemHealthPayload(status="ok", uptime_s=10.0, db_ok=True)
        with pytest.raises(FrozenInstanceError):
            payload.db_ok = False  # type: ignore[misc]
