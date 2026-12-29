"""MAVLink messages -> MAI-OS observation rows (docs/mai-os/02-architecture.md §6).

Pure: no I/O, no clock of its own. The caller passes the receive time of each message.

| MAVLink                         | Observation                                  |
|---------------------------------|----------------------------------------------|
| GLOBAL_POSITION_INT             | position (local ENU), depth for AUV/ROV      |
| VFR_HUD                         | speed, heading                               |
| SYS_STATUS / BATTERY_STATUS     | battery                                      |
| HEARTBEAT                       | mode and armed state (-> task_progress state)|
| HOME_POSITION                   | none (where a return ends)                   |
| MISSION_CURRENT / ITEM_REACHED  | task_progress (lane, waypoint, lanes done)   |
"""

from __future__ import annotations

import math
from typing import Any

from adapters.mavlink.geo import LocalFrame
from adapters.mavlink.mission import MissionPlan

Row = tuple[str, dict[str, float | str], dict[str, float]]

ARMED_FLAG = 128  # MAV_MODE_FLAG_SAFETY_ARMED
HEADING_UNKNOWN = 65535
REACHED_MARGIN_M = 5.0  # waypoint radius; plus 3 sigma of position error (see _is_at)
HOME_RADIUS_M = 5.0
HOME_ALT_MARGIN_M = 2.5  # a sub on its way home is also at the ordered depth
BATTERY_INTERVAL_S = 5.0  # it changes slowly: never more often than this


def mode_name(heartbeat: Any) -> str:
    from pymavlink import mavutil

    return str(mavutil.mode_string_v10(heartbeat))


class Telemetry:
    def __init__(self, kind: str, frame: LocalFrame, nav_sigma_m: float = 3.0) -> None:
        self.kind = kind
        self.report_interval_s = 1.0  # changed by SET_REPORT_INTERVAL
        self.frame = frame
        self.nav_sigma_m = nav_sigma_m
        self.plan = MissionPlan()
        self.done: set[str] = set()
        self.mode = ""
        self.armed = False
        self.current_seq = 0
        self.last_geo: tuple[float, float] | None = None
        self.rel_alt_m = 0.0
        self.home_geo: tuple[float, float] | None = None
        # Where it was launched: its home when it was armed. Kept here because ArduPilot moves
        # home to where the vehicle is armed again, and a disarmed Rover moves it as it drifts.
        self.launch: tuple[float, float, float] | None = None  # lat, lon, altitude (AMSL)
        self.keep_launch = False  # while the adapter arms it again away from there
        self._boot_ms = 0
        self.home_mission = False  # a sub: its mission is the way home, not the lanes
        self.home_alt_m = 0.0
        self.arrived = False  # the return that is going on has reached home
        self.rejected_reached = 0
        self._unconfirmed: set[str] = set()  # lanes reported finished since the last heartbeat
        self._last_emit: dict[str, float] = {}

    # --- mission bookkeeping (called by the adapter after a successful upload) ----------
    def set_plan(self, plan: MissionPlan) -> None:
        self.plan = plan
        self.current_seq = 0
        self._unconfirmed.clear()

    def progress_row(self) -> Row:
        pending = [t for t in self.plan.task_ids() if t not in self.done]
        state = self._state(bool(pending))
        task_id = pending[0] if pending else ""
        wp_index = 0
        if state == "ACTIVE" and (loc := self.plan.locate(self.current_seq)) is not None:
            task_id, wp_index, _ = loc
        queued = [t for t in pending if t != task_id]
        return (
            "task_progress",
            {
                "state": state,
                "task_id": task_id,
                "wp_index": float(wp_index),
                "queued": ",".join(queued),
                "done": ",".join(sorted(self.done)),
                "armed": float(self.armed),
            },
            {},
        )

    def _state(self, has_work: bool) -> str:
        if self.going_home():
            return "RETURNED" if self.arrived else "HOME"
        if self.mode in ("HOLD", "POSHOLD"):
            return "HOLD"
        if self.armed and self.mode == "AUTO" and has_work:
            return "ACTIVE"
        return "IDLE"

    # --- messages --------------------------------------------------------------------
    def _due(self, kind: str, t: float) -> bool:
        last = self._last_emit.get(kind)
        interval = max(self.report_interval_s, BATTERY_INTERVAL_S if kind == "battery" else 0.0)
        if last is not None and t - last < interval:
            return False
        self._last_emit[kind] = t
        return True

    def on_message(self, msg: Any, t: float) -> list[Row]:
        handler = getattr(self, f"_on_{msg.get_type().lower()}", None)
        return [] if handler is None else list(handler(msg, t))

    def _on_heartbeat(self, msg: Any, t: float) -> list[Row]:
        mode, armed = mode_name(msg), bool(msg.base_mode & ARMED_FLAG)
        changed = (mode, armed) != (self.mode, self.armed)
        if armed and not self.armed and not self.keep_launch:
            self.launch = None  # armed by someone else: a new launch, the adapter asks where
        self.mode, self.armed = mode, armed
        if not self.going_home():
            self.arrived = False  # stopped, resumed or taken over by hand
        if self._unconfirmed:
            if armed:
                self.done |= self._unconfirmed
                changed = True
            else:
                self.rejected_reached += len(self._unconfirmed)
            self._unconfirmed.clear()
        return [self.progress_row()] if changed else []

    def _on_global_position_int(self, msg: Any, t: float) -> list[Row]:
        if msg.time_boot_ms < self._boot_ms:  # it was restarted, perhaps somewhere else
            self.launch = None
        self._boot_ms = msg.time_boot_ms
        if msg.lat == 0 and msg.lon == 0:  # no GPS fix yet
            return []
        lat, lon = msg.lat / 1e7, msg.lon / 1e7
        self.last_geo = (lat, lon)
        self.rel_alt_m = msg.relative_alt / 1000.0
        rows: list[Row] = []
        if self._due("position", t):
            e, n = self.frame.to_enu(lat, lon)
            u = msg.relative_alt / 1000.0
            sig = self.nav_sigma_m
            rows.append(("position", {"e": e, "n": n, "u": u}, {"e": sig, "n": sig}))
            if self.kind in ("AUV", "ROV"):
                rows.append(("depth", {"m": -u}, {}))
            rows.append(self.progress_row())
        return rows

    def _on_home_position(self, msg: Any, t: float) -> list[Row]:
        self.home_geo = (msg.latitude / 1e7, msg.longitude / 1e7)
        if self.armed and self.launch is None:
            self.launch = (*self.home_geo, msg.altitude / 1000.0)
        return []

    def going_home(self) -> bool:
        return self.armed and (self.mode == "RTL" or (self.home_mission and self.mode == "AUTO"))

    def at_home(self) -> bool:
        if self.last_geo is None or self.home_geo is None:
            return False
        if self.home_mission and abs(self.rel_alt_m - self.home_alt_m) > HOME_ALT_MARGIN_M:
            return False
        e, n = self.frame.to_enu(*self.last_geo)
        he, hn = self.frame.to_enu(*self.home_geo)
        return math.hypot(he - e, hn - n) <= HOME_RADIUS_M

    def _on_vfr_hud(self, msg: Any, t: float) -> list[Row]:
        rows: list[Row] = []
        if self._due("speed", t):
            rows.append(("speed", {"mps": float(msg.groundspeed)}, {}))
        if self._due("heading", t):
            rows.append(("heading", {"deg": float(msg.heading) % 360.0}, {}))
        return rows

    def _battery(self, remaining: int, t: float) -> list[Row]:
        if remaining < 0 or not self._due("battery", t):  # -1 = the autopilot does not know
            return []
        return [("battery", {"pct": float(remaining)}, {})]

    def _on_sys_status(self, msg: Any, t: float) -> list[Row]:
        return self._battery(int(msg.battery_remaining), t)

    def _on_battery_status(self, msg: Any, t: float) -> list[Row]:
        return self._battery(int(msg.battery_remaining), t)

    def _on_mission_current(self, msg: Any, t: float) -> list[Row]:
        changed = int(msg.seq) != self.current_seq  # the vehicle repeats it several times a second
        self.current_seq = int(msg.seq)
        return [self.progress_row()] if changed else []

    def _on_mission_item_reached(self, msg: Any, t: float) -> list[Row]:
        if self.home_mission:
            return []  # a point on the way home, not on a lane
        loc = self.plan.locate(int(msg.seq))
        if loc is not None and loc[2]:  # the last point of a lane: that lane is finished
            # ArduSub reports every remaining waypoint as reached the moment it is disarmed (for
            # example by a failsafe), before a heartbeat says so. Hence two conditions: the
            # vehicle is at the lane's end now, and the next heartbeat still says armed.
            if self.armed and self._is_at(int(msg.seq)):
                self._unconfirmed.add(loc[0])
            else:
                self.rejected_reached += 1
        return [self.progress_row()]

    def _is_at(self, seq: int) -> bool:
        if self.last_geo is None:
            return False
        e, n = self.frame.to_enu(*self.last_geo)
        we, wn = self.plan.waypoints()[seq - 1]
        return math.hypot(we - e, wn - n) <= REACHED_MARGIN_M + 3.0 * self.nav_sigma_m
