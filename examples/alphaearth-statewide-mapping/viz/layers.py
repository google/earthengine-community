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
"""Earth Engine layer recipes used by the map figures.

Each function returns an ee.Image. The figures fetch them with
ee_render.fetch on an exact grid, so nothing here downloads data.
"""

from __future__ import annotations

import ee

S2_TOA = "COPERNICUS/S2_HARMONIZED"
CLOUD_SCORE = "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED"
DEM = "USGS/SRTMGL1_003"
EMBEDDINGS = "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL"


def hillshade(exaggeration: float = 3.0) -> ee.Image:
    """Gray hillshade (0 to 255) from SRTM, exaggerated for small-scale maps."""
    dem = ee.Image(DEM).select("elevation").multiply(exaggeration)
    return ee.Terrain.hillshade(dem, 315, 40).rename("hs")


def s2_true_color(year: int, region: ee.Geometry, months=(4, 10),
                  clear: float = 0.60) -> ee.Image:
    """Cloud-masked median Sentinel-2 L1C true color (B4, B3, B2 reflectance 0 to 1).

    L1C top-of-atmosphere is used for every year so 2017 and 2024 compare
    fairly (surface reflectance is not complete in the US before 2019).
    """
    start = ee.Date.fromYMD(year, months[0], 1)
    end = ee.Date.fromYMD(year, months[1], 30)
    cs = ee.ImageCollection(CLOUD_SCORE).filterBounds(region).filterDate(start, end)
    col = (ee.ImageCollection(S2_TOA).filterBounds(region).filterDate(start, end)
           .linkCollection(cs, ["cs_cdf"])
           .map(lambda im: im.updateMask(im.select("cs_cdf").gte(clear))))
    return col.select(["B4", "B3", "B2"]).median().divide(10000)


def embedding_rgb(year: int, bands=("A01", "A16", "A09")) -> ee.Image:
    """Three embedding axes as a false-color image (context only)."""
    return (ee.ImageCollection(EMBEDDINGS)
            .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
            .mosaic().select(list(bands)))


def asset(path: str) -> ee.Image:
    return ee.Image(path)
