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
"""Offline tests for the figure helpers (no Earth Engine calls)."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fig_accuracy  # noqa: E402
import fig_counties  # noqa: E402
import fig_maps  # noqa: E402
import geo  # noqa: E402
import style  # noqa: E402
from shapely.geometry import box  # noqa: E402


def test_house_width_is_1600_px():
    assert style.WIDTH_IN * style.DPI == 1600


def test_min_font_renders_at_14px_in_700px_column():
    px_at_700 = style.MIN_PT / 72 * style.DPI * 700 / 1600
    assert px_at_700 >= 14.0


def test_attribution_is_verbatim():
    assert ("The AlphaEarth Foundations Satellite Embedding dataset is produced by "
            "Google and Google DeepMind.") in style.AE_ATTRIBUTION.replace(" (CC BY 4.0)", "")


def test_grid_round_trip_extent():
    crs = geo.state_albers(box(-84.3, 33.8, -75.5, 36.6))
    g = geo.grid_for(geo.project(box(-84.3, 33.8, -75.5, 36.6), crs), crs, 1600)
    l, r, b, t = g.extent
    assert g.width == 1600
    assert r - l == pytest.approx(1600 * g.scale)
    assert t - b == pytest.approx(g.height * g.scale)
    eg = g.ee_grid()
    assert eg["affineTransform"]["scaleY"] == -g.scale
    assert eg["affineTransform"]["translateX"] == g.x0


def test_dilate_grows_one_pixel_in_8_neighbors():
    m = np.zeros((5, 5), bool)
    m[2, 2] = True
    d = fig_maps.dilate(m, 1)
    assert d.sum() == 9 and d[1:4, 1:4].all()
    assert fig_maps.dilate(np.zeros((3, 3), bool), 2).sum() == 0


def test_inside_mask_counts_pixels_in_square():
    crs = geo.state_albers(box(-80, 35, -79, 36))
    sq = box(0, 0, 1000, 1000)
    g = geo.Grid(crs, -500, 1500, 100, 20, 20)
    m = fig_maps.inside_mask(g, sq)
    assert m.sum() == 100


def test_class_breaks_are_increasing_and_rounded():
    rng = np.random.default_rng(0)
    v = np.concatenate([np.zeros(10), rng.lognormal(4, 1.5, 90)])
    b = fig_counties.class_breaks(v)
    assert all(x < y for x, y in zip(b, b[1:]))
    for x in b:
        mag = 10 ** np.floor(np.log10(x))
        assert x / mag == pytest.approx(round(x / mag))


def test_sweep_summary_median_iqr_and_filter():
    rows = [{"method": "centroid", "n_pos": "20", "seed": str(s), "f1": str(f)}
            for s, f in enumerate([0.5, 0.7, 0.9])]
    rows.append({"method": "centroid", "n_pos": "20", "seed": "9", "f1": "0.1",
                 "year": "2023"})
    for r in rows[:3]:
        r["year"] = "2024"
    out = fig_accuracy.sweep_summary(rows, "f1", {"year": 2024})
    n, mid, lo, hi, k = out["centroid"][0]
    assert (n, k) == (20, 3)
    assert mid == 0.7 and lo == 0.6 and hi == pytest.approx(0.8)
