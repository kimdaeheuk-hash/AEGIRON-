"""Test harness: run a scenario with lanes handed out at t=0."""

from __future__ import annotations

import uuid
from pathlib import Path

from adapters.sim import SimAdapter
from maios.mission.survey import lawnmower_lanes, split_contiguous
from maios.schema.models import Command, Task
from sim.scenario import load_scenario

SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"


def make_adapter(
    name: str = "auv2_failure", seed: int | None = None, **overrides: float
) -> SimAdapter:
    sc = load_scenario(SCENARIOS / f"{name}.yaml", seed=seed)
    for k, v in overrides.items():
        setattr(sc.world.comms, k, v)
    return SimAdapter(sc)


def initial_plan(adapter: SimAdapter) -> dict[str, list[Task]]:
    sc = adapter.scenario
    a = sc.area
    lanes = lawnmower_lanes("M1", a["e_min"], a["e_max"], a["n_min"], a["n_max"], sc.lane_spacing_m)
    return split_contiguous(lanes, sc.surveyors)


def assign_commands(plan: dict[str, list[Task]], t: float) -> list[Command]:
    cmds: list[Command] = []
    k = 0
    for asset, tasks in plan.items():
        for task in tasks:
            k += 1
            cmds.append(
                Command(
                    command_id=uuid.UUID(int=k),
                    target=asset,
                    type="ASSIGN_TASK",
                    params={"task_id": task.task_id, "lane": [list(p) for p in task.lane]},
                    expires_t=t + 600,
                )
            )
    return cmds


def deliver_all(adapter: SimAdapter, cmds: list[Command]) -> None:
    """Retry each command every second until it is SENT (test convenience, not the M4 queue)."""
    pending = list(cmds)
    for _ in range(120):
        pending = [c for c in pending if adapter.send_now(c).status != "SENT"]
        if not pending:
            return
        adapter.step(1.0)
    raise AssertionError(f"could not deliver {len(pending)} commands")


# --- M3: run the simulator into the state engine --------------------------------
import math  # noqa: E402
from collections.abc import Callable  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

from maios.schema.models import Asset  # noqa: E402
from maios.state.engine import EngineEvent, StateEngine  # noqa: E402
from maios.state.params import Coverage, StateParams  # noqa: E402


def engine_for(adapter: SimAdapter, params: StateParams | None = None) -> StateEngine:
    c = adapter.world.comms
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
    eng = StateEngine(cov, params)
    for v in adapter.world.vehicles.values():
        eng.register(Asset(asset_id=v.asset_id, kind=v.kind, adapter_id="sim"))  # type: ignore[arg-type]
    return eng


@dataclass
class Run:
    adapter: SimAdapter
    engine: StateEngine
    events: list[tuple[float, EngineEvent]] = field(default_factory=list)

    def of(self, etype: str) -> list[tuple[float, dict]]:  # type: ignore[type-arg]
        return [(t, p) for t, (et, p) in self.events if et == etype]


def run_scenario(
    seconds: int,
    adapter: SimAdapter | None = None,
    on_tick: Callable[[Run, float], None] | None = None,
    params: StateParams | None = None,
) -> Run:
    ad = adapter or make_adapter()
    eng = engine_for(ad, params)
    plan = initial_plan(ad)
    for tasks in plan.values():
        for task in tasks:
            eng.learn_task(task)
    run = Run(ad, eng)
    deliver = assign_commands(plan, 0.0)
    pending = list(deliver)
    while ad.world.t < seconds:
        pending = [c for c in pending if ad.send_now(c).status != "SENT"]
        for o in ad.step(1.0):
            eng.ingest(o)
        t = ad.world.t
        for e in eng.tick(t):
            run.events.append((t, e))
        if on_tick:
            on_tick(run, t)
    return run


def truth_error(run: Run, asset_id: str, t: float) -> tuple[float, float] | None:
    est = run.engine.estimate(asset_id, t)
    if est is None:
        return None
    v = run.adapter.world.vehicles[asset_id]
    e, n, _ = est.position_enu_m
    return math.hypot(v.e - e, v.n - n), est.radius95_m


# --- M4: the full core against the simulator --------------------------------------
from maios.core import Core  # noqa: E402


def core_for(adapter: SimAdapter) -> Core:
    eng = engine_for(adapter)  # reuse its coverage
    core = Core(coverage=eng.coverage, link=adapter)
    for v in adapter.world.vehicles.values():
        core.register(Asset(asset_id=v.asset_id, kind=v.kind, adapter_id="sim"))  # type: ignore[arg-type]
    return core


def run_core(
    core: Core,
    adapter: SimAdapter,
    until: float,
    on_tick: Callable[[Core, float], None] | None = None,
) -> None:
    while adapter.world.t < until:
        for o in adapter.step(1.0):
            core.ingest(o)
        core.tick(adapter.world.t)
        if on_tick:
            on_tick(core, adapter.world.t)


def open_proposals(core: Core) -> list:  # type: ignore[type-arg]
    return [p for p in core.gate.proposals.values() if p.status == "OPEN"]


def approve_all(core: Core, t: float) -> None:
    for p in open_proposals(core):
        role = "supervisor" if p.risk_level == "L3" else "operator"
        core.decide(p.proposal_id, "op1", role, "APPROVE")  # type: ignore[arg-type]
