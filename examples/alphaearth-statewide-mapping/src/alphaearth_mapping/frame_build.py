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
"""Builds the frozen evaluation frame mostly offline (method.md v1.2).

Points sit on 10 m EPSG:5070 pixel centers. Strata 1 (inside any USPVDB
polygon) and 2 (within 300 m) are drawn uniformly inside the polygon
geometry. Strata 3 to 7 (far zone by NLCD group) come from uniform points in
the state outside the 300 m zone, with the NLCD class read from Earth Engine
at the points. Reference labels, exclusion, and edge flags per year are
computed with the same pixel-center rules as the Earth Engine rasters.
Embedding vectors come from the public AlphaEarth COGs (same int8 values as
Earth Engine), so the frame costs almost no Earth Engine compute.
"""

from __future__ import annotations

import csv
import math
import pathlib
from collections.abc import Sequence
from typing import Any

import numpy as np
import shapely
from shapely import geometry as sgeom
from shapely import ops as sops

from alphaearth_mapping import reference as refmod

STRATA_COUNTS = {1: 40000, 2: 50000, 3: 30000, 4: 40000, 5: 40000, 6: 20000, 7: 30000}
NLCD_TO_STRATUM = {**{c: 3 for c in (21, 22, 23, 24)}, **{c: 4 for c in (41, 42, 43)}, **{c: 5 for c in (81, 82)}, **{c: 6 for c in (90, 95)}, **{c: 7 for c in (31, 52, 71)}}
YEARS = (2017, 2023, 2024)


def snap(x: np.ndarray) -> np.ndarray:
    """Pixel-center coordinate on the 10 m grid aligned to multiples of 10."""
    return np.floor(x / 10.0) * 10.0 + 5.0


def uniform_in(geom, n: int, rng: np.random.Generator, batch: int = 200_000) -> np.ndarray:
    """n points uniform inside geom (EPSG:5070), snapped to pixel centers, unique."""
    minx, miny, maxx, maxy = geom.bounds
    shapely.prepare(geom)
    out: dict[tuple[float, float], None] = {}
    while len(out) < n:
        xs = snap(rng.uniform(minx, maxx, batch))
        ys = snap(rng.uniform(miny, maxy, batch))
        inside = shapely.contains_xy(geom, xs, ys)
        for x, y in zip(xs[inside], ys[inside]):
            out[(float(x), float(y))] = None
            if len(out) >= n:
                break
    return np.array(list(out.keys()))


def zones(facilities: Sequence[refmod.Facility], near_m: float):
    inside = sops.unary_union([f.geom for f in facilities])
    near = inside.buffer(near_m).difference(inside)
    return inside, near


def flags(xy: np.ndarray, facilities: Sequence[refmod.Facility], year: int) -> dict[str, np.ndarray]:
    """ref, excluded, and edge flags at pixel centers for map year Y."""
    pos = [f.geom for f in facilities if f.p_year <= year - 1]
    exc = [f.geom.buffer(100) for f in facilities if f.p_year in (year, year + 1)]
    pos_u = sops.unary_union(pos) if pos else sgeom.GeometryCollection()
    exc_u = sops.unary_union(exc) if exc else sgeom.GeometryCollection()
    shapely.prepare(pos_u)
    shapely.prepare(exc_u)
    x, y = xy[:, 0], xy[:, 1]
    ref = shapely.contains_xy(pos_u, x, y)
    excl = shapely.contains_xy(exc_u, x, y) if not exc_u.is_empty else np.zeros(len(x), bool)
    any_in = ref.copy()
    any_out = ~ref
    for dx in (-10, 0, 10):
        for dy in (-10, 0, 10):
            if dx == 0 and dy == 0:
                continue
            nb = shapely.contains_xy(pos_u, x + dx, y + dy)
            any_in |= nb
            any_out |= ~nb
    edge = any_in & any_out
    return {f"ref_{year}": ref, f"excl_{year}": excl, f"edge_{year}": edge}


def case_ids(xy: np.ndarray, facilities: Sequence[refmod.Facility]) -> np.ndarray:
    """case_id of the polygon holding each point (any year), else -1."""
    out = np.full(len(xy), -1, dtype=np.int64)
    tree = shapely.STRtree([f.geom for f in facilities])
    pts = shapely.points(xy[:, 0], xy[:, 1])
    idx_pt, idx_geom = tree.query(pts, predicate="within")
    out[idx_pt] = [facilities[i].case_id for i in idx_geom]
    return out


def split_eval_pool(n: int, seed: int) -> np.ndarray:
    """Seeded 50/50 split per stratum: True = EVAL, False = POOL."""
    rng = np.random.default_rng(seed)
    flag = np.zeros(n, bool)
    flag[rng.permutation(n)[: n // 2]] = True
    return flag


def write_csv(path: pathlib.Path, columns: dict[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = list(columns)
    n = len(columns[keys[0]])
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(keys)
        for i in range(n):
            w.writerow([_fmt(columns[k][i]) for k in keys])


def _fmt(v: Any) -> Any:
    if isinstance(v, (bool, np.bool_)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return "" if math.isnan(v) else f"{v:.7g}"
    return v


# Embeddings from the public COGs --------------------------------------------------------


def dequantize(a: np.ndarray) -> np.ndarray:
    """AlphaEarth COG int8 to float: sign(v) * (v / 127.5) ** 2 (bucket README)."""
    a = a.astype(np.float32)
    return np.sign(a) * (a / 127.5) ** 2


AEF_BASE = "gs://alphaearth_foundations/satellite_embedding/v1/annual"


def tile_for_points(index_rows: Sequence[dict[str, str]], year: int, lon: np.ndarray, lat: np.ndarray) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray]:
    """For each point, the COG path and the (col, row) of its pixel.

    Returns (paths, path_idx, col, row). Rows count from the south edge
    because the COGs are stored bottom-up.
    """
    import pyproj  # pylint: disable=import-outside-toplevel

    rows = [r for r in index_rows if r["year"] == str(year)]
    paths: list[str] = []
    pidx = np.full(len(lon), -1, dtype=np.int64)
    col = np.zeros(len(lon), dtype=np.int64)
    row = np.zeros(len(lon), dtype=np.int64)
    by_crs: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        by_crs.setdefault(r["crs"], []).append(r)
    for crs, tiles in by_crs.items():
        tf = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)
        x, y = tf.transform(lon, lat)
        x, y = np.asarray(x), np.asarray(y)
        for t in tiles:
            w, s, e, n = (float(t[k]) for k in ("utm_west", "utm_south", "utm_east", "utm_north"))
            lw, ls, le, ln = (float(t[k]) for k in ("wgs84_west", "wgs84_south", "wgs84_east", "wgs84_north"))
            m = (pidx < 0) & (x >= w) & (x < e) & (y >= s) & (y < n) & (lon >= lw - 0.01) & (lon <= le + 0.01) & (lat >= ls - 0.01) & (lat <= ln + 0.01)
            if not m.any():
                continue
            paths.append(t["path"])
            pidx[m] = len(paths) - 1
            col[m] = ((x[m] - w) // 10).astype(np.int64)
            row[m] = ((y[m] - s) // 10).astype(np.int64)
    return paths, pidx, col, row


def read_vectors(local_paths: Sequence[pathlib.Path], pidx: np.ndarray, col: np.ndarray, row: np.ndarray) -> np.ndarray:
    """De-quantized 64-float vectors for each point (NaN where masked or missing)."""
    import rasterio  # pylint: disable=import-outside-toplevel

    out = np.full((len(pidx), 64), np.nan, dtype=np.float32)
    for i, path in enumerate(local_paths):
        sel = np.flatnonzero(pidx == i)
        if sel.size == 0:
            continue
        with rasterio.open(path) as ds:
            r0, r1 = int(row[sel].min()), int(row[sel].max()) + 1
            c0, c1 = int(col[sel].min()), int(col[sel].max()) + 1
            block = ds.read(window=rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0))
        v = block[:, row[sel] - r0, col[sel] - c0].T  # (n, 64), int8
        ok = ~(v == -128).any(axis=1)
        out[sel[ok]] = dequantize(v[ok])
    return out
