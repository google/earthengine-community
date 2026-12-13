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
"""Offline metrics from Earth Engine census histograms. Pure Python.

Two reductions come back from Earth Engine per run (method.md Section 6):

1. ee.Reducer.frequencyHistogram() of code = 2 * pred + ref over the
   evaluation mask. Keys are strings ("0" to "3", sometimes "2.0").
   code 3 = TP, 2 = FP, 1 = FN, 0 = TN.
2. ee.Reducer.fixedHistogram(min, max, bins) of the continuous score, once
   over ref = 1 pixels and once over ref = 0 pixels. Each is a list of
   [bin_lower_edge, count] rows. Both must use the same min, max, and bins.

A pixel is predicted positive when score >= threshold. From the score
histograms, the only thresholds whose counts are exact are bin lower edges:
at edge k, every pixel in bins k, k+1, ... counts as positive. A threshold
inside a bin cannot be resolved, so consistency_check snaps a threshold that
sits on an edge (within a tolerance) and otherwise reports the counts at the
lower and upper edge of the bin that contains it, which bracket the truth.

The check is only meaningful for the raw thresholded map. A minimum mapping
unit or any other post-processing changes the binary counts but not the score
histograms.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from alphaearth_mapping.metrics import Confusion

_CODE_TO_CELL = {3: "tp", 2: "fp", 1: "fn", 0: "tn"}


def _ratio(num: float, den: float) -> float:
    return num / den if den else float("nan")


def decode_code_histogram(hist: Mapping[Any, float]) -> Confusion:
    """Converts a frequencyHistogram of code = 2 * pred + ref to a Confusion.

    Args:
      hist: Mapping of code to pixel count, as returned by Earth Engine. Keys
        may be str ("3", "3.0"), int, or float. Missing codes count as 0.

    Raises:
      ValueError: On a code outside 0 to 3, a negative count, or a count
        that is not a whole number.
    """
    cells = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for key, count in hist.items():
        code_f = float(key)
        if not code_f.is_integer() or int(code_f) not in _CODE_TO_CELL:
            raise ValueError(f"unexpected code {key!r}, expected 0 to 3")
        count_f = float(count)
        if count_f < 0 or not count_f.is_integer():
            raise ValueError(f"count for code {key!r} must be a whole number >= 0")
        cells[_CODE_TO_CELL[int(code_f)]] += int(count_f)
    return Confusion(**cells)


def census_metrics(hist: Mapping[Any, float]) -> dict[str, float]:
    """tp, fp, fn, tn, precision, recall, f1, iou, and eval_px from a census."""
    c = decode_code_histogram(hist)
    prec = _ratio(c.tp, c.tp + c.fp)
    rec = _ratio(c.tp, c.tp + c.fn)
    return {
        "tp": c.tp,
        "fp": c.fp,
        "fn": c.fn,
        "tn": c.tn,
        "precision": prec,
        "recall": rec,
        "f1": _ratio(2 * c.tp, 2 * c.tp + c.fp + c.fn),
        "iou": _ratio(c.tp, c.tp + c.fp + c.fn),
        "eval_px": c.n,
    }


def _parse_fixed(hist: Sequence[Sequence[float]]) -> tuple[np.ndarray, np.ndarray]:
    arr = np.asarray(hist, dtype=float)
    if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] < 1:
        raise ValueError("fixedHistogram must be a list of [bin_low, count] rows")
    if not np.all(np.isfinite(arr)):
        raise ValueError("fixedHistogram has NaN or infinite edges or counts")
    edges, counts = arr[:, 0], arr[:, 1]
    if np.any(np.diff(edges) <= 0):
        raise ValueError("bin edges must be strictly increasing")
    if np.any(counts < 0):
        raise ValueError("counts must be >= 0")
    return edges, counts


@dataclasses.dataclass(frozen=True)
class PRCurve:
    """Counts and rates at each bin lower edge, in ascending threshold order."""

    thresholds: np.ndarray
    tp: np.ndarray
    fp: np.ndarray
    n_pos: float
    n_neg: float

    @property
    def fn(self) -> np.ndarray:
        return self.n_pos - self.tp

    @property
    def tn(self) -> np.ndarray:
        return self.n_neg - self.fp

    @property
    def precision(self) -> np.ndarray:
        """NaN where nothing is predicted positive."""
        pred = self.tp + self.fp
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(pred > 0, self.tp / pred, np.nan)

    @property
    def recall(self) -> np.ndarray:
        if self.n_pos == 0:
            return np.full_like(self.tp, np.nan)
        return self.tp / self.n_pos

    @property
    def f1(self) -> np.ndarray:
        den = self.tp + self.fp + self.n_pos
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(den > 0, 2 * self.tp / den, np.nan)


def pr_curve(
    pos_hist: Sequence[Sequence[float]],
    neg_hist: Sequence[Sequence[float]],
    edge_tol: float = 1e-9,
) -> PRCurve:
    """PR curve from score histograms of reference-positive and -negative pixels.

    Args:
      pos_hist: fixedHistogram rows [bin_low, count] over ref = 1 pixels.
      neg_hist: Same over ref = 0 pixels, with identical bin edges.
      edge_tol: Absolute tolerance when comparing the two sets of edges.

    Returns:
      PRCurve where entry k uses threshold = edge k, so tp[k] is the number of
      positive pixels in bins k and above.
    """
    pos_edges, pos_counts = _parse_fixed(pos_hist)
    neg_edges, neg_counts = _parse_fixed(neg_hist)
    if pos_edges.shape != neg_edges.shape or not np.allclose(
        pos_edges, neg_edges, rtol=0, atol=edge_tol
    ):
        raise ValueError("positive and negative histograms have different bins")
    tp = np.cumsum(pos_counts[::-1])[::-1]
    fp = np.cumsum(neg_counts[::-1])[::-1]
    return PRCurve(
        thresholds=pos_edges,
        tp=tp,
        fp=fp,
        n_pos=float(pos_counts.sum()),
        n_neg=float(neg_counts.sum()),
    )


def average_precision(curve: PRCurve) -> float:
    """Step-wise AP, sum over thresholds of (R_k - R_(k-1)) * P_k.

    Thresholds run from high to low, starting from recall 0. This matches
    sklearn.metrics.average_precision_score when every distinct score is a
    candidate threshold; here the candidates are the bin edges. NaN when
    there are no reference positives.
    """
    if curve.n_pos == 0:
        return float("nan")
    rec = curve.recall[::-1]
    prec = curve.precision[::-1]
    ap = 0.0
    prev = 0.0
    for r, p in zip(rec, prec):
        if r > prev:
            ap += (r - prev) * p
            prev = r
    return float(ap)


def oracle_f1(curve: PRCurve) -> tuple[float, float]:
    """Best F1 over bin-edge thresholds and the threshold that gives it.

    Ties go to the lowest threshold (favors recall), as in
    metrics.best_threshold. Returns (nan, nan) when F1 is undefined
    everywhere.
    """
    f1 = curve.f1
    if np.all(np.isnan(f1)):
        return (float("nan"), float("nan"))
    best = float(np.nanmax(f1))
    k = int(np.flatnonzero(f1 >= best - 1e-12)[0])
    return (best, float(curve.thresholds[k]))


def _counts_at(curve: PRCurve, k: int) -> dict[str, float]:
    """Counts at threshold = edge k; k = len(edges) means nothing positive."""
    if k >= len(curve.thresholds):
        return {"tp": 0.0, "fp": 0.0, "fn": curve.n_pos, "tn": curve.n_neg}
    return {
        "tp": float(curve.tp[k]),
        "fp": float(curve.fp[k]),
        "fn": float(curve.n_pos - curve.tp[k]),
        "tn": float(curve.n_neg - curve.fp[k]),
    }


def consistency_check(
    pos_hist: Sequence[Sequence[float]],
    neg_hist: Sequence[Sequence[float]],
    threshold: float,
    census: Confusion | Mapping[Any, float],
    snap_tol: float = 1e-6,
) -> dict[str, Any]:
    """Compares histogram-derived counts at a threshold with census counts.

    If the threshold is within snap_tol * bin_width of a bin lower edge, or
    outside the histogram range, it is snapped to that edge (or to the range
    end) and the histogram counts are exact, so every difference should be 0. Otherwise the threshold falls inside bin k, and
    the census counts should lie between the counts at edge k (upper bound
    for tp and fp) and edge k + 1 (lower bound). The returned differences
    then use edge k and are not expected to be 0.

    Args:
      pos_hist: fixedHistogram over ref = 1 pixels.
      neg_hist: fixedHistogram over ref = 0 pixels.
      threshold: Decision threshold of the binary map (score >= threshold).
      census: Confusion, or the raw frequencyHistogram of 2 * pred + ref.
      snap_tol: Snap tolerance as a fraction of the bin width.

    Returns:
      Dict with threshold_used, snapped, hist counts, census counts,
      differences d_<cell> = hist - census, d_eval_px, within_bin_bounds,
      and consistent (snapped and all differences 0).
    """
    curve = pr_curve(pos_hist, neg_hist)
    edges = curve.thresholds
    if len(edges) < 2:
        raise ValueError("consistency_check needs at least 2 bins to know the bin width")
    width = float(edges[1] - edges[0])
    c = census if isinstance(census, Confusion) else decode_code_histogram(census)
    census_counts = {"tp": c.tp, "fp": c.fp, "fn": c.fn, "tn": c.tn}
    nearest = int(np.argmin(np.abs(edges - threshold)))
    top = float(edges[-1]) + width
    if abs(edges[nearest] - threshold) <= snap_tol * width:
        k_low = k_high = nearest
        snapped, used = True, float(edges[nearest])
    elif abs(top - threshold) <= snap_tol * width:
        k_low = k_high = len(edges)
        snapped, used = True, top
    else:
        k_low = int(np.searchsorted(edges, threshold, side="right")) - 1
        k_low = max(k_low, 0)
        k_high = min(k_low + 1, len(edges))
        snapped, used = False, float(edges[k_low])
    # Outside the histogram range every counted pixel is on one side of the
    # threshold, so the counts are exact (the histogram counts nothing there).
    if threshold < edges[0] - snap_tol * width:
        k_low = k_high = 0
        snapped, used = True, float(edges[0])
    elif threshold > top + snap_tol * width:
        k_low = k_high = len(edges)
        snapped, used = True, top
    hist_counts = _counts_at(curve, k_low)
    lower = _counts_at(curve, k_high)
    out: dict[str, Any] = {
        "threshold": threshold,
        "threshold_used": used,
        "snapped": snapped,
        "hist": hist_counts,
        "census": census_counts,
    }
    for cell in ("tp", "fp", "fn", "tn"):
        out[f"d_{cell}"] = hist_counts[cell] - census_counts[cell]
    out["d_eval_px"] = (curve.n_pos + curve.n_neg) - c.n
    out["within_bin_bounds"] = (
        lower["tp"] <= c.tp <= hist_counts["tp"]
        and lower["fp"] <= c.fp <= hist_counts["fp"]
        and out["d_eval_px"] == 0
        and c.tp + c.fn == curve.n_pos
    )
    out["consistent"] = snapped and all(
        out[f"d_{cell}"] == 0 for cell in ("tp", "fp", "fn", "tn")
    )
    return out


def histogram_summary(
    pos_hist: Sequence[Sequence[float]],
    neg_hist: Sequence[Sequence[float]],
) -> dict[str, float]:
    """AP, oracle F1, and its threshold in one JSON-ready dict."""
    curve = pr_curve(pos_hist, neg_hist)
    best, cut = oracle_f1(curve)
    return {
        "average_precision": average_precision(curve),
        "oracle_f1": best,
        "oracle_threshold": cut,
        "n_pos": curve.n_pos,
        "n_neg": curve.n_neg,
    }


__all__ = [
    "PRCurve",
    "average_precision",
    "census_metrics",
    "consistency_check",
    "decode_code_histogram",
    "histogram_summary",
    "oracle_f1",
    "pr_curve",
]
