"""Operator orders to one vehicle: HOLD (at once), RESUME (operator approves) and RETURN_HOME
(supervisor approves)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from harness import SCENARIOS, approve_all, open_proposals
from test_m6_mavlink import SUB, Rig, cmd, eventually
from test_review3_fixes import AREA, Link, heard, small_core

from maios.api.app import create_app
from maios.runtime import SimRuntime

VIEW, OP, BOSS = (
    {"Authorization": f"Bearer demo-{r}"} for r in ("viewer", "operator", "supervisor")
)


@pytest.fixture
def client() -> Iterator[TestClient]:
    rt = lambda: SimRuntime(SCENARIOS / "auv2_failure.yaml")  # noqa: E731
    with TestClient(create_app(runtime_factory=rt, autostart=False)) as c:
        yield c


def order(c: TestClient, asset: str, type_: str, who: dict[str, str] = OP):  # type: ignore[no-untyped-def]
    return c.post(f"/api/assets/{asset}/order", json={"type": type_}, headers=who)


def row(c: TestClient, asset: str) -> dict:  # type: ignore[type-arg]
    return next(
        a for a in c.get("/api/state", headers=VIEW).json()["assets"] if a["asset_id"] == asset
    )


def advance(c: TestClient, seconds: float) -> None:
    c.portal.call(c.app.state.rt.advance, seconds)  # type: ignore


def start_mission(c: TestClient) -> None:
    pid = c.get("/api/state", headers=OP).json()["proposals"][0]["proposal_id"]
    c.post(f"/api/proposals/{pid}/decision", json={"decision": "APPROVE"}, headers=OP)
    advance(c, 120)


def decide(c: TestClient, pid: str, who: dict[str, str]) -> None:
    r = c.post(f"/api/proposals/{pid}/decision", json={"decision": "APPROVE"}, headers=who)
    assert r.status_code == 200


# --- API and rules ------------------------------------------------------------------------
def test_hold_stops_a_vehicle_without_waiting_for_approval(client: TestClient) -> None:
    start_mission(client)
    assert row(client, "AUV-1")["order"] is None
    r = order(client, "AUV-1", "HOLD")
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    assert row(client, "AUV-1")["order"]["delivery"] == "QUEUED"
    advance(client, 60)
    a = row(client, "AUV-1")
    assert a["order"] == {"type": "HOLD", "delivery": "ACKED", "detail": ""}
    assert a["state"] == "HOLD" and row(client, "AUV-3")["state"] == "ACTIVE"
    v = client.app.state.rt.adapter.world.vehicles["AUV-1"]  # type: ignore[attr-defined]
    before = (v.e, v.n)
    advance(client, 60)
    assert (v.e, v.n) == before


def test_return_home_needs_the_supervisor(client: TestClient) -> None:
    start_mission(client)
    r = order(client, "AUV-1", "RETURN_HOME").json()
    assert r["status"] == "OPEN" and row(client, "AUV-1")["order"] is None
    again = order(client, "AUV-1", "RETURN_HOME").json()
    assert again["proposal_id"] == r["proposal_id"]  # one request, not one per click
    url = f"/api/proposals/{r['proposal_id']}/decision"
    assert client.post(url, json={"decision": "APPROVE"}, headers=OP).status_code == 409
    advance(client, 60)
    assert row(client, "AUV-1")["state"] != "HOME"
    assert client.post(url, json={"decision": "APPROVE"}, headers=BOSS).status_code == 200
    advance(client, 30)
    assert row(client, "AUV-1")["state"] == "HOME"


def test_only_operators_and_only_these_two_orders(client: TestClient) -> None:
    assert order(client, "AUV-1", "HOLD", VIEW).status_code == 403
    assert order(client, "AUV-1", "ASSIGN_TASK").status_code == 422
    assert order(client, "NOPE", "HOLD").status_code == 404
    assert order(client, "BUOY-1", "HOLD").status_code == 409  # it is moored


def test_the_log_says_who_ordered_it(client: TestClient) -> None:
    order(client, "AUV-1", "HOLD")
    evs = client.get("/api/events?limit=5000", headers=OP).json()
    made = [e for e in evs if e["type"] == "PROPOSAL_CREATED"][-1]
    me = client.get("/api/me", headers=OP).json()["user"]
    assert made["actor"] == me and made["payload"]["commands"][0]["type"] == "HOLD"


# --- the queue ------------------------------------------------------------------------------
def test_a_stop_goes_out_before_everything_that_was_waiting() -> None:
    link = Link("UNREACHABLE")
    core = small_core(link, ("A", "AUV"))
    core.plan_survey("M1", AREA, 50.0, ["A"])
    approve_all(core, 0.0)
    core.order("A", "HOLD", "op1")
    link.status = "SENT"
    heard(core, 1.0, "A")
    assert link.sent[0].type == "HOLD" and len(link.sent) > 1


def test_the_newest_stop_order_replaces_an_undelivered_one() -> None:
    """Otherwise a retried HOLD could arrive after RETURN_HOME and undo it."""
    link = Link("UNREACHABLE")
    core = small_core(link, ("A", "AUV"))
    core.order("A", "HOLD", "op1")
    p = core.order("A", "RETURN_HOME", "op1", 5.0)
    core.decide(p.proposal_id, "boss", "supervisor", "APPROVE")
    link.status = "SENT"
    heard(core, 1.0, "A")
    assert [c.type for c in link.sent] == ["RETURN_HOME"]


def test_a_late_approval_still_gives_the_command_its_full_time() -> None:
    link = Link()
    core = small_core(link, ("A", "AUV"))
    heard(core, 1.0, "A")
    core.plan_survey("M1", AREA, 100.0, ["A"])
    heard(core, 1000.0, "A")  # the proposal is good for 1800 s, a command for 600 s
    (p,) = open_proposals(core)
    core.decide(p.proposal_id, "op1", "operator", "APPROVE")
    heard(core, 1001.0, "A")
    assert [c.type for c in link.sent] == ["ASSIGN_TASK"]
    assert link.sent[0].expires_t == pytest.approx(1600.0)


def test_resume_waits_for_an_approval_and_finishes_the_lane(client: TestClient) -> None:
    start_mission(client)
    assert order(client, "AUV-1", "RESUME").status_code == 409  # it is not stopped
    order(client, "AUV-1", "HOLD")
    advance(client, 60)
    assert row(client, "AUV-1")["stopped"]
    v = client.app.state.rt.adapter.world.vehicles["AUV-1"]  # type: ignore[attr-defined]
    at = v.wp_index
    r = order(client, "AUV-1", "RESUME").json()
    advance(client, 60)
    assert r["status"] == "OPEN" and v.mode == "HOLD"
    decide(client, r["proposal_id"], OP)
    for _ in range(12):  # the acoustic link confirms at the next contact
        advance(client, 5)
        a = row(client, "AUV-1")
        if a["order"]["delivery"] == "ACKED":
            break
    assert a["order"]["type"] == "RESUME" and a["order"]["delivery"] == "ACKED"
    assert v.mode in ("ACTIVE", "TRANSIT") and v.wp_index == at and not a["stopped"]


def test_resume_after_a_return_flies_the_lane_from_its_start(client: TestClient) -> None:
    start_mission(client)
    v = client.app.state.rt.adapter.world.vehicles["AUV-1"]  # type: ignore[attr-defined]
    while v.wp_index == 0:
        advance(client, 10)
    lane = v.queue[0].task_id
    decide(client, order(client, "AUV-1", "RETURN_HOME").json()["proposal_id"], BOSS)
    while v.mode != "IDLE":
        advance(client, 30)
    advance(client, 10)
    a = row(client, "AUV-1")
    assert a["state"] == "RETURNED" and a["stopped"]
    decide(client, order(client, "AUV-1", "RESUME").json()["proposal_id"], OP)
    advance(client, 10)
    assert v.mode == "TRANSIT" and v.wp_index == 0 and v.queue[0].task_id == lane


def test_a_new_stop_voids_a_resume_that_still_waits(client: TestClient) -> None:
    start_mission(client)
    order(client, "AUV-1", "HOLD")
    advance(client, 60)
    pid = order(client, "AUV-1", "RESUME").json()["proposal_id"]
    order(client, "AUV-1", "HOLD")
    url = f"/api/proposals/{pid}/decision"
    assert client.post(url, json={"decision": "APPROVE"}, headers=OP).status_code == 409


def test_a_refused_resume_leaves_the_vehicle_stopped_and_can_be_asked_again() -> None:
    core = small_core(Link(), ("A", "AUV"))
    core.order("A", "HOLD", "op1")
    heard(core, 1.0, "A")
    p = core.order("A", "RESUME", "op1")
    core.decide(p.proposal_id, "op1", "operator", "APPROVE")
    heard(core, 2.0, "A")
    core.gate.on_refused(p.commands[0].command_id, "FAILED", "disarmed")
    assert core.is_stopped("A")
    assert core.order("A", "RESUME", "op1").status == "OPEN"


def test_the_return_depth_is_chosen_shown_and_checked(client: TestClient) -> None:
    start_mission(client)

    def ask(depth: float) -> Any:
        body = {"type": "RETURN_HOME", "depth_m": depth}
        return client.post("/api/assets/AUV-1/order", json=body, headers=OP)

    deep = ask(500)
    assert deep.status_code == 409 and "가장 얕은 곳" in deep.json()["detail"]
    assert ask(-1).status_code == 422
    first = ask(5).json()["proposal_id"]
    second = ask(7).json()["proposal_id"]
    props = {p["proposal_id"]: p for p in client.get("/api/state", headers=OP).json()["proposals"]}
    assert props[first]["status"] == "EXPIRED"  # only one of the two can be approved
    assert "수심 7 m" in props[second]["reason"]
    decide(client, second, BOSS)
    advance(client, 60)
    v = client.app.state.rt.adapter.world.vehicles["AUV-1"]  # type: ignore[attr-defined]
    assert v.mode == "HOME" and v.u == -7.0


def test_without_a_configured_depth_the_operator_must_give_one() -> None:
    core = small_core(Link(), ("A", "AUV"), ("U", "USV"))
    with pytest.raises(ValueError, match="귀환 수심"):
        core.order("A", "RETURN_HOME", "op1")
    assert core.order("A", "RETURN_HOME", "op1", 6.0).commands[0].params == {"depth_m": 6.0}
    assert core.order("U", "RETURN_HOME", "op1").commands[0].params == {}


@pytest.mark.parametrize("type_", ["RESUME", "RETURN_HOME"])
def test_starting_the_motors_is_written_in_the_request_and_needs_the_supervisor(
    type_: Any,
) -> None:
    core = small_core(Link(), ("U", "USV"))
    heard(core, 1.0, "U", state="IDLE", armed=0.0)
    p = core.order("U", type_, "op1")
    assert p.risk_level == "L3" and "시동을 걸고" in p.reason
    assert p.commands[0].params["arm"] is True
    with pytest.raises(PermissionError):
        core.decide(p.proposal_id, "op1", "operator", "APPROVE")


def test_a_request_made_before_the_motors_stopped_is_asked_again_with_the_start() -> None:
    core = small_core(Link(), ("A", "AUV"))
    heard(core, 1.0, "A", state="ACTIVE", armed=1.0)
    old = core.order("A", "RETURN_HOME", "op1", 6.0)
    assert core.order("A", "RETURN_HOME", "op1").proposal_id == old.proposal_id
    heard(core, 2.0, "A", state="IDLE", armed=0.0)
    new = core.order("A", "RETURN_HOME", "op1")
    assert new.commands[0].params == {"depth_m": 6.0, "arm": True}
    assert core.gate.proposals[old.proposal_id].status == "EXPIRED"


# --- MAVLink ---------------------------------------------------------------------------------
async def test_a_stop_that_arrives_during_an_upload_prevents_the_start() -> None:
    r = Rig(auto_start=True, speed=2.0)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        modes: list[str] = []
        real = r.adapter.links["USV-1"]._set_mode
        r.adapter.links["USV-1"]._set_mode = (  # type: ignore[method-assign]
            lambda name: (modes.append(name), real(name))[1]
        )
        for i in range(8):
            lane = [[0.0, 10.0 * i], [120.0, 10.0 * i]]
            r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id=f"L{i}", lane=lane))
        await asyncio.sleep(0.15)  # in the middle of the upload
        assert r.vehicle.missions_received == 0
        hold = cmd("USV-1", "HOLD")
        r.adapter.send_now(hold)
        await eventually(lambda: len(r.kinds("ack")) == 9)
        assert "AUTO" not in modes and not r.vehicle.armed and r.vehicle.mode == "HOLD"
    finally:
        r.vehicle.stop()
        await r.adapter.close()


@contextlib.asynccontextmanager
async def running(r: Rig) -> AsyncIterator[Rig]:
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        yield r
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def give(r: Rig, type_: str, **params: Any) -> dict[str, Any]:
    c = cmd("USV-1", type_, **params)
    r.adapter.send_now(c)
    acks = lambda: [a.value for a in r.kinds("ack") if a.value["command_id"] == str(c.command_id)]  # noqa: E731
    await eventually(lambda: bool(acks()))
    return acks()[0]


def state(r: Rig) -> str:
    return str(r.kinds("task_progress")[-1].value["state"])


LANE = [[0.0, -100.0], [0.0, 0.0]]


@contextlib.asynccontextmanager
async def diving_sub(**flags: Any) -> AsyncIterator[Rig]:
    """A sub on its lane, 10 m deep and some way off its home."""
    r = Rig(auto_start=True, speed=20.0, **SUB, **flags)
    r.adapter.vehicles["USV-1"] = dataclasses.replace(r.cfg, alt_m=-10.0)
    async with running(r):
        await give(r, "ASSIGN_TASK", task_id="L1", lane=[[30.0, -120.0], [900.0, -120.0]])
        await eventually(lambda: r.adapter.links["USV-1"].tel.rel_alt_m < -9 and r.vehicle.e > 40)
        yield r


async def test_a_sub_goes_to_the_ordered_depth_first_then_home_and_needs_no_link() -> None:
    async with diving_sub() as r:
        r.vehicle.track.clear()
        assert "result" not in await give(r, "RETURN_HOME", depth_m=4)
        assert state(r) == "HOME" and r.vehicle.missions_received == 2  # both legs are on board
        x = r.vehicle.e
        await r.adapter.close()  # nobody talks to it any more
        await eventually(lambda: abs(r.vehicle.e) < 0.5)
        assert r.vehicle.u == pytest.approx(-4.0, abs=0.1) and r.vehicle.armed
        assert x > 30
        rising = [e for e, _, u in r.vehicle.track if -9.5 < u < -4.6]
        assert len(rising) >= 3 and max(rising) - min(rising) < 3.0  # straight up, not slanted


async def test_the_arrival_shows_and_a_resume_loads_the_lanes_again() -> None:
    async with diving_sub() as r:
        await give(r, "RETURN_HOME", depth_m=4)
        await eventually(lambda: state(r) == "RETURNED")
        assert not any(o.value["done"] for o in r.kinds("task_progress"))
        await give(r, "ASSIGN_TASK", task_id="L2", lane=LANE)  # kept until it resumes
        assert state(r) == "RETURNED" and len(r.vehicle.mission) == 3
        assert "result" not in await give(r, "RESUME")
        assert len(r.vehicle.mission) == 1 + 4 and r.vehicle.mode == "AUTO"
        assert r.vehicle._target_seq == 1 and state(r) == "ACTIVE"


async def test_a_stop_on_the_way_home_ends_the_return() -> None:
    async with diving_sub() as r:
        r.vehicle.speed_mps = 2.0
        await give(r, "RETURN_HOME", depth_m=4)
        await give(r, "HOLD")
        at = (r.vehicle.e, r.vehicle.u)
        await asyncio.sleep(0.5)
        assert r.vehicle.mode == "POSHOLD" and state(r) == "HOLD"
        assert (r.vehicle.e, r.vehicle.u) == at


async def test_a_sub_that_refuses_the_way_home_holds_and_says_so() -> None:
    async with diving_sub() as r:
        r.vehicle.reject_missions = True
        v = await give(r, "RETURN_HOME", depth_m=4)
        assert v["result"] == "FAILED" and "it holds" in v["reason"]
        assert r.vehicle.mode == "POSHOLD"
        r.vehicle.reject_missions = False
        assert "result" not in await give(r, "RESUME")


async def test_no_sub_is_sent_home_without_a_depth() -> None:
    async with diving_sub() as r:
        assert "no depth" in (await give(r, "RETURN_HOME"))["reason"]
        assert r.vehicle.mode == "AUTO"


async def test_an_approved_start_of_the_motors() -> None:
    async with running(Rig()) as r:
        await give(r, "ASSIGN_TASK", task_id="L1", lane=LANE)
        v = await give(r, "RETURN_HOME")
        assert "disarmed" in v["reason"] and not r.vehicle.armed
        r.vehicle.reject_arm = True
        assert "fake check failed" in (await give(r, "RESUME", arm=True))["reason"]
        r.vehicle.reject_arm = False
        assert "result" not in await give(r, "RESUME", arm=True)
        assert r.vehicle.armed and r.vehicle.mode == "AUTO"


@pytest.mark.parametrize("is_sub", [False, True])
async def test_a_vehicle_armed_again_at_sea_still_comes_back_to_its_launch_site(
    is_sub: bool,
) -> None:
    r = Rig(auto_start=True, speed=20.0, **(SUB if is_sub else {}))
    launch = (0.0, -120.0)
    async with running(r):
        tel = r.adapter.links["USV-1"].tel
        await give(r, "ASSIGN_TASK", task_id="L1", lane=[[30.0, -120.0], [900.0, -120.0]])
        for order in ("RESUME", "RETURN_HOME"):
            await eventually(lambda: r.vehicle.e > 40 and tel.launch is not None)
            r.vehicle.armed = False
            await eventually(lambda: not tel.armed)
            assert state(r) == "IDLE"
            assert "result" not in await give(r, order, arm=True, depth_m=4)
            assert r.vehicle.home == pytest.approx(launch, abs=0.1)
        await eventually(lambda: state(r) == "RETURNED")
        assert abs(r.vehicle.e) < 5.5


async def test_no_vehicle_is_armed_for_a_return_to_an_unknown_place() -> None:
    async with running(Rig()) as r:  # never seen armed: its home is where it floats now
        v = await give(r, "RETURN_HOME", arm=True)
        assert "not known where" in v["reason"] and not r.vehicle.armed


async def test_a_launch_by_the_crew_replaces_the_old_launch_site() -> None:
    async with running(Rig()) as r:
        tel = r.adapter.links["USV-1"].tel
        for place in ((0.0, -120.0), (500.0, 30.0)):
            r.vehicle.e, r.vehicle.n = place
            await asyncio.sleep(0.2)
            r.vehicle.armed = True
            await eventually(lambda: tel.armed and tel.launch is not None)
            assert r.adapter.links["USV-1"].frame.to_enu(*tel.launch[:2]) == pytest.approx(
                place, abs=0.1
            )
            r.vehicle.armed = False
            await eventually(lambda: not tel.armed)


@pytest.mark.parametrize("keep_going", [False, True])
async def test_a_sub_that_would_drift_off_without_a_link(keep_going: bool) -> None:
    r = Rig(**SUB)
    r.adapter.vehicles["USV-1"] = dataclasses.replace(r.cfg, keep_going_without_link=keep_going)
    async with running(r):
        if keep_going:
            await eventually(lambda: r.vehicle.fs_gcs == 1)
            await asyncio.sleep(1.2)
            assert r.adapter.drain_problems() == []
        else:
            told: list[tuple[str, str]] = []
            await eventually(lambda: bool(told.extend(r.adapter.drain_problems()) or told))
            await asyncio.sleep(1.2)
            told += r.adapter.drain_problems()
            assert len(told) == 1 and "FS_GCS_ENABLE=2" in told[0][1]
            assert r.vehicle.fs_gcs == 2  # its settings are not changed unasked


async def test_resume_goes_on_after_a_stop_but_restarts_the_lane_after_a_return() -> None:
    async with running(Rig(auto_start=True, speed=10.0)) as r:
        await give(r, "ASSIGN_TASK", task_id="L1", lane=[[0.0, -110.0], [0.0, 300.0]])
        await eventually(lambda: r.adapter.links["USV-1"].tel.current_seq == 2)
        await give(r, "HOLD")
        assert "result" not in await give(r, "RESUME")
        assert r.vehicle.mode == "AUTO" and r.vehicle._target_seq == 2
        await give(r, "RETURN_HOME")
        await eventually(lambda: state(r) == "RETURNED")
        seqs: list[int] = []
        real = r.vehicle._on_mission_set_current
        r.vehicle._on_mission_set_current = (  # type: ignore[method-assign]
            lambda m: (seqs.append(int(m.seq)), real(m))[1]
        )
        assert "result" not in await give(r, "RESUME")
        assert seqs[0] == 1 and r.vehicle.mode == "AUTO"
        assert not r.adapter.links["USV-1"]._stop_ordered  # plan changes start again


async def test_resume_never_arms_a_vehicle_unless_configured() -> None:
    async with running(Rig()) as r:
        assert "no unfinished lane" in (await give(r, "RESUME"))["reason"]
        await give(r, "ASSIGN_TASK", task_id="L1", lane=LANE)
        v = await give(r, "RESUME")
        assert v["result"] == "FAILED" and "disarmed" in v["reason"]
        assert not r.vehicle.armed and r.vehicle.mode == "HOLD"


async def test_a_stop_given_right_after_a_resume_wins() -> None:
    async with running(Rig(auto_start=True, speed=2.0)) as r:
        await give(r, "ASSIGN_TASK", task_id="L1", lane=LANE)
        await give(r, "HOLD")
        r.adapter.send_now(cmd("USV-1", "RESUME"))
        await give(r, "HOLD")
        await asyncio.sleep(0.5)
        assert r.vehicle.mode == "HOLD" and r.adapter.links["USV-1"]._stop_ordered
