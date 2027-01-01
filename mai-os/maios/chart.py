"""Water depths from a file on this machine: the office and the sea have no network.

Reads an ESRI ASCII grid (.asc) or a table of soundings (.csv, .xyz, .txt: lon, lat, value in
WGS84 degrees), regular or scattered. Where the file has nothing the depth is unknown, never
guessed. Two readings of it:

- `shoal_m`: for safety. The least depth of the grid nodes or soundings around a point.
- `mean_m`: for the picture. Interpolated.

Depths are positive down, so land is negative.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from adapters.mavlink.geo import LocalFrame

Array = NDArray[np.float64]

CLIP_M = 20_000.0  # only this far around the origin is kept
MIN_CELL_M = 10.0  # finer grids are thinned to this, keeping the shoalest value of each block
LATTICE_FILL = 0.2  # a table is a grid if at least this share of its lattice is there

LON = {"lon", "long", "lng", "longitude", "x", "경도"}
LAT = {"lat", "latitude", "y", "위도"}
VALUE = {"depth", "elevation", "elev", "z", "value", "수심", "표고", "고도"}


@dataclass(frozen=True)
class ChartConfig:
    file: Path
    values: str  # "depth" (positive down) or "elevation" (positive up): files differ, so say it
    name: str = ""
    offset_m: float = 0.0  # added to every depth, e.g. -1.3 from mean sea level to low water
    reach_m: float = 100.0  # scattered soundings speak for the water this far around them

    def __post_init__(self) -> None:
        if self.values not in ("depth", "elevation"):
            raise ValueError("chart.values must be 'depth' or 'elevation'")
        if not self.reach_m > 0:
            raise ValueError("chart.reach_m must be positive")


@dataclass(frozen=True)
class Chart:
    name: str
    e0: float
    n0: float
    de: float
    dn: float
    mean: Array  # [north][east], NaN = unknown
    shoal: Array

    @property
    def cell_m(self) -> float:
        return max(self.de, self.dn)

    def _corners(self, e: float, n: float) -> tuple[int, int, float, float] | None:
        x, y = (e - self.e0) / self.de, (n - self.n0) / self.dn
        nn, ne = self.mean.shape
        if not (0.0 <= x <= ne - 1 and 0.0 <= y <= nn - 1):
            return None
        i, j = min(int(x), ne - 2), min(int(y), nn - 2)
        return i, j, x - i, y - j

    def shoal_m(self, e: float, n: float) -> float | None:
        if (c := self._corners(e, n)) is None:
            return None
        i, j, _, _ = c
        d = float(self.shoal[j : j + 2, i : i + 2].min())  # NaN if any corner is unknown
        return None if math.isnan(d) else d

    def mean_m(self, e: float, n: float) -> float | None:
        if (c := self._corners(e, n)) is None:
            return None
        i, j, a, b = c
        m = self.mean
        d = float(
            (m[j, i] * (1 - a) + m[j, i + 1] * a) * (1 - b)
            + (m[j + 1, i] * (1 - a) + m[j + 1, i + 1] * a) * b
        )
        return None if math.isnan(d) else d


def load_chart(cfg: ChartConfig, frame: LocalFrame, area: dict[str, float]) -> Chart:
    """Raises ValueError with a plain reason when the file cannot be a chart of `area`."""
    try:
        text = _decode(cfg.file.read_bytes())
    except OSError as exc:
        raise ValueError(f"chart {cfg.file}: {exc.strerror or exc}") from exc
    try:
        if text.lstrip()[:5].lower() == "ncols":
            lon, lat, v = _parse_asc(text)
        else:
            lon, lat, v = _parse_table(text)
        if np.abs(lon).max() > 180.0 or np.abs(lat).max() > 90.0:
            raise ValueError("coordinates must be WGS84 degrees (lon, lat), not metres")
        depth = (v if cfg.values == "depth" else -v) + cfg.offset_m
        chart = _build(cfg, frame, lon, lat, depth)
        _check_area(chart, area)
    except ValueError as exc:
        raise ValueError(f"chart {cfg.file.name}: {exc}") from exc
    return chart


def _sample(chart: Chart, area: dict[str, float]) -> list[float | None]:
    es = np.linspace(area["e_min"], area["e_max"], 25)
    ns = np.linspace(area["n_min"], area["n_max"], 25)
    return [chart.shoal_m(float(e), float(n)) for e in es for n in ns]


def _check_area(chart: Chart, area: dict[str, float]) -> None:
    known = [d for d in _sample(chart, area) if d is not None]
    if not known:
        raise ValueError("it has no depths in the survey area (check the file and lon/lat order)")
    if sum(d <= 0.0 for d in known) > len(known) / 2:
        raise ValueError(
            "most of the survey area is land: is chart.values right (depth or elevation)?"
        )


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp949", errors="replace")  # usual for Korean tables


def _parse_asc(text: str) -> tuple[Array, Array, Array]:
    lines = text.split("\n")
    head: dict[str, float] = {}
    k = 0
    while k < len(lines) and (m := re.match(r"\s*([A-Za-z_]+)\s+(\S+)\s*$", lines[k])):
        head[m[1].lower()] = float(m[2])
        k += 1
    try:
        nx, ny, cell = int(head["ncols"]), int(head["nrows"]), head["cellsize"]
        x0 = head["xllcenter"] if "xllcenter" in head else head["xllcorner"] + cell / 2
        y0 = head["yllcenter"] if "yllcenter" in head else head["yllcorner"] + cell / 2
    except KeyError as exc:
        raise ValueError(f"the grid header has no {exc.args[0]}") from exc
    v = np.array(" ".join(lines[k:]).split(), dtype=np.float64)
    if v.size != nx * ny:
        raise ValueError(f"{v.size} values for a grid of {nx} x {ny}")
    v[v == head.get("nodata_value", -9999.0)] = np.nan
    lon, lat = np.meshgrid(x0 + np.arange(nx) * cell, y0 + np.arange(ny)[::-1] * cell)
    return lon.ravel(), lat.ravel(), v


def _numbers(parts: list[str]) -> list[float] | None:
    try:
        return [float(p) if p else math.nan for p in parts]
    except ValueError:
        return None


def _parse_table(text: str) -> tuple[Array, Array, Array]:
    cols: tuple[int, int, int] | None = None
    rows: list[tuple[float, float, float]] = []
    for no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sep = next((s for s in (",", ";", "\t") if s in line), None)
        parts = [p.strip().strip('"') for p in line.split(sep)]
        nums = _numbers(parts)
        if nums is None:
            if rows:
                raise ValueError(f"line {no} is not a row of numbers: {line[:60]!r}")
            if cols is None:
                cols = _columns(parts)  # the header; a second one holds units
            continue
        a, b, c = cols or (0, 1, 2)
        if len(nums) <= max(a, b, c):
            raise ValueError(f"line {no} has too few columns")
        rows.append((nums[a], nums[b], nums[c]))
    if len(rows) < 3:
        raise ValueError("there are no soundings in it")
    t = np.array(rows, dtype=np.float64)
    if np.isnan(t[:, :2]).any():
        raise ValueError("a row has no position")
    return t[:, 0], t[:, 1], t[:, 2]


def _columns(header: list[str]) -> tuple[int, int, int]:
    names = [re.sub(r"[\[(].*", "", h).strip().lower() for h in header]
    found = []
    for what, known in (("longitude", LON), ("latitude", LAT), ("depth", VALUE)):
        at = [i for i, n in enumerate(names) if n in known]
        if len(at) != 1:
            raise ValueError(f"cannot tell the {what} column in the header {header}")
        found.append(at[0])
    return found[0], found[1], found[2]


def _build(cfg: ChartConfig, frame: LocalFrame, lon: Array, lat: Array, depth: Array) -> Chart:
    ke, kn = frame.to_enu(frame.lat0 + 1.0, frame.lon0 + 1.0)  # metres per degree
    e, n = (lon - frame.lon0) * ke, (lat - frame.lat0) * kn
    near = (np.abs(e) <= CLIP_M) & (np.abs(n) <= CLIP_M)
    e, n, depth = e[near], n[near], depth[near]
    if np.isfinite(depth).sum() == 0:
        raise ValueError(f"it has no depths within {CLIP_M / 1000:.0f} km of the origin")
    name = cfg.name or cfg.file.name
    ax, ay = _axis(e), _axis(n)
    if ax is not None and ay is not None:
        (e0, de, ne), (n0, dn, nn) = ax, ay
        if len(e) >= LATTICE_FILL * ne * nn:
            g = np.full((nn, ne), np.nan)
            g[np.rint((n - n0) / dn).astype(int), np.rint((e - e0) / de).astype(int)] = depth
            return _thin(Chart(name, e0, n0, de, dn, g, g))
    ok = np.isfinite(depth)
    return _from_soundings(name, e[ok], n[ok], depth[ok], cfg.reach_m)


def _axis(x: Array) -> tuple[float, float, int] | None:
    """(start, step, count) when the values are evenly spaced, whatever rows are missing."""
    u = np.unique(np.round(x, 2))
    u = u[np.concatenate(([True], np.diff(u) > 0.5))]  # the same line, written a bit differently
    if len(u) < 2:
        return None
    step = float(np.median(np.diff(u)))
    k = (u - u[0]) / step
    if np.abs(k - np.rint(k)).max() > 0.2:
        return None
    count = int(np.rint(k[-1])) + 1
    return float(u[0]), float((u[-1] - u[0]) / (count - 1)), count


def _thin(c: Chart) -> Chart:
    fe, fn = (max(1, math.ceil(MIN_CELL_M / d)) for d in (c.de, c.dn))
    nn, ne = c.mean.shape
    if (fe == 1 and fn == 1) or ne < 2 * fe or nn < 2 * fn:
        return c
    b = c.mean[: nn // fn * fn, : ne // fe * fe].reshape(nn // fn, fn, ne // fe, fe)
    return Chart(
        c.name, c.e0 + (fe - 1) / 2 * c.de, c.n0 + (fn - 1) / 2 * c.dn, fe * c.de, fn * c.dn,
        b.mean(axis=(1, 3)), b.min(axis=(1, 3)),
    )  # fmt: skip


def _from_soundings(name: str, e: Array, n: Array, depth: Array, reach: float) -> Chart:
    cell = max(MIN_CELL_M, reach / 4.0)
    e0, n0 = float(e.min()) - reach, float(n.min()) - reach
    ne = math.ceil((float(e.max()) + reach - e0) / cell) + 1
    nn = math.ceil((float(n.max()) + reach - n0) / cell) + 1
    shoal = np.full((nn, ne), np.inf)
    total, weight = np.zeros((nn, ne)), np.zeros((nn, ne))
    r = math.ceil(reach / cell)
    for pe, pn, d in zip(e, n, depth, strict=True):
        i, j = round((pe - e0) / cell), round((pn - n0) / cell)
        i0, j0 = max(i - r, 0), max(j - r, 0)
        box = np.s_[j0 : j + r + 1, i0 : i + r + 1]
        h, w = shoal[box].shape
        x = e0 + (i0 + np.arange(w)) * cell - pe
        y = n0 + (j0 + np.arange(h)) * cell - pn
        dist2 = x[None, :] ** 2 + y[:, None] ** 2
        near = dist2 <= reach * reach
        shoal[box] = np.where(near, np.minimum(shoal[box], d), shoal[box])
        k = near / (dist2 + 1.0)
        total[box] += k * d
        weight[box] += k
    known = weight > 0
    mean = np.divide(total, weight, out=np.full_like(total, np.nan), where=known)
    return Chart(name, e0, n0, cell, cell, mean, np.where(known, shoal, np.nan))


def profile(
    area: dict[str, float], chart: Chart | None, assumed_m: float, step: float = 40.0
) -> dict[str, Any]:
    """Seabed grid for the console. null = not on the chart."""
    around = 300.0 if chart is None else 600.0  # with a chart, show the coast nearby
    e0, n0 = area["e_min"] - around, area["n_min"] - around
    ne = math.ceil((area["e_max"] + around - e0) / step) + 1
    nn = math.ceil((area["n_max"] + around - n0) / step) + 1
    rows: list[list[float | None]] = []
    for j in range(nn):
        row: list[float | None] = []
        for i in range(ne):
            d = assumed_m if chart is None else chart.mean_m(e0 + i * step, n0 + j * step)
            row.append(None if d is None else round(d, 2))
        rows.append(row)
    source: dict[str, Any] = {"kind": "flat", "assumed_m": assumed_m}
    if chart is not None:
        survey = _sample(chart, area)
        known = sum(d is not None for d in survey) / len(survey)
        source |= {
            "kind": "chart",
            "name": chart.name,
            "cell_m": round(chart.cell_m, 1),
            "known_pct": math.floor(100 * known),  # of the survey area
        }
    return {
        "e0": e0, "n0": n0, "step": step, "ne": ne, "nn": nn, "depth_m": rows, "source": source,
    }  # fmt: skip
