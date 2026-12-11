"""Run a scenario live: simulator → core → event store, at a chosen speed.

The runtime owns the only Core instance. Every change to it (ticks and human
decisions) happens under one asyncio lock, so the event log stays ordered.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from adapters.sim import SimAdapter
from maios.audit.store import EventStore, MemoryEventStore
from maios.core import Core
from maios.schema.models import Asset, Event, Role
from maios.state.params import Coverage
from sim.scenario import load_scenario

Listener = Callable[[], Awaitable[None]]


class SimRuntime:
    def __init__(
        self,
        scenario_path: str | Path,
        store: EventStore | None = None,
        speed: float = 10.0,
        step_s: float = 1.0,
    ) -> None:
        self.scenario = load_scenario(scenario_path)
        self.adapter = SimAdapter(self.scenario)
        c = self.scenario.world.comms
        cov = Coverage(
            station_e=c.station_e,
            station_n=c.station_n,
            range_m={
                "AUV": c.acoustic_range_m,
                "ROV": c.acoustic_range_m,
                "USV": c.rf_range_m,
                "BUOY": c.rf_range_m,
            },
        )
        self.store: EventStore = store or MemoryEventStore()
        self._pending: list[Event] = []
        self.core = Core(coverage=cov, link=self.adapter, sink=self._pending.append)
        self.speed = speed
        self.step_s = step_s
        self.paused = False
        self.lock = asyncio.Lock()
        self.listeners: set[Listener] = set()
        self._task: asyncio.Task[None] | None = None
        for v in self.scenario.world.vehicles.values():
            self.core.register(Asset(asset_id=v.asset_id, kind=v.kind, adapter_id="sim"))
        sc = self.scenario
        self.core.plan_survey("M1", sc.area, sc.lane_spacing_m, sc.surveyors)

    # --- stepping ----------------------------------------------------------------
    async def _flush(self) -> None:
        batch, self._pending[:] = list(self._pending), []
        for e in batch:
            await self.store.append(e.type, e.actor, e.payload, e.t)

    async def advance(self, seconds: float) -> None:
        """Step the world forward (used by the loop and by tests)."""
        steps = max(1, round(seconds / self.step_s))
        async with self.lock:
            for _ in range(steps):
                for o in self.adapter.step(self.step_s):
                    self.core.ingest(o)
                self.core.tick(self.adapter.world.t)
            await self._flush()
        await self._notify()

    async def decide(
        self, proposal_id: uuid.UUID, user: str, role: Role, decision: str, seen: int | None
    ) -> None:
        async with self.lock:
            self.core.decide(proposal_id, user, role, decision, seen_state_ref=seen)
            await self._flush()
        await self._notify()

    async def reassign_orphans(self, asset_id: str) -> str | None:
        async with self.lock:
            p = self.core.reassign_orphans(asset_id)
            await self._flush()
        await self._notify()
        return None if p is None else str(p.proposal_id)

    async def flush_initial(self) -> None:
        async with self.lock:
            await self._flush()

    async def _notify(self) -> None:
        for fn in list(self.listeners):
            with contextlib.suppress(Exception):
                await fn()

    # --- live loop ----------------------------------------------------------------
    async def _loop(self) -> None:
        while True:
            if self.paused or self.speed <= 0:
                await asyncio.sleep(0.1)
                continue
            # aim for ~10 updates per real second; each covers speed/10 sim seconds
            sim_chunk = max(self.step_s, self.speed / 10.0)
            await self.advance(sim_chunk)
            await asyncio.sleep(sim_chunk / self.speed)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    # Frequent bookkeeping events (every observation, every lane upsert, every command state
    # change) stay in the log but would bury what an operator wants to read in the live feed.
    _FEED_HIDDEN = frozenset(
        {"OBSERVATION_RECEIVED", "ESTIMATE_UPDATED", "TASK_UPSERTED", "COMMAND_UPDATED"}
    )

    def _recent_events(self, limit: int = 60) -> list[dict[str, Any]]:
        """The latest events worth showing an operator, oldest first."""
        out: list[dict[str, Any]] = []
        for e in reversed(self.core.events):
            if e.type in self._FEED_HIDDEN:
                continue
            p = e.payload
            detail = p.get("new") or p.get("decision") or p.get("reason") or p.get("silent_s")
            out.append(
                {
                    "seq": e.seq,
                    "t": e.t,
                    "type": e.type,
                    "actor": e.actor,
                    "asset_id": p.get("asset_id") or p.get("target"),
                    "detail": None if detail is None else str(detail),
                }
            )
            if len(out) >= limit:
                break
        out.reverse()
        return out

    # --- views ----------------------------------------------------------------------
    def snapshot(self, truth: bool = False) -> dict[str, Any]:
        core, t = self.core, self.core.t
        assets = []
        for aid, asset in sorted(core.assets.items()):
            tr = core.engine.tracks[aid]
            est = core.engine.estimate(aid, t)
            lv = tr.last_values
            row: dict[str, Any] = {
                "asset_id": aid,
                "kind": asset.kind,
                "freshness": None if tr.freshness is None else str(tr.freshness),
                "age_s": None if tr.last_contact_t is None else round(t - tr.last_contact_t, 1),
                "est": None
                if est is None
                else {
                    "e": round(est.position_enu_m[0], 1),
                    "n": round(est.position_enu_m[1], 1),
                    "u": round(est.position_enu_m[2], 1),
                    "r95": round(est.radius95_m, 1),
                },
                "battery_pct": lv.get("battery", {}).get("pct"),
                "speed_mps": lv.get("speed", {}).get("mps"),
                "heading_deg": lv.get("heading", {}).get("deg"),
                "depth_m": lv.get("depth", {}).get("m"),
                "state": tr.dr.state,
                "task_id": tr.dr.task_id,
                "wp_index": tr.dr.wp_index,
                "water_temp_c": lv.get("water_temp", {}).get("c"),
            }
            assets.append(row)
        snap: dict[str, Any] = {
            "t": t,
            "seq": core.last_seq,
            "speed": self.speed,
            "paused": self.paused,
            "scenario": self.scenario.name,
            "area": self.scenario.area,
            "coverage": {
                "station_e": core.coverage.station_e,
                "station_n": core.coverage.station_n,
                "range_m": core.coverage.range_m,
            },
            "assets": assets,
            "tasks": [
                {"task_id": k, "assignee": v.assignee, "status": v.status, "lane": v.lane}
                for k, v in sorted(core.tasks.items())
            ],
            "proposals": [
                {
                    "proposal_id": str(p.proposal_id),
                    "reason": p.reason,
                    "risk_level": p.risk_level,
                    "status": p.status,
                    "created_t": core._proposal_born.get(p.proposal_id),
                    "commands": [
                        {
                            "target": c.target,
                            "type": c.type,
                            "task_id": c.params.get("task_id"),
                            "delivery": core.gate.commands.get(c.command_id, c).delivery,
                        }
                        for c in p.commands
                    ],
                }
                for p in core.gate.proposals.values()
            ],
            "events": self._recent_events(),
        }
        if truth:
            snap["sim_truth"] = {
                aid: {
                    "e": round(v.e, 1),
                    "n": round(v.n, 1),
                    "u": round(v.u, 1),
                    "failed": v.failed,
                }
                for aid, v in self.scenario.world.vehicles.items()
            }
        return snap


def depth_profile(scenario_area: dict[str, float], step: float = 40.0) -> dict[str, Any]:
    """Seabed grid for the console's 3D view (sim world, shared like a chart)."""
    from sim.world import seabed_depth_m

    e0, e1 = scenario_area["e_min"] - 200, scenario_area["e_max"] + 200
    n0, n1 = scenario_area["n_min"] - 300, scenario_area["n_max"] + 200
    ne = int(math.ceil((e1 - e0) / step)) + 1
    nn = int(math.ceil((n1 - n0) / step)) + 1
    rows = [
        [round(seabed_depth_m(e0 + i * step, n0 + j * step), 2) for i in range(ne)]
        for j in range(nn)
    ]
    return {"e0": e0, "n0": n0, "step": step, "ne": ne, "nn": nn, "depth_m": rows}
