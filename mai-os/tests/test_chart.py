"""Water depths from a file: reading it, and what the operator is told about a route."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_m6_mavlink import LIVE_YAML, ORIGIN
from test_review3_fixes import Link, heard, obs, small_core

from adapters.mavlink.geo import LocalFrame
from maios.api.app import create_app
from maios.chart import Chart, ChartConfig, load_chart, profile
from maios.live import LiveRuntime, load_live_config

FRAME = LocalFrame(*ORIGIN)
AREA = {"e_min": -300.0, "e_max": 300.0, "n_min": 0.0, "n_max": 400.0}


def bottom(e: float, n: float) -> float:
    """20 m deep, with an island of 100 m radius at (150, 200)."""
    return -5.0 if (e - 150) ** 2 + (n - 200) ** 2 < 100**2 else 20.0


def table(step: float = 50.0, sign: float = 1.0, header: str = "lon,lat,depth") -> str:
    rows = [header] if header else []
    for j in range(int(1200 / step) + 1):
        for i in range(int(1200 / step) + 1):
            e, n = -600 + i * step, -400 + j * step
            lat, lon = FRAME.to_geo(e, n)
            rows.append(f"{lon:.7f},{lat:.7f},{sign * bottom(e, n)}")
    return "\n".join(rows)


def load(tmp_path: Path, text: str | bytes, values: str = "depth", **kw: Any) -> Chart:
    f = tmp_path / "chart.csv"
    f.write_bytes(text.encode() if isinstance(text, str) else text)
    return load_chart(ChartConfig(f, values, **kw), FRAME, AREA)


@pytest.mark.parametrize(
    "text",
    [
        table(),
        table(header=""),
        table(header="경도,위도,수심(m)").encode("cp949"),
        table().replace(",", "\t"),
        table().replace("lon,lat,depth", "lon,lat,depth\ndegrees_east,degrees_north,m"),
    ],
)
def test_tables_are_read(tmp_path: Path, text: str | bytes) -> None:
    c = load(tmp_path, text)
    assert c.cell_m == pytest.approx(50.0, abs=0.5)
    assert c.mean_m(-200, 100) == pytest.approx(20.0)
    assert c.shoal_m(150, 200) == pytest.approx(-5.0)
    assert c.shoal_m(5000, 0) is None and c.mean_m(5000, 0) is None


def test_an_esri_grid_is_read_the_right_way_up(tmp_path: Path) -> None:
    lat, lon = FRAME.to_geo(-600, -400)
    d = 0.0005
    head = f"ncols 20\nnrows 30\nxllcorner {lon}\nyllcorner {lat}\ncellsize {d}\n"
    rows = [" ".join(["-9999" if r == 0 else str(-(r + 1))] * 20) for r in range(30)]
    c = load(tmp_path, head + "NODATA_value -9999\n" + "\n".join(rows), "elevation")
    north, south = c.mean_m(0, 900), c.mean_m(0, -300)
    assert north is not None and south is not None and north < south  # first row = north
    assert c.shoal_m(0, c.n0 + 29 * c.dn) is None  # no data stays unknown
    with pytest.raises(ValueError, match="values for a grid"):
        load(tmp_path, head + "1 2 3", "elevation")


def test_the_safe_depth_is_the_shoalest_around(tmp_path: Path) -> None:
    c = load(tmp_path, table(5.0))  # 5 m grid: thinned, but the edge of the island stays
    assert c.de == pytest.approx(10.0, abs=0.1)
    assert c.shoal_m(53, 200) == pytest.approx(-5.0)
    assert c.shoal_m(20, 200) == pytest.approx(20.0)


def test_scattered_soundings_speak_only_for_their_surroundings(tmp_path: Path) -> None:
    pts = [(0, 100, 12.0), (37, 131, 8.0), (-211, 303, 15.0)]
    rows = [f"{FRAME.to_geo(e, n)[1]:.7f} {FRAME.to_geo(e, n)[0]:.7f} {d}" for e, n, d in pts]
    c = load(tmp_path, "\n".join(rows))
    assert c.shoal_m(15, 110) == pytest.approx(8.0)
    mean = c.mean_m(0, 100)
    assert mean is not None and 11.0 < mean <= 12.0
    assert c.shoal_m(200, 50) is None


@pytest.mark.parametrize(
    ("text", "values", "why"),
    [
        (table(sign=-1.0), "depth", "land"),
        (table(header="lat,lon,depth"), "depth", "degrees|no depths"),
        (table(header="a,b,c"), "depth", "longitude column"),
        ("lon,lat,depth\n500000,3900000,5\n500050,3900000,5\n500000,3900050,5", "depth", "WGS84"),
        (table() + "\nbroken", "depth", "not a row"),
        ("", "depth", "no soundings"),
    ],
)
def test_a_wrong_file_is_refused_with_the_reason(
    tmp_path: Path, text: str, values: str, why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        load(tmp_path, text, values)


def test_offset_sign_and_missing_file(tmp_path: Path) -> None:
    c = load(tmp_path, table(sign=-1.0), "elevation", offset_m=-1.5)
    assert c.shoal_m(-200, 100) == pytest.approx(18.5)
    with pytest.raises(ValueError, match="values must be"):
        ChartConfig(tmp_path / "x", "height")
    with pytest.raises(ValueError, match=r"nowhere\.csv"):
        load_chart(ChartConfig(tmp_path / "nowhere.csv", "depth"), FRAME, AREA)


def test_the_picture_says_what_is_not_charted(tmp_path: Path) -> None:
    c = load(tmp_path, table())
    p = profile({**AREA, "e_max": 900.0}, c, 30.0)
    assert None in p["depth_m"][0] and p["source"]["kind"] == "chart"
    assert p["source"]["known_pct"] in range(70, 80)  # of the survey area
    assert profile(AREA, None, 30.0)["source"] == {"kind": "flat", "assumed_m": 30.0}


# --- what the approver is told ---------------------------------------------------------
def charted_core(tmp_path: Path, kind: str, at: tuple[float, float]) -> Any:
    core = small_core(Link(), ("A", kind))
    core.seabed_m = load(tmp_path, table()).shoal_m
    core.assumed_depth_m = 30.0
    core.travel_depth_m["A"] = 10.0 if kind == "AUV" else 0.0
    heard(core, 1.0, "A", state="ACTIVE")
    move(core, 2.0, at)
    return core


def move(core: Any, t: float, at: tuple[float, float]) -> None:
    core.ingest(obs("A", "position", {"e": at[0], "n": at[1], "u": 0.0}, t))
    core.tick(t)


def test_a_sub_is_not_sent_home_through_an_island(tmp_path: Path) -> None:
    core = charted_core(tmp_path, "AUV", (300.0, 400.0))  # the island is half way
    with pytest.raises(ValueError, match="육지가 있습니다.*수면"):
        core.order("A", "RETURN_HOME", "op1", 5.0)
    p = core.order("A", "RETURN_HOME", "op1", 0.0)  # the last resort stays open
    assert core.route_warnings(p) == ["A 귀환 길: 육지를 지납니다"]


def test_the_way_home_is_checked_again_at_the_approval(tmp_path: Path) -> None:
    core = charted_core(tmp_path, "AUV", (-200.0, 300.0))
    p = core.order("A", "RETURN_HOME", "op1", 5.0)
    assert core.route_warnings(p) == []
    move(core, 30.0, (300.0, 400.0))
    assert core.route_warnings(p) == ["A 귀환 길: 육지를 지납니다"]
    with pytest.raises(ValueError, match="육지"):
        core.decide(p.proposal_id, "boss", "supervisor", "APPROVE")
    assert core.gate.proposals[p.proposal_id].status == "OPEN"
    core.decide(p.proposal_id, "boss", "supervisor", "REJECT")


def test_a_surface_vehicle_is_warned_but_not_refused(tmp_path: Path) -> None:
    core = charted_core(tmp_path, "USV", (300.0, 400.0))
    p = core.order("A", "RETURN_HOME", "op1")
    assert core.route_warnings(p) == ["A 귀환 길: 육지를 지납니다"]
    core.decide(p.proposal_id, "boss", "supervisor", "APPROVE")
    decided = core.gate.proposals[p.proposal_id]
    assert decided.status == "APPROVED"
    assert core.route_warnings(decided) == []  # nothing left to warn of


def test_lanes_over_land_and_off_the_chart_are_named(tmp_path: Path) -> None:
    core = charted_core(tmp_path, "AUV", (-200.0, 0.0))
    area = {"e_min": -250.0, "e_max": 1000.0, "n_min": 0.0, "n_max": 300.0}
    p = core.plan_survey("M1", area, 100.0, ["A"])
    warned = " / ".join(core.route_warnings(p))
    assert "육지를 지납니다" in warned and "해도에 없는 곳" in warned
    assert warned.count("A 측선 ") == 2


def live_yaml(tmp_path: Path, chart: str) -> Path:
    (tmp_path / "busan.csv").write_text(table(), encoding="utf-8")
    f = tmp_path / "live.yaml"
    f.write_text(LIVE_YAML.read_text(encoding="utf-8") + chart, encoding="utf-8")
    return f


def test_a_live_run_uses_the_chart(tmp_path: Path) -> None:
    f = live_yaml(tmp_path, "\nchart: {file: busan.csv, values: depth}\n")
    app = create_app(runtime_factory=lambda: LiveRuntime(load_live_config(f)), autostart=False)
    with TestClient(app) as c:
        op = {"Authorization": "Bearer demo-operator"}
        sb = c.get("/api/seabed", headers=op).json()
        assert sb["source"]["name"] == "busan.csv"
        depths = {d for row in sb["depth_m"] for d in row}
        assert 20.0 in depths and min(d for d in depths if d is not None) < 0
        (p,) = c.get("/api/state", headers=op).json()["proposals"]
        assert any("USV-1 측선" in w and "육지" in w for w in p["warnings"])


def test_a_live_run_does_not_start_with_a_wrong_chart(tmp_path: Path) -> None:
    f = live_yaml(tmp_path, "\nchart: {file: busan.csv, values: elevation}\n")
    with pytest.raises(ValueError, match="land"):
        LiveRuntime(load_live_config(f))


def test_the_shipped_busan_chart_knows_yeongdo() -> None:
    """Its source had filled the island in as shallow water: the land must stay land."""
    cfg = load_live_config(LIVE_YAML.with_name("live_yeongdo.yaml"))
    assert cfg.chart is not None and cfg.area is not None
    frame = LocalFrame(*cfg.origin)
    c = load_chart(cfg.chart, frame, cfg.area)
    assert c.cell_m > 300  # coarse, and the console says so
    for lat, lon in [(35.08, 129.062), (35.071, 129.074), (35.0575, 129.088)]:  # down the island
        mean = c.mean_m(*frame.to_enu(lat, lon))
        assert mean is not None and mean < 0, (lat, lon, mean)
    off_taejongdae, strait = c.shoal_m(600, 400), c.shoal_m(*frame.to_enu(34.99, 129.15))
    assert off_taejongdae is not None and 20 < off_taejongdae < 70
    assert strait is not None and 70 < strait < 130
