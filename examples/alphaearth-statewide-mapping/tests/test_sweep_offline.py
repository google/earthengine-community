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
"""Offline tests for sweep_offline.py and frame_build.py (method.md v1.3)."""

import numpy as np
import pytest

from alphaearth_mapping import frame_build as fb
from alphaearth_mapping import similarity
from alphaearth_mapping import sweep_offline as so


def _clusters(n_pos: int, n_neg: int, dim: int = 64, seed: int = 0, noise: float = 0.05):
    rng = np.random.default_rng(seed)
    c_pos = np.zeros(dim)
    c_pos[:8] = 1.0 / np.sqrt(8)
    c_neg = np.zeros(dim)
    c_neg[8:16] = 1.0 / np.sqrt(8)
    xp = c_pos + rng.normal(0, noise, size=(n_pos, dim))
    xn = c_neg + rng.normal(0, noise, size=(n_neg, dim))
    xp /= np.linalg.norm(xp, axis=1, keepdims=True)
    xn /= np.linalg.norm(xn, axis=1, keepdims=True)
    X = np.vstack([xp, xn]).astype(np.float32)
    y = np.r_[np.ones(n_pos, int), np.zeros(n_neg, int)]
    return X, y


def test_weighted_metrics_matches_hand_values():
    pred = np.array([1, 1, 0, 0])
    ref = np.array([1, 0, 1, 0])
    w = np.array([10.0, 20.0, 30.0, 40.0])
    m = so.weighted_metrics(pred, ref, w)
    assert m["tp"] == 10.0 and m["fp"] == 20.0 and m["fn"] == 30.0 and m["tn"] == 40.0
    assert m["precision"] == pytest.approx(10.0 / 30.0)
    assert m["recall"] == pytest.approx(10.0 / 40.0)
    assert m["f1"] == pytest.approx(20.0 / 70.0)
    assert m["iou"] == pytest.approx(10.0 / 60.0)


def test_weighted_pr_ap_and_oracle():
    # Perfect separation: AP = 1, oracle F1 = 1.
    score = np.array([0.9, 0.8, 0.2, 0.1])
    ref = np.array([1, 1, 0, 0])
    w = np.array([1.0, 2.0, 50.0, 50.0])
    pr = so.weighted_pr(score, ref, w)
    assert pr["ap"] == pytest.approx(1.0)
    assert pr["f1_oracle"] == pytest.approx(1.0)
    assert pr["threshold_oracle"] == pytest.approx(0.8)


def test_pu_linear_separates_clusters_and_matches_linear_dot():
    Xtr, ytr = _clusters(20, 400, seed=1)
    Xev, yev = _clusters(50, 200, seed=2)
    s, thr, info = so.fit_predict("pu_linear", Xtr, ytr, Xev, seed=0, threshold=0.50)
    assert thr == 0.50
    assert len(info["weights"]) == 64
    # Exact algebraic parity with EE dot(w, e) + b -> sigmoid.
    manual = so.sigmoid(Xev.astype(np.float64) @ np.asarray(info["weights"]) + info["bias"])
    assert np.max(np.abs(s - manual)) < 1e-12
    assert np.all((s >= thr) == (yev == 1))


def test_pu_linear_s2_folds_scaler_into_raw_weights():
    rng = np.random.default_rng(3)
    Xtr = np.vstack([rng.normal(1000, 50, (20, 10)), rng.normal(3000, 100, (200, 10))])
    ytr = np.r_[np.ones(20, int), np.zeros(200, int)]
    Xev = np.vstack([rng.normal(1000, 50, (30, 10)), rng.normal(3000, 100, (60, 10))])
    s, thr, info = so.fit_predict("pu_linear_s2", Xtr, ytr, Xev, seed=0, threshold=0.50)
    assert len(info["weights"]) == 10
    manual = so.sigmoid(Xev.astype(np.float64) @ np.asarray(info["weights"]) + info["bias"])
    assert np.max(np.abs(s - manual)) < 1e-12
    assert ((s >= thr) == np.r_[np.ones(30, bool), np.zeros(60, bool)]).mean() > 0.95


def test_draw_background_and_weighted_hard_negatives_seeded():
    valid = np.array([True, True, False, True, True, True])
    w = np.array([1.0, 100.0, 50.0, 1.0, 100.0, 1.0])
    a = so.draw_background(valid, w, 3, seed=7)
    b = so.draw_background(valid, w, 3, seed=7)
    assert np.array_equal(a, b) and 2 not in a and len(set(a)) == 3

    xy = np.array([[0.0, 0.0], [100.0, 0.0], [600.0, 0.0], [1200.0, 0.0]])
    w_p = np.array([1.0, 1.0, 1.0, 1.0])
    fp = np.array([True, True, True, True])
    order = so.pick_hard_negatives_weighted(xy, w_p, fp, n=2, seed=4, spacing_m=500.0)
    for i in range(len(order)):
        for j in range(i + 1, len(order)):
            d = np.hypot(*(xy[order[i]] - xy[order[j]]))
            assert d >= 500.0


def test_leak_mask_drops_training_cases_and_negative_discs():
    xy = np.array([[0.0, 0.0], [100.0, 0.0], [500.0, 0.0], [1000.0, 0.0]])
    cids = np.array([42, -1, -1, 99])
    neg_xy = np.array([[100.0, 0.0]])
    drop = so.leak_mask(xy, cids, [42], neg_xy, disc_m=200.0)
    assert drop.tolist() == [True, True, False, False]


def test_frame_build_snap_split_and_dequantize():
    assert fb.snap(np.array([0.1, 9.9, 10.0, -0.1])).tolist() == [5.0, 5.0, 15.0, -5.0]
    s = fb.split_eval_pool(100, seed=1)
    assert s.sum() == 50 and np.array_equal(s, fb.split_eval_pool(100, seed=1))
    # De-quantization sign(v) * (v/127.5)^2
    vals = fb.dequantize(np.array([-127, 0, 127], dtype=np.int8))
    assert vals[1] == 0.0
    assert vals[0] == pytest.approx(-(127 / 127.5) ** 2, rel=1e-6)
    assert vals[2] == pytest.approx((127 / 127.5) ** 2, rel=1e-6)
    assert similarity.norm(np.array([1.0, 0.0])) == 1.0
