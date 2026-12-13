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
"""Fetch OpenStreetMap solar polygons for a US state and keep the ones USPVDB lacks.

Used for the external check of the far-zone assumption in the hero sample. OSM data
is ODbL 1.0. Do not commit the output. Derived area shares need the credit
"(c) OpenStreetMap contributors".

Usage (Python with shapely and pyproj):
  python -m alphaearth_mapping.fetch_osm --uspvdb data/uspvdb_nc.geojson \
      --iso US-NC --out /tmp/osm_nc_solar_not_uspvdb.geojson
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import time

import numpy as np
import requests
from pyproj import Transformer
from shapely import transform as shp_transform
from shapely.geometry import MultiLineString, Polygon, mapping, shape
from shapely.ops import polygonize, unary_union

OVERPASS = "https://overpass-api.de/api/interpreter"
_ISO_RE = re.compile(r"^[A-Z]{2}-[A-Z0-9]{1,3}$")
QUERY = """[out:json][timeout:180];
area["ISO3166-2"="{iso}"][admin_level=4]->.a;
(
  way["power"="plant"]["plant:source"="solar"](area.a);
  relation["power"="plant"]["plant:source"="solar"](area.a);
  way["power"="generator"]["generator:source"="solar"](area.a);
);
out geom;
"""


def fetch(iso: str, tries: int = 4) -> dict:
    """Query Overpass with retries (it returns 429 or 502 under load)."""
    if not _ISO_RE.fullmatch(iso):
        raise ValueError(f"invalid ISO3166-2 code: {iso!r}")
    payload = {"data": QUERY.format(iso=iso)}
    for k in range(tries):
        resp = requests.post(
            OVERPASS,
            data=payload,
            headers={"User-Agent": "alphaearth-statewide-mapping"},
            timeout=240,
            allow_redirects=False,
        )
        if resp.status_code in (429, 502, 503, 504) and k < tries - 1:
            time.sleep(30 * (k + 1))
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("unreachable")


def polygons(osm: dict) -> list[Polygon]:
    out = []
    for e in osm["elements"]:
        if e["type"] == "way" and "geometry" in e:
            g = e["geometry"]
            if len(g) >= 4 and g[0] == g[-1]:
                out.append(Polygon([(q["lon"], q["lat"]) for q in g]).buffer(0))
        elif e["type"] == "relation":
            lines = [[(q["lon"], q["lat"]) for q in m["geometry"]]
                     for m in e.get("members", []) if m.get("role") == "outer" and "geometry" in m]
            if lines:
                out += list(polygonize(MultiLineString(lines)))
    return [p for p in out if not p.is_empty]


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uspvdb", required=True)
    ap.add_argument("--iso", default="US-NC")
    ap.add_argument("--min-area-m2", type=float, default=5000.0)
    ap.add_argument("--buffer-m", type=float, default=100.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--osm-json", help="use a saved Overpass response instead of querying")
    a = ap.parse_args(argv)
    fw = Transformer.from_crs(4326, 5070, always_xy=True)
    bw = Transformer.from_crs(5070, 4326, always_xy=True)
    to_m = lambda g: shp_transform(g, lambda xy: np.column_stack(fw.transform(xy[:, 0], xy[:, 1])))
    to_d = lambda g: shp_transform(g, lambda xy: np.column_stack(bw.transform(xy[:, 0], xy[:, 1])))
    osm = json.loads(pathlib.Path(a.osm_json).read_text(encoding="utf-8")) if a.osm_json else fetch(a.iso)
    u = unary_union([to_m(p).buffer(0) for p in polygons(osm)])
    parts = [p for p in getattr(u, "geoms", [u]) if p.area >= a.min_area_m2]
    usp_data = json.loads(pathlib.Path(a.uspvdb).read_text(encoding="utf-8"))
    usp = unary_union([to_m(shape(f["geometry"]).buffer(0)) for f in usp_data["features"]])
    near = usp.buffer(a.buffer_m)
    outside = [p for p in parts if not p.intersects(near)]
    cover = usp.intersection(unary_union(parts)).area / usp.area
    feats = [{"type": "Feature", "properties": {"osm_part_id": i, "area_ha": round(p.area / 1e4, 3)},
              "geometry": mapping(to_d(p))} for i, p in enumerate(outside)]
    out_path = pathlib.Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"type": "FeatureCollection", "osm_base": osm["osm3s"]["timestamp_osm_base"],
                    "license": "ODbL 1.0, (c) OpenStreetMap contributors", "features": feats}),
        encoding="utf-8",
    )
    print(json.dumps({"osm_base": osm["osm3s"]["timestamp_osm_base"], "parts": len(parts),
                      "parts_km2": round(sum(p.area for p in parts) / 1e6, 2),
                      "uspvdb_area_covered_by_osm": round(cover, 3),
                      "not_in_uspvdb": len(outside), "not_in_uspvdb_km2": round(sum(p.area for p in outside) / 1e6, 2)}))


if __name__ == "__main__":
    main()
