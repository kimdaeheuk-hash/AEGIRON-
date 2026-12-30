"""Runtimes: something that feeds the core (simulator or vehicles) → core → event store.

`Runtime` is the base the API talks to. `SimRuntime` runs a scenario at a chosen speed;
`LiveRuntime` (maios/live.py) is fed by real or SITL vehicles on the wall clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from adapters.sim import SimAdapter
from maios.audit.store import EventStore, MemoryEventStore
from maios.core import Core
from maios.integration import CommandLink
from maios.schema import events as ev
from maios.schema.models import Asset, CommandType, Event, Proposal, Role
from maios.state.params import Coverage
from sim.scenario import load_scenario
from sim.world import seabed_depth_m

log = logging.getLogger("maios.runtime")
FEED_ROWS = 60

Listener = Callable[[], Awaitable[None]]


class Runtime:
    """What the API needs from a running system, whatever feeds it.

    The runtime owns the only Core instance. Every change to it (ticks and human
    decisions) happens under one asyncio lock, so the event log stays ordered.
    """

    mode = "sim"  # "sim" or "live": the console hides simulator-only controls for a live run
    name: str
    area: dict[str, float]
    core: Core

    def __init__(self, store: EventStore | None, speed: float) -> None:
        self.store: EventStore = store or MemoryEventStore()
        self._pending: deque[Event] = deque()  # not in the store yet
        self._feed: deque[Event] = deque(maxlen=FEED_ROWS)
        self.store_error: str | None = None  # shown on the console: the audit log is behind
        self.speed = speed
        self.paused = False
        self.lock = asyncio.Lock()
        self.listeners: set[Listener] = set()
        self._task: asyncio.Task[None] | None = None

    def _make_core(self, coverage: Coverage, link: CommandLink) -> Core:
        return Core(coverage=coverage, link=link, sink=self._on_event)

    def _on_event(self, e: Event) -> None:
        self._pending.append(e)
        if self._in_feed(e):
            self._feed.append(e)

    async def _flush(self) -> None:
        """Write new events to the store. If it fails they stay queued, in order, and the next
        flush tries again: a database outage stops neither the run nor leaves a gap."""
        try:
            if self.store_error is not None:  # was the last one written although it "failed"?
                last = await self.store.last_seq()
                while self._pending and self._pending[0].seq <= last:
                    self._pending.popleft()
            while self._pending:
                e = self._pending[0]
                await self.store.append(e.type, e.actor, e.payload, e.t)
                self._pending.popleft()
        except Exception as exc:
            if self.store_error is None:
                log.exception("event store failed; %d events are waiting", len(self._pending))
            self.store_error = f"{type(exc).__name__}: {exc}"
            return
        if self.store_error is not None:
            log.warning("event store is back")
            self.store_error = None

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

    async def repropose_plan(self) -> str | None:
        async with self.lock:
            p = self.core.repropose_plan()
            await self._flush()
        await self._notify()
        return None if p is None else str(p.proposal_id)

    async def order(
        self, asset_id: str, type: CommandType, user: str, depth_m: float | None = None
    ) -> Proposal:
        async with self.lock:
            p = self.core.order(asset_id, type, user, depth_m)
            await self._flush()
        await self._notify()
        return p

    async def flush_initial(self) -> None:
        async with self.lock:
            await self._flush()
        if self.store_error is not None:
            raise RuntimeError(f"the event store does not work: {self.store_error}")

    async def control(self, speed: float | None, paused: bool | None) -> None:
        """Simulation controls; pushed to every console, also when the clock stands still."""
        if speed is not None:
            self.speed = speed
        if paused is not None:
            self.paused = paused
        await self._notify()

    async def _notify(self) -> None:
        for fn in list(self.listeners):
            with contextlib.suppress(Exception):
                await fn()

    # --- live loop ----------------------------------------------------------------
    async def _loop(self) -> None:
        raise NotImplementedError

    async def _run(self) -> None:
        """Keep the loop going: one bad cycle must not freeze the picture for good."""
        while True:
            try:
                await self._loop()
            except Exception:
                log.exception("the run loop failed; starting it again")
                await asyncio.sleep(1.0)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def aclose(self) -> None:
        """Stop the loop, write what is still queued, release whatever feeds the core."""
        await self.stop()
        async with self.lock:
            await self._flush()

    # --- views ----------------------------------------------------------------------
    def seabed(self) -> dict[str, Any]:
        raise NotImplementedError

    def _truth(self) -> dict[str, Any] | None:
        """Simulator ground truth, for runtimes that have one."""
        return None

    # Frequent bookkeeping events (every observation, every lane upsert, every command state
    # change) stay in the log but would bury what an operator wants to read in the live feed.
    _FEED_HIDDEN = frozenset(
        {"OBSERVATION_RECEIVED", "ESTIMATE_UPDATED", "TASK_UPSERTED", "COMMAND_UPDATED"}
    )

    def _in_feed(self, e: Event) -> bool:
        if e.type == ev.COMMAND_UPDATED:  # only the ones that went wrong
            return e.payload["delivery"] in ("FAILED", "EXPIRED")
        return e.type not in self._FEED_HIDDEN

    def _recent_events(self) -> list[dict[str, Any]]:
        """The latest events worth showing an operator, oldest first."""
        out: list[dict[str, Any]] = []
        for e in self._feed:
            p = e.payload
            detail = p.get("new") or p.get("decision") or p.get("reason") or p.get("silent_s")
            if e.type == ev.COMMAND_UPDATED:
                what = " ".join(filter(None, (p["type"], p["params"].get("task_id"))))
                detail = f"{what}: {p['detail']}"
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
        return out

    def snapshot(self, truth: bool = False) -> dict[str, Any]:
        core, t = self.core, self.core.t
        assets = []
        for aid, asset in sorted(core.assets.items()):
            tr = core.engine.tracks[aid]
            est = core.engine.estimate(aid, t)
            lv = tr.last_values
            order = core.gate.last_order(aid)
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
                "stopped": core.is_stopped(aid),
                "disarmed": core.is_disarmed(aid),
                "return_depth_m": core.return_depth_m.get(aid),
                "order": None
                if order is None
                else {"type": order.type, "delivery": order.delivery, "detail": order.detail},
                "water_temp_c": lv.get("water_temp", {}).get("c"),
            }
            assets.append(row)
        snap: dict[str, Any] = {
            "t": t,
            "seq": core.last_seq,
            "speed": self.speed,
            "paused": self.paused,
            "store_error": self.store_error,
            "scenario": self.name,
            "mode": self.mode,
            "area": self.area,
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
                            "detail": core.gate.commands.get(c.command_id, c).detail,
                        }
                        for c in p.commands
                    ],
                }
                for p in core.gate.proposals.values()
            ],
            "events": self._recent_events(),
        }
        if truth and (gt := self._truth()) is not None:
            snap["sim_truth"] = gt
        return snap


SIM_RETURN_DEPTH_M = 5.0  # no ships in the simulated area; a live run must configure its own


class SimRuntime(Runtime):
    def __init__(
        self,
        scenario_path: str | Path,
        store: EventStore | None = None,
        speed: float = 10.0,
        step_s: float = 1.0,
    ) -> None:
        super().__init__(store, speed)
        self.scenario = load_scenario(scenario_path)
        self.name = self.scenario.name
        self.area = self.scenario.area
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
        self.core = self._make_core(cov, self.adapter)
        self.step_s = step_s
        for v in self.scenario.world.vehicles.values():
            self.core.register(Asset(asset_id=v.asset_id, kind=v.kind, adapter_id="sim"))
            if v.kind in ("AUV", "ROV"):
                self.core.return_depth_m[v.asset_id] = SIM_RETURN_DEPTH_M
        self.core.seabed_m = seabed_depth_m
        sc = self.scenario
        self.core.plan_survey("M1", sc.area, sc.lane_spacing_m, sc.surveyors)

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

    async def _loop(self) -> None:
        while True:
            speed = self.speed  # may be changed from the API at any await below
            if self.paused or speed <= 0:
                await asyncio.sleep(0.1)
                continue
            # aim for ~10 updates per real second; each covers speed/10 sim seconds
            sim_chunk = max(self.step_s, speed / 10.0)
            await self.advance(sim_chunk)
            await asyncio.sleep(sim_chunk / speed)

    def seabed(self) -> dict[str, Any]:
        return depth_profile(self.scenario.area)

    def _truth(self) -> dict[str, Any] | None:
        return {
            aid: {"e": round(v.e, 1), "n": round(v.n, 1), "u": round(v.u, 1), "failed": v.failed}
            for aid, v in self.scenario.world.vehicles.items()
        }


def depth_profile(
    scenario_area: dict[str, float], step: float = 40.0, flat_m: float | None = None
) -> dict[str, Any]:
    """Seabed grid for the console's 3D view. The sim world's chart, or a flat bottom of
    `flat_m` metres where no chart is known (live runs)."""
    e0, e1 = scenario_area["e_min"] - 200, scenario_area["e_max"] + 200
    n0, n1 = scenario_area["n_min"] - 300, scenario_area["n_max"] + 200
    ne = int(math.ceil((e1 - e0) / step)) + 1
    nn = int(math.ceil((n1 - n0) / step)) + 1
    rows = [
        [
            round(flat_m if flat_m is not None else seabed_depth_m(e0 + i * step, n0 + j * step), 2)
            for i in range(ne)
        ]
        for j in range(nn)
    ]
    return {"e0": e0, "n0": n0, "step": step, "ne": ne, "nn": nn, "depth_m": rows}
