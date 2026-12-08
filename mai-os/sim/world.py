"""Simulated ocean: seabed, current, acoustic/RF comms and vehicles.

The simulator owns the truth. MAI-OS core never reads it; tests may.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

import numpy as np

from maios.schema.models import Command, Observation
from sim.vehicle import SimVehicle

SOUND_SPEED_MPS = 1500.0


def seabed_depth_m(e: float, n: float) -> float:
    """Smooth synthetic bathymetry: deepening to the north, gentle ridges. 25–75 m."""
    d = 40.0 + 0.03 * n + 6.0 * math.sin(e / 180.0) * math.cos(n / 240.0)
    return float(min(75.0, max(25.0, d)))


@dataclass
class CommsConfig:
    station_e: float = 0.0
    station_n: float = -100.0
    acoustic_range_m: float = 800.0
    rf_range_m: float = 5000.0
    packet_loss: float = 0.1
    report_interval_s: float = 5.0


@dataclass
class SimWorld:
    seed: int
    comms: CommsConfig
    current_e_mps: float = 0.08
    current_n_mps: float = 0.05
    current_noise_mps: float = 0.03
    t: float = 0.0
    vehicles: dict[str, SimVehicle] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.rng = np.random.default_rng(self.seed)
        self._uuid_counter = 0

    # --- helpers -----------------------------------------------------------
    def _uuid(self) -> uuid.UUID:
        self._uuid_counter += 1
        return uuid.UUID(int=(self.seed << 64) + self._uuid_counter)

    def range_for(self, v: SimVehicle) -> float:
        return self.comms.rf_range_m if v.medium == "RF" else self.comms.acoustic_range_m

    def distance_to_station(self, v: SimVehicle) -> float:
        return math.hypot(v.e - self.comms.station_e, v.n - self.comms.station_n)

    def in_range(self, v: SimVehicle) -> bool:
        return self.distance_to_station(v) <= self.range_for(v)

    def current(self) -> tuple[float, float]:
        ce = self.current_e_mps + self.rng.normal(0.0, self.current_noise_mps)
        cn = self.current_n_mps + self.rng.normal(0.0, self.current_noise_mps)
        return float(ce), float(cn)

    def latency_s(self, v: SimVehicle) -> float:
        if v.medium == "RF":
            return 0.2
        return self.distance_to_station(v) / SOUND_SPEED_MPS + 0.5

    # --- stepping ----------------------------------------------------------
    def add(self, v: SimVehicle) -> None:
        self.vehicles[v.asset_id] = v
        v.next_report_t = self.t + (len(self.vehicles) % 5) * 0.7  # stagger reports

    def step(self, dt: float) -> list[Observation]:
        """Advance truth by dt seconds; return observations that reached the station."""
        self.t += dt
        ce, cn = self.current()
        out: list[Observation] = []
        for v in self.vehicles.values():
            v.step(dt, ce, cn, seabed_depth_m)
            if v.failed or self.t < v.next_report_t:
                continue
            v.next_report_t = self.t + v.report_interval_s
            if not self.in_range(v):
                continue
            if self.rng.random() < self.comms.packet_loss:
                continue
            out.extend(self._report(v))
        return out

    def _report(self, v: SimVehicle) -> list[Observation]:
        t_obs = self.t
        t_rx = self.t + self.latency_s(v)
        sig = v.nav_sigma_m
        ne, nn = (float(x) for x in self.rng.normal(0.0, sig, 2))
        rows: list[tuple[str, dict[str, float | str], dict[str, float]]] = [
            ("position", {"e": v.e + ne, "n": v.n + nn, "u": v.u}, {"e": sig, "n": sig}),
            ("heading", {"deg": v.heading_deg}, {}),
            ("speed", {"mps": v.cmd_speed_mps}, {}),
            ("battery", {"pct": round(v.battery_pct, 2)}, {}),
            ("task_progress", v.progress(), {}),
        ]
        if v.kind in ("AUV", "ROV"):
            rows.append(("depth", {"m": -v.u}, {}))
        if v.kind == "BUOY":
            rows.append(("water_temp", {"c": 14.0 + 0.5 * math.sin(self.t / 600.0)}, {}))
            ce, cn = self.current()
            rows.append(("current", {"e_mps": ce, "n_mps": cn}, {}))
        for ack in v.pop_acks():
            rows.append(("ack", {"command_id": ack}, {}))
        return [
            Observation(
                obs_id=self._uuid(),
                asset_id=v.asset_id,
                kind=kind,  # type: ignore[arg-type]
                value=value,
                sigma=sigma,
                t_observed=t_obs,
                t_received=t_rx,
                source="sim",
            )
            for kind, value, sigma in rows
        ]

    def deliver(self, cmd: Command) -> str:
        """Try to deliver a command now. Returns SENT, UNREACHABLE, FAILED or EXPIRED."""
        v = self.vehicles.get(cmd.target)
        if v is None:
            return "FAILED"
        if self.t > cmd.expires_t:
            return "EXPIRED"  # a vehicle never acts on a command that arrives too late
        if v.failed or not self.in_range(v):
            return "UNREACHABLE"
        if self.rng.random() < self.comms.packet_loss:
            return "FAILED"
        v.accept(cmd, self.t)
        return "SENT"

    def inject_failure(self, asset_id: str) -> None:
        self.vehicles[asset_id].failed = True
