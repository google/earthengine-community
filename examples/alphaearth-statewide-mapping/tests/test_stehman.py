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
"""Tests for stehman.py: hand values plus the method.md 7.3 invariants."""

import math

import numpy as np
import pytest

from alphaearth_mapping import metrics, stehman

# Two strata, hand-computed below. Points are (stratum, map, ref).
HAND = [
    ("A", 1, 1), ("A", 1, 1), ("A", 1, 0), ("A", 0, 0),
    ("B", 0, 0), ("B", 0, 0), ("B", 0, 1), ("B", 0, 0),
]
HAND_N = {"A": 100, "B": 900}
FPC_A = 1 - 4 / 100
FPC_B = 1 - 4 / 900


def _hand():
    s, m, r = stehman.split_records(HAND)
    return stehman.stehman_estimate(s, m, r, HAND_N, domain_area_km2=2000.0)


def test_hand_area_proportion():
    res = _hand()
    # Y = 100 * 0.5 + 900 * 0.25 = 275, X = 1000.
    assert res.area_proportion.est == pytest.approx(0.275, abs=1e-15)
    # var(ref | A) = 1/3, var(ref | B) = 1/4, both with ddof 1.
    var = (100**2 * FPC_A * (1 / 3) / 4 + 900**2 * FPC_B * 0.25 / 4) / 1000**2
    assert res.area_proportion.se == pytest.approx(math.sqrt(var), rel=1e-12)
    lo, hi = res.area_proportion.ci95
    assert lo == pytest.approx(0.275 - metrics.Z_95 * math.sqrt(var), rel=1e-12)
    assert hi == pytest.approx(0.275 + metrics.Z_95 * math.sqrt(var), rel=1e-12)
    assert res.area_km2.est == pytest.approx(550.0)
    assert res.area_km2.se == pytest.approx(2000 * math.sqrt(var), rel=1e-12)


def test_hand_precision_recall_oa_f1():
    res = _hand()
    # Precision: Y = 100 * 2/4, X = 100 * 3/4. Residuals in A: 1/3, 1/3, -2/3, 0.
    assert res.precision.est == pytest.approx(2 / 3, abs=1e-15)
    var_p = 100**2 * FPC_A * (2 / 9) / 4 / 75**2
    assert res.precision.se == pytest.approx(math.sqrt(var_p), rel=1e-12)
    # Recall: Y = 50, X = 50 + 225. Residuals A: 9/11, 9/11, 0, 0. B: 0, 0, -2/11, 0.
    assert res.recall.est == pytest.approx(2 / 11, abs=1e-15)
    var_a = 4 * (9 / 22) ** 2 / 3
    var_b = (2 / 11) ** 2 * 0.25
    var_r = (100**2 * FPC_A * var_a / 4 + 900**2 * FPC_B * var_b / 4) / 275**2
    assert res.recall.se == pytest.approx(math.sqrt(var_r), rel=1e-12)
    # OA: agreement 3 of 4 in both strata.
    assert res.overall_accuracy.est == pytest.approx(0.75, abs=1e-15)
    var_o = (100**2 * FPC_A * 0.25 / 4 + 900**2 * FPC_B * 0.25 / 4) / 1000**2
    assert res.overall_accuracy.se == pytest.approx(math.sqrt(var_o), rel=1e-12)
    assert res.f1 == pytest.approx(2 / 7, abs=1e-15)


def test_hand_error_matrix():
    m = _hand().error_matrix
    # Row = map, column = ref. W_A = 0.1, W_B = 0.9.
    assert m[1][1] == pytest.approx(0.05)
    assert m[1][0] == pytest.approx(0.025)
    assert m[0][1] == pytest.approx(0.225)
    assert m[0][0] == pytest.approx(0.7)
    assert m[0][1] + m[1][1] == pytest.approx(_hand().area_proportion.est)


def _population(rng, sizes, p_map, p_ref_given_map):
    """Per-stratum population arrays of map and ref labels."""
    pop = {}
    for h, size in sizes.items():
        m = (rng.random(size) < p_map[h]).astype(int)
        r = np.where(
            m == 1,
            rng.random(size) < p_ref_given_map[h][1],
            rng.random(size) < p_ref_given_map[h][0],
        ).astype(int)
        pop[h] = (m, r)
    return pop


def test_census_identity():
    """n_h = N_h for all h gives population values and zero variance."""
    rng = np.random.default_rng(7)
    sizes = {"h1": 40, "h2": 70, "h3": 200, "h4": 15}
    p_map = {"h1": 0.9, "h2": 0.1, "h3": 0.02, "h4": 0.3}
    p_ref = {"h1": (0.2, 0.7), "h2": (0.15, 0.6), "h3": (0.01, 0.5), "h4": (0.1, 0.4)}
    pop = _population(rng, sizes, p_map, p_ref)
    s = [h for h in sizes for _ in range(sizes[h])]
    m = np.concatenate([pop[h][0] for h in sizes])
    r = np.concatenate([pop[h][1] for h in sizes])
    res = stehman.stehman_estimate(s, list(m), list(r), sizes, domain_area_km2=5.0)
    c = metrics.Confusion.from_pairs(list(r), list(m))
    assert res.area_proportion.est == pytest.approx(r.mean(), abs=1e-12)
    assert res.precision.est == pytest.approx(metrics.precision(c), abs=1e-12)
    assert res.recall.est == pytest.approx(metrics.recall(c), abs=1e-12)
    assert res.overall_accuracy.est == pytest.approx(metrics.accuracy(c), abs=1e-12)
    assert res.f1 == pytest.approx(metrics.f1(c), abs=1e-12)
    for q in stehman.QUANTITIES:
        assert getattr(res, q).se == 0.0
    assert res.area_km2.se == 0.0
    total = c.n
    assert res.error_matrix[1][1] == pytest.approx(c.tp / total, abs=1e-12)
    assert res.error_matrix[1][0] == pytest.approx(c.fp / total, abs=1e-12)
    assert res.error_matrix[0][1] == pytest.approx(c.fn / total, abs=1e-12)
    assert res.error_matrix[0][0] == pytest.approx(c.tn / total, abs=1e-12)


@pytest.mark.parametrize("seed", range(10))
@pytest.mark.parametrize("fpc", [False, True])
def test_olofsson_identity(seed, fpc):
    """Strata = map classes reproduces metrics.stratified_estimate to 1e-12."""
    rng = np.random.default_rng(seed)
    n1 = int(rng.integers(5, 300))
    n0 = int(rng.integers(5, 300))
    tp = int(rng.integers(0, n1 + 1))
    fn = int(rng.integers(0, n0 + 1))
    w1 = float(rng.uniform(0.001, 0.5))
    # With fpc on, N_h = 1e15 makes (1 - n_h / N_h) = 1 to about 1e-13.
    total = 1e15 if fpc else 1e7
    sizes = {1: w1 * total, 0: (1 - w1) * total}
    s = [1] * n1 + [0] * n0
    m = [1] * n1 + [0] * n0
    r = [1] * tp + [0] * (n1 - tp) + [1] * fn + [0] * (n0 - fn)
    res = stehman.stehman_estimate(s, m, r, sizes, finite_population_correction=fpc)
    ols = metrics.stratified_estimate(metrics.Confusion(tp, n1 - tp, fn, n0 - fn), w1)
    pairs = [
        (res.area_proportion.est, ols.area_proportion),
        (res.area_proportion.se, ols.area_proportion_se),
        (res.precision.est, ols.users_accuracy),
        (res.precision.se, ols.users_accuracy_se),
        (res.overall_accuracy.est, ols.overall_accuracy),
        (res.overall_accuracy.se, ols.overall_accuracy_se),
    ]
    if ols.area_proportion > 0:
        pairs += [
            (res.recall.est, ols.producers_accuracy),
            (res.recall.se, ols.producers_accuracy_se),
        ]
    else:
        assert math.isnan(res.recall.est)
    for got, want in pairs:
        assert got == pytest.approx(want, abs=1e-12, rel=0)
    assert res.error_matrix[1][1] == pytest.approx(w1 * tp / n1, abs=1e-12)
    assert res.error_matrix[0][1] == pytest.approx((1 - w1) * fn / n0, abs=1e-12)


def test_coverage_rare_class_four_strata():
    """95% CIs cover the truth 93% to 97% of the time over 2,000 samples.

    Population: 2,000,000 pixels, 0.1% solar (2,000 pixels). Strata mirror
    method.md 7.1. The rare class sits in h1 (mapped), h2 (near), and h4
    (near-miss) at rates where n_h * p_h >= 2.5. h3 holds no solar.
    """
    # (map, ref) categories: m1r1, m1r0, m0r1, m0r0; then n_h.
    pop = {
        "h1": ([1500, 500, 0, 0], 250),
        "h2": ([0, 0, 400, 3600], 100),
        "h4": ([0, 0, 100, 5900], 150),
        "h3": ([0, 0, 0, 1988000], 250),
    }
    cats = [(1, 1), (1, 0), (0, 1), (0, 0)]
    sizes = {h: sum(c) for h, (c, _) in pop.items()}
    total = sum(sizes.values())
    true_p = sum(c[0] + c[2] for c, _ in pop.values()) / total
    assert true_p == pytest.approx(0.001)
    true_prec = 1500 / 2000
    rng = np.random.default_rng(0)
    reps = 2000
    hit_area = hit_prec = 0
    for _ in range(reps):
        s, m, r = [], [], []
        for h, (counts, n) in pop.items():
            k = rng.multivariate_hypergeometric(counts, n)
            for (mm, rr), kk in zip(cats, k):
                s += [h] * int(kk)
                m += [mm] * int(kk)
                r += [rr] * int(kk)
        res = stehman.stehman_estimate(s, m, r, sizes)
        lo, hi = res.area_proportion.ci95
        hit_area += lo <= true_p <= hi
        lo, hi = res.precision.ci95
        hit_prec += lo <= true_prec <= hi
    assert 0.93 <= hit_area / reps <= 0.97
    assert 0.93 <= hit_prec / reps <= 0.97


def _sample():
    rng = np.random.default_rng(3)
    sizes = {"h1": 5000, "h2": 20000, "h3": 900000, "h4": 60000}
    n = {"h1": 60, "h2": 30, "h3": 50, "h4": 40}
    p_ref = {"h1": 0.7, "h2": 0.1, "h3": 0.0, "h4": 0.05}
    s, m, r = [], [], []
    for h in sizes:
        s += [h] * n[h]
        m += [1 if h == "h1" else 0] * n[h]
        r += list((rng.random(n[h]) < p_ref[h]).astype(int))
    return s, m, r, sizes


def test_bootstrap_is_seeded_and_brackets_estimate():
    s, m, r, sizes = _sample()
    a = stehman.stratified_bootstrap(s, m, r, sizes, domain_area_km2=100.0, reps=500, seed=0)
    b = stehman.stratified_bootstrap(s, m, r, sizes, domain_area_km2=100.0, reps=500, seed=0)
    c = stehman.stratified_bootstrap(s, m, r, sizes, domain_area_km2=100.0, reps=500, seed=1)
    assert a == b
    assert a != c
    est = stehman.stehman_estimate(s, m, r, sizes, domain_area_km2=100.0)
    values = {
        "precision": est.precision.est,
        "recall": est.recall.est,
        "f1": est.f1,
        "area_km2": est.area_km2.est,
        "area_proportion": est.area_proportion.est,
        "overall_accuracy": est.overall_accuracy.est,
    }
    for key, value in values.items():
        lo, hi = a[key]
        assert lo <= value <= hi, key
        assert lo < hi, key


def test_bootstrap_default_reps_and_census_degenerate():
    # Strata of identical points resample to themselves, so every interval
    # collapses to a point.
    s = ["a"] * 3 + ["b"] * 3
    m = [1, 1, 1, 0, 0, 0]
    r = [1, 1, 1, 0, 0, 0]
    out = stehman.stratified_bootstrap(s, m, r, {"a": 10, "b": 90})
    for key in ("precision", "recall", "f1", "overall_accuracy"):
        assert out[key] == (1.0, 1.0)
    assert out["area_proportion"] == pytest.approx((0.1, 0.1))
    assert "area_km2" not in out


def test_stratum_with_one_point_adds_no_variance():
    s = ["a", "a", "a", "b"]
    m = [1, 1, 0, 0]
    r = [1, 0, 0, 1]
    res = stehman.stehman_estimate(s, m, r, {"a": 30, "b": 70})
    # p = (30 * 1/3 + 70 * 1) / 100. Only stratum a contributes variance.
    assert res.area_proportion.est == pytest.approx(0.8)
    var = 30**2 * (1 - 3 / 30) * (1 / 3) / 3 / 100**2
    assert res.area_proportion.se == pytest.approx(math.sqrt(var), rel=1e-12)


def test_zero_denominator_gives_nan():
    s = ["a", "a", "b", "b"]
    m = [0, 0, 0, 0]
    r = [1, 0, 0, 0]
    res = stehman.stehman_estimate(s, m, r, {"a": 10, "b": 10})
    assert math.isnan(res.precision.est) and math.isnan(res.precision.se)
    assert res.recall.est == 0.0
    assert math.isnan(res.f1)
    boot = stehman.stratified_bootstrap(s, m, r, {"a": 10, "b": 10}, reps=50)
    assert all(math.isnan(v) for v in boot["precision"])


def test_missing_reference_is_dropped():
    s = ["a", "a", "a", "b", "b"]
    m = [1, 1, 0, 0, 0]
    r = [1, None, 0, float("nan"), 0]
    res = stehman.stehman_estimate(s, m, r, {"a": 10, "b": 10})
    assert res.n_used == 3
    assert res.n_dropped == 2
    with pytest.raises(ValueError, match="no usable sample"):
        stehman.stehman_estimate(["a", "b"], [1, 0], [1, None], {"a": 5, "b": 5})


def test_bad_input_raises():
    with pytest.raises(ValueError, match="no pixel count"):
        stehman.stehman_estimate(["z"], [1], [1], {"a": 5})
    with pytest.raises(ValueError, match="0 or 1"):
        stehman.stehman_estimate(["a"], [2], [1], {"a": 5})
    with pytest.raises(ValueError, match="n_h > N_h"):
        stehman.stehman_estimate(["a", "a"], [1, 1], [1, 1], {"a": 1})
    with pytest.raises(ValueError, match="differ in length"):
        stehman.stehman_estimate(["a"], [1, 0], [1], {"a": 5})


def test_empty_stratum_with_zero_pixels_is_ignored():
    res = stehman.stehman_estimate(["a", "a"], [1, 0], [1, 0], {"a": 10, "empty": 0})
    assert res.area_proportion.est == pytest.approx(0.5)


def test_assess_accepts_dict_records_and_reports_hectares():
    records = [{"stratum": h, "map_label": mm, "ref_label": rr} for h, mm, rr in HAND]
    # HAND_N has 1,000 pixels, so 2,000 km2 means 2 km2 (2e6 m2) per pixel.
    out = stehman.assess(records, HAND_N, domain_area_km2=2000.0, reps=200, pixel_area_m2=2e6)
    assert out["area_km2"]["est"] == pytest.approx(550.0)
    assert out["area_ha"]["est"] == pytest.approx(55000.0)
    assert out["f1"] == pytest.approx(2 / 7)
    assert out["bootstrap"]["reps"] == 200 and out["bootstrap"]["seed"] == 0
    for key in ("precision", "recall", "f1", "area_km2"):
        assert out["bootstrap"][key]["ci95_low"] <= out["bootstrap"][key]["ci95_high"]
    assert out["error_matrix"][0][0] == pytest.approx(0.7)


# Jeffreys Monte Carlo (method.md 7.3 v1.1). Map label is constant per stratum.
J_N = {"s1": 1000, "s2": 500, "s3": 400, "s6": 200}
J_n = {"s1": 10, "s2": 20, "s3": 10, "s6": 5}
J_y = {"s1": 9, "s2": 5, "s3": 2, "s6": 1}
J_MAP = {"s1": 1, "s2": 1, "s3": 0, "s6": None}


def test_jeffreys_point_estimates_hand_values():
    out = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP, draws=2000)
    # p = 0.9, 0.25, 0.2, 0.2. TP = 900 + 125, T = 1025 + 80, s6 adds 40 to area.
    assert out["precision"]["est"] == pytest.approx(1025 / 1500)
    assert out["recall"]["est"] == pytest.approx(1025 / 1105)
    p, r = 1025 / 1500, 1025 / 1105
    assert out["f1"]["est"] == pytest.approx(2 * p * r / (p + r))
    assert out["area_km2"]["est"] == pytest.approx(1145 * 100 / 1e6)
    assert out["area_ha"]["est"] == pytest.approx(1145 * 100 / 1e4)
    assert out["strata"] == ["s1", "s2", "s3", "s6"] and out["excluded"] == []


def test_jeffreys_matches_stehman_point_estimates():
    """Same plug-in precision and recall as the ratio estimator (no s6)."""
    keys = ["s1", "s2", "s3"]
    s, m, r = [], [], []
    for h in keys:
        s += [h] * J_n[h]
        m += [J_MAP[h]] * J_n[h]
        r += [1] * J_y[h] + [0] * (J_n[h] - J_y[h])
    sizes = {h: J_N[h] for h in keys}
    ratio = stehman.stehman_estimate(s, m, r, sizes)
    jef = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP, draws=100, exclude=["s6"])
    assert jef["precision"]["est"] == pytest.approx(ratio.precision.est, abs=1e-12)
    assert jef["recall"]["est"] == pytest.approx(ratio.recall.est, abs=1e-12)
    assert jef["excluded"] == ["s6"]


def test_jeffreys_is_seeded_and_brackets_estimate():
    a = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP)
    b = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP)
    c = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP, seed=1)
    assert a == b
    assert a != c
    assert a["draws"] == 10000 and a["seed"] == 0
    for key in ("precision", "recall", "f1", "area_km2", "area_ha"):
        lo, hi = a[key]["ci95_jeffreys"]
        assert lo < a[key]["est"] < hi, key


def test_jeffreys_coverage_rare_class_five_strata():
    """Jeffreys 95% intervals cover the truth 93% to 98% of the time.

    Simulated truth follows ROOT/method_sim/sim_design2.py: NC-like strata
    s1 to s5, 0.1% prevalence, sample 100/200/150/300/150 drawn without
    replacement (hypergeometric) from the finite population. s5 holds no PV,
    so A0 is true and s5 is excluded as in the headline numbers.
    """
    keys = ["s1", "s2", "s3", "s4", "s5"]
    sizes = np.array([1_088_000, 335_000, 202_000, 7_000_000, 0])
    solar = np.array([1_082_000, 85_000, 148_000, 51_000, 0])
    sizes[4] = 1_366_000_000 - sizes[:4].sum()
    assert solar.sum() / sizes.sum() == pytest.approx(0.001)
    maps = {"s1": 1, "s2": 1, "s3": 0, "s4": 0, "s5": 0}
    alloc = np.array([100, 200, 150, 300, 150])
    truth = {
        "precision": (solar[0] + solar[1]) / (sizes[0] + sizes[1]),
        "recall": (solar[0] + solar[1]) / solar.sum(),
        "area_km2": solar.sum() * 100 / 1e6,
    }
    rng = np.random.default_rng(0)
    reps = 1500
    hits = dict.fromkeys(truth, 0)
    for _ in range(reps):
        y = rng.hypergeometric(solar[:4], sizes[:4] - solar[:4], alloc[:4])
        y = np.append(y, 0)  # no PV in s5, every far-zone point is negative
        out = stehman.jeffreys_mc(
            dict(zip(keys, sizes)),
            dict(zip(keys, alloc)),
            dict(zip(keys, y)),
            maps,
            draws=2000,
            seed=int(rng.integers(2**31)),
            exclude=["s5"],
        )
        for key, value in truth.items():
            lo, hi = out[key]["ci95_jeffreys"]
            hits[key] += lo <= value <= hi
    for key in truth:
        assert 0.93 <= hits[key] / reps <= 0.98, (key, hits[key] / reps)


def test_jeffreys_rejects_bad_input():
    with pytest.raises(ValueError, match="missing"):
        stehman.jeffreys_mc({"a": 10}, {}, {"a": 1}, {"a": 1})
    with pytest.raises(ValueError, match="0, 1, or None"):
        stehman.jeffreys_mc({"a": 10}, {"a": 2}, {"a": 1}, {"a": 2})
    with pytest.raises(ValueError, match="y_h <= n_h"):
        stehman.jeffreys_mc({"a": 10}, {"a": 2}, {"a": 3}, {"a": 1})
    with pytest.raises(ValueError, match="n_h > N_h"):
        stehman.jeffreys_mc({"a": 1}, {"a": 2}, {"a": 1}, {"a": 1})
    with pytest.raises(ValueError, match="no strata"):
        stehman.jeffreys_mc({"a": 10}, {"a": 2}, {"a": 1}, {"a": 1}, exclude=["a"])


def test_jeffreys_no_mapped_strata_gives_nan_precision():
    out = stehman.jeffreys_mc({"a": 10}, {"a": 4}, {"a": 2}, {"a": 0}, draws=50)
    assert math.isnan(out["precision"]["est"])
    assert all(math.isnan(v) for v in out["precision"]["ci95_jeffreys"])
    assert out["recall"]["est"] == 0.0


def test_sparse_strata_warnings():
    warnings = stehman.sparse_strata_warnings(
        {"s1": 100, "s4": 300, "s5": 150}, {"s1": 97, "s4": 12, "s5": 0}
    )
    assert warnings == [
        "stratum s1: 3 reference negatives (< 5)",
        "stratum s5: 0 reference positives (< 5)",
    ]
    assert stehman.sparse_strata_warnings({"a": 20}, {"a": 10}) == []


def test_domain_area_is_checked_against_pixel_count():
    s, m, r = stehman.split_records(HAND)
    derived = stehman.stehman_estimate(s, m, r, HAND_N, pixel_area_m2=100.0)
    # 1,000 pixels of 100 m2 = 0.1 km2.
    assert derived.area_km2.est == pytest.approx(0.1 * 0.275)
    with pytest.raises(ValueError, match="domain_area_km2"):
        stehman.stehman_estimate(s, m, r, HAND_N, domain_area_km2=2000.0, pixel_area_m2=100.0)
    with pytest.raises(ValueError, match="domain_area_km2"):
        stehman.assess(HAND, HAND_N, domain_area_km2=2000.0, reps=10)
    with pytest.raises(ValueError, match="domain_area_km2"):
        stehman.stratified_bootstrap(s, m, r, HAND_N, 2000.0, reps=10, pixel_area_m2=100.0)
    out = stehman.assess(HAND, HAND_N, reps=10)
    assert out["area_km2"]["est"] == pytest.approx(0.0275)


def test_jeffreys_prior_is_beta_half_half():
    """0 of 10 in a 1e6-pixel stratum: area high = 100 km2 * Beta(0.5, 10.5) q0.975.

    q0.975 of Beta(0.5, 10.5) is 0.217063 (numeric integration), so the
    upper limit is 21.706 km2. A uniform Beta(1, 1) prior gives 28.49.
    """
    out = stehman.jeffreys_mc({"a": 1_000_000}, {"a": 10}, {"a": 0}, {"a": 1}, draws=200_000)
    assert out["area_km2"]["ci95_jeffreys"][1] == pytest.approx(21.706, rel=0.01)
    assert out["area_km2"]["est"] == 0.0
    assert out["area_km2"]["brackets_est"] is False


def test_jeffreys_flags_interval_that_excludes_estimate():
    sizes = {"s1": 1000, "s5": 100_000_000}
    n = {"s1": 10, "s5": 150}
    y = {"s1": 9, "s5": 0}
    maps = {"s1": 1, "s5": 0}
    kept = stehman.jeffreys_mc(sizes, n, y, maps, draws=4000)
    assert kept["area_km2"]["brackets_est"] is False
    assert kept["recall"]["brackets_est"] is False
    assert kept["precision"]["brackets_est"] is True
    assert any(w.startswith("area_km2:") for w in kept["warnings"])
    assert any(w.startswith("recall:") for w in kept["warnings"])
    dropped = stehman.jeffreys_mc(sizes, n, y, maps, draws=4000, exclude=["s5"])
    assert dropped["recall"]["est"] == 1.0
    ok = stehman.jeffreys_mc(J_N, J_n, J_y, J_MAP, draws=4000)
    assert ok["warnings"] == []
    assert all(ok[k]["brackets_est"] for k in ("precision", "recall", "f1", "area_km2"))


def test_far_zone_rule_drops_far_stratum_when_no_positives():
    sizes = {"s1": 1000, "s2": 500, "s3": 400, "s5": 10_000_000}
    n = {"s1": 10, "s2": 20, "s3": 10, "s5": 150}
    maps = {"s1": 1, "s2": 1, "s3": 0, "s5": 0}
    out = stehman.jeffreys_far_zone(sizes, n, {"s1": 9, "s2": 5, "s3": 2, "s5": 0}, maps, draws=4000)
    assert out["headline"] == "a0" and out["with_far"] is None
    assert out["assumption"] == "A0: no PV in s5"
    assert out["a0"]["excluded"] == ["s5"]
    assert out["a0"]["recall"]["est"] == pytest.approx(1025 / 1105)
    assert out["far_zone_positives"] == 0 and out["far_zone_n"] == 150
    # One-sided 95% bound for 0 of 150: 1 - 0.05 ** (1 / 150) = 0.019773.
    assert out["far_zone_p_upper95"] == pytest.approx(0.019773, abs=1e-6)
    assert out["far_zone_km2_upper95"] == pytest.approx(0.019773 * 1000, rel=1e-4)
    assert out["warnings"] == []


def test_far_zone_rule_includes_far_stratum_with_positives():
    sizes = {"s1": 1000, "s2": 500, "s3": 400, "s5": 10_000_000}
    n = {"s1": 10, "s2": 20, "s3": 10, "s5": 150}
    maps = {"s1": 1, "s2": 1, "s3": 0, "s5": 0}
    out = stehman.jeffreys_far_zone(sizes, n, {"s1": 9, "s2": 5, "s3": 2, "s5": 3}, maps, draws=4000)
    assert out["headline"] == "with_far" and out["assumption"] is None
    assert out["with_far"]["excluded"] == []
    # s5 adds 1e7 * 3 / 150 = 200,000 solar pixels to T.
    assert out["with_far"]["recall"]["est"] == pytest.approx(1025 / (1105 + 200_000))
    assert out["a0"]["recall"]["est"] == pytest.approx(1025 / 1105)
    assert out["far_zone_p_upper95"] is None
    assert any("A0 fails" in w for w in out["warnings"])
    with pytest.raises(ValueError, match="far stratum"):
        stehman.jeffreys_far_zone(sizes, n, {"s1": 9, "s2": 5, "s3": 2, "s5": 3}, maps, far_stratum="s9")
