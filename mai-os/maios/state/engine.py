"""State engine: observations in, estimates and freshness events out.

Pure logic: it returns (event_type, payload) pairs and never writes anywhere.
The caller records them in the event store.

Freshness rule (docs/mai-os/02-architecture.md §4):
  (thresholds scale with the asset kind's nominal report interval)
  LIVE          heard within stale_after_s
  STALE         silent longer, but not yet judged
  OUT_OF_RANGE  silent > lost_after_s and the estimate is outside coverage (expected)
  LOST_SUSPECT  the estimate has stayed inside coverage for lost_after_s without a
                single report. Sticky until the asset is heard again.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from maios.schema import events as ev
from maios.schema.models import Asset, Freshness, Observation, StateEstimate, Task, Vec2
from maios.state.estimator import DeadReckoning
from maios.state.params import Coverage, StateParams

EngineEvent = tuple[str, dict[str, Any]]


def _check_finite(o: Observation) -> None:
    """NaN or infinity from a sensor must not reach the estimate or the event log."""
    for name, v in [*o.value.items(), *o.sigma.items()]:
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"{name} is {v}")


@dataclass
class _Track:
    asset: Asset
    dr: DeadReckoning
    last_contact_t: float | None = None
    freshness: Freshness | None = None
    lost: bool = False
    in_cov_silent_s: float = 0.0
    last_emit_t: float = float("-inf")
    dirty: bool = False
    last_values: dict[str, dict[str, float | str]] = field(default_factory=dict)


class StateEngine:
    def __init__(self, coverage: Coverage, params: StateParams | None = None) -> None:
        self.coverage = coverage
        self.params = params or StateParams()
        self.tracks: dict[str, _Track] = {}
        self.lanes: dict[str, list[Vec2]] = {}
        self._pending: list[Observation] = []
        self._last_tick: float | None = None

    # --- inputs ----------------------------------------------------------------
    def register(self, asset: Asset) -> None:
        self.tracks[asset.asset_id] = _Track(
            asset, DeadReckoning(asset.asset_id, asset.kind, self.params)
        )

    def learn_task(self, task: Task) -> None:
        self.lanes[task.task_id] = list(task.lane)

    def ingest(self, o: Observation) -> None:
        """Queue an observation; it takes effect at the tick where t >= t_received."""
        if o.asset_id not in self.tracks:
            raise KeyError(f"unknown asset {o.asset_id}")
        self._pending.append(o)

    # --- outputs ---------------------------------------------------------------
    def estimate(self, asset_id: str, t: float) -> StateEstimate | None:
        tr = self.tracks[asset_id]
        if tr.dr.fix is None or tr.last_contact_t is None or tr.freshness is None:
            return None
        pos, r = tr.dr.predict(t, self.lanes)
        return StateEstimate(
            asset_id=asset_id,
            t=t,
            position_enu_m=pos,
            radius95_m=r,
            freshness=tr.freshness,
            last_contact_t=tr.last_contact_t,
            based_on_obs=[o.obs_id for o in tr.dr.based_on],
        )

    def tick(self, t: float) -> list[EngineEvent]:
        prev_tick = t if self._last_tick is None else self._last_tick
        self._last_tick = t
        out: list[EngineEvent] = []

        due = sorted((o for o in self._pending if o.t_received <= t), key=lambda o: o.t_received)
        self._pending = [o for o in self._pending if o.t_received > t]
        for o in due:
            tr = self.tracks[o.asset_id]
            try:
                _check_finite(o)
                tr.dr.update(o)
            except (KeyError, ValueError, TypeError) as exc:
                # a malformed message must not stop the loop; record it and move on
                out.append(
                    (
                        ev.INPUT_REJECTED,
                        {
                            "asset_id": o.asset_id,
                            "kind": o.kind,
                            "obs_id": str(o.obs_id),
                            "reason": f"{type(exc).__name__}: {exc}",
                        },
                    )
                )
                continue
            if o.t_observed >= tr.dr.applied_t.get(o.kind, o.t_observed):  # not a late old one
                tr.last_values[o.kind] = dict(o.value)
            tr.last_contact_t = max(tr.last_contact_t or o.t_received, o.t_received)
            tr.in_cov_silent_s = 0.0
            tr.dirty = True
            out.append((ev.OBSERVATION_RECEIVED, o.model_dump(mode="json")))

        p = self.params
        for aid, tr in self.tracks.items():
            if tr.dr.fix is None or tr.last_contact_t is None:
                continue
            age = t - tr.last_contact_t
            stale_s, lost_s = p.thresholds(tr.asset.kind)
            (e, n, _), _ = tr.dr.predict(t, self.lanes)
            in_cov = self.coverage.covers(tr.asset.kind, e, n)
            # continuous time the estimate has sat inside coverage without a report;
            # never count time from before the last contact
            silent_dt = max(0.0, t - max(prev_tick, tr.last_contact_t))
            tr.in_cov_silent_s = tr.in_cov_silent_s + silent_dt if in_cov else 0.0

            if age <= stale_s:
                tr.lost = False
                new = Freshness.LIVE
            else:
                if not tr.lost and tr.in_cov_silent_s >= lost_s:
                    tr.lost = True
                    out.append((ev.LOST_SUSPECTED, {"asset_id": aid, "silent_s": round(age, 3)}))
                if tr.lost:
                    new = Freshness.LOST_SUSPECT
                elif age > lost_s and not in_cov:
                    new = Freshness.OUT_OF_RANGE
                else:
                    new = Freshness.STALE

            if new != tr.freshness:
                old = tr.freshness
                tr.freshness = new
                tr.dirty = True
                out.append(
                    (
                        ev.FRESHNESS_CHANGED,
                        {
                            "asset_id": aid,
                            "old": None if old is None else str(old),
                            "new": str(new),
                        },
                    )
                )

            emit_due = new != Freshness.LIVE and t - tr.last_emit_t >= p.estimate_emit_interval_s
            if tr.dirty or emit_due:
                est = self.estimate(aid, t)
                if est is not None:
                    out.append((ev.ESTIMATE_UPDATED, est.model_dump(mode="json")))
                    tr.last_emit_t = t
                tr.dirty = False
        return out
