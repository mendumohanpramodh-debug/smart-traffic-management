"""Shared polygon coordinate scaling and prepared geometry caching."""

from __future__ import annotations

import threading
from typing import Callable, Iterable, Sequence

from shapely.geometry import Polygon
from shapely.prepared import PreparedGeometry, prep


def is_normalized(region: Iterable[Sequence[float | int]]) -> bool:
    """Return True if all coordinates in ``region`` lie within ``[0.0, 1.0]``."""
    return all(0.0 <= float(v) <= 1.0 for point in region for v in point)


def scale_region(
    region: Sequence[Sequence[float | int]] | None,
    width: int,
    height: int,
    *,
    normalized: bool | None = None,
) -> list[tuple[float, float]]:
    """Convert normalized or pixel polygon coordinates to ``(float, float)`` pixel tuples."""
    if not region:
        return []
    if normalized is None:
        normalized = is_normalized(region)
    if normalized:
        return [(float(x) * width, float(y) * height) for x, y in region]
    return [(float(x), float(y)) for x, y in region]


class PreparedPolygonCache:
    """Thread-safe cache of prepared Shapely polygons keyed by ``(name, width, height)``."""

    def __init__(self, lock: threading.Lock | None = None):
        self._entries: dict[tuple[str, int, int], PreparedGeometry | None] = {}
        self._lock = lock or threading.Lock()

    @property
    def entries(self) -> dict[tuple[str, int, int], PreparedGeometry | None]:
        return self._entries

    def get(
        self,
        name: str,
        region: Sequence[Sequence[float | int]] | None,
        width: int,
        height: int,
        *,
        normalized: bool | None = None,
        polygon_builder: Callable[[Sequence[Sequence[float | int]] | None, int, int], Polygon | None] | None = None,
    ) -> PreparedGeometry | None:
        key = (name, width, height)
        with self._lock:
            if key in self._entries:
                return self._entries[key]

        if polygon_builder is not None:
            poly = polygon_builder(region, width, height)
        else:
            points = scale_region(region, width, height, normalized=normalized)
            poly = Polygon(points) if len(points) >= 3 else None

        prepared = prep(poly) if poly is not None else None
        with self._lock:
            self._entries[key] = prepared
        return prepared
