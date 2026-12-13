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
"""Offline tests for metrics.py with hand-computed values."""

import math

import pytest

from alphaearth_mapping import metrics

C = metrics.Confusion(tp=40, fp=10, fn=20, tn=30)


def test_from_pairs_counts_each_cell():
    ref = [1, 1, 0, 0, 1]
    pred = [1, 0, 1, 0, 1]
    assert metrics.Confusion.from_pairs(ref, pred) == metrics.Confusion(2, 1, 1, 1)


def test_from_pairs_rejects_bad_input():
    with pytest.raises(ValueError):
        metrics.Confusion.from_pairs([1], [1, 0])
    with pytest.raises(ValueError):
        metrics.Confusion.from_pairs([2], [1])


def test_basic_metrics_match_hand_values():
    assert metrics.precision(C) == pytest.approx(0.8)
    assert metrics.recall(C) == pytest.approx(40 / 60)
    assert metrics.f1(C) == pytest.approx(80 / 110)
    assert metrics.iou(C) == pytest.approx(40 / 70)
    assert metrics.accuracy(C) == pytest.approx(0.7)
    assert metrics.specificity(C) == pytest.approx(0.75)
    assert metrics.balanced_accuracy(C) == pytest.approx((40 / 60 + 0.75) / 2)
    # kappa: po=0.7, pe=(50*60+50*40)/100^2=0.5
    assert metrics.cohen_kappa(C) == pytest.approx(0.4)
    assert metrics.mcc(C) == pytest.approx((40 * 30 - 10 * 20) / math.sqrt(50 * 60 * 40 * 50))


def test_empty_denominators_give_nan():
    empty = metrics.Confusion(0, 0, 0, 0)
    assert math.isnan(metrics.precision(empty))
    assert math.isnan(metrics.cohen_kappa(empty))


def test_wilson_interval_known_value():
    lo, hi = metrics.wilson_interval(8, 10)
    assert lo == pytest.approx(0.4902, abs=1e-4)
    assert hi == pytest.approx(0.9433, abs=1e-4)


def test_bootstrap_is_seeded_and_brackets_point_estimate():
    ref = [1] * 60 + [0] * 40
    pred = [1] * 40 + [0] * 20 + [1] * 10 + [0] * 30
    a = metrics.bootstrap_ci(ref, pred, metrics.f1, iterations=300, seed=3)
    b = metrics.bootstrap_ci(ref, pred, metrics.f1, iterations=300, seed=3)
    assert a == b
    assert a[0] < metrics.f1(C) < a[1]


def test_quantile_interpolates():
    assert metrics.quantile([0.0, 1.0], 0.5) == 0.5
    assert metrics.quantile([1.0, 2.0, 3.0], 1.0) == 3.0


def test_stratified_perfect_map_recovers_mapped_share():
    perfect = metrics.Confusion(tp=50, fp=0, fn=0, tn=50)
    est = metrics.stratified_estimate(perfect, 0.1)
    assert est.area_proportion == pytest.approx(0.1)
    assert est.area_proportion_se == pytest.approx(0.0)
    assert est.users_accuracy == 1.0
    assert est.producers_accuracy == 1.0
    assert est.overall_accuracy == 1.0


def test_stratified_hand_values():
    # W1=0.2. Stratum 1: 40 of 50 correct. Stratum 0: 5 of 50 omitted.
    c = metrics.Confusion(tp=40, fp=10, fn=5, tn=45)
    est = metrics.stratified_estimate(c, 0.2)
    p11 = 0.2 * 0.8
    p01 = 0.8 * 0.1
    assert est.area_proportion == pytest.approx(p11 + p01)  # 0.24
    assert est.users_accuracy == pytest.approx(0.8)
    assert est.producers_accuracy == pytest.approx(p11 / (p11 + p01))  # 2/3
    assert est.overall_accuracy == pytest.approx(0.2 * 0.8 + 0.8 * 0.9)
    var_area = 0.04 * 0.8 * 0.2 / 49 + 0.64 * 0.1 * 0.9 / 49
    assert est.area_proportion_se == pytest.approx(math.sqrt(var_area))
    pa = 2 / 3
    var_pa = (0.04 * (1 - pa) ** 2 * 0.16 / 49 + pa**2 * 0.64 * 0.09 / 49) / 0.24**2
    assert est.producers_accuracy_se == pytest.approx(math.sqrt(var_pa))
    assert metrics.stratified_f1(est) == pytest.approx(2 * 0.8 * pa / (0.8 + pa))


def test_stratified_equals_simple_estimate_under_proportional_allocation():
    # When W1 equals the sample share of stratum 1, the stratified area
    # estimate equals the plain share of reference positives in the sample.
    c = metrics.Confusion(tp=30, fp=10, fn=12, tn=148)
    w1 = (c.tp + c.fp) / c.n
    est = metrics.stratified_estimate(c, w1)
    assert est.area_proportion == pytest.approx((c.tp + c.fn) / c.n)


def test_stratified_area_in_units():
    c = metrics.Confusion(tp=40, fp=10, fn=5, tn=45)
    est = metrics.stratified_estimate(c, 0.2)
    area, half = est.area(1000.0)
    assert area == pytest.approx(240.0)
    assert half == pytest.approx(metrics.Z_95 * est.area_proportion_se * 1000.0)
    d = est.as_dict(1000.0)
    assert d["mapped_area"] == pytest.approx(200.0)
    assert d["area_ci95_low"] < 240.0 < d["area_ci95_high"]


def test_stratified_rejects_tiny_strata_and_bad_share():
    with pytest.raises(ValueError):
        metrics.stratified_estimate(metrics.Confusion(1, 0, 5, 5), 0.2)
    with pytest.raises(ValueError):
        metrics.stratified_estimate(C, 1.5)


def test_stratified_bootstrap_brackets_and_is_seeded():
    c = metrics.Confusion(tp=200, fp=50, fn=25, tn=225)
    est = metrics.stratified_estimate(c, 0.2)
    a = metrics.stratified_bootstrap(c, 0.2, iterations=400, seed=11)
    b = metrics.stratified_bootstrap(c, 0.2, iterations=400, seed=11)
    assert a == b
    lo, hi = a["area_proportion"]
    assert lo < est.area_proportion < hi
    se_half = metrics.Z_95 * est.area_proportion_se
    assert (hi - lo) / 2 == pytest.approx(se_half, rel=0.25)
    lo, hi = a["f1"]
    assert lo < metrics.stratified_f1(est) < hi


def test_prevalence_adjusted_precision_drops_for_rare_feature():
    balanced = metrics.prevalence_adjusted(0.9, 0.95, 0.5)
    rare = metrics.prevalence_adjusted(0.9, 0.95, 0.01)
    assert balanced["precision"] == pytest.approx(0.45 / (0.45 + 0.025))
    assert rare["precision"] == pytest.approx(0.009 / (0.009 + 0.0495))
    assert rare["precision"] < balanced["precision"]


def test_prevalence_adjusted_is_monotonic_in_prevalence():
    values = [metrics.prevalence_adjusted(0.8, 0.9, p)["precision"] for p in (0.01, 0.05, 0.2, 0.5, 0.9)]
    assert values == sorted(values)


def test_best_threshold_separates_clean_data():
    pos = [0.9, 0.85, 0.8]
    neg = [0.2, 0.3, 0.4]
    t = metrics.best_threshold(pos, neg)
    assert 0.4 < t < 0.8
    assert all(s >= t for s in pos) and all(s < t for s in neg)
    t2 = metrics.best_threshold(pos, neg, objective="youden")
    assert 0.4 < t2 < 0.8


def test_best_threshold_overlap_and_errors():
    t = metrics.best_threshold([0.5, 0.7, 0.9], [0.6, 0.1])
    assert t <= 0.5 + 1e-9 or t > 0.6
    with pytest.raises(ValueError):
        metrics.best_threshold([], [0.1])
    with pytest.raises(ValueError):
        metrics.best_threshold([0.1], [0.2], objective="auc")
