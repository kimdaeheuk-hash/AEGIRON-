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
from typing import Any

from maios.command.gate import CommandGate
from maios.fleet.allocate import Candidate, lane_length, reassign
from maios.integration import CommandLink
from maios.mission.survey import lawnmower_lanes, split_contiguous
from maios.schema import events as ev
from maios.schema.models import (
    Asset,
    Command,
    Event,
    Freshness,
    Observation,
    Proposal,
    Role,
    Task,
)
from maios.state.engine import StateEngine
from maios.state.params import Coverage, StateParams

Sink = Callable[[Event], None]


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
        self.gate = CommandGate(self._emit_system)
        self.assets: dict[str, Asset] = {}
        self.tasks: dict[str, Task] = {}
        self._orphan_proposal: dict[str, uuid.UUID] = {}  # lost asset -> open proposal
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
        lanes = lawnmower_lanes(
            mission_id, area["e_min"], area["e_max"], area["n_min"], area["n_max"], spacing_m
        )
        for task in lanes:
            self._upsert_task(task)
        plan = split_contiguous(lanes, surveyors)
        return self._propose_assignment(plan, f"{mission_id}: 초기 레인 배정", cancel_from=None)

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
            for tasks in plan.values():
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
    def decide(self, proposal_id: uuid.UUID, user: str, role: Role, decision: str) -> None:
        self.gate.decide(proposal_id, user, role, decision, seen_state_ref=self.last_seq)
        if decision == "APPROVE":
            for tasks in self._proposal_tasks.get(proposal_id, {}).values():
                for task in tasks:
                    self._upsert_task(task)
        for lost, pid in list(self._orphan_proposal.items()):
            if pid == proposal_id:
                del self._orphan_proposal[lost]

    def command(self, target: str, type: str, params: dict[str, Any], risk: str) -> Proposal:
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
            reason=f"운용자 명령: {type} → {target}",
            risk_level=risk,
            commands=[cmd],
        )
        self._proposal_born[p.proposal_id] = self.t
        return self.gate.propose(p)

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
            elif etype == ev.FRESHNESS_CHANGED and payload["new"] == Freshness.LIVE:
                self._on_back(str(payload["asset_id"]))
        for aid in dict.fromkeys(heard):
            self.gate.on_contact(aid, t, self.link)
        self.gate.expire_queued(t)
        for pid, born in self._proposal_born.items():
            if t - born > self.params.proposal_ttl_s:
                self.gate.expire(pid, "결정 시간 초과")

    def _on_observation(self, o: Observation, heard: list[str]) -> None:
        heard.append(o.asset_id)
        if o.kind == "ack":
            self.gate.on_ack(str(o.value["command_id"]))
        elif o.kind == "task_progress":
            done = {d for d in str(o.value.get("done", "")).split(",") if d}
            current = str(o.value.get("task_id", ""))
            for tid in done:
                task = self.tasks.get(tid)
                if task is not None and task.status != "DONE":
                    self._upsert_task(task.model_copy(update={"status": "DONE"}))
            task = self.tasks.get(current)
            if task is not None and task.status == "ASSIGNED" and task.assignee == o.asset_id:
                self._upsert_task(task.model_copy(update={"status": "ACTIVE"}))

    def _on_lost(self, asset_id: str) -> None:
        orphans = [
            t
            for t in sorted(self.tasks.values(), key=lambda t: t.task_id)
            if t.assignee == asset_id and t.status in ("ASSIGNED", "ACTIVE")
        ]
        if not orphans:
            return
        for task in orphans:
            self._upsert_task(task.model_copy(update={"status": "ORPHANED"}))
        candidates = self._candidates(exclude=asset_id)
        if not candidates:
            return
        plan = reassign([self.tasks[t.task_id] for t in orphans], candidates)
        p = self._propose_assignment(
            plan, f"{asset_id} 손실 의심 → 레인 {len(orphans)}개 재배정", cancel_from=asset_id
        )
        self._orphan_proposal[asset_id] = p.proposal_id

    def _on_back(self, asset_id: str) -> None:
        """A vehicle judged lost was heard again before anyone decided: undo the orphaning."""
        pid = self._orphan_proposal.pop(asset_id, None)
        if pid is None:
            return
        self.gate.expire(pid, f"{asset_id} 통신 복구")
        for task in list(self.tasks.values()):
            if task.assignee == asset_id and task.status == "ORPHANED":
                self._upsert_task(task.model_copy(update={"status": "ASSIGNED"}))

    def _candidates(self, exclude: str) -> list[Candidate]:
        out: list[Candidate] = []
        for aid, asset in sorted(self.assets.items()):
            if aid == exclude or asset.kind not in ("AUV", "ROV"):
                continue
            tr = self.engine.tracks[aid]
            if tr.freshness in (None, Freshness.LOST_SUSPECT) or tr.dr.fix is None:
                continue
            est = self.engine.estimate(aid, self.t)
            if est is None:
                continue
            pos = (est.position_enu_m[0], est.position_enu_m[1])
            work = 0.0
            for task in sorted(self.tasks.values(), key=lambda t: t.task_id):
                if task.assignee == aid and task.status in ("ASSIGNED", "ACTIVE"):
                    work += math.dist(pos, task.lane[0]) + lane_length(task.lane)
                    pos = task.lane[-1]
            speed = tr.dr.speed_mps or self.params.default_speed_mps
            out.append(Candidate(aid, pos, work, speed))
        return out
