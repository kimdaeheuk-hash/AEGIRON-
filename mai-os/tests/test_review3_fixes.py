"""Regression tests for the third bug hunt (after M6)."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from harness import SCENARIOS, approve_all, core_for, make_adapter, open_proposals, run_core
from pymavlink import mavutil
from test_m6_mavlink import LIVE_YAML, ORIGIN, Rig, cmd, eventually, live_config, rig  # noqa: F401

from adapters.mavlink import LocalFrame, VehicleConfig
from adapters.mavlink.telemetry import Telemetry
from maios.api.app import create_app
from maios.api.auth import load_users
from maios.audit.store import MemoryEventStore
from maios.clock import ElapsedClock
from maios.core import Core
from maios.integration import DeliveryResult
from maios.live import LiveConfig, LiveRuntime, load_live_config
from maios.runtime import SimRuntime
from maios.schema.models import Asset, Command, Event, Freshness, Observation
from maios.state.params import Coverage

SCENARIO = SCENARIOS / "auv2_failure.yaml"
OP = {"Authorization": "Bearer demo-operator"}
mav = mavutil.mavlink


def obs(asset: str, kind: str, value: dict[str, Any], t: float, rx: float | None = None) -> Any:
    return Observation(
        obs_id=uuid.uuid4(),
        asset_id=asset,
        kind=kind,  # type: ignore[arg-type]
        value=value,
        t_observed=t,
        t_received=t if rx is None else rx,
        source="test",
    )


class Link:
    """A command link that always answers the same."""

    def __init__(self, status: str = "SENT") -> None:
        self.status = status
        self.sent: list[Command] = []

    def send_now(self, c: Command) -> DeliveryResult:
        if self.status == "SENT":
            self.sent.append(c)
        return DeliveryResult(command_id=str(c.command_id), status=self.status, t=0.0)  # type: ignore[arg-type]


def small_core(link: Link, *kinds: tuple[str, str]) -> Core:
    core = Core(coverage=Coverage(), link=link)
    for aid, kind in kinds:
        core.register(Asset(asset_id=aid, kind=kind, adapter_id="t"))  # type: ignore[arg-type]
    return core


def heard(core: Core, t: float, *assets: str, **progress: Any) -> None:
    for a in assets:
        core.ingest(obs(a, "position", {"e": 0.0, "n": 0.0, "u": 0.0}, t))
        core.ingest(obs(a, "speed", {"mps": 0.0}, t))
        if progress:
            core.ingest(obs(a, "task_progress", progress, t))
    core.tick(t)


AREA = {"e_min": 0.0, "e_max": 100.0, "n_min": 0.0, "n_max": 100.0}


# --- the run must not stop, and its log must not lose anything --------------------------
def test_mission_clock_ignores_a_change_of_the_system_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ElapsedClock()
    a = clock.now()
    monkeypatch.setattr(time, "time", lambda: 0.0)  # e.g. an NTP correction backwards
    assert 0.0 <= a <= clock.now() < 5.0


class FlakyStore(MemoryEventStore):
    fail = False

    async def append(self, type: str, actor: str, payload: dict[str, Any], t: float) -> Event:
        if self.fail:
            raise OSError("database is gone")
        return await super().append(type, actor, payload, t)


async def test_store_outage_stops_neither_the_run_nor_loses_events() -> None:
    store = FlakyStore()
    rt = LiveRuntime(live_config(1), store=store, clock=ElapsedClock(), tick_s=0.02)
    rt.adapter.links["x"] = None  # type: ignore[assignment]  # no sockets in this test
    n = [0]

    def drain() -> list[Observation]:
        n[0] += 1
        return [obs("USV-1", "position", {"e": float(n[0]), "n": 0.0, "u": 0.0}, rt.clock.now())]

    rt.adapter.drain = drain  # type: ignore[method-assign]
    rt.adapter.links.clear()
    rt.adapter.vehicles.clear()
    rt.start()
    try:
        await eventually(lambda: n[0] > 5)
        store.fail = True
        await asyncio.sleep(0.2)
        store.fail = False
        before = n[0]
        await eventually(lambda: n[0] > before + 5)  # still running
        async with rt.lock:
            await rt._flush()
            stored = await store.read()
        assert [(e.seq, e.type) for e in stored] == [(e.seq, e.type) for e in rt.core.events]
    finally:
        await rt.aclose()


async def test_speed_zero_during_a_step_does_not_kill_the_simulation() -> None:
    rt = SimRuntime(SCENARIO, speed=100.0)
    real = rt.advance

    async def advance(seconds: float) -> None:
        await real(seconds)
        rt.speed = 0.0  # what POST /api/sim/control {"speed": 0} does at a bad moment

    rt.advance = advance  # type: ignore[method-assign]
    rt.start()
    try:
        await eventually(lambda: rt.speed == 0.0)
        await asyncio.sleep(0.2)
        assert rt._task is not None and not rt._task.done()
        t = rt.core.t
        rt.speed = 100.0
        await eventually(lambda: rt.core.t > t)
    finally:
        await rt.stop()


def test_a_not_a_number_reading_is_rejected_not_fatal() -> None:
    core = small_core(Link(), ("A", "AUV"))
    core.ingest(obs("A", "position", {"e": 1.0, "n": 1.0, "u": 0.0}, 1.0))
    core.ingest(obs("A", "speed", {"mps": float("nan")}, 1.0))
    core.tick(1.0)
    assert [e.payload["kind"] for e in core.events if e.type == "INPUT_REJECTED"] == ["speed"]
    assert core.engine.tracks["A"].dr.speed_mps == 0.0
    for e in core.events:
        asyncio.run(MemoryEventStore().append(e.type, e.actor, e.payload, e.t))


# --- API ------------------------------------------------------------------------------
@pytest.fixture
def client() -> Iterator[TestClient]:
    app = create_app(runtime_factory=lambda: SimRuntime(SCENARIO), autostart=False)
    with TestClient(app) as c:
        yield c


def test_the_state_is_read_on_the_thread_that_changes_it(client: TestClient) -> None:
    rt = client.app.state.rt  # type: ignore[attr-defined]
    loop_thread = client.portal.call(threading.get_ident)  # type: ignore[union-attr]
    seen: list[int] = []
    real = rt.snapshot
    rt.snapshot = lambda truth=False: (seen.append(threading.get_ident()), real(truth))[1]
    assert client.get("/api/state", headers=OP).status_code == 200
    assert seen == [loop_thread]


def test_pausing_is_pushed_to_every_console(client: TestClient) -> None:
    with client.websocket_connect("/ws?token=demo-viewer") as ws:
        assert ws.receive_json()["paused"] is False
        got: list[Any] = []
        th = threading.Thread(target=lambda: got.append(ws.receive_json()), daemon=True)
        th.start()
        client.post("/api/sim/control", json={"paused": True}, headers=OP)
        th.join(timeout=3.0)
        alive = th.is_alive()
        if alive:  # let the reader finish so the test can end
            client.portal.call(client.app.state.rt.advance, 1.0)  # type: ignore
            th.join(timeout=3.0)
        assert not alive and got[0]["paused"] is True


def test_closing_a_console_never_leaks_a_cancellation(client: TestClient) -> None:
    for _ in range(100):  # it was a race: about one close in four
        with client.websocket_connect("/ws?token=demo-viewer") as ws:
            ws.receive_json()


async def test_a_closed_console_is_forgotten_even_while_paused() -> None:
    """Raw ASGI: the client goes away while nothing changes."""
    app = create_app(runtime_factory=lambda: SimRuntime(SCENARIO), autostart=False)
    async with app.router.lifespan_context(app):
        rt = app.state.rt
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        sent: list[dict[str, Any]] = []

        async def send(m: Any) -> None:
            sent.append(m)

        scope = {
            "type": "websocket", "path": "/ws", "raw_path": b"/ws", "root_path": "",
            "query_string": b"token=demo-viewer", "headers": [], "subprotocols": [],
            "client": ("t", 1), "server": ("t", 1), "scheme": "ws",
        }  # fmt: skip
        await inbox.put({"type": "websocket.connect"})
        task = asyncio.create_task(app(scope, inbox.get, send))
        await eventually(lambda: len(rt.listeners) == 1 and len(sent) >= 2)
        await inbox.put({"type": "websocket.disconnect", "code": 1001})
        try:
            await eventually(lambda: not rt.listeners, 2.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def test_an_account_without_a_token_is_refused() -> None:
    with pytest.raises(ValueError, match="token"):
        load_users("guest:viewer:")
    with pytest.raises(ValueError, match="token"):
        load_users("a:viewer:same,b:supervisor:same")


# --- lanes must not disappear -----------------------------------------------------------
def test_a_lane_whose_assignment_never_arrived_is_not_forgotten() -> None:
    link = Link("UNREACHABLE")
    core = small_core(link, ("A", "AUV"))
    heard(core, 1.0, "A")
    core.plan_survey("M1", AREA, 100.0, ["A"])
    approve_all(core, 1.0)
    t = 1.0
    while t < 700.0:  # heard all the time, but the command never gets through and expires
        t += 5.0
        heard(core, t, "A")
    assert [c.delivery for c in core.gate.commands.values()] == ["EXPIRED"]
    assert core.tasks["M1-L01"].status == "ORPHANED"
    link.status = "SENT"
    (p,) = open_proposals(core)  # offered again, to the only vehicle there is
    core.decide(p.proposal_id, "op1", "operator", "APPROVE")
    heard(core, t + 5.0, "A")
    assert [c.type for c in link.sent] == ["ASSIGN_TASK"]  # and no cancel of its own lane
    assert core.tasks["M1-L01"].status == "ASSIGNED"


def test_approving_a_takeover_cannot_undo_a_finished_lane() -> None:
    link = Link("UNREACHABLE")
    core = small_core(link, ("A", "AUV"))
    heard(core, 1.0, "A")
    core.plan_survey("M1", AREA, 50.0, ["A"])
    approve_all(core, 1.0)
    t = 1.0
    while t < 700.0:
        t += 5.0
        heard(core, t, "A")
    (first,) = open_proposals(core)
    heard(core, t + 1, "A", state="IDLE", task_id="", done="M1-L01")  # it had the lane after all
    assert core.gate.proposals[first.proposal_id].status == "EXPIRED"
    (p,) = open_proposals(core)
    core.decide(p.proposal_id, "op1", "operator", "APPROVE")
    assert core.tasks["M1-L01"].status == "DONE"
    assert "M1-L01" not in {c.params["task_id"] for c in p.commands}


def test_a_command_no_vehicle_can_do_fails_at_once() -> None:
    link = Link()
    link.send_now = lambda c: DeliveryResult(  # type: ignore[method-assign]
        command_id=str(c.command_id), status="FAILED", t=0.0, detail="unsupported", permanent=True
    )
    core = small_core(link, ("A", "AUV"))
    core.command("A", "HOLD", {}, "L1")
    heard(core, 1.0, "A")
    assert [(c.delivery, c.detail) for c in core.gate.commands.values()] == [
        ("FAILED", "unsupported")
    ]


def test_a_rejected_plan_can_be_offered_again(client: TestClient) -> None:
    state = client.get("/api/state", headers=OP).json()
    pid = state["proposals"][0]["proposal_id"]
    assert client.post("/api/plan/propose", headers=OP).json()["proposal_id"] is None  # still open
    client.post(f"/api/proposals/{pid}/decision", json={"decision": "REJECT"}, headers=OP)
    again = client.post("/api/plan/propose", headers=OP).json()["proposal_id"]
    assert again and again != pid
    r = client.post(f"/api/proposals/{again}/decision", json={"decision": "APPROVE"}, headers=OP)
    assert r.status_code == 200
    tasks = client.get("/api/state", headers=OP).json()["tasks"]
    assert {t["status"] for t in tasks} == {"ASSIGNED"}


def test_a_lane_is_active_only_when_the_vehicle_is_moving_on_it() -> None:
    core = small_core(Link(), ("A", "AUV"))
    core.plan_survey("M1", AREA, 100.0, ["A"])
    approve_all(core, 0.0)
    heard(core, 1.0, "A", state="IDLE", task_id="M1-L01")  # uploaded, but it never started
    assert core.tasks["M1-L01"].status == "ASSIGNED"
    heard(core, 2.0, "A", state="ACTIVE", task_id="M1-L01")
    assert core.tasks["M1-L01"].status == "ACTIVE"


def test_a_usv_surveyor_can_take_over_from_a_lost_usv_surveyor() -> None:
    core = small_core(Link(), ("U1", "USV"), ("U2", "USV"), ("PATROL", "USV"))
    heard(core, 1.0, "U1", "U2", "PATROL")
    core.plan_survey("M1", AREA, 50.0, ["U1", "U2"])
    approve_all(core, 1.0)
    for t in range(5, 100, 5):
        heard(core, float(t), "U2", "PATROL")
    assert core.engine.tracks["U1"].freshness == Freshness.LOST_SUSPECT
    (p,) = open_proposals(core)
    assert {c.target for c in p.commands if c.type == "ASSIGN_TASK"} == {"U2"}


def test_a_late_old_report_does_not_replace_the_newest_reading() -> None:
    core = small_core(Link(), ("A", "AUV"))
    core.ingest(obs("A", "battery", {"pct": 50.0}, 10.0, 10.5))
    core.ingest(obs("A", "battery", {"pct": 60.0}, 9.0, 11.0))
    core.tick(12.0)
    assert core.engine.tracks["A"].last_values["battery"] == {"pct": 50.0}


def test_a_vehicle_driven_by_hand_is_not_assumed_to_stand_still() -> None:
    core = small_core(Link(), ("U", "USV"))
    core.ingest(obs("U", "position", {"e": 0.0, "n": 0.0, "u": 0.0}, 1.0))
    core.ingest(obs("U", "speed", {"mps": 3.0}, 1.0))
    core.ingest(obs("U", "heading", {"deg": 90.0}, 1.0))
    core.ingest(obs("U", "task_progress", {"state": "IDLE", "task_id": ""}, 1.0))  # MANUAL mode
    core.tick(1.0)
    est = core.engine.estimate("U", 21.0)
    assert est is not None and est.position_enu_m[0] == pytest.approx(60.0)


def test_the_whole_demo_still_finishes() -> None:
    ad = make_adapter()
    core = core_for(ad)
    sc = ad.scenario
    core.plan_survey("M1", sc.area, sc.lane_spacing_m, sc.surveyors)
    run_core(core, ad, 6000, approve_all)
    assert {t.status for t in core.tasks.values()} == {"DONE"}


# --- MAVLink --------------------------------------------------------------------------
async def test_a_companion_computer_heartbeat_does_not_look_like_a_disarm() -> None:
    r = Rig(auto_start=True, speed=5.0)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        lane = [[0.0, 0.0], [120.0, 0.0]]
        r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=lane))
        tel = r.adapter.links["USV-1"].tel
        await eventually(lambda: tel.armed and tel.mode == "AUTO")
        flips: list[str] = []
        m = r.vehicle.conn.mav
        for _ in range(20):
            m.srcComponent = mav.MAV_COMP_ID_ONBOARD_COMPUTER
            m.heartbeat_send(mav.MAV_TYPE_ONBOARD_CONTROLLER, mav.MAV_AUTOPILOT_INVALID, 0, 0, 4)
            m.srcComponent = 1
            await asyncio.sleep(0.03)
            flips += [] if tel.armed and tel.mode == "AUTO" else [tel.mode]
        assert flips == []
    finally:
        r.vehicle.stop()
        await r.adapter.close()


@pytest.mark.parametrize("order", ["HOLD", "RETURN_HOME"])
async def test_an_operators_stop_stands_when_the_plan_changes(order: str) -> None:
    r = Rig(auto_start=True, speed=2.0)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        lane = [[0.0, 0.0], [120.0, 0.0]]
        for tid in ("L1", "L2"):
            r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id=tid, lane=lane))
        await eventually(lambda: r.vehicle.armed and r.vehicle.mode == "AUTO")
        r.adapter.send_now(cmd("USV-1", order))
        await eventually(lambda: len(r.kinds("ack")) == 3)
        stopped = r.vehicle.mode
        r.adapter.send_now(cmd("USV-1", "CANCEL_TASK", task_id="L1"))
        await eventually(lambda: len(r.kinds("ack")) == 4)
        r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id="L3", lane=lane))
        await eventually(lambda: len(r.kinds("ack")) == 5)
        await asyncio.sleep(0.5)
        assert r.vehicle.mode == stopped and stopped != "AUTO"
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_cancelling_a_lane_never_starts_a_vehicle() -> None:
    r = Rig(auto_start=True, reject_arm=True)
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        lane = [[0.0, 0.0], [120.0, 0.0]]
        for tid in ("L1", "L2"):
            r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id=tid, lane=lane))
        await eventually(lambda: len(r.kinds("ack")) == 2)
        await eventually(lambda: "refused to arm" in str(r.adapter.failures()))
        r.vehicle.reject_arm = False
        r.adapter.send_now(cmd("USV-1", "CANCEL_TASK", task_id="L1"))
        await eventually(lambda: len(r.kinds("ack")) == 3)
        await asyncio.sleep(0.5)
        assert not r.vehicle.armed
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_a_command_survives_a_connection_that_breaks_while_it_is_sent() -> None:
    r = Rig()
    await r.adapter.connect()
    r.vehicle.start()
    try:
        await eventually(lambda: r.adapter.link_alive("USV-1") and bool(r.kinds("position")))
        link = r.adapter.links["USV-1"]
        real, broke = link._upload, []

        def upload(plan: Any) -> bool:
            if not broke:
                broke.append(1)
                raise ConnectionResetError("cable pulled")
            return real(plan)

        link._upload = upload  # type: ignore[method-assign]
        lane = [[0.0, 0.0], [120.0, 0.0]]
        r.adapter.send_now(cmd("USV-1", "ASSIGN_TASK", task_id="L1", lane=lane))
        await eventually(lambda: len(r.kinds("ack")) == 1, 6.0)
        assert len(r.vehicle.mission) == 3
    finally:
        r.vehicle.stop()
        await r.adapter.close()


async def test_a_report_interval_that_was_acknowledged_is_really_used(
    rig: Rig,  # noqa: F811
) -> None:
    rig.adapter.send_now(cmd("USV-1", "SET_REPORT_INTERVAL", seconds=30.0))
    await eventually(lambda: len(rig.kinds("ack")) == 1)
    n = len(rig.kinds("position"))
    await asyncio.sleep(2.5)
    assert len(rig.kinds("position")) <= n + 1


def test_mission_current_is_reported_only_when_it_changes() -> None:
    tel = Telemetry("USV", LocalFrame(*ORIGIN))
    msg = mav.MAVLink_mission_current_message(2)
    assert len(tel.on_message(msg, 1.0)) == 1
    assert tel.on_message(msg, 1.5) == []


def test_live_config_mistakes_are_reported_at_start(tmp_path: Path) -> None:
    text = LIVE_YAML.read_text(encoding="utf-8")
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace("surveyors: [USV-1]", "surveyors: [USV-9]"), encoding="utf-8")
    with pytest.raises(ValueError, match="USV-9"):
        load_live_config(bad)
    v = VehicleConfig("USV-1", "USV", "udpin:127.0.0.1:1")
    with pytest.raises(ValueError, match="USV-1"):
        LiveConfig(name="x", origin=ORIGIN, vehicles=[v, v])


# --- the operator must see what failed ---------------------------------------------------
async def test_a_refused_command_is_shown_as_failed_with_the_reason() -> None:
    r = Rig(reject_missions=True)
    r.vehicle.start()
    rt = LiveRuntime(live_config(r.port), clock=ElapsedClock(), tick_s=0.05)
    rt.start()
    try:
        await eventually(lambda: rt.core.engine.tracks["USV-1"].freshness == Freshness.LIVE)
        (p,) = open_proposals(rt.core)
        await rt.decide(p.proposal_id, "op1", "operator", "APPROVE", None)

        def rows() -> list[dict[str, Any]]:
            props = {x["proposal_id"]: x for x in rt.snapshot()["proposals"]}
            return list(props[str(p.proposal_id)]["commands"])

        await eventually(lambda: {c["delivery"] for c in rows()} == {"FAILED"}, 10.0)
        assert "mission upload" in rows()[0]["detail"]
        feed = [e for e in rt.snapshot()["events"] if e["type"] == "COMMAND_UPDATED"]
        assert feed and feed[-1]["asset_id"] == "USV-1" and "mission upload" in feed[-1]["detail"]
    finally:
        await rt.aclose()
        r.vehicle.stop()


async def test_a_refused_start_is_shown_to_the_operator() -> None:
    r = Rig(reject_arm=True)
    r.vehicle.start()
    cfg = live_config(r.port)
    v = cfg.vehicles[0]
    cfg.vehicles[0] = VehicleConfig(v.asset_id, v.kind, v.connection, auto_start=True)
    rt = LiveRuntime(cfg, clock=ElapsedClock(), tick_s=0.05)
    rt.start()
    try:
        await eventually(lambda: rt.core.engine.tracks["USV-1"].freshness == Freshness.LIVE)
        approve_all(rt.core, 0.0)
        feed = lambda: [e for e in rt.snapshot()["events"] if e["type"] == "VEHICLE_PROBLEM"]  # noqa: E731
        await eventually(lambda: bool(feed()), 10.0)
        assert feed()[0]["asset_id"] == "USV-1"
        assert "PreArm: fake check failed" in feed()[0]["detail"]
    finally:
        await rt.aclose()
        r.vehicle.stop()
