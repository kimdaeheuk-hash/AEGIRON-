"""Load a scenario YAML into a SimWorld."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from sim.vehicle import SimVehicle
from sim.world import CommsConfig, SimWorld


@dataclass
class Scenario:
    name: str
    world: SimWorld
    duration_s: float
    area: dict[str, float]
    lane_spacing_m: float
    surveyors: list[str]
    failures: list[tuple[float, str]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def load_scenario(path: str | Path, seed: int | None = None) -> Scenario:
    raw: dict[str, Any] = yaml.safe_load(Path(path).read_text())
    comms = CommsConfig(**raw.get("comms", {}))
    w = SimWorld(seed=int(seed if seed is not None else raw.get("seed", 1)), comms=comms)
    cur = raw.get("current", {})
    w.current_e_mps = float(cur.get("e_mps", w.current_e_mps))
    w.current_n_mps = float(cur.get("n_mps", w.current_n_mps))
    w.current_noise_mps = float(cur.get("noise_mps", w.current_noise_mps))
    surveyors: list[str] = []
    for spec in raw["vehicles"]:
        spec = dict(spec)
        patrol = [tuple(p) for p in spec.pop("patrol", [])]
        default_interval = comms.report_interval_s if spec.get("kind") != "BUOY" else 30.0
        v = SimVehicle(
            report_interval_s=float(spec.pop("report_interval_s", default_interval)),
            patrol=patrol,  # type: ignore[arg-type]
            **spec,
        )
        if v.kind in ("USV", "BUOY"):
            v.medium = "RF"
        w.add(v)
        if v.kind == "AUV":
            surveyors.append(v.asset_id)
    failures = [(float(f["t"]), str(f["asset_id"])) for f in raw.get("failures", [])]
    return Scenario(
        name=str(raw["name"]),
        world=w,
        duration_s=float(raw["duration_s"]),
        area={k: float(v) for k, v in raw["area"].items()},
        lane_spacing_m=float(raw.get("lane_spacing_m", 60.0)),
        surveyors=surveyors,
        failures=sorted(failures),
        raw=raw,
    )
