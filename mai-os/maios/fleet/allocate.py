"""Hand lanes to vehicles.

Initial plan: contiguous blocks (see mission.survey.split_contiguous).
Reassignment: greedy finish-time balancing. Each orphaned lane, in lane order,
goes to the healthy vehicle that would finish it earliest, counting the work it
already has queued and the transit from where its queue ends.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from maios.schema.models import Task, Vec2


def lane_length(lane: list[Vec2]) -> float:
    return sum(math.dist(a, b) for a, b in zip(lane, lane[1:], strict=False))


@dataclass
class Candidate:
    asset_id: str
    position: Vec2  # where its queue currently ends (or where it is, if idle)
    work_m: float  # metres still to travel for its queued tasks
    speed_mps: float


def reassign(orphans: list[Task], candidates: list[Candidate]) -> dict[str, list[Task]]:
    if not candidates:
        raise ValueError("no healthy vehicles to take over the lanes")
    state = {
        c.asset_id: Candidate(c.asset_id, c.position, c.work_m, c.speed_mps) for c in candidates
    }
    out: dict[str, list[Task]] = {}
    for task in orphans:
        start, length = task.lane[0], lane_length(task.lane)

        def finish(c: Candidate, start: Vec2 = start, length: float = length) -> float:
            return (c.work_m + math.dist(c.position, start) + length) / max(c.speed_mps, 1e-6)

        best = min(state.values(), key=lambda c: (finish(c), c.asset_id))
        best.work_m += math.dist(best.position, start) + length
        best.position = task.lane[-1]
        out.setdefault(best.asset_id, []).append(
            task.model_copy(update={"assignee": best.asset_id, "status": "ASSIGNED"})
        )
    return out
