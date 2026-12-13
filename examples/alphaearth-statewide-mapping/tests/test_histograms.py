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
"""Tests for histograms.py with hand-computed values."""

import math

import numpy as np
import pytest

from alphaearth_mapping import histograms
from alphaearth_mapping.metrics import Confusion

# Four bins of width 0.25 on [0, 1].
POS = [[0.0, 1], [0.25, 1], [0.5, 3], [0.75, 5]]  # 10 reference positives
NEG = [[0.0, 50], [0.25, 30], [0.5, 4], [0.75, 1]]  # 85 reference negatives


def test_decode_code_histogram_handles_ee_keys():
    hist = {"0": 940, "1": 20, "2.0": 10, 3: 30.0}
    assert histograms.decode_code_histogram(hist) == Confusion(tp=30, fp=10, fn=20, tn=940)
    assert histograms.decode_code_histogram({"3": 4}) == Confusion(4, 0, 0, 0)


def test_census_metrics_hand_values():
    out = histograms.census_metrics({"0": 940, "1": 20, "2": 10, "3": 30})
    assert (out["tp"], out["fp"], out["fn"], out["tn"]) == (30, 10, 20, 940)
    assert out["precision"] == pytest.approx(0.75)
    assert out["recall"] == pytest.approx(0.6)
    assert out["f1"] == pytest.approx(2 / 3)
    assert out["iou"] == pytest.approx(0.5)
    assert out["eval_px"] == 1000


def test_census_metrics_empty_positive_class_is_nan():
    out = histograms.census_metrics({"0": 100})
    assert math.isnan(out["precision"]) and math.isnan(out["recall"])
    assert math.isnan(out["f1"]) and math.isnan(out["iou"])


@pytest.mark.parametrize("hist", [{"4": 1}, {"1.5": 1}, {"3": 2.5}, {"3": -1}])
def test_decode_rejects_bad_input(hist):
    with pytest.raises(ValueError):
        histograms.decode_code_histogram(hist)


def test_pr_curve_hand_values():
    curve = histograms.pr_curve(POS, NEG)
    np.testing.assert_array_equal(curve.thresholds, [0.0, 0.25, 0.5, 0.75])
    np.testing.assert_array_equal(curve.tp, [10, 9, 8, 5])
    np.testing.assert_array_equal(curve.fp, [85, 35, 5, 1])
    np.testing.assert_array_equal(curve.fn, [0, 1, 2, 5])
    np.testing.assert_array_equal(curve.tn, [0, 50, 80, 84])
    np.testing.assert_allclose(curve.precision, [10 / 95, 9 / 44, 8 / 13, 5 / 6])
    np.testing.assert_allclose(curve.recall, [1.0, 0.9, 0.8, 0.5])
    np.testing.assert_allclose(curve.f1, [20 / 105, 18 / 54, 16 / 23, 10 / 16])
    assert (curve.n_pos, curve.n_neg) == (10, 85)


def test_average_precision_hand_value():
    curve = histograms.pr_curve(POS, NEG)
    want = 0.5 * 5 / 6 + 0.3 * 8 / 13 + 0.1 * 9 / 44 + 0.1 * 10 / 95
    assert histograms.average_precision(curve) == pytest.approx(want, abs=1e-12)


def test_average_precision_skips_empty_top_bins_and_perfect_is_one():
    pos = [[0.0, 0], [0.5, 4], [1.0, 0]]
    neg = [[0.0, 7], [0.5, 0], [1.0, 0]]
    curve = histograms.pr_curve(pos, neg)
    assert histograms.average_precision(curve) == pytest.approx(1.0)
    assert histograms.oracle_f1(curve) == (1.0, 0.5)


def test_average_precision_no_positives_is_nan():
    curve = histograms.pr_curve([[0.0, 0], [0.5, 0]], [[0.0, 3], [0.5, 1]])
    assert math.isnan(histograms.average_precision(curve))
    assert histograms.oracle_f1(curve) == (0.0, 0.0)


def test_oracle_f1_hand_value_and_tie_goes_low():
    best, cut = histograms.oracle_f1(histograms.pr_curve(POS, NEG))
    assert best == pytest.approx(16 / 23)
    assert cut == 0.5
    # Edges 0 and 0.5 both give F1 = 2/3; the lower edge wins.
    pos = [[0.0, 0], [0.5, 1]]
    neg = [[0.0, 0], [0.5, 1]]
    assert histograms.oracle_f1(histograms.pr_curve(pos, neg)) == (pytest.approx(2 / 3), 0.0)


def test_pr_curve_rejects_mismatched_or_bad_bins():
    with pytest.raises(ValueError, match="different bins"):
        histograms.pr_curve(POS, [[0.0, 1], [0.3, 1], [0.5, 1], [0.75, 1]])
    with pytest.raises(ValueError, match="different bins"):
        histograms.pr_curve(POS, NEG[:3])
    with pytest.raises(ValueError, match="increasing"):
        histograms.pr_curve([[0.5, 1], [0.0, 1]], [[0.5, 1], [0.0, 1]])
    with pytest.raises(ValueError):
        histograms.pr_curve([1, 2, 3], [1, 2, 3])


def test_consistency_snapped_threshold_matches_census():
    out = histograms.consistency_check(POS, NEG, 0.5, Confusion(tp=8, fp=5, fn=2, tn=80))
    assert out["snapped"] and out["threshold_used"] == 0.5
    assert out["consistent"] and out["within_bin_bounds"]
    assert (out["d_tp"], out["d_fp"], out["d_fn"], out["d_tn"], out["d_eval_px"]) == (0, 0, 0, 0, 0)


def test_consistency_accepts_raw_code_histogram_and_float_noise():
    code_hist = {"3": 8, "2": 5, "1": 2, "0": 80}
    out = histograms.consistency_check(POS, NEG, 0.5 + 1e-9, code_hist)
    assert out["snapped"] and out["consistent"]


def test_consistency_reports_mismatch():
    out = histograms.consistency_check(POS, NEG, 0.5, Confusion(tp=7, fp=5, fn=3, tn=80))
    assert not out["consistent"]
    assert out["d_tp"] == 1 and out["d_fn"] == -1
    assert not out["within_bin_bounds"]  # snapped, so the bracket is the point tp = 8


def test_consistency_threshold_inside_bin_uses_lower_edge_and_brackets():
    # 0.6 sits in bin [0.5, 0.75): counts at edge 0.5 bound tp, fp from above.
    census = Confusion(tp=6, fp=2, fn=4, tn=83)
    out = histograms.consistency_check(POS, NEG, 0.6, census)
    assert not out["snapped"] and out["threshold_used"] == 0.5
    assert out["d_tp"] == 2 and out["d_fp"] == 3
    assert out["within_bin_bounds"]
    assert not out["consistent"]
    outside = histograms.consistency_check(POS, NEG, 0.6, Confusion(tp=4, fp=2, fn=6, tn=83))
    assert not outside["within_bin_bounds"]


def test_consistency_flags_pixel_total_mismatch():
    out = histograms.consistency_check(POS, NEG, 0.5, Confusion(tp=8, fp=5, fn=2, tn=81))
    assert out["d_eval_px"] == -1 and out["d_tn"] == -1
    assert not out["within_bin_bounds"] and not out["consistent"]


def test_consistency_threshold_at_top_and_bottom():
    top = histograms.consistency_check(POS, NEG, 1.0, Confusion(0, 0, 10, 85))
    assert top["snapped"] and top["consistent"] and top["threshold_used"] == 1.0
    low = histograms.consistency_check(POS, NEG, -0.5, Confusion(10, 85, 0, 0))
    # Below the range every counted pixel is predicted positive: exact counts.
    assert low["snapped"] and low["consistent"] and low["within_bin_bounds"]
    high = histograms.consistency_check(POS, NEG, 3.0, Confusion(0, 0, 10, 85))
    assert high["snapped"] and high["consistent"] and high["threshold_used"] == 1.0
    wrong = histograms.consistency_check(POS, NEG, -0.5, Confusion(9, 85, 1, 0))
    assert wrong["snapped"] and not wrong["consistent"]


def test_consistency_on_m1_style_800_bins():
    # M1 histograms: 800 bins on [-1, 1]; EE edges carry float noise.
    edges = -1.0 + 0.0025 * np.arange(800)
    rng = np.random.default_rng(0)
    pos_counts = rng.integers(0, 50, 800)
    neg_counts = rng.integers(0, 500, 800)
    pos = [[float(e), int(c)] for e, c in zip(edges, pos_counts)]
    neg = [[float(e), int(c)] for e, c in zip(edges, neg_counts)]
    k = 460  # edge 0.15
    census = Confusion(
        tp=int(pos_counts[k:].sum()),
        fp=int(neg_counts[k:].sum()),
        fn=int(pos_counts[:k].sum()),
        tn=int(neg_counts[:k].sum()),
    )
    out = histograms.consistency_check(pos, neg, 0.15, census)
    assert out["snapped"] and out["consistent"]
    assert out["threshold_used"] == pytest.approx(0.15)


def test_histogram_summary_keys():
    out = histograms.histogram_summary(POS, NEG)
    assert out["oracle_f1"] == pytest.approx(16 / 23)
    assert out["oracle_threshold"] == 0.5
    assert out["n_pos"] == 10 and out["n_neg"] == 85
    assert out["average_precision"] == pytest.approx(
        0.5 * 5 / 6 + 0.3 * 8 / 13 + 0.1 * 9 / 44 + 0.1 * 10 / 95
    )


def test_nan_histogram_raises():
    bad = [[0.0, 1], [0.25, float("nan")], [0.5, 3], [0.75, 5]]
    with pytest.raises(ValueError, match="NaN"):
        histograms.pr_curve(bad, NEG)
    with pytest.raises(ValueError, match="NaN"):
        histograms.histogram_summary(POS, [[float("nan"), 1], [0.25, 1], [0.5, 1], [0.75, 1]])


def test_consistency_needs_two_bins():
    with pytest.raises(ValueError, match="2 bins"):
        histograms.consistency_check([[0.0, 3]], [[0.0, 4]], 0.015, Confusion(3, 4, 0, 0))
