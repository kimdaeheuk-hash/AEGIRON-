"""Regression tests for the second code review (M4, 2026-12-10)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from harness import approve_all, core_for, make_adapter, run_core

from maios.audit.replay import replay
from maios.command.gate import DecisionError
from maios.integration import DeliveryResult
from maios.schema import events as ev
from maios.schema.models import Command, Freshness, Observation
from sim.scenario import load_scenario


def start():  # type: ignore[no-untyped-def]
    ad = make_adapter()
    core = core_for(ad)
    sc = ad.scenario
    plan = core.plan_survey("M1", sc.area, sc.lane_spacing_m, sc.surveyors)
    return ad, core, plan


def reassignments(core):  # type: ignore[no-untyped-def]
    return [p for p in core.gate.proposals.values() if "손실 의심" in p.reason]


# 1. auto-released low-risk proposals are closed
def test_low_risk_proposal_cannot_be_approved_again_or_expire() -> None:
    ad, core, _ = start()
    p = core.command("AUV-1", "SET_REPORT_INTERVAL", {"seconds": 10}, "L1")
    with pytest.raises(DecisionError, match="not OPEN"):
        core.decide(p.proposal_id, "op", "operator", "APPROVE")
    assert len(core.gate.queues["AUV-1"]) == 1
    run_core(core, ad, core.params.proposal_ttl_s + 10)
    assert core.gate.proposals[p.proposal_id].status == "APPROVED"


# 2. orphaned lanes return to a vehicle that resurfaces even after a REJECT
def test_rejected_takeover_then_vehicle_returns_restores_its_lanes() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 380)
    (p,) = reassignments(core)
    core.decide(p.proposal_id, "op", "operator", "REJECT")
    assert {t.status for t in core.tasks.values() if t.assignee == "AUV-2"} == {"ORPHANED"}
    ad.world.vehicles["AUV-2"].failed = False
    run_core(core, ad, 430)
    assert "ORPHANED" not in {t.status for t in core.tasks.values()}


def test_operator_can_ask_again_after_reject() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 380)
    (p,) = reassignments(core)
    core.decide(p.proposal_id, "op", "operator", "REJECT")
    again = core.reassign_orphans("AUV-2")
    assert again is not None and again.status == "OPEN"


def test_takeover_waits_for_a_candidate_instead_of_giving_up() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 30)  # lanes handed out, everyone reporting
    for aid in ("AUV-1", "AUV-2", "AUV-3", "AUV-4"):
        ad.world.vehicles[aid].failed = True
    run_core(core, ad, 200)
    # the last vehicles judged lost found nobody healthy: they wait, they do not give up
    waiting = set(core._awaiting_candidates)
    assert waiting
    ad.world.vehicles["AUV-3"].failed = False  # one comes back
    run_core(core, ad, 300)
    for lost in waiting - {"AUV-3"}:
        props = [p for p in reassignments(core) if p.reason.startswith(lost)]
        assert props, f"{lost}: takeover proposed once a candidate was LIVE again"
        assert {c.target for c in props[-1].commands if c.type == "ASSIGN_TASK"} == {"AUV-3"}


def test_lanes_orphaned_while_a_takeover_is_open_are_proposed_after_it_closes() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 380)  # AUV-2 lost; takeover proposed to AUV-1/3/4
    (p,) = reassignments(core)
    ad.world.vehicles["AUV-1"].failed = True
    run_core(core, ad, 470)  # AUV-1 lost too while AUV-2's proposal is open
    approve_all(core, ad.world.t)  # approves AUV-2's (hands lanes to dead AUV-1) and AUV-1's
    run_core(core, ad, 480)
    approve_all(core, ad.world.t)
    run_core(core, ad, 490)
    stuck = [t.task_id for t in core.tasks.values() if t.status == "ORPHANED"]
    assert not stuck, stuck


# 3. approving a plan whose assignee is already lost hands its lanes on
def test_approving_plan_for_an_already_lost_vehicle_triggers_takeover() -> None:
    ad, core, plan = start()
    run_core(core, ad, 30)  # everyone reports from the dock
    ad.world.vehicles["AUV-2"].failed = True
    run_core(core, ad, 200)
    assert core.engine.tracks["AUV-2"].freshness == Freshness.LOST_SUSPECT
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    assert not [
        t
        for t in core.tasks.values()
        if t.assignee == "AUV-2" and t.status in ("ASSIGNED", "ACTIVE")
    ]
    assert len(reassignments(core)) == 1


# 4. an ACK closes a command that was still queued; it is never resent
class FlakyLink:
    """Delivers to the vehicle but reports FAILED (the reply was lost)."""

    def __init__(self, inner) -> None:  # type: ignore[no-untyped-def]
        self.inner, self.sends = inner, 0

    def send_now(self, cmd: Command) -> DeliveryResult:
        self.sends += 1
        r = self.inner.send_now(cmd)
        return r.model_copy(update={"status": "FAILED"}) if r.status == "SENT" else r


def test_acked_command_is_not_sent_again() -> None:
    ad = make_adapter(packet_loss=0.0)
    core = core_for(ad)
    core.link = FlakyLink(ad)
    p = core.command("AUV-1", "HOLD", {}, "L3")
    core.decide(p.proposal_id, "boss", "supervisor", "APPROVE")
    run_core(core, ad, 60)
    (cmd,) = p.commands
    assert core.gate.commands[cmd.command_id].delivery == "ACKED"
    assert core.link.sends == 1
    assert not core.gate.queues["AUV-1"]


# 5. seen_state_ref records what the operator saw
def test_decision_keeps_the_seq_the_operator_saw() -> None:
    ad, core, plan = start()
    seen = core.last_seq
    run_core(core, ad, 60)
    core.decide(plan.proposal_id, "op", "operator", "APPROVE", seen_state_ref=seen)
    (a,) = replay(core.events).approvals
    assert a.seen_state_ref == seen < core.last_seq
    with pytest.raises(ValueError):
        core.decide(
            core.command("AUV-1", "HOLD", {}, "L3").proposal_id,
            "b",
            "supervisor",
            "APPROVE",
            seen_state_ref=core.last_seq + 99,
        )


# 6. the event log is deterministic, approvals included
def test_two_identical_runs_give_identical_logs() -> None:
    def once() -> list[dict]:  # type: ignore[type-arg]
        ad, core, plan = start()
        run_core(core, ad, 600, on_tick=approve_all)
        return [e.model_dump(mode="json") for e in core.events]

    assert once() == once()


# 7. a malformed message is recorded, not fatal
def test_bad_ack_and_bad_position_do_not_stop_the_loop() -> None:
    ad, core, _ = start()
    run_core(core, ad, 10)
    t = ad.world.t
    for k, (kind, value) in enumerate(
        [("ack", {"command_id": "abc"}), ("ack", {}), ("position", {"n": 1.0})]
    ):
        core.ingest(
            Observation(
                obs_id=uuid.UUID(int=900 + k),
                asset_id="AUV-1",
                kind=kind,
                value=value,
                t_observed=t,
                t_received=t,
                source="test",
            )
        )
    run_core(core, ad, 40)
    rejected = [e for e in core.events if e.type == ev.INPUT_REJECTED]
    assert len(rejected) == 3
    assert replay(core.events).rejected_inputs == 3
    assert core.engine.tracks["AUV-1"].freshness == Freshness.LIVE


# 8. silent vehicles are not picked while a LIVE one can take the lanes,
#    and a vehicle midway down a lane is charged only for what is left of it
def test_takeover_prefers_vehicles_being_heard() -> None:
    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 300)
    core.engine.tracks["AUV-4"].freshness = Freshness.OUT_OF_RANGE
    ids = {c.asset_id for c in core._candidates(exclude="AUV-2")}
    assert ids == {"AUV-1", "AUV-3"}
    for a in ("AUV-1", "AUV-3"):
        core.engine.tracks[a].freshness = Freshness.STALE
    ids = {c.asset_id for c in core._candidates(exclude="AUV-2")}
    assert ids == {"AUV-1", "AUV-3", "AUV-4"}, "silent vehicles only when nobody is LIVE"


def test_workload_counts_only_the_rest_of_the_current_lane() -> None:
    from maios.fleet.allocate import lane_length

    ad, core, plan = start()
    core.decide(plan.proposal_id, "op", "operator", "APPROVE")
    run_core(core, ad, 500)  # AUV-1 is partway down its first lane
    import math

    c = {x.asset_id: x for x in core._candidates(exclude="AUV-2")}["AUV-1"]
    assert core.engine.tracks["AUV-1"].dr.wp_index >= 1
    est = core.engine.estimate("AUV-1", core.t)
    assert est is not None
    pos = est.position_enu_m[:2]
    whole_lanes = 0.0  # the old estimate: every lane in full, including the one it is on
    for t in sorted(core.tasks.values(), key=lambda t: t.task_id):
        if t.assignee == "AUV-1" and t.status in ("ASSIGNED", "ACTIVE"):
            whole_lanes += math.dist(pos, t.lane[0]) + lane_length(t.lane)
            pos = t.lane[-1]
    assert c.work_m < whole_lanes - 300  # it is several hundred metres down lane 1


# 9. re-planning an existing mission is refused
def test_replanning_same_mission_is_refused() -> None:
    ad, core, _ = start()
    with pytest.raises(ValueError, match="already exists"):
        core.plan_survey("M1", ad.scenario.area, 60.0, ad.scenario.surveyors)


# 10. per-vehicle report interval in a scenario
def test_scenario_vehicle_may_set_its_own_report_interval(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "scenarios" / "auv2_failure.yaml"
    text = src.read_text().replace(
        "{asset_id: AUV-1, kind: AUV, e: -30, n: -120}",
        "{asset_id: AUV-1, kind: AUV, e: -30, n: -120, report_interval_s: 10}",
    )
    (tmp_path / "s.yaml").write_text(text)
    sc = load_scenario(tmp_path / "s.yaml")
    assert sc.world.vehicles["AUV-1"].report_interval_s == 10
