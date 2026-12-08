from __future__ import annotations

from harness import assign_commands, deliver_all, initial_plan, make_adapter


def run(seed: int, seconds: int) -> list[tuple[str, str, float]]:
    ad = make_adapter(seed=seed)
    deliver_all(ad, assign_commands(initial_plan(ad), 0.0))
    out = []
    for _ in range(seconds):
        for o in ad.step(1.0):
            out.append((o.asset_id, o.kind, round(o.t_received, 6)))
    return out


def test_same_seed_same_result() -> None:
    assert run(3, 400) == run(3, 400)
    assert run(3, 400) != run(4, 400)


def test_out_of_range_vehicles_send_nothing() -> None:
    ad = make_adapter()
    deliver_all(ad, assign_commands(initial_plan(ad), 0.0))
    w = ad.world
    seen_out_of_range = 0
    for _ in range(2500):
        obs = ad.step(1.0)
        reporters = {o.asset_id for o in obs}
        for aid in reporters:
            assert w.in_range(w.vehicles[aid]), f"{aid} reported while out of range at t={w.t}"
        seen_out_of_range += sum(1 for v in w.vehicles.values() if not w.in_range(v))
    assert seen_out_of_range > 0, "scenario should take some vehicles out of range"


def test_failed_vehicle_goes_silent() -> None:
    ad = make_adapter()
    deliver_all(ad, assign_commands(initial_plan(ad), 0.0))
    after = []
    for _ in range(900):
        for o in ad.step(1.0):
            if o.asset_id == "AUV-2" and o.t_observed > 300:
                after.append(o)
    assert ad.world.vehicles["AUV-2"].failed
    assert after == []


def test_vehicles_survey_their_lanes() -> None:
    ad = make_adapter()
    plan = initial_plan(ad)
    deliver_all(ad, assign_commands(plan, 0.0))
    for _ in range(3600):
        ad.step(1.0)
    v1 = ad.world.vehicles["AUV-1"]
    assert v1.done == [t.task_id for t in plan["AUV-1"]]
    # failed AUV-2 leaves lanes unfinished — the gap M4 must fill
    assert len(ad.world.vehicles["AUV-2"].done) < len(plan["AUV-2"])


def test_auv_depth_follows_seabed() -> None:
    ad = make_adapter()
    deliver_all(ad, assign_commands(initial_plan(ad), 0.0))
    for _ in range(200):
        ad.step(1.0)
    v = ad.world.vehicles["AUV-3"]
    from sim.world import seabed_depth_m

    assert abs((-v.u) - (seabed_depth_m(v.e, v.n) - 12.0)) < 1e-6
