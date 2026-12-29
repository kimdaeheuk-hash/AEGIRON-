"""Operator orders to one vehicle: HOLD (at once) and RETURN_HOME (supervisor approves)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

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
    p = core.order("A", "RETURN_HOME", "op1")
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


async def test_a_sub_without_rtl_says_so() -> None:
    r = Rig(**SUB)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1"))
        r.adapter.send_now(cmd("USV-1", "RETURN_HOME"))
        await eventually(lambda: bool(r.kinds("ack")))
        v = r.kinds("ack")[0].value
        assert v["result"] == "FAILED" and "RTL" in str(v["reason"])
    finally:
        r.vehicle.stop()
        await r.adapter.close()
