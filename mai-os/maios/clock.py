"""Shared clock interface.

All MAI-OS code reads time through a Clock so that simulation, replay and tests
are deterministic. Never call time.time() or datetime.now() elsewhere.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float:
        """Seconds since the clock's epoch."""
        ...


class WallClock:
    """Real time, in seconds since the Unix epoch."""

    def now(self) -> float:
        return time.time()


class MonotonicClock:
    """Seconds that only ever go forward: a corrected system clock (NTP) does not move it."""

    def now(self) -> float:
        return time.monotonic()


class SimClock:
    """Manually advanced clock for simulation, replay and tests."""

    def __init__(self, start: float = 0.0) -> None:
        self._t = start

    def now(self) -> float:
        return self._t

    def advance(self, dt: float) -> float:
        if dt < 0:
            raise ValueError("SimClock cannot run backwards")
        self._t += dt
        return self._t

    def set(self, t: float) -> None:
        if t < self._t:
            raise ValueError("SimClock cannot run backwards")
        self._t = t


class ElapsedClock:
    """Real time as seconds since this clock was created (the mission clock of a live run)."""

    def __init__(self, base: Clock | None = None) -> None:
        self._base: Clock = base or MonotonicClock()
        self._t0 = self._base.now()

    def now(self) -> float:
        return self._base.now() - self._t0
