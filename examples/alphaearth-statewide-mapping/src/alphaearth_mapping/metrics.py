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
"""Accuracy and area metrics for a binary map. Pure Python, no Earth Engine.

The stratified estimators follow Olofsson et al. (2014), "Good practices for
estimating area and assessing accuracy of land change", Remote Sensing of
Environment 148:42-57, https://doi.org/10.1016/j.rse.2014.02.015.
"""

from __future__ import annotations

import dataclasses
import math
import random
from collections.abc import Callable, Sequence

Z_95 = 1.959963984540054


@dataclasses.dataclass(frozen=True)
class Confusion:
    """Binary confusion counts. Rows are map labels, columns are reference."""

    tp: int  # map 1, reference 1
    fp: int  # map 1, reference 0
    fn: int  # map 0, reference 1
    tn: int  # map 0, reference 0

    @property
    def n(self) -> int:
        return self.tp + self.fp + self.fn + self.tn

    @classmethod
    def from_pairs(cls, reference: Sequence[int], predicted: Sequence[int]) -> "Confusion":
        """Counts outcomes from parallel 0/1 sequences."""
        if len(reference) != len(predicted):
            raise ValueError("reference and predicted differ in length")
        tp = fp = fn = tn = 0
        for ref, pred in zip(reference, predicted):
            if ref not in (0, 1) or pred not in (0, 1):
                raise ValueError("labels must be 0 or 1")
            if pred and ref:
                tp += 1
            elif pred:
                fp += 1
            elif ref:
                fn += 1
            else:
                tn += 1
        return cls(tp, fp, fn, tn)


def _ratio(num: float, den: float) -> float:
    return num / den if den else float("nan")


def precision(c: Confusion) -> float:
    """Share of mapped positives that are true positives (user's accuracy)."""
    return _ratio(c.tp, c.tp + c.fp)


def recall(c: Confusion) -> float:
    """Share of reference positives that are mapped (producer's accuracy)."""
    return _ratio(c.tp, c.tp + c.fn)


def f1(c: Confusion) -> float:
    return _ratio(2 * c.tp, 2 * c.tp + c.fp + c.fn)


def iou(c: Confusion) -> float:
    """Intersection over union of the positive class."""
    return _ratio(c.tp, c.tp + c.fp + c.fn)


def accuracy(c: Confusion) -> float:
    return _ratio(c.tp + c.tn, c.n)


def balanced_accuracy(c: Confusion) -> float:
    specificity = _ratio(c.tn, c.tn + c.fp)
    return (recall(c) + specificity) / 2


def cohen_kappa(c: Confusion) -> float:
    n = c.n
    if not n:
        return float("nan")
    observed = (c.tp + c.tn) / n
    expected = (
        (c.tp + c.fp) * (c.tp + c.fn) + (c.fn + c.tn) * (c.fp + c.tn)
    ) / (n * n)
    return _ratio(observed - expected, 1 - expected)


def mcc(c: Confusion) -> float:
    """Matthews correlation coefficient."""
    den = math.sqrt(
        (c.tp + c.fp) * (c.tp + c.fn) * (c.tn + c.fp) * (c.tn + c.fn)
    )
    return _ratio(c.tp * c.tn - c.fp * c.fn, den)


def summary(c: Confusion) -> dict[str, float]:
    """All sample-based metrics in one dict."""
    return {
        "n": c.n,
        "tp": c.tp,
        "fp": c.fp,
        "fn": c.fn,
        "tn": c.tn,
        "precision": precision(c),
        "recall": recall(c),
        "f1": f1(c),
        "iou": iou(c),
        "accuracy": accuracy(c),
        "balanced_accuracy": balanced_accuracy(c),
        "kappa": cohen_kappa(c),
        "mcc": mcc(c),
    }


def wilson_interval(successes: int, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if n <= 0:
        return (float("nan"), float("nan"))
    p = successes / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, center - half), min(1.0, center + half))


def bootstrap_ci(
    reference: Sequence[int],
    predicted: Sequence[int],
    metric: Callable[[Confusion], float],
    iterations: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Percentile bootstrap interval of a metric over resampled points."""
    if len(reference) != len(predicted):
        raise ValueError("reference and predicted differ in length")
    n = len(reference)
    if n == 0:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    values = []
    for _ in range(iterations):
        idx = [rng.randrange(n) for _ in range(n)]
        value = metric(
            Confusion.from_pairs([reference[i] for i in idx], [predicted[i] for i in idx])
        )
        if not math.isnan(value):
            values.append(value)
    if not values:
        return (float("nan"), float("nan"))
    values.sort()
    return (quantile(values, alpha / 2), quantile(values, 1 - alpha / 2))


def quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile of an already sorted list."""
    if not sorted_values:
        return float("nan")
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


@dataclasses.dataclass(frozen=True)
class StratifiedEstimate:
    """Olofsson et al. (2014) estimates for the positive class of a binary map.

    Proportions are shares of the total mapped area (the state). Multiply by
    total_area to get area units. Standard errors are for the proportions.
    """

    mapped_proportion: float
    area_proportion: float
    area_proportion_se: float
    users_accuracy: float
    users_accuracy_se: float
    producers_accuracy: float
    producers_accuracy_se: float
    overall_accuracy: float
    overall_accuracy_se: float

    def area(self, total_area: float) -> tuple[float, float]:
        """Returns (area estimate, 95% half-width) in total_area units."""
        return (
            self.area_proportion * total_area,
            Z_95 * self.area_proportion_se * total_area,
        )

    def as_dict(self, total_area: float | None = None) -> dict[str, float]:
        out = dataclasses.asdict(self)
        if total_area is not None:
            est, half = self.area(total_area)
            out["total_area"] = total_area
            out["area_estimate"] = est
            out["area_ci95_low"] = est - half
            out["area_ci95_high"] = est + half
            out["mapped_area"] = self.mapped_proportion * total_area
        return out


def stratified_estimate(c: Confusion, mapped_proportion: float) -> StratifiedEstimate:
    """Area and accuracy estimates from a sample stratified by map class.

    Args:
      c: Confusion counts from the validation sample. The sample must be drawn
        separately within the mapped-positive and mapped-negative strata.
      mapped_proportion: Share of the region that the map labels positive (W1).

    Returns:
      StratifiedEstimate with unbiased area and accuracy estimates.
    """
    if not 0.0 <= mapped_proportion <= 1.0:
        raise ValueError("mapped_proportion must be in [0, 1]")
    w1 = mapped_proportion
    w0 = 1.0 - mapped_proportion
    n1 = c.tp + c.fp  # sample size in mapped-positive stratum
    n0 = c.fn + c.tn  # sample size in mapped-negative stratum
    if n1 < 2 or n0 < 2:
        raise ValueError("each stratum needs at least 2 sample points")
    u1 = c.tp / n1  # user's accuracy, positive
    u0 = c.tn / n0  # user's accuracy, negative
    q0 = c.fn / n0  # omission share inside mapped-negative stratum
    p11 = w1 * u1
    p01 = w0 * q0
    area = p11 + p01
    var_area = w1 * w1 * u1 * (1 - u1) / (n1 - 1) + w0 * w0 * q0 * (1 - q0) / (n0 - 1)
    producers = _ratio(p11, area)
    var_users = u1 * (1 - u1) / (n1 - 1)
    if area > 0:
        var_prod = (
            (w1 * w1) * (1 - producers) ** 2 * u1 * (1 - u1) / (n1 - 1)
            + producers * producers * (w0 * w0) * q0 * (1 - q0) / (n0 - 1)
        ) / (area * area)
    else:
        var_prod = float("nan")
    overall = w1 * u1 + w0 * u0
    var_overall = w1 * w1 * u1 * (1 - u1) / (n1 - 1) + w0 * w0 * u0 * (1 - u0) / (n0 - 1)
    return StratifiedEstimate(
        mapped_proportion=w1,
        area_proportion=area,
        area_proportion_se=math.sqrt(var_area),
        users_accuracy=u1,
        users_accuracy_se=math.sqrt(var_users),
        producers_accuracy=producers,
        producers_accuracy_se=math.sqrt(var_prod) if not math.isnan(var_prod) else var_prod,
        overall_accuracy=overall,
        overall_accuracy_se=math.sqrt(var_overall),
    )


def stratified_f1(est: StratifiedEstimate) -> float:
    """F1 from the stratified user's and producer's accuracy."""
    u = est.users_accuracy
    p = est.producers_accuracy
    return _ratio(2 * u * p, u + p)


def stratified_bootstrap(
    c: Confusion,
    mapped_proportion: float,
    iterations: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, tuple[float, float]]:
    """Percentile intervals by resampling points within each map stratum.

    Returns intervals for users_accuracy, producers_accuracy, f1,
    overall_accuracy, and area_proportion.
    """
    rng = random.Random(seed)
    n1 = c.tp + c.fp
    n0 = c.fn + c.tn
    keys = ("users_accuracy", "producers_accuracy", "f1", "overall_accuracy", "area_proportion")
    draws: dict[str, list[float]] = {k: [] for k in keys}
    for _ in range(iterations):
        tp = sum(1 for _ in range(n1) if rng.randrange(n1) < c.tp)
        fn = sum(1 for _ in range(n0) if rng.randrange(n0) < c.fn)
        try:
            est = stratified_estimate(Confusion(tp, n1 - tp, fn, n0 - fn), mapped_proportion)
        except ValueError:
            continue
        values = {
            "users_accuracy": est.users_accuracy,
            "producers_accuracy": est.producers_accuracy,
            "f1": stratified_f1(est),
            "overall_accuracy": est.overall_accuracy,
            "area_proportion": est.area_proportion,
        }
        for k, v in values.items():
            if not math.isnan(v):
                draws[k].append(v)
    out = {}
    for k in keys:
        vals = sorted(draws[k])
        out[k] = (quantile(vals, alpha / 2), quantile(vals, 1 - alpha / 2))
    return out


def prevalence_adjusted(recall_value: float, specificity: float, prevalence: float) -> dict[str, float]:
    """Precision and F1 at a known statewide prevalence.

    A sample balanced by reference class inflates precision for a rare
    feature. This rescales it to the true share of positives (Bayes rule).
    """
    if not 0.0 <= prevalence <= 1.0:
        raise ValueError("prevalence must be in [0, 1]")
    tp_rate = recall_value * prevalence
    fp_rate = (1 - specificity) * (1 - prevalence)
    prec = _ratio(tp_rate, tp_rate + fp_rate)
    return {"precision": prec, "f1": _ratio(2 * prec * recall_value, prec + recall_value)}


def specificity(c: Confusion) -> float:
    return _ratio(c.tn, c.tn + c.fp)


def best_threshold(
    positive_scores: Sequence[float],
    negative_scores: Sequence[float],
    objective: str = "f1",
) -> float:
    """Picks the score cutoff that best separates labeled examples.

    Candidate cutoffs are midpoints between adjacent distinct scores. Ties in
    the objective resolve to the lowest cutoff, which favors recall.

    Args:
      positive_scores: Similarity scores of positive examples.
      negative_scores: Similarity scores of negative examples.
      objective: "f1" or "youden" (sensitivity + specificity - 1).

    Returns:
      The chosen threshold. A pixel is positive when score >= threshold.
    """
    if not positive_scores or not negative_scores:
        raise ValueError("need at least one positive and one negative score")
    if objective not in ("f1", "youden"):
        raise ValueError("objective must be 'f1' or 'youden'")
    values = sorted(set(positive_scores) | set(negative_scores))
    candidates = [values[0] - 1e-9]
    candidates += [(a + b) / 2 for a, b in zip(values, values[1:])]
    candidates.append(values[-1] + 1e-9)
    best_value = -math.inf
    best_cut = candidates[0]
    n_pos = len(positive_scores)
    n_neg = len(negative_scores)
    for cut in candidates:
        tp = sum(1 for s in positive_scores if s >= cut)
        fp = sum(1 for s in negative_scores if s >= cut)
        if objective == "f1":
            value = _ratio(2 * tp, tp + n_pos + fp)
        else:
            value = tp / n_pos - fp / n_neg
        if value > best_value + 1e-12:
            best_value = value
            best_cut = cut
    return best_cut
