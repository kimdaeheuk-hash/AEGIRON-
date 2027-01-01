"""MAI-OS core loop: state engine + mission + fleet + command gate.

Synchronous and deterministic. Every change is emitted as an event through the
sink; `events` keeps them in order with seq numbers for tests and replay. The
API layer (M5) feeds the same sink into the persistent event store.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from maios.command.gate import CommandGate
from maios.command.policy import ORDER_RISK, STOPS
from maios.fleet.allocate import Candidate, lane_length, reassign
from maios.integration import CommandLink
from maios.mission.survey import lawnmower_lanes, split_contiguous
from maios.schema import events as ev
from maios.schema.models import (
    Asset,
    Command,
    CommandType,
    Event,
    Freshness,
    Observation,
    Proposal,
    Role,
    Task,
    Vec2,
)
from maios.state.engine import StateEngine
from maios.state.params import Coverage, StateParams

Sink = Callable[[Event], None]


SEABED_CLEARANCE_M = 2.0  # a returning sub stays at least this far above the charted seabed


ROUTE_STEP_M = 10.0
SHORE_M = 50.0  # a surface vehicle is not warned of the shallows it was launched from


def _say(where: str, least: float, gaps: bool, depth_m: float) -> list[str]:
    out = []
    if least <= 0:
        out.append(f"{where}: 육지를 지납니다")
    elif least < depth_m + SEABED_CLEARANCE_M:
        how = f"깊이 {depth_m:g} m로" if depth_m > 0 else "수면으로"
        out.append(f"{where}: 수심 {least:.1f} m인 곳을 {how} 지납니다")
    if gaps:
        out.append(f"{where}: 해도에 없는 곳을 지납니다")
    return out


@dataclass(frozen=True)
class CoreParams:
    command_ttl_s: float = 600.0
    cancel_ttl_s: float = 7200.0  # a cancel must still reach a vehicle that resurfaces late
    proposal_ttl_s: float = 1800.0
    default_speed_mps: float = 1.5


@dataclass
class Core:
    coverage: Coverage
    link: CommandLink
    state_params: StateParams = field(default_factory=StateParams)
    params: CoreParams = field(default_factory=CoreParams)
    sink: Sink | None = None

    def __post_init__(self) -> None:
        self.t = 0.0
        self.events: list[Event] = []
        self.engine = StateEngine(self.coverage, self.state_params)
        self.gate = CommandGate(self._emit_system, new_id=self._id)
        self.assets: dict[str, Asset] = {}
        self.tasks: dict[str, Task] = {}
        self._orphan_proposal: dict[str, uuid.UUID] = {}  # lost asset -> open proposal
        self._awaiting_candidates: set[str] = set()  # lost assets whose lanes found no taker
        self.return_depth_m: dict[str, float] = {}  # per sub, from its configuration
        # least water depth around (e, n); None = not on the chart
        self.seabed_m: Callable[[float, float], float | None] | None = None
        self.assumed_depth_m = math.inf  # used where the chart knows nothing
        self.travel_depth_m: dict[str, float] = {}  # of the lanes, where it is fixed
        self._warned: dict[uuid.UUID, tuple[object, list[str]]] = {}
        self._undelivered: set[str] = set()  # orphaned lanes their assignee never received
        self._surveyors: dict[str, list[str]] = {}  # mission -> vehicles that survey it
        self._proposal_tasks: dict[uuid.UUID, dict[str, list[Task]]] = {}
        self._proposal_born: dict[uuid.UUID, float] = {}
        self._uuid = 0

    # --- event plumbing ------------------------------------------------------------
    def emit(self, type: str, actor: str, payload: dict[str, Any]) -> Event:
        e = Event(seq=len(self.events) + 1, t=self.t, type=type, actor=actor, payload=payload)
        self.events.append(e)
        if self.sink is not None:
            self.sink(e)
        return e

    def _emit_system(self, type: str, actor: str, payload: dict[str, object]) -> None:
        self.emit(type, actor, dict(payload))

    def _id(self) -> uuid.UUID:
        self._uuid += 1
        return uuid.UUID(int=(0xC0DE << 96) + self._uuid)

    @property
    def last_seq(self) -> int:
        return len(self.events)

    # --- setup -----------------------------------------------------------------------
    def register(self, asset: Asset) -> None:
        self.assets[asset.asset_id] = asset
        self.engine.register(asset)
        self.emit(ev.ASSET_REGISTERED, "system", asset.model_dump(mode="json"))

    def _upsert_task(self, task: Task) -> None:
        if self.tasks.get(task.task_id) == task:
            return
        self.tasks[task.task_id] = task
        self.engine.learn_task(task)
        self.emit(ev.TASK_UPSERTED, "system", task.model_dump(mode="json"))

    def plan_survey(
        self,
        mission_id: str,
        area: dict[str, float],
        spacing_m: float,
        surveyors: list[str],
    ) -> Proposal:
        """Split the area into lanes and propose the initial assignment (L2)."""
        if any(t.mission_id == mission_id for t in self.tasks.values()):
            raise ValueError(f"mission {mission_id!r} already exists; use a new mission id")
        lanes = lawnmower_lanes(
            mission_id, area["e_min"], area["e_max"], area["n_min"], area["n_max"], spacing_m
        )
        plan = split_contiguous(lanes, surveyors)  # raises before anything is recorded
        self._surveyors[mission_id] = list(surveyors)
        for task in lanes:
            self._upsert_task(task)
        return self._propose_assignment(plan, f"{mission_id}: 초기 레인 배정", cancel_from=None)

    def repropose_plan(self) -> Proposal | None:
        """Offer lanes again whose first plan was rejected or timed out."""
        waiting = {
            task.task_id
            for pid, plan in self._proposal_tasks.items()
            if self.gate.proposals[pid].status == "OPEN"
            for tasks in plan.values()
            for task in tasks
        }
        for mission_id, surveyors in self._surveyors.items():
            lanes = [
                t
                for _, t in sorted(self.tasks.items())
                if t.mission_id == mission_id and t.status == "PLANNED" and t.task_id not in waiting
            ]
            if lanes:
                plan = split_contiguous(lanes, surveyors)
                return self._propose_assignment(plan, f"{mission_id}: 레인 배정 (다시 제안)", None)
        return None

    def _assign_cmd(self, asset_id: str, task: Task) -> Command:
        return Command(
            command_id=self._id(),
            target=asset_id,
            type="ASSIGN_TASK",
            params={"task_id": task.task_id, "lane": [list(p) for p in task.lane]},
            expires_t=self.t + self.params.command_ttl_s,
        )

    def _propose_assignment(
        self, plan: dict[str, list[Task]], reason: str, cancel_from: str | None
    ) -> Proposal:
        cmds = [self._assign_cmd(a, task) for a, tasks in plan.items() for task in tasks]
        if cancel_from is not None:
            # if the lost vehicle resurfaces, it must not survey the lanes a second time
            for assignee, tasks in plan.items():
                if assignee == cancel_from:
                    continue  # offered to the same vehicle again
                for task in tasks:
                    cmds.append(
                        Command(
                            command_id=self._id(),
                            target=cancel_from,
                            type="CANCEL_TASK",
                            params={"task_id": task.task_id},
                            expires_t=self.t + self.params.cancel_ttl_s,
                        )
                    )
        p = Proposal(proposal_id=self._id(), reason=reason, risk_level="L2", commands=cmds)
        self._proposal_tasks[p.proposal_id] = plan
        self._proposal_born[p.proposal_id] = self.t
        return self.gate.propose(p)

    # --- operator ---------------------------------------------------------------------
    def decide(
        self,
        proposal_id: uuid.UUID,
        user: str,
        role: Role,
        decision: str,
        seen_state_ref: int | None = None,
    ) -> None:
        """Record a human decision.

        seen_state_ref is the event seq the operator's screen was showing; pass it from
        the console so an approval made on stale information can be found later.
        """
        ref = self.last_seq if seen_state_ref is None else seen_state_ref
        if not 0 <= ref <= self.last_seq:
            raise ValueError(f"seen_state_ref {ref} is outside the event log (0..{self.last_seq})")
        asked = self.gate.proposals.get(proposal_id)
        if decision == "APPROVE" and asked is not None and asked.status == "OPEN":
            for c in asked.commands:  # it has moved on since the request
                if c.type == "RETURN_HOME" and "depth_m" in c.params:
                    self._checked_return_depth(c.target, c.params["depth_m"])
        waited = self.t - self._proposal_born.get(proposal_id, self.t)
        self.gate.decide(proposal_id, user, role, decision, seen_state_ref=ref, waited_s=waited)
        for lost, pid in list(self._orphan_proposal.items()):
            if pid == proposal_id:
                del self._orphan_proposal[lost]
                if decision != "APPROVE":
                    # the operator said no: lanes stay ORPHANED and visible, and are not
                    # proposed again until the operator asks (reassign_orphans)
                    self._awaiting_candidates.discard(lost)
        if decision != "APPROVE":
            return
        for c in self.gate.proposals[proposal_id].commands:
            if c.type in STOPS:
                self._drop_open_resume(c.target)
        assignees: set[str] = set()
        for asset_id, tasks in self._proposal_tasks.get(proposal_id, {}).items():
            assignees.add(asset_id)
            for task in tasks:
                self._undelivered.discard(task.task_id)
                if self.tasks[task.task_id].status != "DONE":
                    self._upsert_task(task)
        # an assignee may have been lost while the proposal waited: hand its lanes on now
        for asset_id in sorted(assignees):
            if self.engine.tracks[asset_id].freshness == Freshness.LOST_SUSPECT:
                self._on_lost(asset_id)

    def reassign_orphans(self, asset_id: str) -> Proposal | None:
        """Operator asks again for a takeover of a lost vehicle's orphaned lanes."""
        return self._propose_orphans(asset_id)

    def why_no_takeover(self, asset_id: str) -> str:
        """Why reassign_orphans proposed nothing: OPEN, NO_CANDIDATE or NO_LANES."""
        if asset_id in self._orphan_proposal:
            return "OPEN"
        return "NO_CANDIDATE" if asset_id in self._awaiting_candidates else "NO_LANES"

    def order(
        self, target: str, type: CommandType, user: str, depth_m: float | None = None
    ) -> Proposal:
        """HOLD goes out at once; RETURN_HOME (supervisor) and RESUME wait in the inbox."""
        if self.assets[target].kind == "BUOY":
            raise ValueError(f"{target} is moored: it cannot stop or return")
        if type == "RESUME" and not self.is_stopped(target):
            raise ValueError(f"{target} is not stopped")
        arm = type != "HOLD" and self.is_disarmed(target)
        again: uuid.UUID | None = None
        for p in self.gate.proposals.values():
            if p.status == "OPEN" and [(c.target, c.type) for c in p.commands] == [(target, type)]:
                was = p.commands[0].params
                if depth_m in (None, was.get("depth_m")) and (not arm or was.get("arm")):
                    return p  # already asked
                again = p.proposal_id  # at another depth, or it has been disarmed since
                depth_m = was.get("depth_m") if depth_m is None else depth_m
        params: dict[str, Any] = {}
        if type == "RETURN_HOME" and self.assets[target].kind in ("AUV", "ROV"):
            params["depth_m"] = self._checked_return_depth(target, depth_m)
        if again is not None:
            self.gate.expire(again, "내용을 바꿔 다시 요청")
        what = {"HOLD": "정지 명령", "RETURN_HOME": "귀환 요청", "RESUME": "임무 재개 요청"}[type]
        risk = ORDER_RISK[type]
        if type == "HOLD":
            self._drop_open_resume(target)
        elif arm:
            # propellers may start next to people: the approval says so, and it is a supervisor's
            params["arm"], risk = True, "L3"
            what = f"시동을 걸고 {what}"
        if "depth_m" in params:
            what = f"{what} · 수심 {params['depth_m']:g} m로 이동"
        return self.command(target, type, params, risk, reason=f"{target} {what}", actor=user)

    def _checked_return_depth(self, target: str, depth_m: float | None) -> float:
        """Too shallow meets ships, too deep meets the seabed, and only people on site know the
        traffic: so there is no silent default."""
        d = self.return_depth_m.get(target) if depth_m is None else depth_m
        if d is None:
            raise ValueError(f"{target}: 귀환 수심을 정해야 합니다")
        if d <= 0.0 or (home := self._way_home(target)) is None:
            return d  # at the surface it can always come: what is in the way is a warning
        bottom = min(home[0], self.assumed_depth_m) if home[1] else home[0]
        if d > (limit := bottom - SEABED_CLEARANCE_M):
            what = (
                "에 육지가 있습니다" if bottom <= 0 else f"의 가장 얕은 곳이 {bottom:.0f} m입니다"
            )
            how = f"{limit:.0f} m보다 얕게 정하세요" if limit >= 1 else "0 m(수면)로 정하세요"
            raise ValueError(f"{target}: 귀환 경로{what}. {how}")
        return d

    # --- what lies under a route -----------------------------------------------------
    def _way_home(self, target: str) -> tuple[float, bool] | None:
        dr = self.engine.tracks[target].dr
        if dr.fix is None or dr.home is None:
            return None
        return self._least_water([dr.fix[:2], dr.home])

    def _least_water(
        self, points: list[Vec2], leave_out: list[Vec2] | None = None
    ) -> tuple[float, bool] | None:
        """Least charted depth along straight legs, and whether a part is not on the chart.
        `leave_out`: places a surface vehicle floats in anyway, such as its own quay."""
        if self.seabed_m is None:
            return None
        least, gaps = math.inf, False
        for (e0, n0), (e1, n1) in pairwise(points):
            steps = max(1, math.ceil(math.hypot(e1 - e0, n1 - n0) / ROUTE_STEP_M))
            for i in range(steps + 1):
                at = (e0 + (e1 - e0) * i / steps, n0 + (n1 - n0) * i / steps)
                if any(math.dist(at, x) < SHORE_M for x in leave_out or []):
                    continue
                d = self.seabed_m(*at)
                if d is None:
                    gaps = True
                else:
                    least = min(least, d)
        return least, gaps

    def route_warnings(self, p: Proposal) -> list[str]:
        """What the approver must know about the water on the routes that `p` orders, seen from
        where the vehicles are now."""
        if self.seabed_m is None or p.status != "OPEN":
            return []
        fixes = {c.target: self.engine.tracks[c.target].dr.fix for c in p.commands}
        key = {a: f and (round(f[0], -1), round(f[1], -1)) for a, f in fixes.items()}
        if (old := self._warned.get(p.proposal_id)) is not None and old[0] == key:
            return old[1]
        out: list[str] = []
        for c in p.commands:
            if c.type == "RETURN_HOME":
                out += self._return_warnings(c.target, c.params.get("depth_m"))
        for a in dict.fromkeys(c.target for c in p.commands if c.type == "ASSIGN_TASK"):
            lanes = [c for c in p.commands if c.target == a and c.type == "ASSIGN_TASK"]
            out += self._lane_warnings(a, lanes)
        self._warned[p.proposal_id] = (key, out)
        return out

    def _afloat(self, asset_id: str) -> list[Vec2]:
        dr = self.engine.tracks[asset_id].dr
        return [x for x in (dr.fix and dr.fix[:2], dr.home) if x is not None]

    def _return_warnings(self, target: str, depth_m: float | None) -> list[str]:
        dr, d = self.engine.tracks[target].dr, depth_m or 0.0
        if dr.fix is None or dr.home is None:
            return []
        points: list[Vec2] = [dr.fix[:2], dr.home]
        water = self._least_water(points, self._afloat(target) if d <= 0 else None)
        return [] if water is None else _say(f"{target} 귀환 길", *water, d)

    def _lane_warnings(self, asset_id: str, lanes: list[Command]) -> list[str]:
        if (d := self.travel_depth_m.get(asset_id)) is None:
            return []
        afloat = self._afloat(asset_id)
        idle = not any(
            t.assignee == asset_id and t.status in ("ASSIGNED", "ACTIVE")
            for t in self.tasks.values()
        )
        last = [afloat[0]] if idle and self.engine.tracks[asset_id].dr.fix is not None else []
        bad: dict[str, list[str]] = {}
        for c in lanes:
            lane: list[Vec2] = [(float(x[0]), float(x[1])) for x in c.params["lane"]]
            water = self._least_water([*last, *lane], afloat if d <= 0 else None)
            last = lane[-1:]
            for w in _say("", *water, d) if water is not None else []:
                bad.setdefault(w, []).append(str(c.params["task_id"]))
        return [f"{asset_id} 측선 {', '.join(ids)}{w}" for w, ids in bad.items()]

    def is_disarmed(self, asset_id: str) -> bool:
        """Only when the vehicle says so; not every vehicle reports it."""
        progress = self.engine.tracks[asset_id].last_values.get("task_progress", {})
        return progress.get("armed") == 0.0

    def is_stopped(self, asset_id: str) -> bool:
        """Does an operator's stop stand, or does the vehicle say that it holds?"""
        if self.engine.tracks[asset_id].dr.state == "HOLD" or self.is_disarmed(asset_id):
            return True
        last = self.gate.last_order(asset_id, in_force=True)
        return last is not None and last.type in STOPS

    def _drop_open_resume(self, target: str) -> None:
        """A resume that was asked for before the newest stop must not be approved after it."""
        for p in list(self.gate.proposals.values()):
            if p.status == "OPEN" and [(c.target, c.type) for c in p.commands] == [
                (target, "RESUME")
            ]:
                self.gate.expire(p.proposal_id, "새 정지·귀환 명령으로 취소")

    def command(
        self,
        target: str,
        type: str,
        params: dict[str, Any],
        risk: str,
        reason: str | None = None,
        actor: str = "system",
    ) -> Proposal:
        """Operator-initiated command, wrapped in a proposal so it goes through the gate."""
        cmd = Command(
            command_id=self._id(),
            target=target,
            type=type,
            params=params,
            expires_t=self.t + self.params.command_ttl_s,
        )
        p = Proposal(
            proposal_id=self._id(),
            reason=reason or f"운용자 명령: {type} → {target}",
            risk_level=risk,
            commands=[cmd],
        )
        self._proposal_born[p.proposal_id] = self.t
        return self.gate.propose(p, actor)

    # --- loop -------------------------------------------------------------------------
    def ingest(self, o: Observation) -> None:
        self.engine.ingest(o)

    def tick(self, t: float) -> None:
        self.t = t
        heard: list[str] = []
        for etype, payload in self.engine.tick(t):
            self.emit(etype, "system", payload)
            if etype == ev.OBSERVATION_RECEIVED:
                self._on_observation(Observation.model_validate(payload), heard)
            elif etype == ev.LOST_SUSPECTED:
                self._on_lost(str(payload["asset_id"]))
            elif etype == ev.FRESHNESS_CHANGED and payload["old"] == Freshness.LOST_SUSPECT:
                self._on_back(str(payload["asset_id"]))
        for aid in dict.fromkeys(heard):
            self.gate.on_contact(aid, t, self.link)
        self.gate.expire_queued(t)
        self._on_undelivered()
        for pid, born in self._proposal_born.items():
            if t - born > self.params.proposal_ttl_s:
                self.gate.expire(pid, "결정 시간 초과")
        for lost, pid in list(self._orphan_proposal.items()):
            if self.gate.proposals[pid].status != "OPEN":
                del self._orphan_proposal[lost]
        for lost in sorted(self._awaiting_candidates):
            if self._is_lost(lost) or self._never_received(lost):
                self._propose_orphans(lost)
            else:
                self._awaiting_candidates.discard(lost)

    def _is_lost(self, asset_id: str) -> bool:
        return self.engine.tracks[asset_id].freshness == Freshness.LOST_SUSPECT

    def _never_received(self, asset_id: str) -> bool:
        return any(self.tasks[t].assignee == asset_id for t in self._undelivered)

    def _on_undelivered(self) -> None:
        """An assignment that expired or failed: the vehicle does not have the lane, so the
        lane goes back to the operator instead of staying "assigned" for ever."""
        assets: set[str] = set()
        for c in self.gate.take_undelivered():
            task = self.tasks.get(str(c.params.get("task_id", "")))
            if c.type != "ASSIGN_TASK" or task is None or task.assignee != c.target:
                continue
            if task.status not in ("ASSIGNED", "ORPHANED"):
                continue
            if self.gate.holds_lane(c.target, task.task_id):
                continue
            self._undelivered.add(task.task_id)
            self._upsert_task(task.model_copy(update={"status": "ORPHANED"}))
            assets.add(c.target)
        for asset_id in sorted(assets):
            self._propose_orphans(asset_id)

    def report_problem(self, asset_id: str, reason: str) -> None:
        """Something the vehicle's adapter wants the operator to know (feed and audit log)."""
        self.emit(ev.VEHICLE_PROBLEM, "system", {"asset_id": asset_id, "reason": reason})

    def _on_observation(self, o: Observation, heard: list[str]) -> None:
        heard.append(o.asset_id)
        if o.kind == "ack":
            try:
                cid = uuid.UUID(str(o.value["command_id"]))
            except (KeyError, ValueError) as exc:
                self._reject(o, f"bad ack: {type(exc).__name__}: {exc}")
                return
            result = str(o.value.get("result", "ACKED"))
            if result in ("FAILED", "EXPIRED"):
                known = self.gate.on_refused(cid, result, str(o.value.get("reason", "")))
            else:
                known = self.gate.on_ack(cid)
            if not known:
                self._reject(o, f"ack for unknown command {cid}")
        elif o.kind == "task_progress":
            done = {d for d in str(o.value.get("done", "")).split(",") if d}
            current = str(o.value.get("task_id", ""))
            for tid in done:
                task = self.tasks.get(tid)
                if task is not None and task.status != "DONE":
                    self._undelivered.discard(tid)
                    self._upsert_task(task.model_copy(update={"status": "DONE"}))
                    self._withdraw_takeover_of(tid)
            # an adapter also names the next lane of a vehicle that has not started
            moving = str(o.value.get("state", "")) in ("TRANSIT", "ACTIVE")
            task = self.tasks.get(current) if moving else None
            if task is not None and task.status == "ASSIGNED" and task.assignee == o.asset_id:
                self._upsert_task(task.model_copy(update={"status": "ACTIVE"}))

    def _withdraw_takeover_of(self, task_id: str) -> None:
        """A lane on offer turns out to be finished: propose the others again without it."""
        for asset_id, pid in list(self._orphan_proposal.items()):
            plan = self._proposal_tasks[pid]
            if any(task.task_id == task_id for tasks in plan.values() for task in tasks):
                self.gate.expire(pid, f"{task_id} 완료 확인")
                del self._orphan_proposal[asset_id]
                self._awaiting_candidates.add(asset_id)

    def _reject(self, o: Observation, reason: str) -> None:
        self.emit(
            ev.INPUT_REJECTED,
            "system",
            {"asset_id": o.asset_id, "kind": o.kind, "obs_id": str(o.obs_id), "reason": reason},
        )

    def _on_lost(self, asset_id: str) -> None:
        for task in sorted(self.tasks.values(), key=lambda t: t.task_id):
            if task.assignee == asset_id and task.status in ("ASSIGNED", "ACTIVE"):
                self._upsert_task(task.model_copy(update={"status": "ORPHANED"}))
        self._propose_orphans(asset_id)

    def _propose_orphans(self, asset_id: str) -> Proposal | None:
        if asset_id in self._orphan_proposal:
            # one open takeover proposal per lost vehicle; lanes orphaned meanwhile are
            # proposed once that one closes
            self._awaiting_candidates.add(asset_id)
            return None
        orphans = [
            t
            for t in sorted(self.tasks.values(), key=lambda t: t.task_id)
            if t.assignee == asset_id and t.status == "ORPHANED"
        ]
        if not orphans:
            self._awaiting_candidates.discard(asset_id)
            return None
        lost = self._is_lost(asset_id)
        candidates = self._candidates(exclude=asset_id)
        if not candidates and not lost:
            candidates = self._candidates(exclude=None)  # nobody else: offer them to it again
        if not candidates:
            self._awaiting_candidates.add(asset_id)  # retried every tick
            return None
        self._awaiting_candidates.discard(asset_id)
        plan = reassign(orphans, candidates)
        why = "손실 의심" if lost else "레인을 받지 못함"
        p = self._propose_assignment(
            plan, f"{asset_id} {why} → 레인 {len(orphans)}개 재배정", cancel_from=asset_id
        )
        self._orphan_proposal[asset_id] = p.proposal_id
        return p

    def _on_back(self, asset_id: str) -> None:
        """A vehicle judged lost is heard again: whatever it still holds is its own again."""
        self._awaiting_candidates.discard(asset_id)
        pid = self._orphan_proposal.pop(asset_id, None)
        if pid is not None:
            self.gate.expire(pid, f"{asset_id} 통신 복구")
        for task in list(self.tasks.values()):
            if task.assignee != asset_id or task.status != "ORPHANED":
                continue
            if task.task_id not in self._undelivered:
                self._upsert_task(task.model_copy(update={"status": "ASSIGNED"}))
        if self._never_received(asset_id):
            self._propose_orphans(asset_id)

    def _candidates(self, exclude: str | None) -> list[Candidate]:
        """Healthy vehicles that can take lanes. Vehicles being heard (LIVE) come first;
        silent ones are used only when no vehicle is LIVE, since their commands would wait."""
        live = self._candidates_with(exclude, {Freshness.LIVE})
        return live or self._candidates_with(exclude, {Freshness.STALE, Freshness.OUT_OF_RANGE})

    def _candidates_with(self, exclude: str | None, allowed: set[Freshness]) -> list[Candidate]:
        out: list[Candidate] = []
        surveyors = {a for names in self._surveyors.values() for a in names}
        for aid, asset in sorted(self.assets.items()):
            if aid == exclude or not (asset.kind in ("AUV", "ROV") or aid in surveyors):
                continue
            tr = self.engine.tracks[aid]
            if tr.freshness not in allowed or tr.dr.fix is None:
                continue
            est = self.engine.estimate(aid, self.t)
            if est is None:
                continue
            pos = (est.position_enu_m[0], est.position_enu_m[1])
            work = 0.0
            for task in sorted(self.tasks.values(), key=lambda t: t.task_id):
                if task.assignee == aid and task.status in ("ASSIGNED", "ACTIVE"):
                    # for the lane it is on, count only what is left of it
                    rest = (
                        task.lane[tr.dr.wp_index :] if task.task_id == tr.dr.task_id else task.lane
                    )
                    if rest:
                        work += math.dist(pos, rest[0]) + lane_length(rest)
                        pos = rest[-1]
            speed = tr.dr.speed_mps or self.params.default_speed_mps
            out.append(Candidate(aid, pos, work, speed))
        return out
