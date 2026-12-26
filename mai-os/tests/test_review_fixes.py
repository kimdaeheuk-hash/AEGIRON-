"""Regression tests for the code review of M0–M3 (2026-12-08)."""

from __future__ import annotations

import math
import uuid

import pytest
from harness import make_adapter
from test_m3_state import engine, obs, report

from maios.audit.replay import replay
from maios.audit.store import EventOrderError, EventPayloadError, EventStore
from maios.mission.survey import lawnmower_lanes, split_contiguous
from maios.schema import events as ev
from maios.schema.models import Approval, Command, Event, Proposal


# 1. out-of-order reports
def test_older_report_never_overwrites_newer_task_state() -> None:
    eng = engine()
    report(eng, 2, 105.0, 0.0, 150.0, state="ACTIVE")  # newer report arrives first
    eng.tick(106.0)
    eng.ingest(
        obs(
            91,
            "task_progress",
            {"state": "TRANSIT", "task_id": "T1", "wp_index": 0.0, "queued": "T1", "done": ""},
            100.0,
        )
    )
    eng.ingest(obs(92, "speed", {"mps": 0.3}, 100.0))
    eng.tick(107.0)
    dr = eng.tracks["A"].dr
    assert (dr.state, dr.wp_index, dr.speed_mps) == ("ACTIVE", 1, 1.5)


# 2. silence counted from the last contact, not from the previous tick
def test_sparse_ticks_do_not_shorten_the_loss_judgement() -> None:
    eng = engine(lane_n_max=300.0)
    eng.tick(0.0)
    eng.ingest(obs(1, "position", {"e": 0.0, "n": 100.0, "u": -20.0}, 29.4))
    eng.ingest(obs(2, "task_progress", {"state": "HOLD"}, 29.4))  # received at 29.9
    eng.tick(30.0)
    events = eng.tick(60.0)  # 30.1 s after the report
    assert not [p for et, p in events if et == ev.LOST_SUSPECTED]
    events = eng.tick(90.0)  # 60.1 s after the report
    assert [p["asset_id"] for et, p in events if et == ev.LOST_SUSPECTED] == ["A"]


# 3. expired commands
def test_simulator_refuses_expired_commands() -> None:
    ad = make_adapter()
    cmd = Command(command_id=uuid.UUID(int=1), target="AUV-1", type="HOLD", expires_t=10.0)
    for _ in range(20):
        ad.step(1.0)
    assert ad.send_now(cmd).status == "EXPIRED"
    assert ad.world.vehicles["AUV-1"].mode == "IDLE"


# 4. LOST_SUSPECTED is a known event for replay
def test_replay_records_loss_and_clears_it_on_contact() -> None:
    evs = [
        Event(
            seq=1,
            t=60.0,
            type=ev.LOST_SUSPECTED,
            actor="system",
            payload={"asset_id": "A", "silent_s": 60.0},
        ),
    ]
    w = replay(evs)
    assert w.unknown_events == 0 and w.lost == {"A": 60.0}
    evs.append(
        Event(
            seq=2,
            t=70.0,
            type=ev.FRESHNESS_CHANGED,
            actor="system",
            payload={"asset_id": "A", "old": "LOST_SUSPECT", "new": "LIVE"},
        )
    )
    assert replay(evs).lost == {}


# 5 + 9. survey lanes
@pytest.mark.parametrize("width", [89.0, 150.0, 1200.0, 61.0])
def test_lane_spacing_never_exceeds_request(width: float) -> None:
    lanes = lawnmower_lanes("M", 0.0, width, 0.0, 100.0, 60.0)
    es = [t.lane[0][0] for t in lanes]
    gaps = [es[0] * 2] + [b - a for a, b in zip(es, es[1:], strict=False)]
    assert max(gaps) <= 60.0 + 1e-9


def test_split_with_no_assignees_is_a_clear_error() -> None:
    lanes = lawnmower_lanes("M", 0.0, 120.0, 0.0, 100.0, 60.0)
    with pytest.raises(ValueError, match="no assignees"):
        split_contiguous(lanes, [])
    assert split_contiguous([], []) == {}


# 6 + 7. strict payloads and finite time, same on every store
async def test_store_rejects_nan_payload(store: EventStore) -> None:
    with pytest.raises(EventPayloadError):
        await store.append("X", "t", {"depth_m": math.nan}, 0.0)
    with pytest.raises(EventPayloadError):
        await store.append("X", "t", {"obj": object()}, 0.0)
    assert await store.last_seq() == 0


async def test_store_rejects_non_finite_time(store: EventStore) -> None:
    await store.append("X", "t", {}, 100.0)
    for bad in (math.nan, math.inf):
        with pytest.raises(EventOrderError):
            await store.append("X", "t", {}, bad)
    with pytest.raises(EventOrderError):
        await store.append("X", "t", {}, 5.0)


# 8. a lane assignment does not cancel RETURN_HOME
def test_assign_while_returning_home_is_queued_not_obeyed() -> None:
    ad = make_adapter()
    home = Command(command_id=uuid.UUID(int=1), target="AUV-1", type="RETURN_HOME", expires_t=999)
    lane = Command(
        command_id=uuid.UUID(int=2),
        target="AUV-1",
        type="ASSIGN_TASK",
        params={"task_id": "X", "lane": [[0, 0], [0, 100]]},
        expires_t=999,
    )
    while ad.send_now(home).status != "SENT":
        ad.step(1.0)
    while ad.send_now(lane).status != "SENT":
        ad.step(1.0)
    v = ad.world.vehicles["AUV-1"]
    assert v.mode in ("HOME", "IDLE") and [q.task_id for q in v.queue] == ["X"]


# 10. replay honours decision rules
def _proposal(risk: str) -> Event:
    p = Proposal(proposal_id=uuid.UUID(int=7), reason="r", risk_level=risk, commands=[])  # type: ignore[arg-type]
    return Event(
        seq=1, t=0.0, type=ev.PROPOSAL_CREATED, actor="system", payload=p.model_dump(mode="json")
    )


def _decision(seq: int, role: str, decision: str) -> Event:
    a = Approval(
        approval_id=uuid.UUID(int=seq),
        proposal_id=uuid.UUID(int=7),
        user="u",
        role=role,
        decision=decision,
        seen_state_ref=1,
    )  # type: ignore[arg-type]
    return Event(
        seq=seq,
        t=float(seq),
        type=ev.PROPOSAL_DECIDED,
        actor="u",
        payload=a.model_dump(mode="json"),
    )


def test_replay_ignores_decisions_on_closed_or_unauthorised_proposals() -> None:
    w = replay(
        [_proposal("L2"), _decision(2, "operator", "REJECT"), _decision(3, "supervisor", "APPROVE")]
    )
    assert w.proposals[str(uuid.UUID(int=7))].status == "REJECTED"
    assert len(w.rejected_decisions) == 1

    w = replay([_proposal("L2"), _decision(2, "viewer", "APPROVE")])
    assert w.proposals[str(uuid.UUID(int=7))].status == "OPEN"

    w = replay([_proposal("L3"), _decision(2, "operator", "APPROVE")])
    assert w.proposals[str(uuid.UUID(int=7))].status == "OPEN"
    w = replay([_proposal("L3"), _decision(2, "supervisor", "APPROVE")])
    assert w.proposals[str(uuid.UUID(int=7))].status == "APPROVED"
