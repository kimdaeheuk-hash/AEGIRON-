"""M6: MAVLink adapter, tested over the real wire protocol against a fake ArduPilot-like vehicle.

Not covered here (needs real ArduPilot SITL, see README): ArduPilot's own mission semantics.
"""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pymavlink import mavutil

from adapters.mavlink import LocalFrame, MavlinkAdapter, VehicleConfig
from adapters.mavlink.mission import MissionPlan, build_items
from adapters.mavlink.telemetry import Telemetry
from maios.api.app import create_app
from maios.clock import ElapsedClock, SimClock
from maios.live import LiveConfig, LiveRuntime, load_live_config
from maios.schema.models import Command, Observation
from sim.mavlink_fake import FakeMavVehicle

ORIGIN = (35.0777, 129.0836)
mav = mavutil.mavlink
LIVE_YAML = Path(__file__).resolve().parents[1] / "scenarios" / "live_sitl.yaml"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def eventually(cond: Callable[[], bool], timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


def cmd(target: str, type_: str, expires: float = 1e9, **params: Any) -> Command:
    return Command(
        command_id=uuid.uuid4(),
        target=target,
        type=type_,
        params=params,
        expires_t=expires,  # type: ignore[arg-type]
    )


# --- pure pieces ------------------------------------------------------------------------
def test_local_frame_round_trip_and_scale() -> None:
    f = LocalFrame(*ORIGIN)
    lat, lon = f.to_geo(300.0, -450.0)
    e, n = f.to_enu(lat, lon)
    assert (round(e, 6), round(n, 6)) == (300.0, -450.0)
    assert ORIGIN[0] - lat == pytest.approx(450.0 / 111_320.0, rel=0.01)  # metres per degree
    with pytest.raises(ValueError):
        LocalFrame(91.0, 0.0)


def gpi(lat: float, lon: float, rel_alt_mm: int = 0) -> Any:
    return mav.MAVLink_global_position_int_message(
        1000, round(lat * 1e7), round(lon * 1e7), 0, rel_alt_mm, 0, 0, 0, 0
    )


def test_position_message_becomes_enu_observation_and_depth_for_auv() -> None:
    f = LocalFrame(*ORIGIN)
    lat, lon = f.to_geo(120.0, 80.0)
    rows = Telemetry("AUV", f, nav_sigma_m=2.0).on_message(gpi(lat, lon, -25_000), 10.0)
    kinds = {r[0]: r for r in rows}
    assert set(kinds) == {"position", "depth", "task_progress"}
    pos = kinds["position"]
    assert pos[1]["e"] == pytest.approx(120.0, abs=0.05) and pos[1]["n"] == pytest.approx(
        80.0, abs=0.05
    )
    assert pos[1]["u"] == pytest.approx(-25.0) and pos[2] == {"e": 2.0, "n": 2.0}
    assert kinds["depth"][1] == {"m": 25.0}
    # a surface vehicle has no depth observation
    assert "depth" not in {r[0] for r in Telemetry("USV", f).on_message(gpi(lat, lon), 10.0)}


def test_no_gps_fix_and_unknown_battery_are_not_reported() -> None:
    tel = Telemetry("USV", LocalFrame(*ORIGIN))
    assert tel.on_message(gpi(0.0, 0.0), 1.0) == []  # lat = lon = 0: no fix yet
    sys_status = mav.MAVLink_sys_status_message(0, 0, 0, 500, 12000, -1, -1, 0, 0, 0, 0, 0, 0)
    assert tel.on_message(sys_status, 1.0) == []  # -1: the autopilot does not know
    known = mav.MAVLink_sys_status_message(0, 0, 0, 500, 12000, -1, 73, 0, 0, 0, 0, 0, 0)
    assert tel.on_message(known, 1.0) == [("battery", {"pct": 73.0}, {})]


def test_telemetry_is_rate_limited_per_kind() -> None:
    tel = Telemetry("USV", LocalFrame(*ORIGIN))
    hud = mav.MAVLink_vfr_hud_message(4.0, 4.0, 90, 50, 0.0, 0.0)
    assert [r[0] for r in tel.on_message(hud, 0.0)] == ["speed", "heading"]
    assert tel.on_message(hud, 0.4) == []
    assert [r[0] for r in tel.on_message(hud, 1.1)] == ["speed", "heading"]


def heartbeat(mode: int, armed: bool) -> Any:
    return mav.MAVLink_heartbeat_message(
        mav.MAV_TYPE_GROUND_ROVER,
        mav.MAV_AUTOPILOT_ARDUPILOTMEGA,
        1 | (128 if armed else 0),
        mode,
        4,
        3,
    )


def test_mode_and_mission_messages_drive_task_progress() -> None:
    tel = Telemetry("USV", LocalFrame(*ORIGIN))
    plan = MissionPlan()
    plan.add("L1", [(0, 0), (100, 0)])
    plan.add("L2", [(100, 50), (0, 50)])
    tel.set_plan(plan)
    state = lambda: tel.progress_row()[1]  # noqa: E731
    assert state()["state"] == "IDLE" and state()["queued"] == "L2"
    assert tel.on_message(heartbeat(10, True), 1.0)  # AUTO + armed: a change
    assert tel.on_message(heartbeat(10, True), 2.0) == []  # no change, nothing to say
    assert state() == {
        "state": "ACTIVE",
        "task_id": "L1",
        "wp_index": 0.0,
        "queued": "L2",
        "done": "",
        "armed": 1.0,
    }
    tel.on_message(mav.MAVLink_mission_current_message(2), 3.0)
    assert state()["wp_index"] == 1.0
    reached_l1 = mav.MAVLink_mission_item_reached_message(2)  # the last point of L1
    tel.on_message(reached_l1, 3.5)
    assert state()["done"] == ""  # no position yet: not believed
    tel.on_message(gpi(*tel.frame.to_geo(0.0, 0.0)), 3.6)
    tel.on_message(reached_l1, 3.7)
    assert state()["done"] == "" and tel.rejected_reached == 2  # 100 m away: not believed
    tel.on_message(gpi(*tel.frame.to_geo(97.0, 0.0)), 3.8)
    tel.on_message(reached_l1, 3.9)
    tel.on_message(heartbeat(10, False), 3.92)
    assert state()["done"] == "" and tel.rejected_reached == 3  # it had been disarmed
    tel.on_message(heartbeat(10, True), 3.94)
    tel.on_message(reached_l1, 4.0)
    assert state()["done"] == ""  # not before the next heartbeat
    assert tel.on_message(heartbeat(10, True), 4.5)  # still armed: now it counts, and is reported
    assert state()["done"] == "L1"
    tel.on_message(mav.MAVLink_mission_current_message(3), 5.0)
    assert state()["task_id"] == "L2" and state()["queued"] == ""
    tel.on_message(heartbeat(11, True), 6.0)
    assert state()["state"] == "HOME"
    tel.on_message(heartbeat(4, True), 7.0)
    assert state()["state"] == "HOLD"


def test_mission_plan_locates_items_and_builds_wire_items() -> None:
    plan = MissionPlan()
    plan.add("L1", [(0, 0), (100, 0)])
    plan.add("L2", [(100, 50), (0, 50)])
    assert plan.locate(0) is None and plan.locate(5) is None
    assert plan.locate(1) == ("L1", 0, False) and plan.locate(2) == ("L1", 1, True)
    assert plan.locate(4) == ("L2", 1, True) and plan.first_seq("L2") == 3
    plan.add("L1", [(0, 0), (90, 0)])  # re-assignment replaces and moves to the end
    assert plan.task_ids() == ["L2", "L1"]
    f = LocalFrame(*ORIGIN)
    items = build_items(f, plan.waypoints(), -5.0, (35.0, 129.0))
    assert [i.seq for i in items] == [0, 1, 2, 3, 4]
    assert (
        items[0].frame == mav.MAV_FRAME_GLOBAL
        and items[1].frame == mav.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
    )
    assert items[1].command == mav.MAV_CMD_NAV_WAYPOINT and items[1].alt_m == -5.0
    lat, lon = f.to_geo(100.0, 50.0)
    assert items[1].lat_e7 == round(lat * 1e7) and items[1].lon_e7 == round(lon * 1e7)


# --- the adapter against a vehicle on a UDP socket ---------------------------------------
class Rig:
    def __init__(self, auto_start: bool = False, speed: float = 8.0, **vehicle_flags: Any) -> None:
        self.port = free_port()
        self.clock = ElapsedClock()
        self.cfg = VehicleConfig(
            "USV-1", "USV", f"udpin:127.0.0.1:{self.port}", auto_start=auto_start
        )
        self.adapter = MavlinkAdapter([self.cfg], LocalFrame(*ORIGIN), self.clock)
        self.vehicle = FakeMavVehicle(
            f"udpout:127.0.0.1:{self.port}",
            ORIGIN,
            (0.0, -120.0),
            speed_mps=speed,
            rate_hz=20.0,
        )
        for name, value in vehicle_flags.items():  # test hooks on the fake vehicle
            setattr(self.vehicle, name, value)
        self.seen: list[Observation] = []

    def poll(self) -> list[Observation]:
        self.seen.extend(self.adapter.drain())
        return self.seen

    def kinds(self, kind: str) -> list[Observation]:
        return [o for o in self.poll() if o.kind == kind]


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    r = Rig()
    await r.adapter.connect()
    r.vehicle.start()
    await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
    yield r
    r.vehicle.stop()
    await r.adapter.close()


async def test_vehicle_appears_with_telemetry(rig: Rig) -> None:
    await eventually(lambda: bool(rig.kinds("speed")) and bool(rig.kinds("battery")))
    pos = rig.kinds("position")[0]
    assert pos.source == "mavlink" and pos.asset_id == "USV-1"
    assert pos.value["e"] == pytest.approx(0.0, abs=0.1) and pos.value["n"] == pytest.approx(
        -120.0, abs=0.1
    )
    assert rig.kinds("battery")[0].value == {"pct": 90.0}
    await eventually(lambda: rig.vehicle.stream_requests >= 1)  # it asked for the data it needs


async def test_assigned_lanes_are_uploaded_as_one_mission_and_acked(rig: Rig) -> None:
    cmds = [
        cmd("USV-1", "ASSIGN_TASK", task_id=f"L{i}", lane=[[0.0, 50.0 * i], [100.0, 50.0 * i]])
        for i in (1, 2, 3)
    ]
    assert all(rig.adapter.send_now(c).status == "SENT" for c in cmds)
    await eventually(lambda: len(rig.kinds("ack")) == 3)
    assert {o.value["command_id"] for o in rig.kinds("ack")} == {str(c.command_id) for c in cmds}
    assert rig.vehicle.missions_received <= 2  # batched, not one upload per lane
    assert len(rig.vehicle.mission) == 1 + 6  # home placeholder + two points per lane
    first = rig.vehicle.mission[1]
    e, n = LocalFrame(*ORIGIN).to_enu(first[2] / 1e7, first[3] / 1e7)
    assert (round(e, 1), round(n, 1)) == (0.0, 50.0)
    await eventually(
        lambda: any(o.value.get("queued") == "L2,L3" for o in rig.kinds("task_progress"))
    )
    assert not rig.vehicle.armed and rig.vehicle.mode == "HOLD"  # nothing starts by itself


async def test_cancel_removes_a_lane_from_the_mission(rig: Rig) -> None:
    rig.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [50.0, 0.0]]))
    rig.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id="L2", lane=[[0.0, 9.0], [50.0, 9.0]]))
    await eventually(lambda: len(rig.kinds("ack")) == 2)
    rig.adapter.send_now(cmd("USV-1", "CANCEL_TASK", task_id="L1"))
    await eventually(lambda: len(rig.kinds("ack")) == 3)
    assert len(rig.vehicle.mission) == 1 + 2
    rig.adapter.send_now(cmd("USV-1", "CANCEL_TASK", task_id="L2"))
    await eventually(lambda: len(rig.kinds("ack")) == 4)
    assert rig.vehicle.mission == []


async def test_hold_and_return_home_change_the_flight_mode(rig: Rig) -> None:
    rig.vehicle.mode = "AUTO"
    rig.adapter.send_now(cmd("USV-1", "HOLD"))
    await eventually(lambda: len(rig.kinds("ack")) == 1)
    assert rig.vehicle.mode == "HOLD"
    rig.vehicle.armed = True
    await eventually(lambda: rig.adapter.links["USV-1"].tel.armed)
    rig.adapter.send_now(cmd("USV-1", "RETURN_HOME"))
    await eventually(lambda: len(rig.kinds("ack")) == 2)
    assert rig.vehicle.mode == "RTL" and rig.vehicle.armed
    before = rig.vehicle.stream_requests
    rig.adapter.send_now(cmd("USV-1", "SET_REPORT_INTERVAL", seconds=1.0))
    await eventually(lambda: len(rig.kinds("ack")) == 3 and rig.vehicle.stream_requests > before)


async def test_unreachable_expired_and_unknown_targets() -> None:
    r = Rig()
    await r.adapter.connect()  # no vehicle running: no heartbeat
    try:
        c = cmd("USV-1", "HOLD")
        assert r.adapter.send_now(c).status == "UNREACHABLE"
        assert r.adapter.send_now(cmd("USV-9", "HOLD")).status == "FAILED"
        assert r.adapter.send_now(cmd("USV-1", "HOLD", expires=-1.0)).status == "EXPIRED"
    finally:
        await r.adapter.close()


async def test_a_denied_mission_is_never_acked_and_is_reported() -> None:
    r = Rig(reject_missions=True)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1"))
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [10.0, 0.0]])
        )
        await eventually(lambda: bool(r.adapter.failures()))
        assert [o.value["result"] for o in r.kinds("ack")] == ["FAILED"]  # a refusal, not an ack
        assert "mission upload failed" in r.adapter.failures()["USV-1"][0]
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_upload_survives_lost_mission_count_messages() -> None:
    r = Rig()
    await r.adapter.connect()
    r.vehicle.drop_next_count_messages = 2
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1"))
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [10.0, 0.0]])
        )
        await eventually(lambda: len(r.kinds("ack")) == 1, timeout=10.0)
        assert len(r.vehicle.mission) == 3
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_auto_start_flies_the_lane_and_reports_it_done() -> None:
    r = Rig(auto_start=True, speed=60.0)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1"))
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [120.0, 0.0]])
        )
        await eventually(lambda: r.vehicle.armed and r.vehicle.mode == "AUTO")
        await eventually(
            lambda: any(o.value.get("done") == "L1" for o in r.kinds("task_progress")), 10.0
        )
        assert any(o.value.get("state") == "ACTIVE" for o in r.kinds("task_progress"))
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_auto_start_reports_a_refused_arm_with_the_vehicles_reason() -> None:
    r = Rig(auto_start=True, reject_arm=True)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1"))
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [50.0, 0.0]])
        )
        await eventually(lambda: bool(r.adapter.failures()), 10.0)
        why = r.adapter.failures()["USV-1"][0]
        assert "refused to arm" in why and "PreArm: fake check failed" in why
        assert not r.vehicle.armed
        assert len(r.kinds("ack")) == 1  # the mission itself did arrive and is acknowledged
    finally:
        r.vehicle.stop()
        await r.adapter.close()


SUB = {"is_sub": True, "mode": "POSHOLD"}


async def test_a_sub_flies_its_lane_instead_of_skipping_it_while_disarmed() -> None:
    r = Rig(auto_start=True, speed=60.0, **SUB)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [120.0, 0.0]])
        )
        done = lambda: any(o.value.get("done") == "L1" for o in r.kinds("task_progress"))  # noqa: E731
        await eventually(done, 10.0)
        assert (round(r.vehicle.e), round(r.vehicle.n)) == (120, 0)  # it really went there
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_a_disarmed_sub_in_auto_never_completes_a_lane() -> None:
    r = Rig(**SUB)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        # the lane ends where the vehicle already is, so only the armed state tells the truth
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, 0.0], [0.0, -120.0]])
        )
        await eventually(lambda: len(r.kinds("ack")) == 1)
        link = r.adapter.links["USV-1"]
        link.jobs.put(cmd("USV-1", "HOLD"))
        await eventually(lambda: len(r.kinds("ack")) == 2)  # POSHOLD stands in for HOLD
        r.vehicle.conn.mav.mission_item_reached_send(2)
        await eventually(lambda: link.tel.rejected_reached == 1)
        assert all(o.value["done"] == "" for o in r.kinds("task_progress"))
        assert r.kinds("task_progress")[-1].value["state"] == "HOLD"
        r.adapter.send_now(cmd("USV-1", "RETURN_HOME", depth_m=5))  # it is not armed: say so
        why = lambda: r.adapter.failures().get("USV-1", [])  # noqa: E731
        await eventually(lambda: any("the vehicle is disarmed" in f for f in why()))
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_a_failsafe_disarm_does_not_complete_the_lane() -> None:
    r = Rig(auto_start=True, speed=1.0, **SUB)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        # the lane ends within the position tolerance: only the heartbeat can tell
        r.adapter.send_now(
            cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=[[0.0, -110.0], [0.0, -118.0]])
        )
        await eventually(lambda: r.vehicle.armed and r.vehicle.mode == "AUTO")
        await eventually(lambda: r.adapter.links["USV-1"].tel.armed)
        r.vehicle.failsafe_disarm()
        await eventually(lambda: r.adapter.links["USV-1"].tel.rejected_reached >= 1)
        assert all(o.value["done"] == "" for o in r.kinds("task_progress"))
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_changing_the_plan_of_a_running_vehicle_restarts_at_the_right_lane() -> None:
    r = Rig(auto_start=True, speed=40.0)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        for i, n in ((1, -110.0), (2, 0.0), (3, 90.0)):
            lane = [[0.0, n], [60.0, n]]
            r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id=f"L{i}", lane=lane))
        done = lambda: r.poll() and r.kinds("task_progress")[-1].value["done"]  # noqa: E731
        await eventually(lambda: done() == "L1", 12.0)
        r.adapter.send_now(cmd("USV-1", "CANCEL_TASK", task_id="L2"))
        await eventually(lambda: len(r.vehicle.mission) == 1 + 2)  # L1 is done, L2 cancelled
        await eventually(lambda: done() == "L1,L3", 15.0)
        assert (round(r.vehicle.e), round(r.vehicle.n)) == (60, 90)
        assert r.adapter.failures() == {}
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_a_tcp_vehicle_may_start_late_and_restart() -> None:
    port = free_port()
    cfg = VehicleConfig("USV-1", "USV", f"tcp:127.0.0.1:{port}")
    adapter = MavlinkAdapter([cfg], LocalFrame(*ORIGIN), ElapsedClock())
    await adapter.connect()  # nobody is listening yet
    try:
        for _ in range(2):
            vehicle = FakeMavVehicle(f"tcpin:127.0.0.1:{port}", ORIGIN).start()
            try:
                await eventually(lambda: adapter.link_alive("USV-1"), 10.0)
            finally:
                vehicle.stop()
            await eventually(lambda: not adapter.link_alive("USV-1"), 10.0)
        assert all(f.startswith("link lost") for f in adapter.failures()["USV-1"])
        assert len(adapter.failures()["USV-1"]) < 8  # per outage, not per attempt
    finally:
        await adapter.close()


# --- the whole chain: vehicle -> adapter -> core -> events -> API -------------------------
def live_config(port: int, surveyors: bool = True) -> LiveConfig:
    base = load_live_config(LIVE_YAML)
    veh = VehicleConfig("USV-1", "USV", f"udpin:127.0.0.1:{port}")
    return LiveConfig(
        name="test", origin=ORIGIN, vehicles=[veh], station=base.station, range_m=base.range_m,
        area=base.area, lane_spacing_m=150.0, surveyors=["USV-1"] if surveyors else [],
    )  # fmt: skip


async def run_live(rt: LiveRuntime, clock: SimClock, real_s: float) -> None:
    """Let the vehicle's thread talk for `real_s` seconds, with the mission clock at half speed."""
    end = time.monotonic() + real_s
    while time.monotonic() < end:
        clock.advance(0.05)
        await rt.pump()
        await asyncio.sleep(0.1)


def fresh(rt: LiveRuntime) -> str | None:
    f = rt.core.engine.tracks["USV-1"].freshness
    return None if f is None else str(f)


async def test_vehicle_goes_live_then_stale_then_lost_when_it_stops() -> None:
    port, clock = free_port(), SimClock(0.0)
    rt = LiveRuntime(live_config(port, surveyors=False), clock=clock)
    await rt.adapter.connect()
    v = FakeMavVehicle(f"udpout:127.0.0.1:{port}", ORIGIN, (0.0, -120.0), rate_hz=20.0).start()
    try:
        await run_live(rt, clock, 2.5)
        assert fresh(rt) == "LIVE"
        row = next(a for a in rt.snapshot()["assets"] if a["asset_id"] == "USV-1")
        assert row["freshness"] == "LIVE" and row["battery_pct"] == 90.0
        assert row["est"]["n"] == pytest.approx(-120.0, abs=1.0)
        v.stop()  # SITL killed
        await asyncio.sleep(0.3)
        clock.advance(20.0)  # past the 15 s stale limit
        await rt.pump()
        assert fresh(rt) == "STALE"
        clock.advance(100.0)  # past the 60 s limit, still inside the station's radio range
        await rt.pump()
        assert fresh(rt) == "LOST_SUSPECT"
        types = [e.type for e in rt.core.events]
        assert "LOST_SUSPECTED" in types and types.count("FRESHNESS_CHANGED") >= 3
    finally:
        v.stop()
        await rt.aclose()


async def test_approved_plan_reaches_the_vehicle_and_is_acknowledged() -> None:
    port, clock = free_port(), SimClock(0.0)
    rt = LiveRuntime(live_config(port), clock=clock)
    await rt.adapter.connect()
    v = FakeMavVehicle(f"udpout:127.0.0.1:{port}", ORIGIN, (0.0, -120.0), rate_hz=20.0).start()
    try:
        await run_live(rt, clock, 2.0)
        (prop,) = rt.core.gate.proposals.values()
        n_lanes = len([c for c in prop.commands if c.type == "ASSIGN_TASK" and c.target == "USV-1"])
        assert prop.status == "OPEN" and n_lanes >= 2
        await rt.decide(prop.proposal_id, "op", "operator", "APPROVE", rt.core.last_seq)
        await run_live(rt, clock, 3.0)  # delivery happens at the next contact with the vehicle
        assert v.missions_received >= 1
        deliveries = {c.delivery for c in rt.core.gate.commands.values()}
        assert deliveries == {"ACKED"}, deliveries
        assert len(v.mission) == 1 + 2 * n_lanes
    finally:
        v.stop()
        await rt.aclose()


def test_api_serves_a_live_run() -> None:
    port, clock = free_port(), SimClock(0.0)
    app = create_app(
        runtime_factory=lambda: LiveRuntime(live_config(port), clock=clock), autostart=False
    )
    with TestClient(app) as c:
        op = {"Authorization": "Bearer demo-operator"}
        snap = c.get("/api/state", headers=op).json()
        assert snap["mode"] == "live" and snap["scenario"] == "test" and snap["paused"] is False
        assert [a["asset_id"] for a in snap["assets"]] == ["USV-1"]
        assert len(snap["tasks"]) >= 2
        seabed = c.get("/api/seabed", headers=op).json()
        assert {d for row in seabed["depth_m"] for d in row} == {30.0}
        r = c.post("/api/sim/control", json={"speed": 100}, headers=op)
        assert r.status_code == 409


def test_sim_runs_report_their_mode() -> None:
    from maios.runtime import SimRuntime

    scenario = Path(__file__).resolve().parents[1] / "scenarios" / "auv2_failure.yaml"
    app = create_app(runtime_factory=lambda: SimRuntime(scenario), autostart=False)
    with TestClient(app) as c:
        assert (
            c.get("/api/state", headers={"Authorization": "Bearer demo-viewer"}).json()["mode"]
            == "sim"
        )


def test_the_shipped_live_config_loads() -> None:
    cfg = load_live_config(LIVE_YAML)
    assert cfg.vehicles[0].connection.startswith("udpin:") and cfg.surveyors == ["USV-1"]
    assert not cfg.vehicles[0].auto_start  # shipped config never arms a vehicle on its own
