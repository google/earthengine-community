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
"""Map figures for the post: hero (F1), method sequence (F2), change (F4), failure (F7).

Pixels come from Earth Engine through ee.data.computePixels on exact grids
(see ee_render.py) and are cached, so a second run works offline.

Example:
  EE_PROJECT=YOUR_PROJECT_ID python viz/fig_maps.py hero \
      --asset-root projects/YOUR_PROJECT_ID/assets/alphaearth --results results \
      --out figures/fig1_hero.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from matplotlib.colors import ListedColormap
from matplotlib.lines import Line2D
from matplotlib.patches import Patch, Rectangle

import ee_render
import geo
import style

CACHE = Path(__file__).parent / ".cache"
SOLAR = style.OI_VERMILLION
S2_CREDIT = "Contains modified Copernicus Sentinel data {years}."
REF_CREDIT = "Reference: USGS U.S. Large-Scale Solar Photovoltaic Database v4.0."
BOUNDARY_CREDIT = "Boundaries: U.S. Census Bureau."


# ----------------------------------------------------------------------------- helpers
def state_setup(statefp: str):
    st = geo.read_shapes(CACHE, "cb_2018_us_state_5m", statefp)[0][1]
    crs = geo.state_albers(st)
    counties = [(r, geo.project(g, crs)) for r, g in
                geo.read_shapes(CACHE, "cb_2018_us_county_5m", statefp)]
    return st, crs, geo.project(st, crs), counties


def dilate(mask: np.ndarray, r: int = 1) -> np.ndarray:
    """Binary 8-neighbor dilation by r pixels (numpy only)."""
    m = mask.copy()
    for _ in range(r):
        p = np.pad(m, 1)
        m = np.zeros_like(m)
        for dy in (0, 1, 2):
            for dx in (0, 1, 2):
                m |= p[dy:dy + mask.shape[0], dx:dx + mask.shape[1]]
    return m


def gray_hillshade(hs: np.ndarray, inside: np.ndarray, lo=0.80, hi=0.98) -> np.ndarray:
    """Light gray hillshade RGB inside the state, white outside."""
    v = lo + (hi - lo) * np.clip(np.nan_to_num(hs, nan=180) / 255.0, 0, 1)
    rgb = np.repeat(v[..., None], 3, axis=2)
    rgb[~inside] = 1.0
    return rgb


def inside_mask(grid: geo.Grid, geom_proj) -> np.ndarray:
    """Rasterizes a projected polygon onto a grid (pixel centers)."""
    from matplotlib.path import Path as MPath
    l, r, b, t = grid.extent
    xs = l + (np.arange(grid.width) + 0.5) * grid.scale
    ys = t - (np.arange(grid.height) + 0.5) * grid.scale
    X, Y = np.meshgrid(xs, ys)
    pts = np.column_stack([X.ravel(), Y.ravel()])
    out = np.zeros(X.size, bool)
    for p in getattr(geom_proj, "geoms", [geom_proj]):
        out |= MPath(np.asarray(p.exterior.coords)).contains_points(pts)
    return out.reshape(X.shape)


def outline(ax, mask: np.ndarray, grid: geo.Grid, color, lw=1.0, ls="-"):
    """Draws the boundary of a binary mask as contour lines."""
    if mask is None or not np.any(mask):
        return
    l, r, b, t = grid.extent
    xs = l + (np.arange(grid.width) + 0.5) * grid.scale
    ys = t - (np.arange(grid.height) + 0.5) * grid.scale
    ax.contour(xs, ys, mask.astype(float), levels=[0.5], colors=[color],
               linewidths=lw, linestyles=ls)


def map_axes(ax, grid: geo.Grid):
    ax.set_xlim(grid.extent[0], grid.extent[1])
    ax.set_ylim(grid.extent[2], grid.extent[3])
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.grid(False)
    for s in ax.spines.values():
        s.set_visible(False)


def frame(ax, color=style.HAIRLINE):
    for s in ax.spines.values():
        s.set_visible(True)
        s.set_color(color)
        s.set_linewidth(0.8)


def imshow(ax, arr, grid, **kw):
    ax.imshow(arr, extent=grid.extent, origin="upper", interpolation="nearest", **kw)


def true_color(name, year, grid, aoi_ll, refresh=False):
    """Sentinel-2 true color on grid, stretched for display."""
    img = None
    if not (ee_render.CACHE / f"{name}.npy").exists() or refresh:
        import ee
        import layers
        img = layers.s2_true_color(year, ee.Geometry.Rectangle(aoi_ll))
    rgb = ee_render.fetch(name, img, grid, refresh)
    return ee_render.stretch(rgb, 0.02, 0.28, gamma=1.3)


def _load_ee_image(asset: str):
    """Loads an Earth Engine asset, a single GCS COG, or a tiled GCS COG glob."""
    import shutil
    import subprocess
    import ee

    s = str(asset).strip()
    if "," in s:
        uris = [u.strip() for u in s.split(",") if u.strip()]
        return ee.ImageCollection([ee.Image.loadGeoTIFF(u) for u in uris]).mosaic()
    if s.startswith("gs://"):
        if "*" in s or s.endswith("/"):
            gcloud = shutil.which("gcloud") or "gcloud"
            out = subprocess.check_output([gcloud, "storage", "ls", s], text=True, timeout=60)
            uris = [u.strip() for u in out.splitlines() if u.strip().endswith(".tif")]
            if not uris:
                raise FileNotFoundError(f"no .tif files matched {s}")
            return (ee.Image.loadGeoTIFF(uris[0]) if len(uris) == 1
                    else ee.ImageCollection([ee.Image.loadGeoTIFF(u) for u in uris]).mosaic())
        return ee.Image.loadGeoTIFF(s)
    return ee.Image(s)


def asset_layer(name, asset, grid, refresh=False, band=0):
    img = None
    if not (ee_render.CACHE / f"{name}.npy").exists() or refresh:
        img = _load_ee_image(asset).select([band])
    return ee_render.fetch(name, img, grid, refresh)


def hillshade_layer(name, grid, refresh=False):
    img = None
    if not (ee_render.CACHE / f"{name}.npy").exists() or refresh:
        import layers
        img = layers.hillshade()
    return ee_render.fetch(name, img, grid, refresh)


def load_examples(results: Path):
    gj = json.loads((results / "examples_hero.geojson").read_text())
    out = []
    for f in gj["features"]:
        p = f["properties"]
        lon = p.get("lon", f["geometry"]["coordinates"][0])
        lat = p.get("lat", f["geometry"]["coordinates"][1])
        out.append((lon, lat, int(p["label"]), p.get("role", "")))
    return out


def to_proj(crs, lons, lats):
    from pyproj import Transformer
    tr = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    return tr.transform(np.asarray(lons), np.asarray(lats))


def aoi_box(ax, aoi_ll, crs, color=style.INK, lw=1.2, label=None,
            label_offset=(10, 8), leader=False):
    import matplotlib.patheffects as pe
    g = geo.project(geo.box(*aoi_ll), crs)
    minx, miny, maxx, maxy = g.bounds
    ax.add_patch(Rectangle((minx, miny), maxx - minx, maxy - miny, fill=False,
                           ec=color, lw=lw, zorder=5))
    if label:
        halo = [pe.withStroke(linewidth=2.5, foreground="white")]
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        if leader:
            ax.annotate(
                label, xy=(maxx, miny), xytext=label_offset,
                textcoords="offset points", ha="left", va="top",
                fontsize=style.MIN_PT, fontweight="bold", color=color,
                path_effects=halo, zorder=7,
                arrowprops=dict(arrowstyle="-", color=color, lw=0.9, shrinkA=2, shrinkB=2),
            )
        else:
            ax.annotate(
                label, xy=(maxx, maxy), xytext=label_offset,
                textcoords="offset points", ha="left", va="bottom",
                fontsize=style.MIN_PT, fontweight="bold", color=color,
                path_effects=halo, zorder=7,
            )
    return g


def statewide_base(ax, grid, st_proj, counties, refresh, hs_name):
    hs = hillshade_layer(hs_name, grid, refresh)
    inside = inside_mask(grid, st_proj)
    imshow(ax, gray_hillshade(hs, inside), grid)
    for _, g in counties:
        geo.plot_geom(ax, g, facecolor="none", edgecolor="white", lw=0.45, zorder=2)
    geo.plot_geom(ax, st_proj, facecolor="none", edgecolor=style.MUTED, lw=0.8, zorder=3)
    return inside


# ----------------------------------------------------------------------------- F1 hero
def fig_hero(a):
    st, crs, st_proj, counties = state_setup(a.statefp)
    fig, ax = style.figure(style.H_3_2)
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)
    # Place the state map in the upper-right area so the lower-left has generous room
    # for the zoom inset without touching the state border or the footer.
    map_bot = ftr + style.inch_y(fig, 0.42)
    map_h = hdr - map_bot - style.inch_y(fig, 0.04)
    ax.set_position([0.14, map_bot, 0.85, map_h])
    grid = geo.grid_for(st_proj, crs, 1600, pad_frac=0.01)
    statewide_base(ax, grid, st_proj, counties, a.refresh, f"hs_{a.statefp}_1600")
    state_asset = f"{a.asset_root}/{a.state_map_name or a.map_name}"
    frac = asset_layer(f"solar_{a.year}_{a.statefp}_1600", state_asset,
                       grid, a.refresh)
    v = np.nan_to_num(frac, nan=0.0)
    present = dilate((v > 0) & (v < 200), a.dilate)
    rgba = np.zeros(present.shape + (4,))
    rgba[present] = (*_hex(SOLAR), 1.0)
    imshow(ax, rgba, grid, zorder=4)
    map_axes(ax, grid)
    geo.scalebar(ax, grid.extent, loc=(0.38, 0.03))
    style.north_arrow(ax, x=0.02, y=0.76)

    # Zoom inset (true color with the mapped outline).
    if a.inset_aoi:
        aoi = [float(v) for v in a.inset_aoi.split(",")]
        g_aoi = aoi_box(ax, aoi, crs, label=a.inset_label, label_offset=(12, -16), leader=True)
        ig = geo.grid_for(g_aoi, crs, 600, pad_frac=0.0)
        rgb = true_color(f"s2_{a.year}_inset", a.year, ig, aoi, a.refresh)
        m = asset_layer(f"solar_{a.year}_inset", f"{a.asset_root}/{a.map_name}", ig,
                        a.refresh)
        mv = np.nan_to_num(m, nan=0.0)
        x0, y0, w = [float(v) for v in a.inset_pos.split(",")]
        y0 = max(y0, ftr + style.inch_y(fig, 0.08))
        h = w * ig.height / ig.width * fig.get_figwidth() / fig.get_figheight()
        iax = fig.add_axes([x0, y0, w, h])
        imshow(iax, rgb, ig)
        if a.ref_name:
            ref = asset_layer(f"ref_{a.year}_inset", f"{a.asset_root}/{a.ref_name}", ig, a.refresh)
            rv = np.nan_to_num(ref, nan=0.0)
            outline(iax, (rv > 0.5) & (rv < 200), ig, "white", lw=1.0, ls="--")
        outline(iax, (mv > 0.5) & (mv < 200), ig, SOLAR, lw=1.4)
        map_axes(iax, ig)
        frame(iax, style.INK)
        geo.scalebar(iax, ig.extent, color="white", halo=style.INK, loc=(0.06, 0.06))
        iax.set_title(a.inset_title, fontsize=style.MIN_PT, loc="left", pad=4)

    handles = [Patch(facecolor=SOLAR, label=a.legend)]
    if a.ref_name:
        handles.append(Line2D([], [], color=style.INK, ls="--", lw=1.0,
                              label="USPVDB outline (inset)"))
    fig.legend(handles=handles, loc="upper left", ncol=len(handles),
               bbox_to_anchor=(0.02, hdr + style.inch_y(fig, 0.02)),
               frameon=False, handlelength=1.4, columnspacing=1.2)
    style.save(fig, a.out)
    print("wrote", a.out)


def _hex(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


# ----------------------------------------------------------------------------- F2 sequence
def fig_sequence(a):
    st, crs, st_proj, counties = state_setup(a.statefp)
    aoi = [float(v) for v in a.zoom_aoi.split(",")]
    g_aoi = geo.project(geo.box(*aoi), crs)
    zg = geo.grid_for(g_aoi, crs, 500, pad_frac=0.0)
    sg = geo.grid_for(st_proj, crs, 1600, pad_frac=0.01)

    fig = style.figure(style.H_3_2)[0]
    fig.axes[0].remove()
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)

    # Top row: statewide map on the left, legend stacked cleanly on the right.
    top_title_y = hdr - style.inch_y(fig, 0.10)
    fig.text(0.025, top_title_y, "A. The examples", fontsize=10.5, fontweight="medium",
             va="top")
    top_h = 0.26
    axA_top = top_title_y - style.inch_y(fig, 0.16)
    axA = fig.add_axes([0.025, axA_top - top_h, 0.56, top_h])
    statewide_base(axA, sg, st_proj, counties, a.refresh, f"hs_{a.statefp}_1600")
    ex = load_examples(Path(a.results))
    for lab, role, mk, fc, ec, name in [
            (1, None, "o", SOLAR, "white", "Solar example"),
            (0, "negative_random", "o", "white", style.OI_BLUE, "Counter-example"),
            (0, "negative_hard", "D", "white", style.OI_BLUE, "Hard counter-example")]:
        pts = [(x, y) for x, y, l, r in ex if l == lab and (role is None or r == role)]
        if not pts:
            continue
        X, Y = to_proj(crs, [p[0] for p in pts], [p[1] for p in pts])
        axA.scatter(X, Y, s=22 if mk == "o" else 16, marker=mk, facecolor=fc, edgecolor=ec,
                    lw=1.0, zorder=6, label=f"{name} ({len(pts)})")
    aoi_box(axA, aoi, crs, label="B to D", label_offset=(18, -22), leader=True)
    map_axes(axA, sg)
    geo.scalebar(axA, sg.extent, loc=(0.03, 0.04))
    style.north_arrow(axA, x=0.04, y=0.66, size_in=0.16)
    h_leg, l_leg = axA.get_legend_handles_labels()
    if a.ref_name:
        h_leg.append(Line2D([], [], color=style.INK, ls="--", lw=1.0))
        l_leg.append("USPVDB outline (panel D)")
    fig.legend(h_leg, l_leg, loc="upper left", bbox_to_anchor=(0.61, axA_top - 0.02),
               frameon=False, ncol=1, handletextpad=0.4, labelspacing=0.55)

    # Bottom row: three equal zoom panels (B, C, D).
    bottom = ftr + style.inch_y(fig, 0.42)
    max_hpan = (axA_top - top_h) - bottom - style.inch_y(fig, 0.24)
    ratio = fig.get_figheight() / fig.get_figwidth() * zg.width / zg.height
    wpan = min(max_hpan * ratio, (0.95 - 2 * 0.03) / 3)
    hpan = wpan / ratio
    gap = min((0.95 - 3 * wpan) / 2, 0.11)
    left0 = (1.0 - (3 * wpan + 2 * gap)) / 2
    score = asset_layer("score_zoom", f"{a.asset_root}/{a.score_name}", zg, a.refresh)
    m = asset_layer("solar_zoom", f"{a.asset_root}/{a.map_name}", zg, a.refresh)
    rgb = true_color(f"s2_{a.year}_zoom", a.year, zg, aoi, a.refresh)
    ref = asset_layer("ref_zoom_seq", f"{a.asset_root}/{a.ref_name}", zg, a.refresh) if a.ref_name else None
    titles = [a.score_title, "C. Above threshold", "D. Over imagery"]
    axes = []
    for i in range(3):
        ax = fig.add_axes([left0 + i * (wpan + gap), bottom, wpan, hpan])
        axes.append(ax)
        ax.set_title(titles[i], fontsize=10.5, loc="left", pad=4)
    if np.nanmin(score) >= -0.01 and np.nanmax(score) <= 1.01:
        vmin, vmax, lo_lab, hi_lab = 0.0, 1.0, "0.0", "1.0"
    else:
        vmin, vmax = np.nanpercentile(score, [2, 99.8])
        lo_lab, hi_lab = "Low", "High"
    im = axes[0].imshow(score, extent=zg.extent, cmap=style.SIMILARITY_CMAP, vmin=vmin,
                        vmax=vmax, interpolation="nearest")
    mv = np.nan_to_num(m, nan=0.0)
    mask = (mv > 0.5) & (mv < 200)
    axes[1].imshow(np.where(mask, 1, 0), extent=zg.extent, interpolation="nearest",
                   cmap=ListedColormap(["#F1F3F4", SOLAR]), vmin=0, vmax=1)
    imshow(axes[2], rgb, zg)
    if ref is not None:
        rv = np.nan_to_num(ref, nan=0.0)
        outline(axes[2], (rv > 0.5) & (rv < 200), zg, "white", lw=1.0, ls="--")
    outline(axes[2], mask, zg, SOLAR, lw=1.3)
    for ax in axes:
        map_axes(ax, zg)
        frame(ax)
    geo.scalebar(axes[2], zg.extent, color="white", halo=style.INK, loc=(0.06, 0.06))
    style.north_arrow(axes[2], x=0.89, y=0.64, size_in=0.16, color="white", halo=style.INK)
    cax = fig.add_axes([axes[0].get_position().x0, bottom - style.inch_y(fig, 0.11),
                        wpan, style.inch_y(fig, 0.06)])
    cb = fig.colorbar(im, cax=cax, orientation="horizontal")
    cb.set_ticks([])
    cb.outline.set_visible(False)
    cy = bottom - style.inch_y(fig, 0.14)
    fig.text(axes[0].get_position().x0, cy, lo_lab, ha="left", va="top",
             fontsize=style.MIN_PT, color=style.MUTED)
    fig.text(axes[0].get_position().x1, cy, hi_lab, ha="right", va="top",
             fontsize=style.MIN_PT, color=style.MUTED)
    style.save(fig, a.out)
    print("wrote", a.out)


# ----------------------------------------------------------------------------- F4 change
def fig_change(a):
    st, crs, st_proj, counties = state_setup(a.statefp)
    aoi = [float(v) for v in a.zoom_aoi.split(",")]
    g_aoi = geo.project(geo.box(*aoi), crs)
    zg = geo.grid_for(g_aoi, crs, 560, pad_frac=0.0)
    y0, y1 = a.years
    rgb0 = true_color(f"s2_{y0}_change", y0, zg, aoi, a.refresh)
    rgb1 = true_color(f"s2_{y1}_change", y1, zg, aoi, a.refresh)
    chg = asset_layer("change_zoom", f"{a.asset_root}/{a.change_name}", zg, a.refresh)
    ref = None
    if a.ref_name:
        ref = asset_layer("ref_zoom", f"{a.asset_root}/{a.ref_name}", zg, a.refresh)

    fig = style.figure(style.H_16_9)[0]
    fig.axes[0].remove()
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)
    bottom = ftr + style.inch_y(fig, 0.40)
    max_hpan = hdr - bottom - style.inch_y(fig, 0.28)
    ratio = fig.get_figheight() / fig.get_figwidth() * zg.width / zg.height
    wpan = min(max_hpan * ratio, (0.98 - 2 * 0.025) / 3)
    hpan = wpan / ratio
    gap = (0.98 - 3 * wpan) / 2
    axes = [fig.add_axes([0.01 + i * (wpan + gap), bottom, wpan, hpan]) for i in range(3)]
    imshow(axes[0], rgb0, zg)
    imshow(axes[1], rgb1, zg)
    c = np.nan_to_num(chg, nan=0).astype(int)
    c[c > 3] = 0
    # 0 absent, 1 new, 2 persistent, 3 lost
    cmap = ListedColormap(["#F1F3F4", SOLAR, style.OI_BLUE, style.OI_ORANGE])
    axes[2].imshow(c, extent=zg.extent, cmap=cmap, vmin=-0.5, vmax=3.5,
                   interpolation="nearest")
    if ref is not None:
        rv = np.nan_to_num(ref, nan=0.0)
        outline(axes[2], (rv > 0.5) & (rv < 200), zg, style.INK, lw=0.9, ls="--")
    for ax, t in zip(axes, [f"A. {y0} imagery", f"B. {y1} imagery", "C. Mapped change"]):
        map_axes(ax, zg)
        frame(ax)
        ax.set_title(t, fontsize=10.5, loc="left", pad=4)
    geo.scalebar(axes[0], zg.extent, color="white", halo=style.INK, loc=(0.06, 0.06))
    style.north_arrow(axes[0], x=0.90, y=0.68, color="white", halo=style.INK)
    handles = [Patch(facecolor=SOLAR, label=f"New since {y0}"),
               Patch(facecolor=style.OI_BLUE, label="Present both years")]
    if int(np.sum(c == 3)) >= 5:
        handles.append(Patch(facecolor=style.OI_ORANGE, label="Gone by " + str(y1)))
    if ref is not None:
        handles.append(Line2D([], [], color=style.INK, ls="--", lw=0.9,
                              label="USPVDB outline"))
    fig.legend(handles=handles, loc="lower left", ncol=len(handles), frameon=False,
               bbox_to_anchor=(0.01, ftr + style.inch_y(fig, 0.03)), handlelength=1.2)
    style.save(fig, a.out)
    print("wrote", a.out)


def gif_change(a):
    """Two-frame (or annual) GIF of the change AOI with the mapped outline."""
    import imageio.v3 as iio
    import matplotlib.patheffects as pe
    from PIL import Image
    st, crs, st_proj, counties = state_setup(a.statefp)
    aoi = [float(v) for v in a.zoom_aoi.split(",")]
    zg = geo.grid_for(geo.project(geo.box(*aoi), crs), crs, 700, pad_frac=0.0)
    frames = []
    halo = [pe.withStroke(linewidth=3, foreground=style.INK)]
    for y, mname in zip(a.years, a.map_names, strict=True):
        rgb = true_color(f"s2_{y}_gif", y, zg, aoi, a.refresh)
        m = asset_layer(f"solar_{y}_gif", f"{a.asset_root}/{mname}", zg, a.refresh)
        fig, ax = style.figure(style.WIDTH_IN * zg.height / zg.width)
        ax.set_position([0, 0, 1, 1])
        imshow(ax, rgb, zg)
        mv = np.nan_to_num(m, nan=0.0)
        outline(ax, (mv > 0.5) & (mv < 200), zg, SOLAR, lw=1.8)
        map_axes(ax, zg)
        geo.scalebar(ax, zg.extent, color="white", halo=style.INK, loc=(0.05, 0.08))
        style.north_arrow(ax, x=0.93, y=0.84, color="white", halo=style.INK)
        ax.text(0.04, 0.95, str(y), transform=ax.transAxes, fontsize=18, fontweight="bold",
                color="white", va="top", path_effects=halo)
        ax.text(0.04, 0.02, a.source, transform=ax.transAxes, fontsize=style.MIN_PT,
                color="white", va="bottom", path_effects=halo)
        fig.canvas.draw()
        img = np.asarray(fig.canvas.buffer_rgba())[..., :3]
        frames.append(np.asarray(Image.fromarray(img).resize((800, int(800 * img.shape[0]
                                                                         / img.shape[1])))))
        import matplotlib.pyplot as plt
        plt.close(fig)
    iio.imwrite(a.out, frames, duration=1200, loop=0)
    print("wrote", a.out, Path(a.out).stat().st_size, "bytes")


# ----------------------------------------------------------------------------- F7 failure
def fig_failure(a):
    import textwrap
    st, crs, st_proj, counties = state_setup(a.statefp)
    aoi = [float(v) for v in a.zoom_aoi.split(",")]
    zg = geo.grid_for(geo.project(geo.box(*aoi), crs), crs, 500, pad_frac=0.0)
    rgb = true_color(f"s2_{a.year}_failure", a.year, zg, aoi, a.refresh)
    m = asset_layer("solar_failure", f"{a.asset_root}/{a.map_name}", zg, a.refresh)
    ref = asset_layer("ref_failure", f"{a.asset_root}/{a.ref_name}", zg, a.refresh) if a.ref_name else None

    if a.zoom_aoi2:
        # Two-panel failure figure: Panel A (omission) + Panel B (commission).
        aoi2 = [float(v) for v in a.zoom_aoi2.split(",")]
        zg2 = geo.grid_for(geo.project(geo.box(*aoi2), crs), crs, 500, pad_frac=0.0)
        rgb2 = true_color(f"s2_{a.year}_failure2", a.year, zg2, aoi2, a.refresh)
        m2 = asset_layer("solar_failure2", f"{a.asset_root}/{a.map_name}", zg2, a.refresh)
        ref2 = asset_layer("ref_failure2", f"{a.asset_root}/{a.ref_name}", zg2, a.refresh) if a.ref_name else None

        fig = style.figure(style.H_3_2)[0]
        fig.axes[0].remove()
        hdr = style.headline(fig, a.title, a.subtitle)
        ftr = style.source_line(fig, a.source)
        cap_h = style.inch_y(fig, 0.78)
        leg_h = style.inch_y(fig, 0.28)
        bottom = ftr + leg_h + cap_h
        max_hpan = hdr - bottom - style.inch_y(fig, 0.30)
        ratio = fig.get_figheight() / fig.get_figwidth() * zg.width / zg.height
        wpan = min(max_hpan * ratio, 0.42)
        hpan = wpan / ratio
        x_a, x_b = 0.04, 0.52
        axes = [fig.add_axes([x_a, bottom, wpan, hpan]),
                fig.add_axes([x_b, bottom, wpan, hpan])]

        for ax, im_rgb, im_m, im_r, g, title, cap in [
            (axes[0], rgb, m, ref, zg, a.panel_a_title or "A. Missed single-axis arrays", a.caption_a),
            (axes[1], rgb2, m2, ref2, zg2, a.panel_b_title or "B. False alarm", a.caption_b),
        ]:
            imshow(ax, im_rgb, g)
            if im_r is not None:
                rv = np.nan_to_num(im_r, nan=0.0)
                outline(ax, (rv > 0.5) & (rv < 200), g, "white", lw=1.2, ls="--")
            mv = np.nan_to_num(im_m, nan=0.0)
            outline(ax, (mv > 0.5) & (mv < 200), g, SOLAR, lw=1.5)
            map_axes(ax, g)
            frame(ax)
            ax.set_title(title, fontsize=10.5, loc="left", pad=4)
            geo.scalebar(ax, g.extent, color="white", halo=style.INK, loc=(0.06, 0.06))
            style.north_arrow(ax, x=0.90, y=0.68, size_in=0.18, color="white", halo=style.INK)
            if cap:
                fig.text(ax.get_position().x0, bottom - style.inch_y(fig, 0.07),
                         textwrap.fill(cap, width=40), ha="left", va="top",
                         fontsize=style.MIN_PT, linespacing=1.18, color=style.INK)

        handles = [Line2D([], [], color=SOLAR, lw=1.8, label="Mapped solar (P >= 0.50)")]
        if ref is not None:
            handles.append(Line2D([], [], color=style.INK, lw=1.2, ls="--",
                                  label="USPVDB boundary (dashed white on map)"))
        fig.legend(handles=handles, loc="lower left", ncol=len(handles), frameon=False,
                   bbox_to_anchor=(x_a - 0.01, ftr + style.inch_y(fig, 0.01)), handlelength=1.6)
        style.save(fig, a.out)
        print("wrote", a.out)
        return

    fig = style.figure(style.H_16_9)[0]
    fig.axes[0].remove()
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)
    bottom = ftr + style.inch_y(fig, 0.36 if ref is not None else 0.10)
    max_hpan = hdr - bottom - style.inch_y(fig, 0.28)
    ratio = fig.get_figheight() / fig.get_figwidth() * zg.width / zg.height
    wpan = min(max_hpan * ratio, 0.32)
    hpan = wpan / ratio
    axes = [fig.add_axes([0.025, bottom, wpan, hpan]),
            fig.add_axes([0.025 + wpan + 0.025, bottom, wpan, hpan])]
    imshow(axes[0], rgb, zg)
    imshow(axes[1], rgb, zg)
    mv = np.nan_to_num(m, nan=0.0)
    outline(axes[1], (mv > 0.5) & (mv < 200), zg, SOLAR, lw=1.4)
    if ref is not None:
        rv = np.nan_to_num(ref, nan=0.0)
        outline(axes[1], (rv > 0.5) & (rv < 200), zg, "white", lw=1.2, ls="--")
    for ax, t in zip(axes, ["A. 2024 imagery", "B. Mapped vs. USPVDB" if ref is not None else "B. Mapped as solar"]):
        map_axes(ax, zg)
        frame(ax)
        ax.set_title(t, fontsize=10.5, loc="left", pad=4)
    geo.scalebar(axes[0], zg.extent, color="white", halo=style.INK, loc=(0.06, 0.06))
    style.north_arrow(axes[0], x=0.90, y=0.68, color="white", halo=style.INK)
    if ref is not None:
        handles = [Line2D([], [], color=SOLAR, lw=1.6, label="Mapped solar (P >= 0.50)"),
                   Line2D([], [], color=style.INK, lw=1.2, ls="--", label="USPVDB boundary (dashed white on map)")]
        fig.legend(handles=handles, loc="lower left", ncol=2, frameon=False,
                   bbox_to_anchor=(0.02, ftr + style.inch_y(fig, 0.02)), handlelength=1.6)
    tx = 0.025 + 2 * wpan + 0.05
    wrapped = "\n\n".join(textwrap.fill(p, width=30) for p in a.reason.split("\n"))
    fig.text(tx, bottom + hpan, wrapped, ha="left", va="top",
             fontsize=10.0, linespacing=1.22, color=style.INK)
    style.save(fig, a.out)
    print("wrote", a.out)


# ----------------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("figure", choices=["hero", "sequence", "change", "gif", "failure"])
    ap.add_argument("--statefp", default="37")
    ap.add_argument("--asset-root", default="")
    ap.add_argument("--results", default="results")
    ap.add_argument("--year", type=int, default=2024)
    ap.add_argument("--years", type=int, nargs="+", default=[2017, 2024])
    ap.add_argument("--map-name", default="nc_solar_2024")
    ap.add_argument("--state-map-name", default="")
    ap.add_argument("--map-names", nargs="+", default=["nc_solar_2017", "nc_solar_2024"])
    ap.add_argument("--score-name", default="nc_solar_score_2024")
    ap.add_argument("--score-title", default="B. Model score")
    ap.add_argument("--change-name", default="nc_solar_change_2017_2024")
    ap.add_argument("--ref-name", default="")
    ap.add_argument("--zoom-aoi", default="")
    ap.add_argument("--zoom-aoi2", default="")
    ap.add_argument("--panel-a-title", default="")
    ap.add_argument("--panel-b-title", default="")
    ap.add_argument("--caption-a", default="")
    ap.add_argument("--caption-b", default="")
    ap.add_argument("--inset-aoi", default="")
    ap.add_argument("--inset-pos", default="0.03,0.12,0.22")
    ap.add_argument("--inset-label", default="")
    ap.add_argument("--inset-title", default="")
    ap.add_argument("--dilate", type=int, default=1)
    ap.add_argument("--legend", default="Mapped solar")
    ap.add_argument("--reason", default="")
    ap.add_argument("--title", required=True)
    ap.add_argument("--subtitle", default="")
    ap.add_argument("--source", required=True)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.refresh or a.asset_root:
        try:
            ee_render.init()
        except Exception as e:  # cached arrays still work offline
            print("Earth Engine not initialized:", e)
    {"hero": fig_hero, "sequence": fig_sequence, "change": fig_change, "gif": gif_change,
     "failure": fig_failure}[a.figure](a)


if __name__ == "__main__":
    main()
