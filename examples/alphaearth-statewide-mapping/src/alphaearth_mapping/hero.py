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
"""Hero map products on Earth Engine (method.md E4, E5, E6, E8, E9, 7.1).

Phases, each a set of batch tasks that depend on the previous phase:
  A  score rasters for 2024 and 2017, embedding change.
  B  MMU maps from the score assets, reference rasters.
  C  census tables, change confusion, county roll-up, facilities,
     components, strata census and the stratified sample, annual series.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import ee

from alphaearth_mapping import ee_protocol as ep

STRATA = {"s1": 1, "s2": 2, "s3": 3, "s4": 4, "s5": 5, "s6": 6}


def score_for_year(method: str, model: dict[str, Any], year: int, region: ee.Geometry, s2_asset: str | None) -> ee.Image:
    if method == "rf_s2":
        features, bands = ee.Image(s2_asset), ep.S2_BANDS
    else:
        features, bands = ep.embeddings(year, region), ep.BANDS
    score, _ = ep.score_image(method, features, model, bands)
    return score.toFloat().rename("score")


def embedding_change(region: ee.Geometry, y0: int = 2017, y1: int = 2024) -> ee.Image:
    """d = 1 - dot(e_y0, e_y1) at native 10 m."""
    dot = ep.embeddings(y0, region).multiply(ep.embeddings(y1, region)).reduce(ee.Reducer.sum())
    return ee.Image(1).subtract(dot).reproject(ep.proj()).toFloat().rename("d")


def solar_map(score: ee.Image, threshold: float, dom: ee.Image, mmu_px: int) -> ee.Image:
    pred = score.gte(threshold).toByte()
    return ep.mmu(pred, mmu_px).rename("solar").updateMask(dom).toByte()


def raw_map(score: ee.Image, threshold: float, dom: ee.Image) -> ee.Image:
    return score.gte(threshold).rename("solar").updateMask(dom).toByte()


def change_reference(polys: ee.FeatureCollection, dom: ee.Image, params: dict[str, Any]) -> ee.Image:
    """Reference change class: 1 new, 2 persistent, 0 absent, masked where excluded."""
    lo, hi = params["change"]["ref_new_p_year"]
    new = ep.paint(polys.filter(ee.Filter.And(ee.Filter.gte("p_year", lo), ee.Filter.lte("p_year", hi)))).reproject(ep.proj())
    persistent = ep.paint(polys.filter(ee.Filter.lte("p_year", params["change"]["ref_persistent_max_p_year"]))).reproject(ep.proj())
    excl_raw = ep.paint(polys.filter(ee.Filter.inList("p_year", params["change"]["excluded_p_year"]))).reproject(ep.proj())
    excl = ep.buffer_mask(excl_raw, 100.0)
    any_ref = new.Or(persistent)
    edge = any_ref.focalMax(1, "square", "pixels").neq(any_ref.focalMin(1, "square", "pixels"))
    cls = ee.Image(0).byte().where(new, 1).where(persistent, 2)
    return cls.updateMask(dom).updateMask(excl.Not()).updateMask(edge.Not()).rename("ref_change")


def change_map(solar_2017: ee.Image, solar_2024: ee.Image) -> ee.Image:
    """0 stable absent, 1 new, 2 persistent, 3 lost."""
    a, b = solar_2017.unmask(0), solar_2024.unmask(0)
    cls = ee.Image(0).byte().where(a.eq(0).And(b.eq(1)), 1).where(a.eq(1).And(b.eq(1)), 2).where(a.eq(1).And(b.eq(0)), 3)
    return cls.updateMask(solar_2024.mask()).rename("change").toByte()


def error_map(solar: ee.Image, ref: ee.Image) -> ee.Image:
    """1 TP, 2 FP, 3 FN, 0 TN."""
    s, r = solar.unmask(0), ref
    cls = ee.Image(0).byte().where(s.eq(1).And(r.eq(1)), 1).where(s.eq(1).And(r.eq(0)), 2).where(s.eq(0).And(r.eq(1)), 3)
    return cls.updateMask(ref.mask()).rename("error").toByte()


def census_codes(solar: ee.Image, ref: ee.Image, edge: ee.Image, leak: ee.Image) -> dict[str, ee.Image]:
    code = solar.unmask(0).multiply(2).add(ref).updateMask(ref.mask()).updateMask(leak.Not())
    return {"primary": code.updateMask(edge.Not()), "strict": code}


def strata_image(
    solar: ee.Image,
    score: ee.Image,
    ref: ee.Image,
    excluded: ee.Image,
    polys: ee.FeatureCollection,
    dom: ee.Image,
    near_miss: float,
    near_m: float = 100.0,
) -> ee.Image:
    """Stratum band 1 to 6 (method.md 7.1 v1.1)."""
    m = solar.unmask(0)
    near_map = ep.buffer_mask(m, near_m)
    near_poly = ep.buffer_mask(ep.paint(polys).reproject(ep.proj()), near_m)
    near_score = score.gte(near_miss).unmask(0)
    near = near_map.Or(near_poly).Or(near_score)
    r = ref.unmask(0)
    s = (
        ee.Image(5).byte()
        .where(m.eq(0).And(r.eq(0)).And(near), 4)
        .where(m.eq(0).And(r.eq(1)), 3)
        .where(m.eq(1).And(r.eq(0)), 2)
        .where(m.eq(1).And(r.eq(1)), 1)
        .where(excluded.eq(1), 6)
    )
    return s.updateMask(dom).rename("stratum")


def stratified_sample(strata: ee.Image, extra: ee.Image, region: ee.Geometry, counts: dict[str, int], seed: int) -> ee.FeatureCollection:
    keys = sorted(counts, key=lambda k: STRATA[k])
    return strata.addBands(extra).stratifiedSample(
        numPoints=0,
        classBand="stratum",
        region=region,
        scale=ep.SCALE,
        projection=ep.proj(),
        seed=seed,
        classValues=[STRATA[k] for k in keys],
        classPoints=[counts[k] for k in keys],
        dropNulls=False,
        tileScale=ep.TILE_SCALE,
        geometries=True,
    )


def county_table(images: dict[str, ee.Image], fips: str) -> ee.FeatureCollection:
    """Hectares per county for each 0/1 image (sum of pixelArea where 1)."""
    area = ee.Image.pixelArea().divide(1e4)
    # Masked pixels contribute nothing to the sum, so each image keeps its own mask.
    stack = ee.Image.cat([area.multiply(img).rename(name) for name, img in images.items()])
    return stack.reduceRegions(
        collection=ep.counties(fips).select(["GEOID", "NAME"]),
        reducer=ee.Reducer.sum(),
        crs=ep.CRS,
        crsTransform=ep.TRANSFORM,
        tileScale=ep.TILE_SCALE,
    )


def facility_table(polys: ee.FeatureCollection, case_ids: Sequence[int], maps: dict[str, ee.Image]) -> ee.FeatureCollection:
    """Mean of each 0/1 map over each evaluation facility polygon."""
    fc = polys.filter(ee.Filter.inList("case_id", list(case_ids)))
    stack = ee.Image.cat([img.unmask(0).rename(name) for name, img in maps.items()])
    return stack.reduceRegions(collection=fc, reducer=ee.Reducer.mean(), crs=ep.CRS, crsTransform=ep.TRANSFORM, tileScale=ep.TILE_SCALE)


def components(solar: ee.Image, score: ee.Image, polys: ee.FeatureCollection, region: ee.Geometry, match_m: float) -> ee.FeatureCollection:
    """Connected components of mapped solar, with size, max/mean score, and match flag."""
    near = ep.buffer_mask(ep.paint(polys).reproject(ep.proj()), match_m).rename("near")
    stack = solar.selfMask().rename("solar").addBands(score.rename("score")).addBands(near)
    vectors = stack.reduceToVectors(
        geometry=region,
        crs=ep.CRS,
        crsTransform=ep.TRANSFORM,
        geometryType="polygon",
        eightConnected=True,
        labelProperty="solar",
        reducer=ee.Reducer.max().combine(ee.Reducer.mean(), sharedInputs=True).forEach(["score", "near"]),
        maxPixels=ep.MAX_PIXELS,
        tileScale=ep.TILE_SCALE,
    )

    def _summarize(f):
        f = ee.Feature(f)
        geom = f.geometry()
        area = geom.area(maxError=1, proj=ep.proj())
        return f.set({
            "area_ha": area.divide(1e4),
            "max_score": f.get("score_max"),
            "mean_score": f.get("score_mean"),
            "near_polygon": f.get("near_max"),
        }).setGeometry(geom.centroid(maxError=1))

    return vectors.map(_summarize)


def annual_counts(method: str, model: dict[str, Any], years: Sequence[int], region: ee.Geometry, dom: ee.Image) -> ee.Feature:
    """Mapped pixel counts per year on the sweep grid (no MMU)."""
    grid = ep.sweep_grid()
    bands = []
    for y in years:
        emb = ep.embeddings(y, region)
        score, pred = ep.score_image(method, emb, model, ep.BANDS)
        bands.append(pred.selfMask().updateMask(dom).updateMask(grid).rename(f"y{y}"))
    counts = ee.Image.cat(bands).reduceRegion(ee.Reducer.count(), region, **ep.region_kwargs())
    return ee.Feature(None, {"kind": "annual", "counts_json": ee.String.encodeJSON(counts)})


def embedding_change_stats(d: ee.Image, ref_change: ee.Image, region: ee.Geometry) -> ee.Feature:
    """Mean and median of d by reference change class on the sweep grid."""
    img = d.updateMask(ep.sweep_grid()).addBands(ref_change)
    reducer = ee.Reducer.mean().combine(ee.Reducer.median(maxBuckets=10000), sharedInputs=True).group(groupField=1, groupName="ref_change")
    stats = img.reduceRegion(reducer, region, **ep.region_kwargs())
    return ee.Feature(None, {"kind": "embedding_change", "stats_json": ee.String.encodeJSON(stats)})
