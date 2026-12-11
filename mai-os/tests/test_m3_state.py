from __future__ import annotations

import uuid

import pytest
from harness import run_scenario, truth_error

from maios.schema import events as ev
from maios.schema.models import Asset, Freshness, Observation, Task
from maios.state.engine import StateEngine
from maios.state.estimator import walk
from maios.state.params import Coverage

COV = Coverage(station_e=0, station_n=0, range_m={"AUV": 800.0})


def obs(k: int, kind: str, value: dict, t: float, sigma: dict | None = None) -> Observation:  # type: ignore[type-arg]
    return Observation(
        obs_id=uuid.UUID(int=k),
        asset_id="A",
        kind=kind,
        value=value,  # type: ignore[arg-type]
        sigma=sigma or {},
        t_observed=t,
        t_received=t + 0.5,
        source="test",
    )


def report(eng: StateEngine, k: int, t: float, e: float, n: float, state: str = "ACTIVE") -> None:
    eng.ingest(obs(k * 10 + 1, "position", {"e": e, "n": n, "u": -20.0}, t, {"e": 3, "n": 3}))
    eng.ingest(obs(k * 10 + 2, "speed", {"mps": 1.5}, t))
    eng.ingest(
        obs(
            k * 10 + 3,
            "task_progress",
            {"state": state, "task_id": "T1", "wp_index": 1.0, "queued": "T1", "done": ""},
            t,
        )
    )


def engine(lane_n_max: float = 2000.0) -> StateEngine:
    eng = StateEngine(COV)
    eng.register(Asset(asset_id="A", kind="AUV", adapter_id="test"))
    eng.learn_task(
        Task(
            task_id="T1",
            mission_id="M",
            assignee="A",
            lane=[(0.0, 0.0), (0.0, lane_n_max)],
            status="ASSIGNED",
        )
    )
    return eng


def fresh_series(eng: StateEngine, t0: int, t1: int) -> dict[int, Freshness]:
    out = {}
    for t in range(t0, t1 + 1):
        eng.tick(float(t))
        out[t] = eng.tracks["A"].freshness
    return out


def test_walk_follows_polyline() -> None:
    assert walk((0, 0), [(0, 10), (10, 10)], 15) == (5, 10)
    assert walk((0, 0), [(0, 10)], 50) == (0, 10)


def test_continuous_reports_stay_live() -> None:
    eng = engine()
    for k in range(20):
        report(eng, k, 5.0 * k, 0.0, 7.5 * k)
        eng.tick(5.0 * k + 1)
        assert eng.tracks["A"].freshness == Freshness.LIVE


def test_silence_goes_stale_and_radius_grows() -> None:
    eng = engine()
    report(eng, 0, 0.0, 0.0, 100.0)
    radii = []
    for t in range(1, 21):
        eng.tick(float(t))
        est = eng.estimate("A", float(t))
        assert est is not None
        radii.append(est.radius95_m)
    assert eng.tracks["A"].freshness == Freshness.STALE
    assert all(b > a for a, b in zip(radii, radii[1:], strict=False))
    # estimate moves along the lane at reported speed
    est = eng.estimate("A", 20.0)
    assert est is not None and est.position_enu_m[1] == pytest.approx(130.0)


def test_silent_in_coverage_means_lost_suspect_exactly_once() -> None:
    eng = engine(lane_n_max=300.0)  # the whole lane is inside 800 m coverage
    report(eng, 0, 0.0, 0.0, 100.0)
    events = []
    for t in range(1, 400):
        events += eng.tick(float(t))
    lost = [p for et, p in events if et == ev.LOST_SUSPECTED]
    assert len(lost) == 1
    assert eng.tracks["A"].freshness == Freshness.LOST_SUSPECT
    first = next(i for i, (et, _) in enumerate(events) if et == ev.LOST_SUSPECTED)
    assert 59.0 <= lost[0]["silent_s"] <= 62.0, first


def test_silent_out_of_coverage_is_out_of_range_not_lost() -> None:
    eng = engine()
    report(eng, 0, 0.0, 0.0, 900.0)  # already past the 800 m edge, heading away
    events = []
    for t in range(1, 400):
        events += eng.tick(float(t))
    assert not [p for et, p in events if et == ev.LOST_SUSPECTED]
    assert eng.tracks["A"].freshness == Freshness.OUT_OF_RANGE


def test_contact_after_lost_returns_to_live() -> None:
    eng = engine(lane_n_max=300.0)
    report(eng, 0, 0.0, 0.0, 100.0)
    fresh_series(eng, 1, 100)
    assert eng.tracks["A"].freshness == Freshness.LOST_SUSPECT
    report(eng, 1, 100.0, 0.0, 250.0)
    eng.tick(101.0)
    assert eng.tracks["A"].freshness == Freshness.LIVE


def test_late_packet_never_moves_fix_backwards() -> None:
    eng = engine()
    report(eng, 1, 10.0, 0.0, 50.0)
    eng.tick(11.0)
    eng.ingest(obs(99, "position", {"e": 0.0, "n": 0.0, "u": -20.0}, 2.0))
    eng.tick(12.0)
    assert eng.tracks["A"].dr.fix_t == 10.0


# --- against the simulator ------------------------------------------------------


@pytest.fixture(scope="module")
def full_run():  # type: ignore[no-untyped-def]
    samples: list[tuple[str, float, float, float, str]] = []

    def check(run, t):  # type: ignore[no-untyped-def]
        for aid in ("AUV-1", "AUV-3", "AUV-4"):
            tr = run.engine.tracks[aid]
            if tr.freshness in (Freshness.STALE, Freshness.OUT_OF_RANGE):
                r = truth_error(run, aid, t)
                if r is not None:
                    samples.append((aid, t, r[0], r[1], str(tr.freshness)))

    run = run_scenario(3600, on_tick=check)
    return run, samples


def test_auv2_failure_is_judged_lost_about_a_minute_later(full_run) -> None:  # type: ignore[no-untyped-def]
    run, _ = full_run
    lost = run.of(ev.LOST_SUSPECTED)
    assert [p["asset_id"] for _, p in lost] == ["AUV-2"], "no false alarms on healthy assets"
    t_lost = lost[0][0]
    assert 340 <= t_lost <= 380, t_lost


def test_truth_inside_uncertainty_circle_while_silent(full_run) -> None:  # type: ignore[no-untyped-def]
    _, samples = full_run
    assert len(samples) > 300, "scenario must produce silent periods to test"
    inside = sum(1 for _, _, err, r, _ in samples if err <= r)
    assert inside / len(samples) >= 0.95, (inside, len(samples))


def test_engine_events_replay_to_same_estimates(full_run) -> None:  # type: ignore[no-untyped-def]
    from maios.audit.replay import replay
    from maios.schema.models import Event

    run, _ = full_run
    events = [
        Event(seq=i + 1, t=t, type=et, actor="system", payload=p)
        for i, (t, (et, p)) in enumerate(run.events)
    ]
    w = replay(events)
    assert w.freshness["AUV-2"] == Freshness.LOST_SUSPECT
    assert set(w.estimates) == set(run.engine.tracks)
