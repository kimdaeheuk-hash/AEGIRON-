"""Rebuild the operator's world view from the event log.

The world view is a pure function of the events: replaying the same log always
gives the same result, and replaying up to time t gives what was known at t.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from maios.schema import events as ev
from maios.schema.models import (
    Approval,
    Asset,
    Command,
    Event,
    Freshness,
    Observation,
    Proposal,
    StateEstimate,
    Task,
)


@dataclass
class WorldView:
    t: float = 0.0
    last_seq: int = 0
    assets: dict[str, Asset] = field(default_factory=dict)
    last_obs: dict[str, dict[str, Observation]] = field(default_factory=dict)
    estimates: dict[str, StateEstimate] = field(default_factory=dict)
    freshness: dict[str, Freshness] = field(default_factory=dict)
    tasks: dict[str, Task] = field(default_factory=dict)
    proposals: dict[str, Proposal] = field(default_factory=dict)
    approvals: list[Approval] = field(default_factory=list)
    commands: dict[str, Command] = field(default_factory=dict)
    unknown_events: int = 0

    def snapshot(self) -> dict[str, Any]:
        """Plain JSON-able dump, for comparison and for the API."""
        return {
            "t": self.t,
            "last_seq": self.last_seq,
            "assets": {k: v.model_dump(mode="json") for k, v in sorted(self.assets.items())},
            "last_obs": {
                a: {k: o.model_dump(mode="json") for k, o in sorted(d.items())}
                for a, d in sorted(self.last_obs.items())
            },
            "estimates": {k: v.model_dump(mode="json") for k, v in sorted(self.estimates.items())},
            "freshness": {k: str(v) for k, v in sorted(self.freshness.items())},
            "tasks": {k: v.model_dump(mode="json") for k, v in sorted(self.tasks.items())},
            "proposals": {k: v.model_dump(mode="json") for k, v in sorted(self.proposals.items())},
            "approvals": [a.model_dump(mode="json") for a in self.approvals],
            "commands": {k: v.model_dump(mode="json") for k, v in sorted(self.commands.items())},
            "unknown_events": self.unknown_events,
        }


Reducer = Callable[[WorldView, Event], None]


def _asset(w: WorldView, e: Event) -> None:
    a = Asset.model_validate(e.payload)
    w.assets[a.asset_id] = a


def _obs(w: WorldView, e: Event) -> None:
    o = Observation.model_validate(e.payload)
    w.last_obs.setdefault(o.asset_id, {})[o.kind] = o


def _estimate(w: WorldView, e: Event) -> None:
    s = StateEstimate.model_validate(e.payload)
    w.estimates[s.asset_id] = s


def _fresh(w: WorldView, e: Event) -> None:
    w.freshness[str(e.payload["asset_id"])] = Freshness(e.payload["new"])


def _task(w: WorldView, e: Event) -> None:
    t = Task.model_validate(e.payload)
    w.tasks[t.task_id] = t


def _proposal(w: WorldView, e: Event) -> None:
    p = Proposal.model_validate(e.payload)
    w.proposals[str(p.proposal_id)] = p


def _decided(w: WorldView, e: Event) -> None:
    a = Approval.model_validate(e.payload)
    w.approvals.append(a)
    key = str(a.proposal_id)
    if key in w.proposals:
        status = "APPROVED" if a.decision == "APPROVE" else "REJECTED"
        w.proposals[key] = w.proposals[key].model_copy(update={"status": status})


def _command(w: WorldView, e: Event) -> None:
    c = Command.model_validate(e.payload)
    w.commands[str(c.command_id)] = c


REDUCERS: dict[str, Reducer] = {
    ev.ASSET_REGISTERED: _asset,
    ev.OBSERVATION_RECEIVED: _obs,
    ev.ESTIMATE_UPDATED: _estimate,
    ev.FRESHNESS_CHANGED: _fresh,
    ev.TASK_UPSERTED: _task,
    ev.PROPOSAL_CREATED: _proposal,
    ev.PROPOSAL_DECIDED: _decided,
    ev.COMMAND_UPDATED: _command,
}


def apply(w: WorldView, e: Event) -> None:
    reducer = REDUCERS.get(e.type)
    if reducer is None:
        w.unknown_events += 1  # forward compatible: newer event types are skipped
    else:
        reducer(w, e)
    w.t = e.t
    w.last_seq = e.seq


def replay(
    events: Iterable[Event], until_t: float | None = None, until_seq: int | None = None
) -> WorldView:
    w = WorldView()
    for e in events:
        if until_t is not None and e.t > until_t:
            break
        if until_seq is not None and e.seq > until_seq:
            break
        apply(w, e)
    return w
