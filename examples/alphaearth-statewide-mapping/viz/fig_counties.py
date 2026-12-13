# Copyright 2026 The Google Earth Engine Community Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""County roll-up choropleth from results/county_rollup.csv.

Example:
  python viz/fig_counties.py --rollup results/county_rollup.csv --statefp 06 \
      --value area_ha_2024 --out figures/fig_county_rollup.png
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.patches import Rectangle

import geo
import style

CLASS_COLORS = ["#C6DAFC", "#8AB4F8", "#4285F4", "#1967D2", "#0B3D91"]
NO_DATA = "#FFFFFF"


def class_breaks(values: np.ndarray, k: int = 5) -> list[float]:
    """Rounded quantile breaks over the non-zero values (zero gets its own class)."""
    nz = np.sort(values[values > 0])
    qs = np.quantile(nz, np.linspace(0, 1, k + 1)[1:-1])
    out = []
    for q in qs:
        mag = 10 ** np.floor(np.log10(max(q, 1e-9)))
        r = float(np.round(q / mag) * mag)
        if not out or r > out[-1]:
            out.append(r)
    return out


def fmt(v: float) -> str:
    return f"{v:,.0f}" if v >= 10 else f"{v:g}"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rollup", required=True)
    ap.add_argument("--statefp", required=True)
    ap.add_argument("--value", required=True, help="column to map")
    ap.add_argument("--geoid-col", default="geoid")
    ap.add_argument("--name-col", default="county_name")
    ap.add_argument("--units", default="hectares")
    ap.add_argument("--title", required=True)
    ap.add_argument("--subtitle", default="")
    ap.add_argument("--source", required=True)
    ap.add_argument("--label-top", type=int, default=5)
    ap.add_argument("--cache", default=str(Path(__file__).parent / ".cache"))
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    with open(a.rollup) as f:
        rows = {r[a.geoid_col].zfill(5): r for r in csv.DictReader(f)}
    counties = geo.read_shapes(Path(a.cache), "cb_2018_us_county_5m", a.statefp)
    state_ll = geo.read_shapes(Path(a.cache), "cb_2018_us_state_5m", a.statefp)[0][1]
    crs = geo.state_albers(state_ll)

    vals = np.array([float(rows[r["GEOID"]][a.value]) if r["GEOID"] in rows else np.nan
                     for r, _ in counties])
    missing = [r["NAME"] for r, _ in counties if r["GEOID"] not in rows]
    if missing:
        raise SystemExit(f"counties missing from roll-up: {missing}")
    breaks = class_breaks(vals)
    edges = [0, 1e-9] + breaks + [max(vals.max(), breaks[-1]) + 1]
    cmap = ListedColormap(["#E8EAED"] + CLASS_COLORS[:len(edges) - 2])
    norm = BoundaryNorm(edges, cmap.N)

    st_proj = geo.project(state_ll, crs)
    minx, miny, maxx, maxy = st_proj.bounds
    wide = (maxx - minx) / (maxy - miny) > 1.6
    labels = ["0"] + [f"{fmt(edges[i])} to {fmt(edges[i + 1])}" if i > 1 else
                      f"Under {fmt(edges[2])}" for i in range(1, len(edges) - 1)]
    labels[-1] = f"{fmt(edges[-2])} or more"
    order = np.argsort(-vals)[:a.label_top]
    name_col = a.name_col

    fig, ax = style.figure(style.H_16_9 if wide else style.H_3_2)
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)
    ax.set_axis_off()
    ax.set_aspect("equal")
    for (rec, g), v in zip(counties, vals):
        geo.plot_geom(ax, geo.project(g, crs), facecolor=cmap(norm(v)),
                      edgecolor="#FFFFFF", lw=0.5)
    geo.plot_geom(ax, st_proj, facecolor="none", edgecolor=style.MUTED, lw=0.8)
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)

    def county_name(i):
        r = rows[counties[i][0]["GEOID"]]
        return r.get(name_col) or counties[i][0]["NAME"]

    def swatch(x, y, i):
        fig.patches.append(Rectangle((x, y - style.inch_y(fig, 0.055)), 0.022,
                                     style.inch_y(fig, 0.11), transform=fig.transFigure,
                                     facecolor=cmap(i), edgecolor=style.HAIRLINE, lw=0.5))

    if wide:
        # Map fills the frame. The legend (2 columns) sits in the empty lower-left corner
        # of the state's bounding box and the top list in the lower-right corner.
        ax.set_position([0.0, ftr + style.inch_y(fig, 0.08), 0.84,
                         hdr - ftr - style.inch_y(fig, 0.12)])
        geo.scalebar(ax, (minx, maxx, miny, maxy), loc=(0.38, 0.04))
        style.north_arrow(ax, x=0.03, y=0.80)
        step = style.inch_y(fig, 0.19)
        per = int(np.ceil(len(labels) / 2))
        base = ftr + style.inch_y(fig, 0.16)
        fig.text(0.025, base + step * per, f"{a.units.capitalize()} per county",
                 fontsize=10.5, fontweight="medium", va="center")
        for i, lab in enumerate(labels):
            x = 0.025 + (i // per) * 0.16
            y = base + step * (per - 1 - i % per)
            swatch(x, y, i)
            fig.text(x + 0.03, y, lab, fontsize=style.MIN_PT, va="center")
        rx = 0.985
        fig.text(rx, base + step * len(order), f"Largest {a.label_top}", fontsize=10.5,
                 fontweight="medium", va="center", ha="right")
        for j, i in enumerate(order):
            y = base + step * (len(order) - 1 - j)
            fig.text(rx, y, f"{county_name(i)}  {fmt(vals[i])}", fontsize=style.MIN_PT,
                     va="center", ha="right")
    else:
        ax.set_position([0.0, ftr, 0.64, hdr - ftr])
        geo.scalebar(ax, (minx, maxx, miny, maxy), loc=(0.05, 0.03))
        style.north_arrow(ax, x=0.92, y=0.86)
        lx, ly = 0.67, hdr - style.inch_y(fig, 0.25)
        step = style.inch_y(fig, 0.21)
        fig.text(lx, ly, a.units.capitalize(), fontsize=10.5, fontweight="medium")
        for i, lab in enumerate(labels):
            y = ly - step * (i + 1)
            swatch(lx, y, i)
            fig.text(lx + 0.035, y, lab, fontsize=style.MIN_PT, va="center")
        ty = ly - step * (len(labels) + 1.6)
        fig.text(lx, ty, f"Largest {a.label_top}", fontsize=10.5, fontweight="medium")
        for j, i in enumerate(order):
            y = ty - step * (j + 1)
            fig.text(lx, y, county_name(i), fontsize=style.MIN_PT, va="center")
            fig.text(0.975, y, fmt(vals[i]), fontsize=style.MIN_PT, ha="right", va="center")

    style.save(fig, a.out)
    print("wrote", a.out)


if __name__ == "__main__":
    main()
