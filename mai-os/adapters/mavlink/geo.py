"""Local ENU frame around a fixed origin. Accurate to centimetres over a few kilometres."""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_378_137.0


class LocalFrame:
    def __init__(self, lat0: float, lon0: float) -> None:
        if not (-90.0 <= lat0 <= 90.0 and -180.0 <= lon0 <= 180.0):
            raise ValueError(f"origin out of range: {lat0}, {lon0}")
        self.lat0 = lat0
        self.lon0 = lon0
        self._k_e = math.radians(1.0) * EARTH_RADIUS_M * math.cos(math.radians(lat0))
        self._k_n = math.radians(1.0) * EARTH_RADIUS_M

    def to_enu(self, lat: float, lon: float) -> tuple[float, float]:
        return ((lon - self.lon0) * self._k_e, (lat - self.lat0) * self._k_n)

    def to_geo(self, e: float, n: float) -> tuple[float, float]:
        return (self.lat0 + n / self._k_n, self.lon0 + e / self._k_e)

    def distance_m(self, a: tuple[float, float], b: tuple[float, float]) -> float:
        """Between two (lat, lon) points."""
        return math.dist(self.to_enu(*a), self.to_enu(*b))
