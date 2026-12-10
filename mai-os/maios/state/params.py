"""State engine parameters (docs/mai-os/03-mvp-spec.md §5)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass(frozen=True)
class StateParams:
    stale_after_s: float = 15.0
    lost_after_s: float = 60.0
    r0_m: float = 5.0
    k_mps: float = 0.25
    estimate_emit_interval_s: float = 5.0
    sigma_to_r95: float = 2.45  # 2-D Gaussian: 95 % radius ≈ 2.45 σ
    # Known vehicle behaviour: when its plan ends it returns to its launch point
    # (the first position it ever reported). Dead reckoning follows that too.
    return_home_at_end: bool = True
    base_report_interval_s: float = 5.0
    report_interval_s: dict[str, float] = field(default_factory=lambda: {"BUOY": 30.0})

    def thresholds(self, kind: str) -> tuple[float, float]:
        """(stale, lost) seconds for an asset kind, scaled by its nominal report interval.

        The defaults (15 s, 60 s) are for 5 s reporting; a buoy reporting every 30 s
        gets (90 s, 360 s), so two dropped packets are not mistaken for a loss.
        """
        scale = max(
            1.0,
            self.report_interval_s.get(kind, self.base_report_interval_s)
            / self.base_report_interval_s,
        )
        return self.stale_after_s * scale, self.lost_after_s * scale


@dataclass(frozen=True)
class Coverage:
    """Where the station can hear each kind of asset. Operator configuration, not truth."""

    station_e: float = 0.0
    station_n: float = 0.0
    range_m: dict[str, float] = field(
        default_factory=lambda: {"AUV": 800.0, "ROV": 800.0, "USV": 5000.0, "BUOY": 5000.0}
    )

    def covers(self, kind: str, e: float, n: float) -> bool:
        r = self.range_m.get(kind, 0.0)
        return math.hypot(e - self.station_e, n - self.station_n) <= r
