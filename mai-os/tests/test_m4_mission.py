from __future__ import annotations

from collections import Counter

import pytest
from harness import approve_all, core_for, make_adapter, open_proposals, run_core

from maios.audit.replay import replay
from maios.command.gate import DecisionError
from maios.schema import events as ev


def start(seed: int | None = None):  # type: ignore[no-untyped-def]
    ad = make_adapter(seed=seed)
    core = core_for(ad)
    sc = ad.scenario
    plan = core.plan_survey("M1", sc.area, sc.lane_spacing_m, sc.surveyors)
    return ad, core, plan


def test_nothing_reaches_a_vehicle_before_approval() -> None:
    ad, core, plan = start()
    run_core(core, ad, 120)
    assert all(not q for q in core.gate.queues.values())
    assert all(
        v.mode == "IDLE" and not v.queue for v in ad.world.vehicles.values() if v.kind == "AUV"
    )
    assert core.gate.proposals[plan.proposal_id].status == "OPEN"


def test_viewer_cannot_decide_and_operator_cannot_approve_l3() -> None:
    ad, core, plan = start()
    with pytest.raises(DecisionError):
        core.decide(plan.proposal_id, "v", "viewer", "APPROVE")
    hold = core.command("AUV-1", "HOLD", {}, "L3")
    with pytest.raises(DecisionError):
        core.decide(hold.proposal_id, "op", "operator", "APPROVE")
    core.decide(hold.proposal_id, "boss", "supervisor", "APPROVE")
    with pytest.raises(DecisionError, match="not OPEN"):
        core.decide(hold.proposal_id, "boss", "supervisor", "REJECT")


def test_low_risk_commands_need_no_approval() -> None:
    ad, core, _ = start()
    p = core.command("AUV-3", "SET_REPORT_INTERVAL", {"seconds": 10}, "L1")
    assert core.gate.queues["AUV-3"] and p.status == "APPROVED"
    run_core(core, ad, 30)
    (cmd,) = p.commands
    assert core.gate.commands[cmd.command_id].delivery == "ACKED"
    assert ad.world.vehicles["AUV-3"].report_interval_s == 10


def test_command_for_out_of_range_vehicle_waits_for_next_contact() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op1", "operator", "APPROVE")
    run_core(core, ad, 30)
    v1 = ad.world.vehicles["AUV-1"]
    # run until AUV-1 is out of acoustic range (northern end of its lanes)
    while ad.world.in_range(v1):
        run_core(core, ad, ad.world.t + 1)
    hold = core.command("AUV-1", "HOLD", {}, "L3")
    core.decide(hold.proposal_id, "boss", "supervisor", "APPROVE")
    (cmd,) = hold.commands
    t_queued = ad.world.t
    while core.gate.commands[cmd.command_id].delivery == "QUEUED":
        run_core(core, ad, ad.world.t + 1)
        assert ad.world.t - t_queued < 590, "never delivered"
    assert core.gate.commands[cmd.command_id].delivery in ("SENT", "ACKED")
    assert ad.world.in_range(v1)
    run_core(core, ad, ad.world.t + 20)
    assert v1.mode == "HOLD"


def test_expired_commands_are_never_delivered() -> None:
    ad, core, plan = start()
    p = core.command("AUV-4", "RETURN_HOME", {}, "L3")
    core.decide(p.proposal_id, "boss", "supervisor", "APPROVE")
    auv = ad.world.vehicles["AUV-4"]
    auv.failed = True  # silent for longer than the command is good for
    run_core(core, ad, core.params.command_ttl_s + 10)
    auv.failed = False
    run_core(core, ad, ad.world.t + 30)
    assert core.engine.tracks["AUV-4"].freshness == "LIVE"  # heard again, and still not sent
    (cmd,) = p.commands
    assert core.gate.commands[cmd.command_id].delivery == "EXPIRED"
    assert ad.world.vehicles["AUV-4"].mode != "HOME"


@pytest.fixture(scope="module")
def full_mission():  # type: ignore[no-untyped-def]
    ad, core, plan = start()
    run_core(core, ad, 7000, on_tick=approve_all)
    return ad, core


def test_every_lane_done_exactly_once_despite_auv2_failure(full_mission) -> None:  # type: ignore[no-untyped-def]
    ad, core = full_mission
    assert {t.status for t in core.tasks.values()} == {"DONE"}
    done_by = Counter(tid for v in ad.world.vehicles.values() for tid in v.done)
    assert set(done_by) == set(core.tasks), "every lane surveyed in the simulator"
    assert max(done_by.values()) == 1, "no lane surveyed twice"
    assert all(
        core.tasks[tid].assignee != "AUV-2"
        for tid in done_by
        if tid not in ad.world.vehicles["AUV-2"].done
    )


def test_reassignment_was_proposed_once_and_approved(full_mission) -> None:  # type: ignore[no-untyped-def]
    _, core = full_mission
    reassignments = [p for p in core.gate.proposals.values() if "손실 의심" in p.reason]
    assert len(reassignments) == 1
    p = reassignments[0]
    assert p.status == "APPROVED" and p.risk_level == "L2"
    targets = {c.target for c in p.commands if c.type == "ASSIGN_TASK"}
    assert "AUV-2" not in targets and len(targets) >= 2, "work spread over survivors"
    assert {c.target for c in p.commands if c.type == "CANCEL_TASK"} == {"AUV-2"}


def test_event_log_replays_to_the_same_mission_state(full_mission) -> None:  # type: ignore[no-untyped-def]
    _, core = full_mission
    w = replay(core.events)
    assert {k: v.status for k, v in w.tasks.items()} == {k: v.status for k, v in core.tasks.items()}
    assert {k: v.status for k, v in w.proposals.items()} == {
        str(k): v.status for k, v in core.gate.proposals.items()
    }
    assert w.unknown_events == 0 and not w.rejected_decisions
    assert "AUV-2" in w.lost
    seqs = [e.seq for e in core.events]
    assert seqs == list(range(1, len(seqs) + 1))


def test_vehicle_heard_again_before_decision_expires_the_proposal() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op1", "operator", "APPROVE")
    run_core(core, ad, 380)  # AUV-2 failed at 300, judged lost ~358
    (p,) = open_proposals(core)
    assert "AUV-2" in p.reason
    ad.world.vehicles["AUV-2"].failed = False  # it was only a long comms outage
    run_core(core, ad, 420)
    assert core.gate.proposals[p.proposal_id].status == "EXPIRED"
    assert {t.status for t in core.tasks.values() if t.assignee == "AUV-2"} <= {
        "ASSIGNED",
        "ACTIVE",
        "DONE",
    }
    assert ev.PROPOSAL_UPDATED in {e.type for e in core.events}
