"""M5: HTTP + WebSocket API."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from maios.api.app import create_app
from maios.api.auth import load_users
from maios.runtime import SimRuntime

SCENARIO = Path(__file__).resolve().parents[1] / "scenarios" / "auv2_failure.yaml"
OP = {"Authorization": "Bearer demo-operator"}
BOSS = {"Authorization": "Bearer demo-supervisor"}
VIEW = {"Authorization": "Bearer demo-viewer"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = create_app(runtime_factory=lambda: SimRuntime(SCENARIO), autostart=False)
    with TestClient(app) as c:
        yield c


def rt_of(client: TestClient) -> SimRuntime:
    rt: SimRuntime = client.app.state.rt  # type: ignore[attr-defined]
    return rt


def advance(client: TestClient, seconds: float) -> None:
    client.portal.call(rt_of(client).advance, seconds)  # type: ignore[union-attr]


def open_proposal_id(client: TestClient) -> str:
    props = client.get("/api/state", headers=OP).json()["proposals"]
    return next(p["proposal_id"] for p in props if p["status"] == "OPEN")


def test_health_is_public_but_api_needs_a_token(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/state", headers=VIEW).status_code == 200


def test_me_reports_the_role(client: TestClient) -> None:
    assert client.get("/api/me", headers=BOSS).json() == {"user": "boss", "role": "supervisor"}


def test_state_snapshot_has_fleet_and_the_survey_plan(client: TestClient) -> None:
    s = client.get("/api/state", headers=VIEW).json()
    assert {a["asset_id"] for a in s["assets"]} >= {"AUV-1", "AUV-2", "AUV-3", "AUV-4"}
    assert len(s["tasks"]) == 20
    assert [p["status"] for p in s["proposals"]] == ["OPEN"]
    assert "sim_truth" not in s
    assert "sim_truth" in client.get("/api/state?truth=true", headers=VIEW).json()


def test_viewer_cannot_decide_but_operator_can(client: TestClient) -> None:
    pid = open_proposal_id(client)
    body = {"decision": "APPROVE", "seen_state_ref": 1}
    assert client.post(f"/api/proposals/{pid}/decision", json=body, headers=VIEW).status_code == 403
    assert client.post(f"/api/proposals/{pid}/decision", json=body, headers=OP).status_code == 200
    s = client.get("/api/state", headers=OP).json()
    assert next(p for p in s["proposals"] if p["proposal_id"] == pid)["status"] == "APPROVED"


def test_second_decision_on_a_closed_proposal_is_conflict(client: TestClient) -> None:
    pid = open_proposal_id(client)
    body = {"decision": "REJECT"}
    assert client.post(f"/api/proposals/{pid}/decision", json=body, headers=OP).status_code == 200
    assert client.post(f"/api/proposals/{pid}/decision", json=body, headers=BOSS).status_code == 409


def test_bad_decision_input_is_rejected(client: TestClient) -> None:
    pid = open_proposal_id(client)
    url = f"/api/proposals/{pid}/decision"
    assert client.post(url, json={"decision": "MAYBE"}, headers=OP).status_code == 422
    assert client.post(
        url, json={"decision": "APPROVE", "seen_state_ref": 10**6}, headers=OP
    ).status_code in (
        409,
        422,
    )
    unknown = "00000000-0000-0000-0000-0000000000ff"
    r = client.post(f"/api/proposals/{unknown}/decision", json={"decision": "APPROVE"}, headers=OP)
    assert r.status_code in (404, 409, 422)


def test_decisions_are_recorded_with_who_and_what_they_saw(client: TestClient) -> None:
    pid = open_proposal_id(client)
    seen = client.get("/api/state", headers=OP).json()["seq"]
    client.post(
        f"/api/proposals/{pid}/decision",
        json={"decision": "APPROVE", "seen_state_ref": seen},
        headers=OP,
    )
    evs = client.get("/api/events?limit=500", headers=OP).json()
    decided = [e for e in evs if e["type"] == "PROPOSAL_DECIDED"]
    assert len(decided) == 1
    assert decided[0]["payload"]["seen_state_ref"] == seen
    assert decided[0]["actor"] == "op1"


def test_sim_control_needs_operator(client: TestClient) -> None:
    assert client.post("/api/sim/control", json={"speed": 50}, headers=VIEW).status_code == 403
    r = client.post("/api/sim/control", json={"speed": 50, "paused": True}, headers=OP)
    assert r.json() == {"speed": 50, "paused": True}
    assert client.post("/api/sim/control", json={"speed": -1}, headers=OP).status_code == 422


def test_replay_matches_the_live_state_at_that_seq(client: TestClient) -> None:
    pid = open_proposal_id(client)
    client.post(f"/api/proposals/{pid}/decision", json={"decision": "APPROVE"}, headers=OP)
    advance(client, 120)
    live = client.get("/api/state", headers=OP).json()
    view = client.get(f"/api/replay?until_seq={live['seq']}", headers=OP).json()
    assert view["seq"] == live["seq"]
    # replay shows what was recorded: each asset's last stored estimate, with the same
    # freshness the live view has (live positions are extrapolated to "now", so they may
    # be a little ahead of the last stored estimate)
    evs = client.get("/api/events?limit=5000", headers=OP).json()
    last: dict[str, dict[str, object]] = {}
    for e in evs:
        if e["type"] == "ESTIMATE_UPDATED":
            last[e["payload"]["asset_id"]] = e["payload"]
    live_fresh = {a["asset_id"]: a["freshness"] for a in live["assets"]}
    assert view["assets"]
    for a in view["assets"]:
        stored = last[a["asset_id"]]
        assert a["est"]["e"] == pytest.approx(stored["position_enu_m"][0], abs=0.05)  # type: ignore[index]
        assert a["est"]["n"] == pytest.approx(stored["position_enu_m"][1], abs=0.05)  # type: ignore[index]
        assert a["est"]["r95"] == pytest.approx(stored["radius95_m"], abs=0.05)
        assert a["freshness"] == live_fresh[a["asset_id"]]
    early = client.get("/api/replay?until_seq=3", headers=OP).json()
    assert early["seq"] == 3
    assert early["proposals"] == []


def test_events_paging(client: TestClient) -> None:
    first = client.get("/api/events?from_seq=1&limit=5", headers=OP).json()
    assert [e["seq"] for e in first] == [1, 2, 3, 4, 5]
    assert client.get("/api/events?from_seq=0", headers=OP).status_code == 422


def test_websocket_requires_token_and_pushes_updates(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws?token=bad") as ws:
        ws.receive_json()
    with client.websocket_connect("/ws?token=demo-viewer") as ws:
        first = ws.receive_json()
        assert first["t"] == 0.0
        advance(client, 30)
        later = ws.receive_json()
        assert later["t"] >= 30.0
        assert "sim_truth" not in later


def test_demo_scenario_runs_through_the_api(client: TestClient) -> None:
    """Spec §6: approve the plan, AUV-2 fails, a takeover proposal appears, approve it."""
    pid = open_proposal_id(client)
    client.post(f"/api/proposals/{pid}/decision", json={"decision": "APPROVE"}, headers=OP)
    for _ in range(40):
        advance(client, 20)
        s = client.get("/api/state", headers=OP).json()
        if any(p["status"] == "OPEN" for p in s["proposals"]):
            break
    s = client.get("/api/state", headers=OP).json()
    auv2 = next(a for a in s["assets"] if a["asset_id"] == "AUV-2")
    assert auv2["freshness"] == "LOST_SUSPECT"
    reassign = next(p for p in s["proposals"] if p["status"] == "OPEN")
    assert "AUV-2" in reassign["reason"]
    r = client.post(
        f"/api/proposals/{reassign['proposal_id']}/decision",
        json={"decision": "APPROVE", "seen_state_ref": s["seq"]},
        headers=OP,
    )
    assert r.status_code == 200


def test_user_spec_parsing() -> None:
    users = load_users("a:viewer:t1,b:supervisor:t2")
    assert users["t2"].role == "supervisor"
    with pytest.raises(ValueError):
        load_users("a:admin:t1")


def test_event_list_in_snapshot_survives_a_flood_of_observations(client: TestClient) -> None:
    """Regression: only the last 400 events used to be considered, so once a stretch of
    observations filled that window the console's event log was empty."""
    pid = open_proposal_id(client)
    client.post(f"/api/proposals/{pid}/decision", json={"decision": "APPROVE"}, headers=OP)
    advance(client, 900)
    events = client.get("/api/state", headers=VIEW).json()["events"]
    assert events
    assert len(events) <= 60
    hidden = {"OBSERVATION_RECEIVED", "ESTIMATE_UPDATED", "TASK_UPSERTED", "COMMAND_UPDATED"}
    assert all(e["type"] not in hidden for e in events)
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)


async def test_default_runtime_stores_the_run_in_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncpg

    from maios.api.app import default_runtime

    dsn = os.environ.get("MAIOS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("MAIOS_TEST_DATABASE_URL not set")
    monkeypatch.setenv("MAIOS_DATABASE_URL", dsn)
    monkeypatch.setenv("MAIOS_SCENARIO", str(SCENARIO))
    rt = await default_runtime()
    schema = await rt.store._pool.fetchval("select current_schema()")  # type: ignore[attr-defined]
    try:
        assert schema.startswith("run_")
        await rt.flush_initial()
        await rt.advance(30)
        stored = await rt.store.read(1, 10**6)
        assert stored[0].type == "ASSET_REGISTERED"
        assert [e.seq for e in stored] == list(range(1, rt.core.last_seq + 1))
    finally:
        await rt.store.close()  # type: ignore[attr-defined]
        con = await asyncpg.connect(dsn)
        await con.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await con.close()
