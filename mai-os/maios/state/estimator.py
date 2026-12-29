"""Dead-reckoning estimator: where is the asset now, and how sure are we?

From the last position fix, walk the asset's known plan (current lane from the
reported waypoint onward, then the queued lanes) at its reported speed. The 95 %
radius grows linearly with time since the fix.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from maios.schema.models import Observation, Vec2, Vec3
from maios.state.params import StateParams

UNDER_WAY_MPS = 0.5  # an idle vehicle reporting less than this is only drifting
MOVING = ("TRANSIT", "ACTIVE", "HOME")


def walk(start: Vec2, path: list[Vec2], distance: float) -> Vec2:
    """Point reached after travelling `distance` from `start` along `path`."""
    e, n = start
    left = distance
    for pe, pn in path:
        seg = math.hypot(pe - e, pn - n)
        if seg >= left:
            if seg == 0:
                return (e, n)
            f = left / seg
            return (e + (pe - e) * f, n + (pn - n) * f)
        left -= seg
        e, n = pe, pn
    return (e, n)


@dataclass
class DeadReckoning:
    asset_id: str
    kind: str
    params: StateParams
    fix: Vec3 | None = None
    fix_t: float = 0.0
    fix_sigma_m: float = 0.0
    speed_mps: float = 0.0
    heading_deg: float = 0.0
    state: str = "IDLE"
    task_id: str = ""
    wp_index: int = 0
    queued: list[str] = field(default_factory=list)
    done: set[str] = field(default_factory=set)
    based_on: list[Observation] = field(default_factory=list)
    applied_t: dict[str, float] = field(default_factory=dict)
    home: Vec2 | None = None  # launch point: the first position fix

    def update(self, o: Observation) -> None:
        """Apply an observation unless a newer one of the same kind is already applied.

        Acoustic latency varies with range, so reports can arrive out of order; an old
        speed or task state must never overwrite a newer one.
        """
        if o.t_observed < self.applied_t.get(o.kind, float("-inf")):
            return
        self.applied_t[o.kind] = o.t_observed
        v = o.value
        if o.kind == "position":
            self.fix = (float(v["e"]), float(v["n"]), float(v.get("u", 0.0)))
            if self.home is None:
                self.home = (self.fix[0], self.fix[1])
            self.fix_t = o.t_observed
            self.fix_sigma_m = max(o.sigma.get("e", 0.0), o.sigma.get("n", 0.0))
            self.based_on = [o]
        elif o.kind == "speed":
            self.speed_mps = float(v["mps"])
        elif o.kind == "heading":
            self.heading_deg = float(v["deg"])
        elif o.kind == "task_progress":
            self.state = str(v.get("state", "IDLE"))
            self.task_id = str(v.get("task_id", ""))
            self.wp_index = int(float(v.get("wp_index", 0)))
            self.queued = [q for q in str(v.get("queued", "")).split(",") if q]
            self.done = {d for d in str(v.get("done", "")).split(",") if d}
        if o.kind != "position" and self.based_on and o.t_observed == self.fix_t:
            self.based_on.append(o)

    def path(self, lanes: dict[str, list[Vec2]]) -> list[Vec2] | None:
        """Where the asset will go from its last fix, as far as the operator knows."""
        if self.state not in MOVING:
            return None
        pts: list[Vec2] = []
        if self.state != "HOME":
            if not self.task_id or self.task_id not in lanes:
                return None
            pts = list(lanes[self.task_id][self.wp_index :])
            for tid in self.queued:
                if tid != self.task_id and tid in lanes:
                    pts.extend(lanes[tid])
        if self.params.return_home_at_end and self.home is not None:
            pts.append(self.home)
        return pts or None

    def predict(self, t: float, lanes: dict[str, list[Vec2]]) -> tuple[Vec3, float]:
        if self.fix is None:
            raise ValueError(f"{self.asset_id}: no position fix yet")
        dt = max(0.0, t - self.fix_t)
        e0, n0, u0 = self.fix
        dist = self.speed_mps * dt
        path = self.path(lanes)
        # IDLE means "not on a mission", not "standing still": it may be driven by hand
        still = self.state in ("HOLD", "RETURNED") or (
            self.state == "IDLE" and self.speed_mps < UNDER_WAY_MPS
        )
        if self.kind == "BUOY" or still or dist == 0:
            e, n = e0, n0
        elif path is not None:
            e, n = walk((e0, n0), path, dist)
        else:
            h = math.radians(self.heading_deg)
            e, n = e0 + math.sin(h) * dist, n0 + math.cos(h) * dist
        p = self.params
        r = max(p.r0_m, p.sigma_to_r95 * self.fix_sigma_m) + p.k_mps * dt
        return (e, n, u0), r
