"""LiveRuntime: real or SITL vehicles over MAVLink, on the wall clock.

Same core, same API, same console as the simulator run. What differs: observations come from
MavlinkAdapter, time is real (seconds since start), and there is no ground truth or speed-up.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from adapters.mavlink.adapter import ConnectionFactory, MavlinkAdapter, VehicleConfig
from adapters.mavlink.geo import LocalFrame
from maios.audit.store import EventStore
from maios.chart import ChartConfig, load_chart, profile
from maios.clock import Clock, ElapsedClock
from maios.runtime import Runtime
from maios.schema.models import Asset
from maios.state.params import Coverage


@dataclass(frozen=True)
class LiveConfig:
    name: str
    origin: tuple[float, float]  # lat, lon of the local ENU frame
    vehicles: list[VehicleConfig]
    station: tuple[float, float] = (0.0, 0.0)
    range_m: dict[str, float] = field(
        default_factory=lambda: {"AUV": 800.0, "ROV": 800.0, "USV": 5000.0, "BUOY": 5000.0}
    )
    area: dict[str, float] | None = None
    lane_spacing_m: float = 60.0
    surveyors: list[str] = field(default_factory=list)
    flat_depth_m: float = 30.0  # assumed where there is no chart
    chart: ChartConfig | None = None

    def __post_init__(self) -> None:
        ids = [v.asset_id for v in self.vehicles]
        if twice := sorted({a for a in ids if ids.count(a) > 1}):
            raise ValueError(f"asset_id used more than once: {', '.join(twice)}")
        if unknown := sorted(set(self.surveyors) - set(ids)):
            raise ValueError(f"surveyors without a vehicle: {', '.join(unknown)}")


def load_live_config(path: str | Path) -> LiveConfig:
    raw: dict[str, Any] = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    vehicles = [VehicleConfig(**v) for v in raw["vehicles"]]
    st = raw.get("station", {})
    kwargs: dict[str, Any] = {}
    if "range_m" in raw:
        kwargs["range_m"] = {k: float(v) for k, v in raw["range_m"].items()}
    if raw.get("chart"):
        c = dict(raw["chart"])
        c["file"] = Path(path).parent / c["file"]  # relative to this file
        kwargs["chart"] = ChartConfig(**c)
    area = raw.get("area")
    return LiveConfig(
        name=str(raw.get("name", "live")),
        origin=(float(raw["origin"]["lat"]), float(raw["origin"]["lon"])),
        vehicles=vehicles,
        station=(float(st.get("e", 0.0)), float(st.get("n", 0.0))),
        area=None if area is None else {k: float(v) for k, v in area.items()},
        lane_spacing_m=float(raw.get("lane_spacing_m", 60.0)),
        surveyors=[str(s) for s in raw.get("surveyors", [])],
        flat_depth_m=float(raw.get("flat_depth_m", 30.0)),
        **kwargs,
    )


class LiveRuntime(Runtime):
    mode = "live"

    def __init__(
        self,
        cfg: LiveConfig,
        store: EventStore | None = None,
        clock: Clock | None = None,
        connection_factory: ConnectionFactory | None = None,
        tick_s: float = 0.5,
    ) -> None:
        super().__init__(store, speed=1.0)
        self.cfg = cfg
        self.name = cfg.name
        self.area = cfg.area or {"e_min": -300.0, "e_max": 300.0, "n_min": 0.0, "n_max": 400.0}
        self.clock: Clock = clock or ElapsedClock()
        self.tick_s = tick_s
        frame = LocalFrame(*cfg.origin)
        self.chart = None if cfg.chart is None else load_chart(cfg.chart, frame, self.area)
        factory: Callable[..., Any] | None = connection_factory
        self.adapter = (
            MavlinkAdapter(cfg.vehicles, frame, self.clock)
            if factory is None
            else MavlinkAdapter(cfg.vehicles, frame, self.clock, factory)
        )
        cov = Coverage(
            station_e=cfg.station[0], station_n=cfg.station[1], range_m=dict(cfg.range_m)
        )
        self.core = self._make_core(cov, self.adapter)
        self.core.assumed_depth_m = cfg.flat_depth_m
        if self.chart is None:
            self.core.seabed_m = lambda e, n: cfg.flat_depth_m
        else:
            self.core.seabed_m = self.chart.shoal_m
        for v in cfg.vehicles:
            self.core.register(Asset(asset_id=v.asset_id, kind=v.kind, adapter_id="mavlink"))
            self.core.travel_depth_m[v.asset_id] = max(0.0, -v.alt_m)
            if v.return_depth_m is not None:
                self.core.return_depth_m[v.asset_id] = v.return_depth_m
        if cfg.area is not None and cfg.surveyors:
            self.core.plan_survey("M1", cfg.area, cfg.lane_spacing_m, cfg.surveyors)

    async def pump(self) -> None:
        """One cycle: take what the vehicles reported, then let the core look at the clock."""
        async with self.lock:
            for o in self.adapter.drain():
                self.core.ingest(o)
            self.core.tick(self.clock.now())
            for asset_id, reason in self.adapter.drain_problems():
                self.core.report_problem(asset_id, reason)
            await self._flush()
        await self._notify()

    async def _loop(self) -> None:
        await self.adapter.connect()  # each link opens, and reopens, its own connection
        while True:
            await self.pump()
            await asyncio.sleep(self.tick_s)

    async def aclose(self) -> None:
        await super().aclose()
        with contextlib.suppress(Exception):
            await self.adapter.close()

    def seabed(self) -> dict[str, Any]:
        return profile(self.area, self.chart, self.cfg.flat_depth_m)
