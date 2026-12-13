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
"""Stratified ratio estimator for strata that differ from the map classes.

Implements Stehman (2014), "Estimating area and map accuracy for stratified
random sampling when the strata are different from the map classes",
International Journal of Remote Sensing 35(13):4923-4939,
https://doi.org/10.1080/01431161.2014.930207.

For stratum h with N_h pixels, n_h sample points, and per-point indicators
y_u and x_u:

    Y_hat = sum_h N_h * ybar_h,  X_hat = sum_h N_h * xbar_h,  R_hat = Y_hat / X_hat
    V(R_hat) = (1 / X_hat^2) * sum_h N_h^2 * (1 - n_h / N_h)
               * (s2_yh + R_hat^2 * s2_xh - 2 * R_hat * s_xyh) / n_h

The bracket equals the sample variance of the residual d_u = y_u - R_hat * x_u,
which is how it is computed here (fewer rounding errors).

| Quantity           | y_u                 | x_u     |
| area proportion p  | ref = 1             | 1       |
| precision (UA)     | map = 1 and ref = 1 | map = 1 |
| recall (PA)        | map = 1 and ref = 1 | ref = 1 |
| overall accuracy   | map = ref           | 1       |

Edge cases:

* A stratum with n_h < 2 has no sample variance. Its variance term is set to 0,
  which understates the standard error. Design for n_h >= 2 in every stratum.
* A zero denominator (X_hat = 0, for example no mapped positives anywhere for
  precision) gives NaN for the estimate and its standard error.
* A stratum with N_h > 0 but no usable sample point (all reference labels
  dropped) makes the estimator undefined, so a ValueError is raised.
* When the strata equal the map classes and the finite population correction
  is off, every estimate equals metrics.stratified_estimate (Olofsson 2014).

jeffreys_mc gives the primary intervals of method.md 7.3 (v1.1) for designs
where the map label is constant within each stratum. The linearized Wald
intervals above under-cover for rare classes, so they are secondary.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Hashable, Iterable, Mapping, Sequence
from typing import Any

import numpy as np

from alphaearth_mapping.metrics import Z_95

QUANTITIES = ("area_proportion", "precision", "recall", "overall_accuracy")


@dataclasses.dataclass(frozen=True)
class Estimate:
    """A point estimate with its linearized standard error."""

    est: float
    se: float

    @property
    def ci95(self) -> tuple[float, float]:
        """Normal-theory 95% interval, est +/- 1.96 * se."""
        half = Z_95 * self.se
        return (self.est - half, self.est + half)

    def as_dict(self) -> dict[str, float]:
        low, high = self.ci95
        return {"est": self.est, "se": self.se, "ci95_low": low, "ci95_high": high}


@dataclasses.dataclass(frozen=True)
class StehmanResult:
    """Area and accuracy estimates for the positive class of a binary map.

    error_matrix[i][j] is the estimated share of the domain area with map label
    i and reference label j (Olofsson et al. 2014, Table 8 layout: rows are
    map classes, columns are reference classes).
    """

    area_proportion: Estimate
    precision: Estimate
    recall: Estimate
    overall_accuracy: Estimate
    f1: float
    area_km2: Estimate | None
    error_matrix: tuple[tuple[float, float], tuple[float, float]]
    n_used: int
    n_dropped: int

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {k: getattr(self, k).as_dict() for k in QUANTITIES}
        out["f1"] = self.f1
        out["area_km2"] = self.area_km2.as_dict() if self.area_km2 else None
        out["error_matrix"] = [list(row) for row in self.error_matrix]
        out["n_used"] = self.n_used
        out["n_dropped"] = self.n_dropped
        return out


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


def split_records(
    records: Iterable[Mapping[str, Any] | Sequence[Any]],
) -> tuple[list[Hashable], list[int], list[int | None]]:
    """Splits per-point records into parallel stratum, map, and ref lists.

    Each record is either a mapping with keys "stratum", "map_label", and
    "ref_label", or a 3-sequence (stratum, map_label, ref_label).
    """
    strata: list[Hashable] = []
    maps: list[int] = []
    refs: list[int | None] = []
    for rec in records:
        if isinstance(rec, Mapping):
            h, m, r = rec["stratum"], rec["map_label"], rec["ref_label"]
        else:
            h, m, r = rec
        strata.append(h)
        maps.append(m)
        refs.append(r)
    return strata, maps, refs


def _clean(
    strata: Sequence[Hashable],
    map_labels: Sequence[Any],
    ref_labels: Sequence[Any],
    stratum_sizes: Mapping[Hashable, float],
) -> tuple[list[tuple[float, np.ndarray, np.ndarray]], int, int]:
    """Drops missing references and groups (N_h, map, ref) by stratum."""
    if not len(strata) == len(map_labels) == len(ref_labels):
        raise ValueError("strata, map_labels, and ref_labels differ in length")
    keep_h: list[Hashable] = []
    keep_m: list[int] = []
    keep_r: list[int] = []
    dropped = 0
    for h, m, r in zip(strata, map_labels, ref_labels):
        if _is_missing(r):
            dropped += 1
            continue
        if h not in stratum_sizes:
            raise ValueError(f"stratum {h!r} has no pixel count in stratum_sizes")
        if m not in (0, 1) or r not in (0, 1):
            raise ValueError("map_label and ref_label must be 0 or 1")
        keep_h.append(h)
        keep_m.append(int(m))
        keep_r.append(int(r))
    h_arr = np.array([str(h) for h in keep_h], dtype=object)
    m_arr = np.array(keep_m, dtype=float)
    r_arr = np.array(keep_r, dtype=float)
    groups = []
    for h, size in stratum_sizes.items():
        size = float(size)
        if size < 0:
            raise ValueError(f"stratum {h!r} has a negative pixel count")
        mask = h_arr == str(h)
        n = int(mask.sum())
        if size == 0:
            if n:
                raise ValueError(f"stratum {h!r} has sample points but N_h = 0")
            continue
        if n == 0:
            raise ValueError(f"stratum {h!r} has N_h > 0 but no usable sample point")
        if n > size:
            raise ValueError(f"stratum {h!r} has n_h > N_h")
        groups.append((size, m_arr[mask], r_arr[mask]))
    return groups, len(keep_h), dropped


def _indicators(m: np.ndarray, r: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    ones = np.ones_like(m)
    both = m * r
    return {
        "area_proportion": (r, ones),
        "precision": (both, m),
        "recall": (both, r),
        "overall_accuracy": ((m == r).astype(float), ones),
    }


def ratio_estimate(
    groups: Sequence[tuple[float, np.ndarray, np.ndarray]],
    finite_population_correction: bool = True,
) -> Estimate:
    """Stehman (2014) ratio estimate R_hat = Y_hat / X_hat and its SE.

    Args:
      groups: One (N_h, y, x) per stratum, where y and x are the per-point
        indicator arrays of that stratum's sample (length n_h >= 1).
      finite_population_correction: Multiply each stratum term by
        (1 - n_h / N_h). Turn off to match Olofsson et al. (2014).

    Returns:
      Estimate(est, se). NaN for both when X_hat = 0.
    """
    y_total = sum(size * float(np.mean(y)) for size, y, _ in groups)
    x_total = sum(size * float(np.mean(x)) for size, _, x in groups)
    if x_total == 0:
        return Estimate(float("nan"), float("nan"))
    r_hat = y_total / x_total
    var = 0.0
    for size, y, x in groups:
        n = len(y)
        if n < 2:
            continue  # no within-stratum variance estimate, term set to 0
        fpc = 1.0 - n / size if finite_population_correction else 1.0
        resid = y - r_hat * x
        var += size * size * fpc * float(np.var(resid, ddof=1)) / n
    var = max(var, 0.0) / (x_total * x_total)
    return Estimate(r_hat, math.sqrt(var))


def _domain_area(
    stratum_sizes: Mapping[Hashable, float],
    domain_area_km2: float | None,
    pixel_area_m2: float | None,
) -> float | None:
    """Domain area from N_h and the pixel area, checked against a given value."""
    if pixel_area_m2 is None:
        return domain_area_km2
    derived = sum(float(v) for v in stratum_sizes.values()) * pixel_area_m2 / 1e6
    if domain_area_km2 is None:
        return derived
    if not math.isclose(domain_area_km2, derived, rel_tol=1e-9, abs_tol=0.0):
        raise ValueError(
            f"domain_area_km2 {domain_area_km2} != sum(N_h) * pixel area = {derived}"
        )
    return domain_area_km2


def _f1(p: float, r: float) -> float:
    return 2 * p * r / (p + r) if (p + r) else float("nan")


def stehman_estimate(
    strata: Sequence[Hashable],
    map_labels: Sequence[Any],
    ref_labels: Sequence[Any],
    stratum_sizes: Mapping[Hashable, float],
    domain_area_km2: float | None = None,
    finite_population_correction: bool = True,
    pixel_area_m2: float | None = None,
) -> StehmanResult:
    """Area and accuracy for a binary map from a stratified sample.

    Args:
      strata: Stratum id per sample point. Ids are compared as strings.
      map_labels: Map label per point, 0 or 1.
      ref_labels: Reference label per point, 0, 1, or None (dropped).
      stratum_sizes: N_h, the pixel count of every stratum in the domain.
      domain_area_km2: Total domain area. When set, area_km2 is A * p.
      finite_population_correction: Apply (1 - n_h / N_h) in the variance.
      pixel_area_m2: Area of one pixel. When set, domain_area_km2 defaults to
        sum(N_h) * pixel_area_m2 / 1e6, and a domain_area_km2 that differs
        from it by more than 1e-9 (relative) raises ValueError.

    Returns:
      StehmanResult with linearized SEs and 95% intervals.
    """
    domain_area_km2 = _domain_area(stratum_sizes, domain_area_km2, pixel_area_m2)
    groups, n_used, n_dropped = _clean(strata, map_labels, ref_labels, stratum_sizes)
    per_group = [(size, _indicators(m, r)) for size, m, r in groups]
    est = {}
    for q in QUANTITIES:
        est[q] = ratio_estimate(
            [(size, ind[q][0], ind[q][1]) for size, ind in per_group],
            finite_population_correction,
        )
    total = sum(size for size, _, _ in groups)
    cells = [[0.0, 0.0], [0.0, 0.0]]
    for size, m, r in groups:
        w = size / total
        for i in (0, 1):
            for j in (0, 1):
                cells[i][j] += w * float(np.mean((m == i) & (r == j)))
    area_km2 = None
    if domain_area_km2 is not None:
        p = est["area_proportion"]
        area_km2 = Estimate(domain_area_km2 * p.est, domain_area_km2 * p.se)
    return StehmanResult(
        area_proportion=est["area_proportion"],
        precision=est["precision"],
        recall=est["recall"],
        overall_accuracy=est["overall_accuracy"],
        f1=_f1(est["precision"].est, est["recall"].est),
        area_km2=area_km2,
        error_matrix=(tuple(cells[0]), tuple(cells[1])),
        n_used=n_used,
        n_dropped=n_dropped,
    )


def stratified_bootstrap(
    strata: Sequence[Hashable],
    map_labels: Sequence[Any],
    ref_labels: Sequence[Any],
    stratum_sizes: Mapping[Hashable, float],
    domain_area_km2: float | None = None,
    reps: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
    pixel_area_m2: float | None = None,
) -> dict[str, tuple[float, float]]:
    """Percentile intervals by resampling points within each stratum.

    Each replicate draws n_h points with replacement inside every stratum and
    recomputes the ratio estimates. Replicates with a zero denominator (NaN)
    are left out of that quantity's percentiles. Uses
    numpy.random.default_rng(seed), strata in stratum_sizes order.

    Returns:
      (low, high) at alpha / 2 and 1 - alpha / 2 for precision, recall, f1,
      overall_accuracy, area_proportion, and area_km2 (when domain_area_km2
      is set).
    """
    domain_area_km2 = _domain_area(stratum_sizes, domain_area_km2, pixel_area_m2)
    groups, _, _ = _clean(strata, map_labels, ref_labels, stratum_sizes)
    rng = np.random.default_rng(seed)
    # Rows: ref, map&ref, map, map==ref. Totals are sum_h N_h * mean_h.
    totals = np.zeros((4, reps))
    population = 0.0
    for size, m, r in groups:
        mat = np.vstack([r, m * r, m, (m == r).astype(float)])
        idx = rng.integers(0, len(m), size=(reps, len(m)))
        totals += size * mat[:, idx].mean(axis=2)
        population += size
    ref_t, tp_t, map_t, agree_t = totals
    with np.errstate(divide="ignore", invalid="ignore"):
        prec = np.where(map_t > 0, tp_t / map_t, np.nan)
        rec = np.where(ref_t > 0, tp_t / ref_t, np.nan)
        f1 = np.where(prec + rec > 0, 2 * prec * rec / (prec + rec), np.nan)
    draws = {
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "overall_accuracy": agree_t / population,
        "area_proportion": ref_t / population,
    }
    if domain_area_km2 is not None:
        draws["area_km2"] = domain_area_km2 * ref_t / population
    out = {}
    for key, vals in draws.items():
        vals = vals[np.isfinite(vals)]
        if vals.size == 0:
            out[key] = (float("nan"), float("nan"))
        else:
            lo, hi = np.quantile(vals, [alpha / 2, 1 - alpha / 2])
            out[key] = (float(lo), float(hi))
    return out


def _jeffreys_quantities(
    sizes: np.ndarray, p: np.ndarray, maps: np.ndarray, area_only: np.ndarray
) -> dict[str, np.ndarray]:
    """Precision, recall, F1, and solar pixel total for p of shape (H, ...)."""
    acc = ~area_only
    shape = (-1,) + (1,) * (p.ndim - 1)
    n_col = sizes.reshape(shape)
    m_col = np.where(acc, maps, 0.0).reshape(shape)
    a_col = acc.astype(float).reshape(shape)
    solar = n_col * p
    tp = (solar * m_col).sum(axis=0)
    total_acc = (solar * a_col).sum(axis=0)
    mapped = float((sizes * np.where(acc, maps, 0.0)).sum())
    with np.errstate(divide="ignore", invalid="ignore"):
        prec = tp / mapped if mapped > 0 else np.full_like(tp, np.nan)
        rec = np.where(total_acc > 0, tp / total_acc, np.nan)
        f1 = np.where(prec + rec > 0, 2 * prec * rec / (prec + rec), np.nan)
    return {"precision": prec, "recall": rec, "f1": f1, "solar_px": solar.sum(axis=0)}


def jeffreys_mc(
    N_h: Mapping[Hashable, float],
    n_h: Mapping[Hashable, int],
    y_h: Mapping[Hashable, int],
    map_label_h: Mapping[Hashable, int | None],
    draws: int = 10000,
    seed: int = 0,
    exclude: Iterable[Hashable] = (),
    pixel_area_m2: float = 100.0,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Jeffreys Monte Carlo intervals when the map label is constant per stratum.

    method.md 7.3 (v1.1). With p_h = y_h / n_h the reference-positive share of
    stratum h:

        T = sum_h N_h p_h over accuracy strata (map label 0 or 1)
        TP = sum_h N_h p_h over strata with map label 1
        precision = TP / sum(N_h with map label 1), recall = TP / T
        F1 = 2PR / (P + R)
        area_km2 = (T + sum of N_h p_h over area-only strata) * pixel_area_m2 / 1e6

    Each draw takes p_h ~ Beta(y_h + 0.5, n_h - y_h + 0.5) independently per
    stratum (numpy.random.default_rng(seed), strata in N_h order), and the
    interval is the alpha / 2 and 1 - alpha / 2 percentiles over draws.

    The point estimate is the plug-in value at p_h = y_h / n_h. The Jeffreys
    posterior never puts mass at exactly 0 or 1, so when a quantity is driven
    by strata with y_h = 0 or y_h = n_h (for example area when every y_h is
    0), the interval can sit just above or below the point estimate.

    Args:
      N_h: Pixel count per stratum.
      n_h: Usable sample points per stratum (unusable imagery removed).
      y_h: Reference-positive points per stratum.
      map_label_h: Map label of each stratum, 0 or 1, or None for an
        area-only stratum (s6, the excluded zone) that counts toward area but
        not precision or recall.
      draws: Monte Carlo draws.
      seed: Seed for numpy.random.default_rng.
      exclude: Strata left out entirely, for example ["s5"] under the
        far-zone assumption A0 (no PV in s5).
      pixel_area_m2: Area of one pixel (100 for 10 m pixels).
      alpha: 0.05 for 95% intervals.

    Returns:
      JSON-ready dict: precision, recall, f1, area_km2, area_ha, each
      {"est", "ci95_jeffreys": [low, high], "brackets_est"}, plus warnings
      (one per finite quantity whose interval excludes its estimate), draws,
      seed, strata, and excluded.
    """
    skip = {str(h) for h in exclude}
    keys = [h for h in N_h if str(h) not in skip]
    if not keys:
        raise ValueError("no strata left after exclude")
    for h in keys:
        if h not in n_h or h not in y_h or h not in map_label_h:
            raise ValueError(f"stratum {h!r} is missing n_h, y_h, or map_label_h")
        if map_label_h[h] not in (0, 1, None):
            raise ValueError("map_label_h values must be 0, 1, or None")
        if not 0 <= y_h[h] <= n_h[h] or n_h[h] < 1:
            raise ValueError(f"stratum {h!r} needs 0 <= y_h <= n_h and n_h >= 1")
        if n_h[h] > N_h[h]:
            raise ValueError(f"stratum {h!r} has n_h > N_h")
    sizes = np.array([float(N_h[h]) for h in keys])
    n = np.array([float(n_h[h]) for h in keys])
    y = np.array([float(y_h[h]) for h in keys])
    area_only = np.array([map_label_h[h] is None for h in keys])
    maps = np.array([0.0 if map_label_h[h] is None else float(map_label_h[h]) for h in keys])
    km2 = pixel_area_m2 / 1e6

    point = _jeffreys_quantities(sizes, y / n, maps, area_only)
    rng = np.random.default_rng(seed)
    p_draws = rng.beta(y[:, None] + 0.5, n[:, None] - y[:, None] + 0.5, size=(len(keys), draws))
    sims = _jeffreys_quantities(sizes, p_draws, maps, area_only)

    def interval(vals: np.ndarray) -> list[float]:
        vals = vals[np.isfinite(vals)]
        if vals.size == 0:
            return [float("nan"), float("nan")]
        lo, hi = np.quantile(vals, [alpha / 2, 1 - alpha / 2])
        return [float(lo), float(hi)]

    def entry(est: float, ci: list[float]) -> dict[str, Any]:
        brackets = bool(ci[0] <= est <= ci[1]) if np.isfinite(est) else False
        return {"est": est, "ci95_jeffreys": ci, "brackets_est": brackets}

    out: dict[str, Any] = {}
    for key in ("precision", "recall", "f1"):
        out[key] = entry(float(point[key]), interval(sims[key]))
    area_ci = interval(sims["solar_px"] * km2)
    area_est = float(point["solar_px"]) * km2
    out["area_km2"] = entry(area_est, area_ci)
    out["area_ha"] = entry(area_est * 100.0, [v * 100.0 for v in area_ci])
    out["warnings"] = [
        f"{key}: Jeffreys 95% interval {out[key]['ci95_jeffreys']} excludes the "
        f"estimate {out[key]['est']}"
        for key in ("precision", "recall", "f1", "area_km2")
        if np.isfinite(out[key]["est"]) and not out[key]["brackets_est"]
    ]
    out["draws"] = draws
    out["seed"] = seed
    out["strata"] = [str(h) for h in keys]
    out["excluded"] = sorted(skip)
    return out


def jeffreys_far_zone(
    N_h: Mapping[Hashable, float],
    n_h: Mapping[Hashable, int],
    y_h: Mapping[Hashable, int],
    map_label_h: Mapping[Hashable, int | None],
    far_stratum: Hashable = "s5",
    draws: int = 10000,
    seed: int = 0,
    pixel_area_m2: float = 100.0,
) -> dict[str, Any]:
    """Jeffreys intervals under the far-zone rule of method.md 7.3 (A0).

    If the far stratum has 0 reference positives, the headline drops it (A0:
    no PV in the far zone). A Jeffreys draw for 0 of n there would put mass
    on hundreds of km2 that the sample cannot rule in or out, and the
    interval would exclude the plug-in estimate. If it has positives, the
    headline includes it, the A0 version is reported next to it, and a
    warning is added for the editor.

    A0 is an assumption. With y = 0 of n far points, the one-sided 95% upper
    bound on the far-zone PV share is 1 - 0.05 ** (1 / n), reported as
    far_zone_p_upper95 and far_zone_km2_upper95.

    Returns:
      {"headline", "assumption", "a0", "with_far" (None when y = 0),
       "far_zone_positives", "far_zone_n", "far_zone_p_upper95",
       "far_zone_km2_upper95", "warnings"}
    """
    if far_stratum not in N_h:
        raise ValueError(f"far stratum {far_stratum!r} is not in N_h")
    y_far = int(y_h[far_stratum])
    n_far = int(n_h[far_stratum])
    kwargs = dict(draws=draws, seed=seed, pixel_area_m2=pixel_area_m2)
    a0 = jeffreys_mc(N_h, n_h, y_h, map_label_h, exclude=[far_stratum], **kwargs)
    warnings = list(a0["warnings"])
    with_far = None
    if y_far > 0:
        with_far = jeffreys_mc(N_h, n_h, y_h, map_label_h, **kwargs)
        warnings += with_far["warnings"]
        warnings.append(
            f"far stratum {far_stratum}: {y_far} of {n_far} points are PV, so A0 fails. "
            "The headline includes it. Flag to the editor."
        )
    p_upper = 1.0 - 0.05 ** (1.0 / n_far) if y_far == 0 and n_far > 0 else None
    return {
        "headline": "a0" if with_far is None else "with_far",
        "assumption": f"A0: no PV in {far_stratum}" if with_far is None else None,
        "a0": a0,
        "with_far": with_far,
        "far_zone_positives": y_far,
        "far_zone_n": n_far,
        "far_zone_p_upper95": p_upper,
        "far_zone_km2_upper95": (
            p_upper * float(N_h[far_stratum]) * pixel_area_m2 / 1e6 if p_upper is not None else None
        ),
        "warnings": warnings,
    }


def sparse_strata_warnings(
    n_h: Mapping[Hashable, int],
    y_h: Mapping[Hashable, int],
    min_count: int = 5,
) -> list[str]:
    """Warnings for strata with fewer than min_count positives or negatives.

    method.md 7.3 test 5. Normal-theory intervals are unreliable there, so
    metrics.json carries these strings in its warnings list.
    """
    out = []
    for h, n in n_h.items():
        pos = int(y_h[h])
        neg = int(n) - pos
        if pos < min_count:
            out.append(f"stratum {h}: {pos} reference positives (< {min_count})")
        if neg < min_count:
            out.append(f"stratum {h}: {neg} reference negatives (< {min_count})")
    return out


def assess(
    records: Iterable[Mapping[str, Any] | Sequence[Any]],
    stratum_sizes: Mapping[Hashable, float],
    domain_area_km2: float | None = None,
    reps: int = 2000,
    seed: int = 0,
    pixel_area_m2: float | None = 100.0,
) -> dict[str, Any]:
    """Linearized estimates plus bootstrap intervals in one JSON-ready dict.

    Areas are in km2, with hectares (km2 * 100) added for the area estimate.
    The domain area defaults to sum(N_h) * pixel_area_m2 (10 m pixels) and a
    given domain_area_km2 must match it. Pass pixel_area_m2=None to skip the
    check.
    """
    domain_area_km2 = _domain_area(stratum_sizes, domain_area_km2, pixel_area_m2)
    if domain_area_km2 is None:
        raise ValueError("pass domain_area_km2 or pixel_area_m2")
    strata, maps, refs = split_records(records)
    result = stehman_estimate(strata, maps, refs, stratum_sizes, domain_area_km2)
    out = result.as_dict()
    area = out["area_km2"]
    out["area_ha"] = {k: v * 100.0 for k, v in area.items()}
    boot = stratified_bootstrap(
        strata, maps, refs, stratum_sizes, domain_area_km2, reps=reps, seed=seed
    )
    out["bootstrap"] = {
        "reps": reps,
        "seed": seed,
        **{k: {"ci95_low": lo, "ci95_high": hi} for k, (lo, hi) in boot.items()},
    }
    return out
