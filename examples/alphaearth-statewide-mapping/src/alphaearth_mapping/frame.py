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
"""Evaluation frame for the sweep: strata, a frozen point sample, and weights.

The sweep scores every model on one frozen, weighted point sample instead of
a statewide census per run. The strata image needs no embeddings, so its 10 m
census (N_h per stratum) is cheap.

Strata: 1 inside any USPVDB polygon (any year), 2 within `near_m` of a
polygon, 3 to 7 far zone by NLCD 2021 group (developed, forest, agriculture,
wetlands, other). Open water and ice are outside the frame.
"""

from __future__ import annotations

from collections.abc import Sequence

import ee

from alphaearth_mapping import ee_protocol as ep

NLCD_GROUPS = {
    3: [21, 22, 23, 24],  # developed
    4: [41, 42, 43],  # forest
    5: [81, 82],  # agriculture
    6: [90, 95],  # wetlands
    7: [31, 52, 71],  # other
}
STRATUM_NAMES = {1: "inside", 2: "near", 3: "far_developed", 4: "far_forest", 5: "far_agriculture", 6: "far_wetlands", 7: "far_other"}


def strata_image(polys: ee.FeatureCollection, fips: str, near_m: float) -> ee.Image:
    lc = ep.nlcd_2021().select("landcover")
    inside = ep.paint(polys).reproject(ep.proj())
    near = ep.paint(ep.buffered(polys, near_m)).reproject(ep.proj())
    s = ee.Image(0).byte()
    for code, classes in NLCD_GROUPS.items():
        s = s.where(lc.remap(classes, [1] * len(classes), 0).eq(1), code)
    s = s.where(near.eq(1), 2).where(inside.eq(1), 1)
    return s.selfMask().clip(ep.state(fips)).rename("stratum")


def census_feature(strata: ee.Image, region: ee.Geometry) -> ee.Feature:
    freq = strata.reduceRegion(ee.Reducer.frequencyHistogram(), region, **ep.region_kwargs())
    return ee.Feature(None, {"kind": "frame_census", "freq_json": ee.String.encodeJSON(freq)})


def sample(strata: ee.Image, region: ee.Geometry, counts: dict[int, int], seed: int) -> ee.FeatureCollection:
    """Seeded stratified points with stratum and NLCD class."""
    keys = sorted(counts)
    img = strata.addBands(ep.nlcd_2021().select("landcover").rename("nlcd"))
    return img.stratifiedSample(
        numPoints=0,
        classBand="stratum",
        region=region,
        scale=ep.SCALE,
        projection=ep.proj(),
        seed=seed,
        classValues=keys,
        classPoints=[counts[k] for k in keys],
        dropNulls=True,
        tileScale=ep.TILE_SCALE,
        geometries=True,
    ).map(lambda f: f.set("kind", "frame_point"))


def weights(n_h: dict[int, int], counts_sampled: dict[int, int]) -> dict[int, float]:
    """Horvitz-Thompson weight per stratum: N_h / n_h."""
    return {h: n_h[h] / counts_sampled[h] for h in counts_sampled if counts_sampled[h]}


def s2_at_points(points: ee.FeatureCollection, region: ee.Geometry, year: int = 2024) -> ee.FeatureCollection:
    """Sentinel-2 annual median bands at points only (no statewide composite)."""
    med = ep.s2_median(year, region)
    return med.reduceRegions(points, ee.Reducer.first().forEachBand(med), crs=ep.CRS, crsTransform=ep.TRANSFORM, tileScale=ep.TILE_SCALE)


def embeddings_at_points(points: ee.FeatureCollection, years: Sequence[int], region: ee.Geometry) -> ee.FeatureCollection:
    """Embedding bands for each year at points, named A00_2024 and so on."""
    img = ee.Image.cat([ep.embeddings(y, region).rename([f"{b}_{y}" for b in ep.BANDS]) for y in years])
    return img.reduceRegions(points, ee.Reducer.first().forEachBand(img), crs=ep.CRS, crsTransform=ep.TRANSFORM, tileScale=ep.TILE_SCALE)
