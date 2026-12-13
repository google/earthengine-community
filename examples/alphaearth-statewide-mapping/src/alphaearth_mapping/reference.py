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
"""Reference polygons (USPVDB) and seeded positive example points. Offline.

The US Large-Scale Solar Photovoltaic Database (USPVDB) is a USGS data
release, https://doi.org/10.5066/P9IA3TUS. Each facility has an array
boundary polygon and p_year, the first year of operation.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Iterable, Sequence

import numpy as np
import pyproj
import shapely
from shapely import geometry as sgeom

ALBERS = "EPSG:5070"
WGS84 = "EPSG:4326"
_TO_ALBERS = pyproj.Transformer.from_crs(WGS84, ALBERS, always_xy=True)
_TO_WGS84 = pyproj.Transformer.from_crs(ALBERS, WGS84, always_xy=True)


@dataclasses.dataclass(frozen=True)
class Facility:
    """One reference facility with its geometry in EPSG:5070 meters."""

    case_id: int
    p_year: int
    county: str
    area_m2: float
    geom: sgeom.base.BaseGeometry  # EPSG:5070
    geojson: dict  # original EPSG:4326 geometry

    @property
    def area_ha(self) -> float:
        return self.geom.area / 1e4


def to_albers(geom: sgeom.base.BaseGeometry) -> sgeom.base.BaseGeometry:
    def _fn(coords: np.ndarray) -> np.ndarray:
        x, y = _TO_ALBERS.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, _fn)


def to_lonlat(x: float, y: float) -> tuple[float, float]:
    lon, lat = _TO_WGS84.transform(x, y)
    return float(lon), float(lat)


def load(path: str | pathlib.Path) -> list[Facility]:
    """Loads a USPVDB GeoJSON (EPSG:4326) into Facility records sorted by case_id."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    out = []
    for feat in data["features"]:
        props = feat["properties"]
        geom = sgeom.shape(feat["geometry"])
        if not geom.is_valid:
            geom = geom.buffer(0)
        out.append(
            Facility(
                case_id=int(props["case_id"]),
                p_year=int(props["p_year"]),
                county=str(props.get("p_county") or ""),
                area_m2=float(props.get("p_area") or 0.0),
                geom=to_albers(geom),
                geojson=feat["geometry"],
            )
        )
    out.sort(key=lambda f: f.case_id)
    return out


def positives_for_year(facilities: Iterable[Facility], year: int) -> list[Facility]:
    """Facilities operating for the whole year: p_year <= year - 1."""
    return [f for f in facilities if f.p_year <= year - 1]


def excluded_for_year(facilities: Iterable[Facility], year: int) -> list[Facility]:
    """Facilities that may be under construction in the year: p_year in {Y, Y+1}."""
    return [f for f in facilities if f.p_year in (year, year + 1)]


def size_class(area_ha: float, edges: Sequence[float] = (5.0, 20.0)) -> str:
    lo, hi = edges
    if area_ha < lo:
        return f"<{lo:g} ha"
    if area_ha <= hi:
        return f"{lo:g}-{hi:g} ha"
    return f">{hi:g} ha"


def _uniform_point(
    poly: sgeom.base.BaseGeometry, rng: np.random.Generator, max_tries: int = 10_000
) -> sgeom.Point | None:
    minx, miny, maxx, maxy = poly.bounds
    for _ in range(max_tries):
        p = sgeom.Point(rng.uniform(minx, maxx), rng.uniform(miny, maxy))
        if poly.contains(p):
            return p
    return None


def sample_point(
    facility: Facility,
    rng: np.random.Generator,
    inner_buffers_m: Sequence[float] = (-20.0, -10.0),
) -> tuple[sgeom.Point, str]:
    """One point uniform inside the shrunk polygon, with the rule that was used.

    Tries each inner buffer in order, then falls back to representative_point.
    """
    for buf in inner_buffers_m:
        shrunk = facility.geom.buffer(buf)
        if not shrunk.is_empty and shrunk.area > 0:
            point = _uniform_point(shrunk, rng)
            if point is not None:
                return point, f"buffer({buf:g})"
    return facility.geom.representative_point(), "representative_point"


def sample_positives(
    facilities: Sequence[Facility],
    year: int,
    n: int,
    seed: int,
    inner_buffers_m: Sequence[float] = (-20.0, -10.0),
    county: str | None = None,
) -> list[dict]:
    """N distinct eligible facilities and one point in each, seeded.

    Uses numpy.random.default_rng(seed): first a choice of N facilities from
    the eligible list sorted by case_id, then one point per facility in that
    order. Returns rows with lon, lat, x, y, case_id, rule.
    """
    eligible = positives_for_year(facilities, year)
    if county is not None:
        eligible = [f for f in eligible if f.county == county]
    if n > len(eligible):
        raise ValueError(f"need {n} facilities, only {len(eligible)} eligible")
    rng = np.random.default_rng(seed)
    idx = rng.choice(len(eligible), size=n, replace=False)
    rows = []
    for i in idx:
        fac = eligible[int(i)]
        point, rule = sample_point(fac, rng, inner_buffers_m)
        lon, lat = to_lonlat(point.x, point.y)
        rows.append(
            {
                "case_id": fac.case_id,
                "lon": lon,
                "lat": lat,
                "x": point.x,
                "y": point.y,
                "label": 1,
                "role": "positive",
                "rule": rule,
            }
        )
    return rows


def _round_coords(geom: dict, digits: int) -> dict:
    """Rounds GeoJSON coordinates (6 digits is about 0.1 m)."""

    def rnd(c):
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            return [round(float(v), digits) for v in c]
        return [rnd(x) for x in c]

    return {"type": geom["type"], "coordinates": rnd(geom["coordinates"])}


def feature_collection(facilities: Iterable[Facility], simplify_deg: float = 0.0) -> dict:
    """GeoJSON FeatureCollection (EPSG:4326) with case_id and p_year only.

    simplify_deg > 0 simplifies each polygon (topology preserved) to shrink
    inline requests. 2e-6 degrees is about 0.2 m.
    """
    feats = []
    for f in facilities:
        geom = f.geojson
        if simplify_deg > 0:
            geom = _round_coords(sgeom.mapping(sgeom.shape(geom).simplify(simplify_deg, preserve_topology=True)), 6)
        feats.append({"type": "Feature", "geometry": geom, "properties": {"case_id": f.case_id, "p_year": f.p_year}})
    return {"type": "FeatureCollection", "features": feats}
