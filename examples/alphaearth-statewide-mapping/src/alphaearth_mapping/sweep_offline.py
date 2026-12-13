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
"""Offline sweep on the frozen, weighted evaluation frame (method.md v1.2).

Every model is scored on the same EVAL points with Horvitz-Thompson weights
w = N_h / n_h. Hard negatives come from POOL false positives drawn with
probability proportional to w. Nothing here calls Earth Engine.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

from alphaearth_mapping import examples as ex

KNN_THRESHOLD = 0.66
RF_THRESHOLD = 0.5
PU_C = 50.0
PU_MAX_ITER = 500
PU_BACKGROUND_N = 2000


def draw_background(
    pool_valid: np.ndarray,
    pool_w: np.ndarray,
    n: int,
    seed: int,
) -> np.ndarray:
    """Draws n unlabeled background indices from valid POOL points, weighted by HT weight.

    Uses zero reference labels (true Positive-Unlabeled background).
    """
    idx = np.flatnonzero(pool_valid)
    k = min(n, idx.size)
    p = pool_w[idx] / pool_w[idx].sum()
    rng = np.random.default_rng(seed)
    return rng.choice(idx, size=k, replace=False, p=p)


def sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(z, -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-z))


def weighted_metrics(pred: np.ndarray, ref: np.ndarray, w: np.ndarray) -> dict[str, float]:
    """Horvitz-Thompson estimates of TP, FP, FN, TN pixel totals and ratios."""
    pred = pred.astype(bool)
    ref = ref.astype(bool)
    tp = float(w[pred & ref].sum())
    fp = float(w[pred & ~ref].sum())
    fn = float(w[~pred & ref].sum())
    tn = float(w[~pred & ~ref].sum())
    prec = tp / (tp + fp) if tp + fp > 0 else float("nan")
    rec = tp / (tp + fn) if tp + fn > 0 else float("nan")
    f1 = 2 * tp / (2 * tp + fp + fn) if tp + fp + fn > 0 else float("nan")
    iou = tp / (tp + fp + fn) if tp + fp + fn > 0 else float("nan")
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": prec, "recall": rec, "f1": f1, "iou": iou, "n_points": int(pred.size)}


def weighted_pr(score: np.ndarray, ref: np.ndarray, w: np.ndarray) -> dict[str, Any]:
    """Weighted PR curve over all distinct scores, AP (step rule), oracle F1."""
    order = np.argsort(-score, kind="stable")
    s, r, ww = score[order], ref[order].astype(bool), w[order]
    tp = np.cumsum(ww * r)
    fp = np.cumsum(ww * ~r)
    total_pos = tp[-1] if tp.size else 0.0
    # Keep the last index of each run of equal scores (threshold = that score).
    last = np.r_[s[1:] != s[:-1], True]
    tp, fp, thr = tp[last], fp[last], s[last]
    prec = tp / np.maximum(tp + fp, 1e-300)
    rec = tp / total_pos if total_pos > 0 else np.zeros_like(tp)
    f1 = np.where(prec + rec > 0, 2 * prec * rec / np.maximum(prec + rec, 1e-300), 0.0)
    rec_prev = np.r_[0.0, rec[:-1]]
    ap = float(np.sum((rec - rec_prev) * prec))
    i = int(np.argmax(f1)) if f1.size else 0
    return {"thresholds": thr, "precision": prec, "recall": rec, "ap": ap, "f1_oracle": float(f1[i]) if f1.size else float("nan"), "threshold_oracle": float(thr[i]) if thr.size else float("nan")}


def fit_predict(
    method: str,
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_eval: np.ndarray,
    seed: int,
    threshold: float | None = None,
) -> tuple[np.ndarray, float, dict[str, Any]]:
    """(scores on X_eval, threshold, info). Mirrors the Earth Engine models."""
    if method == "centroid":
        pos = X_train[y_train == 1]
        neg = X_train[y_train == 0]
        loo = ex.loo_threshold(pos.tolist(), neg.tolist())
        c = np.asarray(ex.centroid(pos.tolist()))
        t = float(loo["threshold"]) if threshold is None else float(threshold)
        return X_eval @ c, t, {"centroid": c.tolist(), "separable": loo["separable"], "youden_j": loo["j"]}
    if method == "pu_linear":
        from sklearn.linear_model import LogisticRegression  # pylint: disable=import-outside-toplevel

        clf = LogisticRegression(C=PU_C, max_iter=PU_MAX_ITER, random_state=seed).fit(X_train, y_train)
        w = clf.coef_[0].astype(np.float64)
        b = float(clf.intercept_[0])
        scores = sigmoid(X_eval.astype(np.float64) @ w + b)
        t = 0.5 if threshold is None else float(threshold)
        return scores, t, {"weights": w.tolist(), "bias": b}
    if method == "pu_linear_s2":
        from sklearn.linear_model import LogisticRegression  # pylint: disable=import-outside-toplevel
        from sklearn.preprocessing import StandardScaler  # pylint: disable=import-outside-toplevel

        scaler = StandardScaler().fit(X_train)
        clf = LogisticRegression(C=PU_C, max_iter=PU_MAX_ITER, random_state=seed).fit(scaler.transform(X_train), y_train)
        # Fold scaler into raw-band linear weights: w_raw = w / scale, b_raw = b - dot(w_raw, mean).
        w_raw = clf.coef_[0].astype(np.float64) / scaler.scale_.astype(np.float64)
        b_raw = float(clf.intercept_[0] - np.dot(w_raw, scaler.mean_.astype(np.float64)))
        scores = sigmoid(X_eval.astype(np.float64) @ w_raw + b_raw)
        t = 0.5 if threshold is None else float(threshold)
        return scores, t, {"weights": w_raw.tolist(), "bias": b_raw}
    if method == "knn":
        from sklearn.neighbors import KNeighborsClassifier  # pylint: disable=import-outside-toplevel

        k = min(3, len(y_train))
        clf = KNeighborsClassifier(n_neighbors=k, metric="euclidean").fit(X_train, y_train)
        t = KNN_THRESHOLD if threshold is None else float(threshold)
        return clf.predict_proba(X_eval)[:, list(clf.classes_).index(1)], t, {}
    if method in ("rf", "rf_s2"):
        from sklearn.ensemble import RandomForestClassifier  # pylint: disable=import-outside-toplevel

        clf = RandomForestClassifier(
            n_estimators=100, min_samples_leaf=1, max_features="sqrt", bootstrap=True, max_samples=0.5, random_state=seed, n_jobs=-1
        ).fit(X_train, y_train)
        t = RF_THRESHOLD if threshold is None else float(threshold)
        return clf.predict_proba(X_eval)[:, list(clf.classes_).index(1)], t, {}
    raise ValueError(method)


def pick_hard_negatives_weighted(
    pool_xy: np.ndarray, pool_w: np.ndarray, fp_mask: np.ndarray, n: int, seed: int, multiplier: int = 10, spacing_m: float = 500.0
) -> np.ndarray:
    """Indices into the pool: 10N false positives drawn without replacement with
    probability proportional to weight, then greedy spacing, first N kept.
    Returns the ordered candidate indices (all spaced ones), caller keeps N."""
    idx = np.flatnonzero(fp_mask)
    if idx.size == 0:
        return idx
    k = min(multiplier * n, idx.size)
    p = pool_w[idx] / pool_w[idx].sum()
    rng = np.random.default_rng(seed)
    cand = rng.choice(idx, size=k, replace=False, p=p)
    keep = ex.greedy_spacing([tuple(pool_xy[i]) for i in cand], spacing_m, k)
    return cand[keep]


def leak_mask(eval_xy: np.ndarray, eval_case: np.ndarray, train_case_ids: Sequence[int], neg_xy: np.ndarray, disc_m: float) -> np.ndarray:
    """True for EVAL points dropped as leakage: inside a training facility polygon
    (case_id match) or within disc_m of any training negative."""
    drop = np.isin(eval_case, np.asarray(list(train_case_ids), dtype=eval_case.dtype)) if len(train_case_ids) else np.zeros(eval_xy.shape[0], bool)
    if neg_xy.size:
        for x, y in neg_xy:
            d2 = (eval_xy[:, 0] - x) ** 2 + (eval_xy[:, 1] - y) ** 2
            drop |= d2 <= disc_m * disc_m
    return drop
