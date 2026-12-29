"""Survey lanes as an ArduPilot mission (MISSION_* protocol, item 0 = home placeholder)."""

from __future__ import annotations

from dataclasses import dataclass, field

from adapters.mavlink.geo import LocalFrame

Vec2 = tuple[float, float]


@dataclass
class MissionPlan:
    """Lanes still to be flown, in order. Each lane is a run of waypoints in the mission."""

    lanes: list[tuple[str, list[Vec2]]] = field(default_factory=list)

    def add(self, task_id: str, lane: list[Vec2]) -> None:
        self.remove(task_id)  # a re-assignment replaces the old copy
        self.lanes.append((task_id, [(float(e), float(n)) for e, n in lane]))

    def remove(self, task_id: str) -> bool:
        before = len(self.lanes)
        self.lanes = [x for x in self.lanes if x[0] != task_id]
        return len(self.lanes) != before

    def task_ids(self) -> list[str]:
        return [t for t, _ in self.lanes]

    def waypoints(self) -> list[Vec2]:
        return [p for _, lane in self.lanes for p in lane]

    def locate(self, seq: int) -> tuple[str, int, bool] | None:
        """Mission item `seq` -> (task_id, index inside the lane, is it the lane's last point)."""
        k = seq - 1  # item 0 is the home placeholder
        if k < 0:
            return None
        for task_id, lane in self.lanes:
            if k < len(lane):
                return task_id, k, k == len(lane) - 1
            k -= len(lane)
        return None

    def first_seq(self, task_id: str) -> int:
        k = 1
        for t, lane in self.lanes:
            if t == task_id:
                return k
            k += len(lane)
        raise KeyError(task_id)


@dataclass(frozen=True)
class MissionItem:
    seq: int
    frame: int
    command: int
    lat_e7: int
    lon_e7: int
    alt_m: float


def build_way_home(
    here: tuple[float, float], home: tuple[float, float], alt_m: float
) -> list[MissionItem]:
    """Vertically to alt_m, level to home, and stay there (it never "completes")."""
    from pymavlink import mavutil

    mav = mavutil.mavlink
    legs = [
        (mav.MAV_FRAME_GLOBAL, mav.MAV_CMD_NAV_WAYPOINT, home, 0.0),
        (mav.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, mav.MAV_CMD_NAV_WAYPOINT, here, alt_m),
        (mav.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, mav.MAV_CMD_NAV_LOITER_UNLIM, home, alt_m),
    ]
    return [
        MissionItem(i, frame, command, round(geo[0] * 1e7), round(geo[1] * 1e7), alt)
        for i, (frame, command, geo, alt) in enumerate(legs)
    ]


def build_items(
    frame: LocalFrame, points: list[Vec2], alt_m: float, home_geo: tuple[float, float]
) -> list[MissionItem]:
    """Home placeholder first, then one NAV_WAYPOINT per lane point (relative altitude)."""
    from pymavlink import mavutil

    mav = mavutil.mavlink
    items = [
        MissionItem(
            0,
            mav.MAV_FRAME_GLOBAL,
            mav.MAV_CMD_NAV_WAYPOINT,
            round(home_geo[0] * 1e7),
            round(home_geo[1] * 1e7),
            0.0,
        )
    ]
    for i, (e, n) in enumerate(points, start=1):
        lat, lon = frame.to_geo(e, n)
        items.append(
            MissionItem(
                i,
                mav.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                mav.MAV_CMD_NAV_WAYPOINT,
                round(lat * 1e7),
                round(lon * 1e7),
                alt_m,
            )
        )
    return items
