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
"""Example selection rules and the centroid model. Offline, pure Python.

Implements method.md Sections 4 and 5: round-robin negative strata, greedy
spacing for hard negatives, and the leave-one-out (LOO) threshold.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from alphaearth_mapping import similarity

NEGATIVE_STRATA = ("developed", "forest", "agriculture", "wetlands", "other")


def round_robin(n: int, classes: Sequence[str] = NEGATIVE_STRATA) -> dict[str, int]:
    """Allocates n points across classes in order: 1 each, then repeat."""
    if n < 0:
        raise ValueError("n must be non-negative")
    counts = {c: n // len(classes) for c in classes}
    for c in classes[: n % len(classes)]:
        counts[c] += 1
    return counts


def greedy_spacing(
    points_xy: Sequence[tuple[float, float]], min_spacing_m: float, n: int
) -> list[int]:
    """Indexes kept greedily in input order, each at least min_spacing_m apart.

    Points are projected meters (EPSG:5070). Stops after n are kept.
    """
    kept: list[int] = []
    min_sq = min_spacing_m * min_spacing_m
    for i, (x, y) in enumerate(points_xy):
        if len(kept) >= n:
            break
        if all((x - points_xy[j][0]) ** 2 + (y - points_xy[j][1]) ** 2 >= min_sq for j in kept):
            kept.append(i)
    return kept


def centroid(vectors: Sequence[Sequence[float]]) -> list[float]:
    """Unit-length mean vector (method.md M1)."""
    return similarity.prototype(vectors)


def loo_threshold(
    pos_vectors: Sequence[Sequence[float]], neg_vectors: Sequence[Sequence[float]]
) -> dict[str, float | bool | list[float]]:
    """Threshold from leave-one-out scores on the training points only.

    Each positive is scored by the centroid of the other positives. Each
    negative is scored by the full centroid. If the classes separate, the
    threshold is the midpoint of (max negative, min positive). Otherwise it
    maximizes Youden's J = TPR - FPR. Ties: the lowest run of maximizing
    intervals wins, and the threshold is the midpoint of that run.

    Returns:
      dict with threshold, separable, j, pos_scores, neg_scores.
    """
    if len(pos_vectors) < 2:
        raise ValueError("LOO needs at least 2 positives")
    if not neg_vectors:
        raise ValueError("need at least one negative")
    full = centroid(pos_vectors)
    pos_scores = []
    for i in range(len(pos_vectors)):
        others = [v for j, v in enumerate(pos_vectors) if j != i]
        pos_scores.append(similarity.dot(pos_vectors[i], centroid(others)))
    neg_scores = [similarity.dot(v, full) for v in neg_vectors]
    t, separable, j = threshold_from_scores(pos_scores, neg_scores)
    return {
        "threshold": t,
        "separable": separable,
        "j": j,
        "pos_scores": pos_scores,
        "neg_scores": neg_scores,
    }


def threshold_from_scores(
    pos_scores: Sequence[float], neg_scores: Sequence[float]
) -> tuple[float, bool, float]:
    """(threshold, separable, Youden J) for the rule in loo_threshold."""
    lo_pos = min(pos_scores)
    hi_neg = max(neg_scores)
    if lo_pos > hi_neg:
        return (lo_pos + hi_neg) / 2, True, 1.0
    values = sorted(set(pos_scores) | set(neg_scores))
    # Interval k holds thresholds in (values[k-1], values[k]]. Interval 0 is
    # below every score, interval m is above every score.
    bounds = [values[0] - 1.0] + values + [values[-1] + 1.0]
    n_pos, n_neg = len(pos_scores), len(neg_scores)
    js = []
    for k in range(len(values) + 1):
        t = bounds[k + 1]  # any t in (bounds[k], bounds[k+1]] behaves the same
        tpr = sum(1 for s in pos_scores if s >= t) / n_pos
        fpr = sum(1 for s in neg_scores if s >= t) / n_neg
        js.append(tpr - fpr)
    best = max(js)
    first = next(k for k, v in enumerate(js) if math.isclose(v, best, abs_tol=1e-12))
    last = first
    while last + 1 < len(js) and math.isclose(js[last + 1], best, abs_tol=1e-12):
        last += 1
    lower = bounds[first] if first > 0 else values[0] - 1e-6
    upper = bounds[last + 1] if last < len(values) else values[-1] + 1e-6
    return (lower + upper) / 2, False, best
