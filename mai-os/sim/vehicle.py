"""Simulated vehicle kinematics. Truth state lives here."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field

from maios.schema.models import Command, Vec2


@dataclass
class SimTask:
    task_id: str
    lane: list[Vec2]


@dataclass
class SimVehicle:
    asset_id: str
    kind: str  # AUV, ROV, USV, BUOY
    e: float
    n: float
    speed_mps: float = 1.5
    altitude_m: float = 12.0
    medium: str = "ACOUSTIC"
    nav_sigma_m: float = 3.0
    report_interval_s: float = 5.0
    battery_pct: float = 100.0
    u: float = 0.0
    heading_deg: float = 0.0
    failed: bool = False
    patrol: list[Vec2] = field(default_factory=list)
    queue: list[SimTask] = field(default_factory=list)
    wp_index: int = 0
    done: list[str] = field(default_factory=list)
    mode: str = "IDLE"  # IDLE, TRANSIT, ACTIVE, HOLD, HOME
    home: Vec2 = (0.0, 0.0)
    next_report_t: float = 0.0
    ordered_home: bool = False
    return_depth_m: float | None = None  # of an ordered return; else it follows the seabed
    returned: bool = False  # it came home because it was ordered to
    _acks: list[str] = field(default_factory=list)
    _patrol_i: int = 0

    def __post_init__(self) -> None:
        self.home = (self.e, self.n)
        if self.kind == "USV" and self.patrol:
            self.mode = "ACTIVE"

    @property
    def cmd_speed_mps(self) -> float:
        return 0.0 if self.mode in ("IDLE", "HOLD") or self.kind == "BUOY" else self.speed_mps

    # --- commands ------------------------------------------------------------
    def accept(self, cmd: Command, t: float) -> None:
        p = cmd.params
        if cmd.type == "ASSIGN_TASK":
            if any(q.task_id == str(p["task_id"]) for q in self.queue):
                self._acks.append(str(cmd.command_id))  # it has this lane already
                return
            was_empty = not self.queue
            self.queue.append(SimTask(str(p["task_id"]), [tuple(x) for x in p["lane"]]))
            # an idle vehicle, or one heading home only because its plan ended, starts
            # the new work; an ordered RETURN_HOME or HOLD stands
            if self.mode == "IDLE" or (self.mode == "HOME" and not self.ordered_home):
                self.mode = "TRANSIT"
                if was_empty:
                    self.wp_index = 0
        elif cmd.type == "CANCEL_TASK":
            tid = str(p["task_id"])
            if self.queue and self.queue[0].task_id == tid:
                self.wp_index = 0
            self.queue = [q for q in self.queue if q.task_id != tid]
            if not self.queue and self.mode in ("TRANSIT", "ACTIVE"):
                self.mode = "IDLE"
        elif cmd.type == "SET_REPORT_INTERVAL":
            self.report_interval_s = float(p["seconds"])
        elif cmd.type == "RETURN_HOME":
            self.mode, self.ordered_home = "HOME", True
            self.return_depth_m = float(p["depth_m"]) if "depth_m" in p else None
            self.wp_index = 0  # it leaves the lane: a resume flies that lane from its start
        elif cmd.type == "HOLD":
            self.mode = "HOLD"
        elif cmd.type == "RESUME" and self.mode not in ("TRANSIT", "ACTIVE"):
            self.ordered_home = self.returned = False
            if self.kind == "USV" and self.patrol:
                self.mode = "ACTIVE"
            elif self.queue:
                self.mode = "ACTIVE" if self.wp_index else "TRANSIT"
            else:
                self.mode = "HOME"  # nothing left to do
        self._acks.append(str(cmd.command_id))

    def pop_acks(self) -> list[str]:
        acks, self._acks = self._acks, []
        return acks

    def progress(self) -> dict[str, float | str]:
        tid = self.queue[0].task_id if self.queue and self.mode in ("TRANSIT", "ACTIVE") else ""
        return {
            "state": "RETURNED" if self.returned and self.mode == "IDLE" else self.mode,
            "task_id": tid,
            "wp_index": float(self.wp_index),
            "queued": ",".join(q.task_id for q in self.queue),
            "done": ",".join(self.done),
        }

    # --- kinematics -----------------------------------------------------------
    def _target(self) -> Vec2 | None:
        if self.failed or self.kind == "BUOY" or self.mode in ("IDLE", "HOLD"):
            return None
        if self.mode == "HOME":
            return self.home
        if self.kind == "USV" and self.patrol:
            return self.patrol[self._patrol_i % len(self.patrol)]
        if not self.queue:
            return None
        return self.queue[0].lane[self.wp_index]

    def _arrive(self) -> None:
        if self.mode == "HOME":
            self.mode, self.returned, self.ordered_home = "IDLE", self.ordered_home, False
            return
        if self.kind == "USV" and self.patrol:
            self._patrol_i += 1
            return
        task = self.queue[0]
        self.wp_index += 1
        self.mode = "ACTIVE"
        if self.wp_index >= len(task.lane):
            self.done.append(task.task_id)
            self.queue.pop(0)
            self.wp_index = 0
            # end of plan: come home, back into comms range, to report completion
            self.mode = "TRANSIT" if self.queue else "HOME"

    def step(
        self, dt: float, ce: float, cn: float, depth_fn: Callable[[float, float], float]
    ) -> None:
        if self.failed:
            # a dead vehicle drifts with the current
            self.e += ce * dt
            self.n += cn * dt
            return
        tgt = self._target()
        if tgt is not None:
            de, dn = tgt[0] - self.e, tgt[1] - self.n
            dist = math.hypot(de, dn)
            reach = self.speed_mps * dt
            if dist <= reach:
                self.e, self.n = tgt
                self._arrive()
            else:
                ue, un = de / dist, dn / dist
                self.e += (ue * self.speed_mps + ce) * dt
                self.n += (un * self.speed_mps + cn) * dt
                self.heading_deg = math.degrees(math.atan2(ue, un)) % 360.0
            self.battery_pct = max(0.0, self.battery_pct - 0.0025 * dt)
        if self.kind in ("AUV", "ROV"):
            self.u = -max(4.0, depth_fn(self.e, self.n) - self.altitude_m)
            if (self.ordered_home or self.returned) and self.return_depth_m is not None:
                self.u = -self.return_depth_m
        else:
            self.u = 0.0
