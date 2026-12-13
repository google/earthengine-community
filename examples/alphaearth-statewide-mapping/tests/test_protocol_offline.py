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
"""Offline tests for reference.py, examples.py, and plan.py (method.md 4, 5.1)."""

import json
import random

import pytest
from shapely import geometry as sgeom

from alphaearth_mapping import examples as ex
from alphaearth_mapping import plan
from alphaearth_mapping import reference as refmod
from alphaearth_mapping import similarity


def _square(lon, lat, d):
    return {"type": "Polygon", "coordinates": [[[lon, lat], [lon + d, lat], [lon + d, lat + d], [lon, lat + d], [lon, lat]]]}


@pytest.fixture()
def facilities(tmp_path):
    feats = []
    for i in range(12):
        size = 0.003 if i % 3 else 0.0002  # about 270 m or about 18 m squares
        feats.append(
            {
                "type": "Feature",
                "geometry": _square(-78.0 + 0.05 * i, 35.5, size),
                "properties": {"case_id": 1000 + i, "p_year": 2012 + i, "p_county": "Wake" if i < 6 else "Duplin", "p_area": 1.0},
            }
        )
    path = tmp_path / "ref.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return refmod.load(path)


def test_year_rules(facilities):
    pos = refmod.positives_for_year(facilities, 2020)
    assert {f.p_year for f in pos} == set(range(2012, 2020))
    exc = refmod.excluded_for_year(facilities, 2020)
    assert {f.p_year for f in exc} == {2020, 2021}


def test_positive_points_are_inside_shrunk_polygons_and_seeded(facilities):
    a = refmod.sample_positives(facilities, 2024, 6, seed=3)
    b = refmod.sample_positives(facilities, 2024, 6, seed=3)
    c = refmod.sample_positives(facilities, 2024, 6, seed=4)
    assert a == b and a != c
    assert len({r["case_id"] for r in a}) == 6
    by_id = {f.case_id: f for f in facilities}
    for r in a:
        fac = by_id[r["case_id"]]
        pt = sgeom.Point(r["x"], r["y"])
        assert fac.geom.contains(pt)
        if r["rule"] == "buffer(-20)":
            assert fac.geom.buffer(-20).contains(pt)
    # Thin facilities fall back to representative_point.
    tiny = [f for f in facilities if f.geom.buffer(-10).is_empty]
    assert tiny, "fixture should include facilities too thin for a 10 m inner buffer"
    rows = [refmod.sample_point(f, __import__("numpy").random.default_rng(0)) for f in tiny]
    assert all(rule == "representative_point" for _, rule in rows)


def test_positive_county_filter_and_errors(facilities):
    rows = refmod.sample_positives(facilities, 2030, 3, seed=1, county="Duplin")
    by_id = {f.case_id: f for f in facilities}
    assert all(by_id[r["case_id"]].county == "Duplin" for r in rows)
    with pytest.raises(ValueError):
        refmod.sample_positives(facilities, 2013, 5, seed=1)


def test_size_class_edges():
    assert refmod.size_class(4.99) == "<5 ha"
    assert refmod.size_class(5.0) == "5-20 ha"
    assert refmod.size_class(20.0) == "5-20 ha"
    assert refmod.size_class(20.01) == ">20 ha"


@pytest.mark.parametrize("n,expected", [(5, [1, 1, 1, 1, 1]), (20, [4] * 5), (7, [2, 2, 1, 1, 1]), (0, [0] * 5)])
def test_round_robin(n, expected):
    counts = ex.round_robin(n)
    assert [counts[c] for c in ex.NEGATIVE_STRATA] == expected


def test_greedy_spacing_keeps_order_and_spacing():
    pts = [(0, 0), (100, 0), (600, 0), (700, 0), (1200, 0), (5000, 0)]
    assert ex.greedy_spacing(pts, 500, 10) == [0, 2, 4, 5]
    assert ex.greedy_spacing(pts, 500, 2) == [0, 2]


def _unit(rng, center, noise):
    return similarity.normalize([c + rng.gauss(0, noise) for c in center])


def test_loo_threshold_separable_midpoint():
    rng = random.Random(0)
    cp = similarity.normalize([1.0] * 4 + [0.0] * 60)
    cn = similarity.normalize([0.0] * 4 + [1.0] * 4 + [0.0] * 56)
    pos = [_unit(rng, cp, 0.02) for _ in range(10)]
    neg = [_unit(rng, cn, 0.02) for _ in range(10)]
    out = ex.loo_threshold(pos, neg)
    assert out["separable"] is True
    assert out["threshold"] == pytest.approx((min(out["pos_scores"]) + max(out["neg_scores"])) / 2)
    # LOO scores use the centroid without the point itself.
    others = ex.centroid(pos[1:])
    assert out["pos_scores"][0] == pytest.approx(similarity.dot(pos[0], others))


def test_threshold_youden_when_overlapping():
    # pos 0.9 0.6 0.4, neg 0.5 0.3 0.1. Best J = 2/3 at t in (0.5, 0.6] and
    # at t in (0.3, 0.4]. The lowest run wins: midpoint of (0.3, 0.4] = 0.35.
    t, separable, j = ex.threshold_from_scores([0.9, 0.6, 0.4], [0.5, 0.3, 0.1])
    assert not separable
    assert j == pytest.approx(2 / 3)
    assert t == pytest.approx(0.35)


def test_threshold_tied_contiguous_run_uses_run_midpoint():
    # pos 0.8, 0.7 and neg 0.75, 0.2: J=0.5 on (0.2,0.7] and (0.75,0.8], and
    # J=0.5 also for (0.7,0.75]? There TPR=0.5, FPR=0.5 -> 0. So runs are split.
    t, separable, j = ex.threshold_from_scores([0.8, 0.7], [0.75, 0.2])
    assert not separable and j == pytest.approx(0.5)
    assert t == pytest.approx((0.2 + 0.7) / 2)


def test_loo_needs_two_positives():
    with pytest.raises(ValueError):
        ex.loo_threshold([[1.0, 0.0]], [[0.0, 1.0]])


def test_fingerprint_stable_and_sensitive():
    a = plan.fingerprint({"k": 1, "v": [1, 2]})
    assert a == plan.fingerprint({"v": [1, 2], "k": 1})
    assert a != plan.fingerprint({"k": 2, "v": [1, 2]})
    assert len(a) == 10


def test_experiment_grid_covers_e1_e2_e3_e7():
    params = {"years": {"dev": 2023, "test": 2024}, "examples": {"n_pos_grid": [5, 10, 20, 50, 100], "n_pos_hero": 20}}
    keys = plan.experiment_grid(params)
    names = {k.name for k in keys}
    assert len(keys) == len(names)
    assert "base_2023_rf_n20_r2ref_grid" in names
    assert "base_2024_rf_s2_n100_r1_grid" in names
    assert "base_2024_knn_n20_r2ref_grid" in names
    # 3 (E1) + 5 (E2) + 5 (E3) + 2 (E7, centroid n20 is in E2) runs, times 2 rounds.
    assert len(keys) == 2 * (3 + 5 + 5 + 2)
    assert not any(k.hn == "interp" for k in keys)
    with_hero = plan.experiment_grid(params, hero="rf")
    assert "base_2024_rf_n20_r2interp_grid" in {k.name for k in with_hero}
    assert "base_2024_rf_n50_r1_grid" in {k.name for k in with_hero}


def test_runkey_round_and_hn_must_agree():
    with pytest.raises(ValueError):
        plan.RunKey(2024, "centroid", 20, 2)
    with pytest.raises(ValueError):
        plan.RunKey(2024, "centroid", 20, 1, hn="ref")
    k = plan.RunKey(2024, "centroid", 20, 2, hn="interp")
    assert k.round1().name == "base_2024_centroid_n20_r1_grid"


def test_candidate_pool_respects_state_and_distance(facilities):
    state = sgeom.box(*refmod.to_albers(sgeom.box(-78.1, 35.4, -77.3, 35.7)).bounds)
    rows = plan.candidate_pool(state, facilities, 300, seed=1, min_dist_m=100)
    assert len(rows) == 300
    assert rows == plan.candidate_pool(state, facilities, 300, seed=1, min_dist_m=100)
    for r in rows[:100]:
        p = sgeom.Point(r["x"], r["y"])
        assert state.contains(p)
        assert all(f.geom.distance(p) >= 100 for f in facilities)


def test_pick_random_negatives_round_robin_and_seeded():
    pool = [{"pid": f"p{i}", "stratum": ex.NEGATIVE_STRATA[i % 5], "x": i, "y": 0} for i in range(100)]
    a = plan.pick_random_negatives(pool, 7, seed=2)
    assert a == plan.pick_random_negatives(pool, 7, seed=2)
    assert [r["nlcd_class"] for r in a].count("developed") == 2
    assert all(r["label"] == 0 and r["role"] == "negative_random" for r in a)
    with pytest.raises(ValueError):
        plan.pick_random_negatives(pool[:5], 10, seed=1)


def test_nlcd_stratum():
    strata = {"developed": [21, 22], "other": [31]}
    assert plan.nlcd_stratum(22, strata) == "developed"
    assert plan.nlcd_stratum(11, strata) is None
    assert plan.nlcd_stratum(None, strata) is None


def test_hard_negatives_spacing():
    cands = [{"pid": str(i), "x": 300.0 * i, "y": 0.0} for i in range(10)]
    out = plan.pick_hard_negatives(cands, 3, 500)
    assert [r["pid"] for r in out] == ["0", "2", "4"]


def test_hero_seed_is_fifth_ranked_not_best():
    f1 = {s: 0.5 + 0.01 * s for s in range(10)}  # seed 9 best
    assert plan.hero_seed(f1) == 5  # ranks: 9, 8, 7, 6, 5
    with pytest.raises(ValueError):
        plan.hero_seed({0: 0.1})


def test_hero_method_prefers_centroid_within_margin():
    assert plan.hero_method({"centroid": 0.80, "knn": 0.815, "rf": 0.79}) == "centroid"
    assert plan.hero_method({"centroid": 0.70, "knn": 0.75, "rf": 0.79}) == "rf"
