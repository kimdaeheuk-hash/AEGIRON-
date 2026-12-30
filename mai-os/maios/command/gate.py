"""Proposals, human approval and per-vehicle dispatch queues.

Nothing reaches a vehicle unless its proposal was approved by a role allowed for
its risk level (L0/L1 need no approval). Approved commands wait in a queue per
vehicle and are attempted only when that vehicle is heard from, because an
acoustic modem can only answer inside a contact window.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from maios.command.policy import ORDER_RISK, STOPS, can_decide
from maios.integration import CommandLink
from maios.schema import events as ev
from maios.schema.models import Approval, Command, Proposal, RiskLevel, Role

Emit = Callable[[str, str, dict[str, object]], None]
IdFactory = Callable[[], uuid.UUID]

NEEDS_APPROVAL: frozenset[RiskLevel] = frozenset({"L2", "L3"})


NOT_REACHED = "유효 시간 안에 기체에 전달하지 못함"
REPLACED = "더 새로운 정지·귀환·재개 명령으로 대체됨"


class DecisionError(PermissionError):
    """Raised for a decision on a closed proposal or by a role not allowed to make it."""


@dataclass
class CommandGate:
    emit: Emit
    new_id: IdFactory = uuid.uuid4  # the core injects a deterministic factory
    proposals: dict[uuid.UUID, Proposal] = field(default_factory=dict)
    queues: dict[str, list[Command]] = field(default_factory=dict)
    commands: dict[uuid.UUID, Command] = field(default_factory=dict)
    _undelivered: list[Command] = field(default_factory=list)  # EXPIRED/FAILED, not yet taken

    # --- proposals -----------------------------------------------------------
    def propose(self, p: Proposal, actor: str = "system") -> Proposal:
        self.proposals[p.proposal_id] = p
        self.emit(ev.PROPOSAL_CREATED, actor, p.model_dump(mode="json"))
        if p.risk_level not in NEEDS_APPROVAL:
            # low risk: released at once and closed, so it can never be approved or expired later
            p = p.model_copy(update={"status": "APPROVED", "reason": f"{p.reason} · 자동 허용"})
            self.proposals[p.proposal_id] = p
            self.emit(ev.PROPOSAL_UPDATED, "system", p.model_dump(mode="json"))
            self._release(p)
        return p

    def decide(
        self,
        proposal_id: uuid.UUID,
        user: str,
        role: Role,
        decision: str,
        seen_state_ref: int,
        waited_s: float = 0.0,
    ) -> Approval:
        """waited_s: how long the proposal was open. The commands' time to live starts at the
        approval, or a late approval would release commands that have already expired."""
        p = self.proposals.get(proposal_id)
        if p is None:
            raise DecisionError(f"unknown proposal {proposal_id}")
        if p.status != "OPEN":
            raise DecisionError(f"proposal is {p.status}, not OPEN")
        if not can_decide(role, p.risk_level):
            raise DecisionError(f"role {role!r} may not decide a {p.risk_level} proposal")
        a = Approval(
            approval_id=self.new_id(),
            proposal_id=proposal_id,
            user=user,
            role=role,
            decision=decision,
            seen_state_ref=seen_state_ref,
        )
        self.emit(ev.PROPOSAL_DECIDED, user, a.model_dump(mode="json"))
        status = "APPROVED" if decision == "APPROVE" else "REJECTED"
        self.proposals[proposal_id] = p.model_copy(update={"status": status})
        if status == "APPROVED":
            self._release(p, waited_s)
        return a

    def expire(self, proposal_id: uuid.UUID, reason: str) -> None:
        p = self.proposals[proposal_id]
        if p.status != "OPEN":
            return
        p = p.model_copy(update={"status": "EXPIRED", "reason": f"{p.reason} · {reason}"})
        self.proposals[proposal_id] = p
        self.emit(ev.PROPOSAL_UPDATED, "system", p.model_dump(mode="json"))

    def _release(self, p: Proposal, waited_s: float = 0.0) -> None:
        for c in p.commands:
            if waited_s > 0:
                c = c.model_copy(update={"expires_t": c.expires_t + waited_s})
            self.commands[c.command_id] = c
            q = self.queues.setdefault(c.target, [])
            if c.type in ORDER_RISK:
                # an older order that never went out must not follow the new one and undo it
                for old in [x for x in q if x.type in ORDER_RISK]:
                    self._set(old, "EXPIRED", REPLACED)
                    q.remove(old)
            if c.type in STOPS:
                q.insert(0, c)  # before everything else that is waiting
            else:
                q.append(c)
            self.emit(ev.COMMAND_UPDATED, "system", c.model_dump(mode="json"))

    # --- delivery ------------------------------------------------------------
    def _set(self, c: Command, delivery: str, detail: str = "") -> Command:
        c = c.model_copy(update={"delivery": delivery, "detail": detail})
        self.commands[c.command_id] = c
        if delivery in ("EXPIRED", "FAILED"):
            self._undelivered.append(c)
        self.emit(ev.COMMAND_UPDATED, "system", c.model_dump(mode="json"))
        return c

    def on_contact(self, asset_id: str, t: float, link: CommandLink) -> None:
        """The vehicle was just heard: try to hand over everything queued for it, in order."""
        keep: list[Command] = []
        for c in self.queues.get(asset_id, []):
            if self.commands[c.command_id].delivery != "QUEUED":
                continue  # already acknowledged through another path: never resend
            if t > c.expires_t:
                self._set(c, "EXPIRED", NOT_REACHED)
                continue
            result = link.send_now(c)
            if result.status == "SENT":
                self._set(c, "SENT")
            elif result.status == "EXPIRED":
                self._set(c, "EXPIRED", NOT_REACHED)
            elif result.permanent:
                self._set(c, "FAILED", result.detail)
            else:
                keep.append(c)  # unreachable or lost packet: retry at the next contact
        self.queues[asset_id] = keep

    def expire_queued(self, t: float) -> None:
        for aid, q in self.queues.items():
            alive = []
            for c in q:
                if t > c.expires_t:
                    self._set(c, "EXPIRED", NOT_REACHED)
                else:
                    alive.append(c)
            self.queues[aid] = alive

    def on_ack(self, command_id: uuid.UUID) -> bool:
        """Close a command the vehicle confirmed. Returns False for an unknown id."""
        c = self.commands.get(command_id)
        if c is None:
            return False
        if c.delivery in ("SENT", "QUEUED"):
            self._set(c, "ACKED")
            q = self.queues.get(c.target, [])
            self.queues[c.target] = [x for x in q if x.command_id != command_id]
        return True

    def on_refused(self, command_id: uuid.UUID, delivery: str, reason: str) -> bool:
        """The vehicle (or its adapter) could not carry out a command it had been handed."""
        c = self.commands.get(command_id)
        if c is None:
            return False
        if c.delivery in ("SENT", "QUEUED"):
            self._set(c, delivery, reason)
            q = self.queues.get(c.target, [])
            self.queues[c.target] = [x for x in q if x.command_id != command_id]
        return True

    def last_order(self, target: str, in_force: bool = False) -> Command | None:
        """The latest HOLD, RETURN_HOME or RESUME released to this vehicle.
        in_force: skip those that were refused or expired; the one before them still stands."""
        for c in reversed(self.commands.values()):
            if c.target == target and c.type in ORDER_RISK:
                if in_force and c.delivery in ("FAILED", "EXPIRED"):
                    continue
                return c
        return None

    def take_undelivered(self) -> list[Command]:
        """Commands that ended EXPIRED or FAILED since the last call."""
        out, self._undelivered = self._undelivered, []
        return out

    def holds_lane(self, target: str, task_id: str) -> bool:
        """Does the vehicle have this lane, or will it get it, as far as the commands say?"""
        holds = False
        for c in self.commands.values():
            if c.target != target or c.params.get("task_id") != task_id:
                continue
            if c.delivery in ("QUEUED", "SENT", "ACKED"):
                holds = c.type == "ASSIGN_TASK"
        return holds
