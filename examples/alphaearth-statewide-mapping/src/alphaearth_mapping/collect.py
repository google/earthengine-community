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
"""Turns exported census tables and model files into sweep results. Offline.

Inputs, one pair per run (method.md Sections 6 and 11):

* Census table rows, as returned by ee_protocol.read_table. The row with
  kind == "census" carries "run" (plan.RunKey.name), "freq" ({band: {code:
  count}}, bands "p<seed>" primary and "s<seed>" strict), and "hist"
  ({"pos<seed>": [[bin_low, count], ...], "neg<seed>": [...]}, primary
  evaluation set only). Rows of any other kind are ignored.
* The model file models/<run>.json: {"key", "fingerprint", "models":
  {"<seed>": {"threshold", ...}}}.

Every function returns plain dicts and lists, ready for CSV or JSON.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np

from alphaearth_mapping import histograms, plan

SWEEP_COLUMNS = (
    "year", "method", "variant", "hn_variant", "round", "n_pos", "seed", "threshold",
    "eval_px", "tp", "fp", "fn", "tn", "precision", "recall", "f1", "iou", "ap",
    "f1_oracle", "threshold_oracle", "hn_candidates_reviewed", "hn_dropped_as_solar",
)
EXTRA_COLUMNS = (
    "census", "grid", "fingerprint", "hist_threshold_used", "hist_snapped",
    "hist_d_tp", "hist_d_fp", "hist_d_fn", "hist_d_tn", "hist_d_eval_px",
    "hist_within_bin", "hist_consistent",
)
ALL_COLUMNS = SWEEP_COLUMNS + EXTRA_COLUMNS
SELECTION_METHODS = ("centroid", "knn", "rf")

_RUN_RE = re.compile(
    r"^(?P<variant>.+)_(?P<year>\d{4})_(?P<method>.+)_n(?P<n_pos>\d+)"
    r"_(?P<rnd>r1|r2ref|r2interp)_(?P<grid>grid|full)$"
)
_BAND_RE = re.compile(r"^([ps])(\d+)$")


def parse_run(name: str) -> plan.RunKey:
    """Inverse of plan.RunKey.name. Handles methods and variants with "_"."""
    m = _RUN_RE.match(name)
    if not m:
        raise ValueError(f"cannot parse run name {name!r}")
    rnd = m["rnd"]
    key = plan.RunKey(
        year=int(m["year"]),
        method=m["method"],
        n_pos=int(m["n_pos"]),
        round=1 if rnd == "r1" else 2,
        variant=m["variant"],
        grid=m["grid"] == "grid",
        hn="none" if rnd == "r1" else rnd[2:],
    )
    if key.name != name:
        raise ValueError(f"run name {name!r} does not round-trip")
    return key


def census_row(table_rows: Sequence[Mapping[str, Any]] | Mapping[str, Any]) -> Mapping[str, Any]:
    """The single kind == "census" row. A dict is returned unchanged."""
    if isinstance(table_rows, Mapping):
        return table_rows
    rows = [r for r in table_rows if r.get("kind") == "census"]
    if len(rows) != 1:
        raise ValueError(f"expected 1 census row, found {len(rows)}")
    return rows[0]


def check_fingerprint(
    census: Mapping[str, Any], model_file: Mapping[str, Any], asset_id: str | None = None
) -> str:
    """Raises unless the table and the model file come from the same models.

    The table fingerprint is the census row's "fingerprint" property, or else
    the suffix of asset_id (protocol_run names assets census_<run>_<fp>).

    Returns:
      The shared fingerprint.
    """
    if census.get("run") != model_file.get("key"):
        raise ValueError(
            f"stale table: run {census.get('run')!r} vs model key {model_file.get('key')!r}"
        )
    table_fp = census.get("fingerprint")
    if table_fp is None and asset_id:
        table_fp = asset_id.rsplit("_", 1)[-1]
    if table_fp is None:
        raise ValueError("table has no fingerprint: set it on the census feature or pass asset_id")
    if str(table_fp) != str(model_file.get("fingerprint")):
        raise ValueError(
            f"stale table: fingerprint {table_fp!r} vs model file {model_file.get('fingerprint')!r}"
        )
    return str(table_fp)


def _seeds_in(freq: Mapping[str, Any], prefix: str) -> set[int]:
    out = set()
    for band in freq:
        m = _BAND_RE.match(band)
        if m and m[1] == prefix:
            out.add(int(m[2]))
    return out


def _hist(census: Mapping[str, Any], name: str) -> list | None:
    h = (census.get("hist") or {}).get(name)
    return h if h else None


def _offset(census: Mapping[str, Any], pos_band: str, neg_band: str) -> float:
    """Shift subtracted from the score before histogramming (0 if absent).

    Centroid runs histogram (score - threshold) so the threshold is the 0 bin
    edge. Both bands of a pair must share the offset.
    """
    offsets = census.get("offsets") or {}
    a = float(offsets.get(pos_band, 0.0))
    b = float(offsets.get(neg_band, 0.0))
    if a != b:
        raise ValueError(f"offsets differ for {pos_band} ({a}) and {neg_band} ({b})")
    return a


def _shift(hist: Sequence[Sequence[float]], offset: float) -> list[list[float]]:
    """Adds the offset back to bin lower edges, giving edges in score units."""
    return [[float(lo) + offset, c] for lo, c in hist]


def _hist_fields(
    census: Mapping[str, Any],
    pos_band: str,
    neg_band: str,
    threshold: float | None,
    code_hist: Mapping[Any, float],
) -> dict[str, Any]:
    """ap, f1_oracle, threshold_oracle, and hist_* consistency fields.

    PR quantities use edges in score units (offset added back). The
    consistency check runs in the shifted units at threshold - offset, which
    is exactly the 0 edge for threshold-shifted histograms.
    """
    pos, neg = _hist(census, pos_band), _hist(census, neg_band)
    if not pos or not neg:
        return {}
    offset = _offset(census, pos_band, neg_band)
    summary = histograms.histogram_summary(_shift(pos, offset), _shift(neg, offset))
    out: dict[str, Any] = {
        "ap": summary["average_precision"],
        "f1_oracle": summary["oracle_f1"],
        "threshold_oracle": summary["oracle_threshold"],
    }
    if threshold is not None:
        chk = histograms.consistency_check(pos, neg, float(threshold) - offset, code_hist)
        out.update(
            hist_threshold_used=chk["threshold_used"] + offset,
            hist_snapped=chk["snapped"],
            hist_d_tp=chk["d_tp"],
            hist_d_fp=chk["d_fp"],
            hist_d_fn=chk["d_fn"],
            hist_d_tn=chk["d_tn"],
            hist_d_eval_px=chk["d_eval_px"],
            hist_within_bin=chk["within_bin_bounds"],
            hist_consistent=chk["consistent"],
        )
    return out


def sweep_rows(
    table_rows: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    model_file: Mapping[str, Any],
    asset_id: str | None = None,
) -> list[dict[str, Any]]:
    """One row per (seed, census) with the method.md 11 sweep.csv columns.

    AP, oracle F1, and the histogram consistency fields come from the score
    histograms, which cover the primary evaluation set only, so they are None
    on strict rows. Bin edges are shifted back by the census row's "offsets"
    (centroid runs histogram score - threshold). Consistency uses each seed's
    model threshold, which matches the binary census only before MMU (true
    for sweep runs).

    Raises:
      ValueError: On a stale table (run or fingerprint mismatch) or when the
        seeds in the table and the model file differ.
    """
    census = census_row(table_rows)
    fp = check_fingerprint(census, model_file, asset_id)
    key = parse_run(census["run"])
    models = {int(s): m for s, m in model_file["models"].items()}
    freq = census.get("freq") or {}
    for prefix in ("p", "s"):
        seeds = _seeds_in(freq, prefix)
        if seeds != set(models):
            raise ValueError(
                f"seed mismatch for {prefix} bands: table {sorted(seeds)} vs models {sorted(models)}"
            )
    out = []
    for seed in sorted(models):
        model = models[seed]
        base = {
            "year": key.year,
            "method": key.method,
            "variant": key.variant,
            "hn_variant": key.hn,
            "round": key.round,
            "n_pos": key.n_pos,
            "seed": seed,
            "threshold": model.get("threshold"),
            "hn_candidates_reviewed": model.get("hn_candidates_reviewed"),
            "hn_dropped_as_solar": model.get("hn_dropped_as_solar"),
            "grid": key.grid,
            "fingerprint": fp,
        }
        for census_name, prefix in (("primary", "p"), ("strict", "s")):
            row = dict.fromkeys(ALL_COLUMNS)
            row.update(base)
            row["census"] = census_name
            cm = histograms.census_metrics(freq.get(f"{prefix}{seed}") or {})
            row.update({k: cm[k] for k in ("eval_px", "tp", "fp", "fn", "tn")})
            row.update({k: cm[k] for k in ("precision", "recall", "f1", "iou")})
            if census_name == "primary":
                row.update(_hist_fields(
                    census, f"pos{seed}", f"neg{seed}", model.get("threshold"),
                    freq.get(f"p{seed}") or {},
                ))
            out.append(row)
    return out


def _finite(values: Iterable[Any]) -> list[float]:
    return [float(v) for v in values if v is not None and not math.isnan(float(v))]


def _select(rows: Iterable[Mapping[str, Any]], **where: Any) -> list[Mapping[str, Any]]:
    return [r for r in rows if all(r.get(k) == v for k, v in where.items())]


def learning_curve(
    rows: Iterable[Mapping[str, Any]],
    metrics: Sequence[str] = ("f1", "precision", "recall"),
) -> list[dict[str, Any]]:
    """Seed spread per (year, variant, method, hn_variant, round, n_pos, census, grid).

    For each metric: <metric>_median, _q25, _q75, _min, _max (numpy linear
    quantiles, same as metrics.quantile), over seeds with a finite value.
    n_seeds counts the rows in the group.
    """
    group_keys = ("year", "variant", "method", "hn_variant", "round", "n_pos", "census", "grid")
    groups: dict[tuple, list[Mapping[str, Any]]] = {}
    for r in rows:
        groups.setdefault(tuple(r.get(k) for k in group_keys), []).append(r)
    out = []
    for gkey in sorted(groups, key=lambda t: tuple(str(v) for v in t)):
        members = groups[gkey]
        rec: dict[str, Any] = dict(zip(group_keys, gkey))
        rec["n_seeds"] = len(members)
        for m in metrics:
            vals = _finite(r.get(m) for r in members)
            if vals:
                q25, med, q75 = np.quantile(vals, [0.25, 0.5, 0.75])
                rec.update({
                    f"{m}_median": float(med),
                    f"{m}_q25": float(q25),
                    f"{m}_q75": float(q75),
                    f"{m}_min": min(vals),
                    f"{m}_max": max(vals),
                })
            else:
                rec.update({f"{m}_{s}": float("nan") for s in ("median", "q25", "q75", "min", "max")})
        out.append(rec)
    return out


def method_selection(
    rows: Iterable[Mapping[str, Any]],
    dev_year: int = 2023,
    n_pos: int = 20,
    methods: Sequence[str] = SELECTION_METHODS,
    prefer: str = "centroid",
    margin: float = 0.02,
) -> dict[str, Any]:
    """Hero method from median primary F1 at N = 20, round 2, hn_ref, dev year.

    Uses base-variant sweep-grid rows and plan.hero_method (prefer centroid
    when within margin of the best).
    """
    rows = list(rows)
    median_f1, n_seeds = {}, {}
    for method in methods:
        sel = _select(rows, year=dev_year, n_pos=n_pos, round=2, hn_variant="ref",
                      census="primary", variant="base", grid=True, method=method)
        vals = _finite(r.get("f1") for r in sel)
        if vals:
            median_f1[method] = float(np.median(vals))
            n_seeds[method] = len(vals)
    if not median_f1:
        raise ValueError(f"no round-2 hn_ref rows at N={n_pos} for dev year {dev_year}")
    return {
        "dev_year": dev_year,
        "median_f1": median_f1,
        "n_seeds": n_seeds,
        "chosen": plan.hero_method(median_f1, prefer=prefer, margin=margin),
    }


def hero_seed_choice(
    rows: Iterable[Mapping[str, Any]],
    method: str | None = None,
    year: int = 2024,
    n_pos: int = 20,
    allow_ref_fallback: bool = False,
    rank: int = 5,
) -> dict[str, Any]:
    """plan.hero_seed over primary sweep-grid F1 at N = 20, round 2, hn_interp.

    If method is None, it is the only method with hn_interp rows. hn_ref is
    used only when allow_ref_fallback is True and no hn_interp rows exist.
    Seeds with a NaN F1 (no reference positives) are left out of the ranking.

    Returns:
      {"method", "hn_variant", "seed", "ranked": [{"seed", "f1"}, ...]} with
      the ranking by F1 descending, ties to the lower seed.
    """
    rows = list(rows)
    where = dict(year=year, n_pos=n_pos, round=2, census="primary", variant="base", grid=True)
    hn = "interp"
    sel = _select(rows, hn_variant="interp", **where)
    if method is None:
        found = sorted({r["method"] for r in sel})
        if len(found) != 1:
            raise ValueError(f"pass method explicitly, hn_interp rows have methods {found}")
        method = found[0]
    sel = [r for r in sel if r["method"] == method]
    if not sel:
        if not allow_ref_fallback:
            raise ValueError(f"no hn_interp rows for {method} at N={n_pos}, {year}")
        hn = "ref"
        sel = _select(rows, hn_variant="ref", method=method, **where)
    f1_by_seed = {
        int(r["seed"]): float(r["f1"])
        for r in sel
        if r.get("f1") is not None and math.isfinite(float(r["f1"]))
    }
    ranked = sorted(f1_by_seed.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        "method": method,
        "hn_variant": hn,
        "seed": plan.hero_seed(f1_by_seed, rank=rank),
        "ranked": [{"seed": s, "f1": f} for s, f in ranked],
    }


def hn_gap(
    rows: Iterable[Mapping[str, Any]],
    method: str | None = None,
    year: int = 2024,
    n_pos: int = 20,
) -> dict[str, Any]:
    """Per seed f1(hn_ref) - f1(hn_interp) at N = 20, round 2, primary census.

    Seeds present in only one variant are skipped. If method is None, it is
    the only method with hn_interp rows.
    """
    rows = list(rows)
    where = dict(year=year, n_pos=n_pos, round=2, census="primary", variant="base", grid=True)
    interp = _select(rows, hn_variant="interp", **where)
    if method is None:
        found = sorted({r["method"] for r in interp})
        if len(found) != 1:
            raise ValueError(f"pass method explicitly, hn_interp rows have methods {found}")
        method = found[0]
    f_int = {int(r["seed"]): r["f1"] for r in interp if r["method"] == method}
    f_ref = {
        int(r["seed"]): r["f1"]
        for r in _select(rows, hn_variant="ref", method=method, **where)
    }
    per_seed = [
        {"seed": s, "f1_ref": f_ref[s], "f1_interp": f_int[s], "gap": f_ref[s] - f_int[s]}
        for s in sorted(set(f_ref) & set(f_int))
    ]
    gaps = _finite(p["gap"] for p in per_seed)
    return {
        "method": method,
        "per_seed": per_seed,
        "median_gap": float(np.median(gaps)) if gaps else float("nan"),
    }


def pr_curve_rows(
    table_row: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    method: str,
    n_pos: int,
    seed: int,
    round: int,  # pylint: disable=redefined-builtin
    prevalence: float | None = None,
) -> list[dict[str, Any]]:
    """pr_curve.csv rows for one seed, plus the no-skill line.

    One row per bin lower edge where something is predicted positive, in
    ascending threshold order. The no-skill line is two rows with method =
    "no_skill", precision = prevalence, recall 0 and 1, threshold None.
    prevalence defaults to n_pos / (n_pos + n_neg) of the histograms.
    """
    census = census_row(table_row)
    pos, neg = _hist(census, f"pos{seed}"), _hist(census, f"neg{seed}")
    if not pos or not neg:
        raise ValueError(f"census row has no score histograms for seed {seed}")
    offset = _offset(census, f"pos{seed}", f"neg{seed}")
    curve = histograms.pr_curve(_shift(pos, offset), _shift(neg, offset))
    if prevalence is None:
        total = curve.n_pos + curve.n_neg
        prevalence = curve.n_pos / total if total else float("nan")
    out = []
    for t, p, r in zip(curve.thresholds, curve.precision, curve.recall):
        if np.isnan(p):
            continue
        out.append({"method": method, "n_pos": n_pos, "seed": seed, "round": round,
                    "threshold": float(t), "precision": float(p), "recall": float(r)})
    for r in (0.0, 1.0):
        out.append({"method": "no_skill", "n_pos": n_pos, "seed": seed, "round": round,
                    "threshold": None, "precision": float(prevalence), "recall": r})
    return out


CHANGE_LABELS = ("new", "persistent", "absent")
_MAP_CHANGE_ROW = {1: 0, 2: 1, 0: 2, 3: 2}  # new, persistent, absent (lost counted as absent)
_REF_CHANGE_COL = {1: 0, 2: 1, 0: 2}
_REF_CHANGE_NAME = {1: "ref_new", 2: "ref_persistent", 0: "ref_absent"}


def change_summary(change_hist: Mapping[Any, float], pixel_area_m2: float = 100.0) -> dict[str, Any]:
    """method.md Section 8 change block from a histogram of map*10 + ref codes.

    Map change: 0 stable absent, 1 new, 2 persistent, 3 lost. Reference
    change: 0 absent, 1 new, 2 persistent. confusion_px rows are map new,
    persistent, absent (lost added to absent), columns are reference new,
    persistent, absent. lost_px also counts lost pixels separately, and
    lost_by_ref splits them by reference class.
    """
    conf = [[0, 0, 0], [0, 0, 0], [0, 0, 0]]
    lost_by_ref = [0, 0, 0]
    for key, count in change_hist.items():
        code_f = float(key)
        count_f = float(count)
        if not code_f.is_integer() or count_f < 0 or not count_f.is_integer():
            raise ValueError(f"bad change histogram entry {key!r}: {count!r}")
        mc, rc = divmod(int(code_f), 10)
        if mc not in _MAP_CHANGE_ROW or rc not in _REF_CHANGE_COL:
            raise ValueError(f"unexpected change code {key!r}")
        conf[_MAP_CHANGE_ROW[mc]][_REF_CHANGE_COL[rc]] += int(count_f)
        if mc == 3:
            lost_by_ref[_REF_CHANGE_COL[rc]] += int(count_f)
    tp = conf[0][0]
    mapped_new = sum(conf[0])
    ref_new = sum(row[0] for row in conf)
    prec = tp / mapped_new if mapped_new else float("nan")
    rec = tp / ref_new if ref_new else float("nan")
    f1 = 2 * tp / (mapped_new + ref_new) if (mapped_new + ref_new) else float("nan")
    km2 = pixel_area_m2 / 1e6
    return {
        "labels": list(CHANGE_LABELS),
        "confusion_px": conf,
        "lost_px": sum(lost_by_ref),
        "lost_by_ref": lost_by_ref,
        "new": {
            "precision": prec,
            "recall": rec,
            "f1": f1,
            "mapped_km2": mapped_new * km2,
            "ref_km2": ref_new * km2,
        },
    }


def embedding_change_summary(stats: Mapping[str, Any] | None) -> dict[str, Any]:
    """Mean and median of d per reference change class from a grouped reducer.

    stats is {"groups": [{"ref_change": k, "mean": x, "median": y}, ...]}.
    Classes with no group get an empty dict.
    """
    out: dict[str, Any] = {name: {} for name in ("ref_new", "ref_persistent", "ref_absent")}
    for group in (stats or {}).get("groups") or []:
        k = int(float(group["ref_change"]))
        if k not in _REF_CHANGE_NAME:
            raise ValueError(f"unexpected ref_change group {k}")
        out[_REF_CHANGE_NAME[k]] = {
            key: group.get(key) for key in ("mean", "median", "count") if key in group
        }
    return out


def hero_census_summary(
    table_rows: Sequence[Mapping[str, Any]],
    threshold: float,
    method: str,
    hero_year: int = 2024,
    transfer_year: int = 2017,
    pixel_area_m2: float = 100.0,
) -> dict[str, Any]:
    """metrics.json census blocks from the hero_census table.

    The census row has freq bands primary_mmu_<year>, strict_mmu_<year>,
    primary_raw_<year>, and change, and score histograms pos_raw_<year> and
    neg_raw_<year> with optional offsets. primary_raw also gets ap,
    f1_oracle, threshold_oracle, and the histogram consistency fields at
    threshold (raw maps are thresholded without MMU, so the check is valid).

    Returns:
      {"hero": {"method", "threshold", "census": {...}},
       "temporal_transfer": {"year", "census": {...}},
       "change_2017_2024": {... change_summary ..., "embedding_change_d": ...}}
    """
    census = census_row(table_rows)
    freq = census.get("freq") or {}

    def year_block(year: int) -> dict[str, Any]:
        block = {}
        for name in ("primary_mmu", "strict_mmu", "primary_raw"):
            band = f"{name}_{year}"
            if band not in freq:
                raise ValueError(f"hero census has no band {band}")
            block[name] = histograms.census_metrics(freq[band] or {})
        for name in ("primary_mmu", "strict_mmu"):
            dev_band = f"{name}_{year}_dev"
            if dev_band in freq:
                block[f"{name}_dev"] = histograms.census_metrics(freq[dev_band] or {})
        block["primary_raw"].update(_hist_fields(
            census, f"pos_raw_{year}", f"neg_raw_{year}", threshold,
            freq[f"primary_raw_{year}"] or {},
        ))
        return block

    if "change" not in freq:
        raise ValueError("hero census has no change band")
    change = change_summary(freq["change"] or {}, pixel_area_m2)
    emb_rows = [r for r in table_rows if isinstance(r, Mapping) and r.get("kind") == "embedding_change"]
    change["embedding_change_d"] = embedding_change_summary(emb_rows[0].get("stats") if emb_rows else None)
    return {
        "hero": {"method": method, "threshold": threshold, "census": year_block(hero_year)},
        "temporal_transfer": {"year": transfer_year, "census": year_block(transfer_year)},
        "change_2017_2024": change,
        "fingerprint": census.get("fingerprint"),
    }
