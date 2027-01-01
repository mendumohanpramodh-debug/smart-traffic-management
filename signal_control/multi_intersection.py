"""Per-intersection signal state isolation manager.

Wraps :class:`signal_control.smart_signal.SmartSignalController` so multiple
intersections can be managed concurrently in-process with strict per-site state
isolation and independent lane topologies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import threading
from typing import Any

from signal_control.smart_signal import SmartSignalController

_DEFAULT_EMERGENCY_DURATION = 30.0


def _validate_intersection_id(intersection_id: str) -> str:
    if not isinstance(intersection_id, str) or not intersection_id.strip():
        raise ValueError("intersection_id must be a non-empty string")
    return intersection_id


def _normalize_lanes(lanes: Mapping[str, Any] | Iterable[str]) -> list[str] | dict[str, Any]:
    if lanes is None or isinstance(lanes, (str, bytes)):
        raise ValueError("lanes must be a non-empty collection of lane names")

    if isinstance(lanes, Mapping):
        if not lanes:
            raise ValueError("lanes must not be empty")
        normalized_dict: dict[str, Any] = {}
        for lane_name, lane_cfg in lanes.items():
            if not isinstance(lane_name, str) or not lane_name.strip():
                raise ValueError(f"invalid lane name: {lane_name!r}")
            normalized_dict[lane_name] = dict(lane_cfg) if isinstance(lane_cfg, Mapping) else lane_cfg
        return normalized_dict

    lane_list = list(lanes)
    if not lane_list:
        raise ValueError("lanes must not be empty")

    seen: set[str] = set()
    normalized_list: list[str] = []
    for lane_name in lane_list:
        if not isinstance(lane_name, str) or not lane_name.strip():
            raise ValueError(f"invalid lane name: {lane_name!r}")
        if lane_name in seen:
            raise ValueError(f"duplicate lane name: {lane_name!r}")
        seen.add(lane_name)
        normalized_list.append(lane_name)
    return normalized_list


class MultiIntersectionSignalManager:
    """Thread-safe manager maintaining an isolated ``SmartSignalController`` per intersection.

    The manager guards its intersection registry with an internal ``RLock`` and
    releases it before invoking per-controller operations.  Each registered
    intersection owns an independent ``SmartSignalController`` with its own
    ``RLock``, lane topology, demand table, phase machine, and emergency state.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._controllers: dict[str, SmartSignalController] = {}

    def __len__(self) -> int:
        with self._lock:
            return len(self._controllers)

    def __contains__(self, intersection_id: object) -> bool:
        with self._lock:
            return intersection_id in self._controllers

    def _get_controller(self, intersection_id: str) -> SmartSignalController:
        with self._lock:
            try:
                return self._controllers[intersection_id]
            except KeyError:
                raise KeyError(f"unknown intersection {intersection_id!r}") from None

    # ------------------------------------------------------------------
    # Intersection lifecycle (CRUD)
    # ------------------------------------------------------------------
    def add_intersection(
        self,
        intersection_id: str,
        lanes: Mapping[str, Any] | Iterable[str],
        **controller_kwargs: Any,
    ) -> SmartSignalController:
        """Register a new isolated intersection controller.

        Args:
            intersection_id: Unique non-empty identifier for the intersection.
            lanes: Non-empty iterable of lane names or mapping of lane configs.
            **controller_kwargs: Optional ``SmartSignalController`` arguments
                (``config``, ``on_change``, ``lock``) and/or signal timing
                overrides (``min_green``, ``max_green``, ``yellow``,
                ``all_red``, ``adaptive``, ``signal``).

        Raises:
            ValueError: If ``intersection_id`` is invalid or already registered,
                or if ``lanes`` is empty or contains invalid/duplicate names.
        """
        _validate_intersection_id(intersection_id)
        normalized_lanes = _normalize_lanes(lanes)

        kwargs = dict(controller_kwargs)
        on_change = kwargs.pop("on_change", None)
        lock = kwargs.pop("lock", None)
        base_config = kwargs.pop("config", None)
        signal_overrides = kwargs.pop("signal", None)

        cfg: dict[str, Any] = dict(base_config) if isinstance(base_config, Mapping) else {}
        signal_cfg: dict[str, Any] = {}
        if isinstance(cfg.get("signal"), Mapping):
            signal_cfg.update(cfg["signal"])
        if isinstance(signal_overrides, Mapping):
            signal_cfg.update(signal_overrides)
        if kwargs:
            signal_cfg.update(kwargs)

        cfg["lanes"] = normalized_lanes
        if signal_cfg:
            cfg["signal"] = signal_cfg

        controller = SmartSignalController(
            config=cfg,
            on_change=on_change,
            lock=lock if lock is not None else threading.RLock(),
        )

        with self._lock:
            if intersection_id in self._controllers:
                raise ValueError(f"intersection {intersection_id!r} already exists")
            self._controllers[intersection_id] = controller
        return controller

    def remove_intersection(self, intersection_id: str) -> bool:
        """Remove an intersection controller. Returns ``True`` if removed."""
        with self._lock:
            return self._controllers.pop(intersection_id, None) is not None

    def list_intersections(self) -> list[str]:
        """Return a snapshot list of registered intersection IDs."""
        with self._lock:
            return list(self._controllers.keys())

    # ------------------------------------------------------------------
    # Signal control delegation
    # ------------------------------------------------------------------
    def update(
        self,
        intersection_id: str,
        lane_counts: Mapping[str, int] | None = None,
        **kwargs: Any,
    ) -> None:
        """Advance the signal state machine for a single intersection.

        ``lane_counts`` may be a flat ``{lane: count}`` mapping, a pre-wrapped
        ``{"lane_counts": {lane: count}}`` density analysis dict, or ``None``.
        Extra keyword arguments (such as ``now``) are forwarded to
        :meth:`SmartSignalController.update`.
        """
        controller = self._get_controller(intersection_id)
        density_analysis: dict[str, Any] | None
        if lane_counts is None:
            density_analysis = None
        elif (
            "lane_counts" in lane_counts
            and isinstance(lane_counts["lane_counts"], Mapping)
            and "lane_counts" not in controller.lanes
        ):
            density_analysis = dict(lane_counts)
        else:
            density_analysis = {"lane_counts": dict(lane_counts)}
        controller.update(density_analysis=density_analysis, **kwargs)

    def force_green(
        self,
        intersection_id: str,
        lane: str,
        duration: float | None = None,
        reason: str = "manual override",
        now: float | None = None,
    ) -> None:
        """Force an immediate green priority phase on one intersection only."""
        controller = self._get_controller(intersection_id)
        effective_duration = _DEFAULT_EMERGENCY_DURATION if duration is None else duration
        controller.force_green(lane, duration=effective_duration, reason=reason, now=now)

    def handle_emergency_vehicle(
        self,
        intersection_id: str,
        lane: str,
        vehicle_type: str = "EMERGENCY",
        duration: float | None = None,
        now: float | None = None,
    ) -> None:
        """Trigger emergency vehicle priority on one intersection only."""
        controller = self._get_controller(intersection_id)
        effective_duration = _DEFAULT_EMERGENCY_DURATION if duration is None else duration
        controller.handle_emergency_vehicle(
            lane,
            vehicle_type=vehicle_type,
            duration=effective_duration,
            now=now,
        )

    def clear_emergency(self, intersection_id: str, now: float | None = None) -> None:
        """Clear active emergency/override priority on one intersection only."""
        controller = self._get_controller(intersection_id)
        controller.clear_emergency(now=now)

    # ------------------------------------------------------------------
    # Observability & fleet aggregation
    # ------------------------------------------------------------------
    @staticmethod
    def _build_status(
        intersection_id: str,
        controller: SmartSignalController,
        now: float | None = None,
    ) -> dict[str, Any]:
        status = dict(controller.get_signal_status(now=now))
        status["intersection_id"] = intersection_id
        return status

    def get_status(self, intersection_id: str, now: float | None = None) -> dict[str, Any]:
        """Return the current signal status snapshot for one intersection."""
        controller = self._get_controller(intersection_id)
        return self._build_status(intersection_id, controller, now=now)

    def get_all_statuses(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Return signal status snapshots for all registered intersections."""
        with self._lock:
            snapshot = list(self._controllers.items())
        return {
            intersection_id: self._build_status(intersection_id, controller, now=now)
            for intersection_id, controller in snapshot
        }

    def fleet_overview(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable fleet summary across all intersections."""
        statuses = self.get_all_statuses(now=now)
        active_emergencies: dict[str, str | None] = {
            intersection_id: status["emergency_lane"]
            for intersection_id, status in statuses.items()
            if status.get("emergency")
        }
        green_lanes: dict[str, str | None] = {
            intersection_id: status.get("green_lane")
            for intersection_id, status in statuses.items()
        }
        phases: dict[str, str] = {
            intersection_id: status["phase"]
            for intersection_id, status in statuses.items()
        }
        return {
            "total_intersections": len(statuses),
            "active_emergency_count": len(active_emergencies),
            "active_emergencies": active_emergencies,
            "green_lanes": green_lanes,
            "phases": phases,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }


__all__ = ["MultiIntersectionSignalManager"]
