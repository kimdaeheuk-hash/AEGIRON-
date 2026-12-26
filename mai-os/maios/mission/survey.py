"""Survey area → lanes (lawnmower pattern)."""

from __future__ import annotations

import math

from maios.schema.models import Task, Vec2


def lawnmower_lanes(
    mission_id: str,
    e_min: float,
    e_max: float,
    n_min: float,
    n_max: float,
    spacing_m: float,
) -> list[Task]:
    """North–south lanes from west to east, alternating direction, half-spacing inset."""
    if spacing_m <= 0 or e_max <= e_min or n_max <= n_min:
        raise ValueError("invalid survey area or spacing")
    # ceil: the real spacing is never wider than requested (no coverage gaps)
    count = max(1, math.ceil((e_max - e_min) / spacing_m - 1e-9))
    step = (e_max - e_min) / count
    tasks: list[Task] = []
    for i in range(count):
        e = e_min + step * (i + 0.5)
        lane: list[Vec2] = [(e, n_min), (e, n_max)] if i % 2 == 0 else [(e, n_max), (e, n_min)]
        tasks.append(
            Task(
                task_id=f"{mission_id}-L{i + 1:02d}",
                mission_id=mission_id,
                assignee=None,
                lane=lane,
                status="PLANNED",
            )
        )
    return tasks


def split_contiguous(tasks: list[Task], assignees: list[str]) -> dict[str, list[Task]]:
    """Give each assignee a contiguous block of lanes (fewest transits between lanes)."""
    if not tasks:
        return {a: [] for a in assignees}
    if not assignees:
        raise ValueError("no assignees for survey lanes")
    out: dict[str, list[Task]] = {a: [] for a in assignees}
    n = len(assignees)
    for i, t in enumerate(tasks):
        a = assignees[min(n - 1, i * n // len(tasks))]
        out[a].append(t.model_copy(update={"assignee": a, "status": "ASSIGNED"}))
    return out
