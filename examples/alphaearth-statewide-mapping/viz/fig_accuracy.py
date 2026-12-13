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
"""Accuracy figure: label-count curve (left) and precision-recall curve (right).

Reads results/sweep.csv and results/pr_curve.csv written by the pipeline.

Example:
  python viz/fig_accuracy.py --results results --out figures/fig3_accuracy.png
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

import numpy as np

import style

# method key in sweep.csv -> (legend label, color, marker, linestyle)
METHOD_STYLE = {
    "pu_linear": ("AlphaEarth (linear)", style.OI_BLUE, "o", "-"),
    "pu_linear_s2": ("Sentinel-2 (linear)", style.OI_ORANGE, "^", "--"),
    "rf_s2": ("Sentinel-2 (RF)", style.MUTED, "s", ":"),
    "centroid": ("Embeddings (centroid)", style.OI_SKY, "o", "-"),
    "knn": ("Embeddings (kNN)", style.OI_SKY, "s", "-"),
    "rf": ("Embeddings (RF)", style.OI_GREEN, "D", "-"),
}


def read_csv(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def sweep_summary(rows, metric, filters=None, n_col="n_pos"):
    """method -> sorted [(n, median, p25, p75, count)] across seeds.

    filters: {column: value} rows must match (for example year, variant, round).
    """
    acc = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if filters and any(str(r.get(k)) != str(v) for k, v in filters.items()):
            continue
        v = r.get(metric, "")
        if v in ("", "nan", "None"):
            continue
        acc[r["method"]][int(r[n_col])].append(float(v))
    out = {}
    for m, by_n in acc.items():
        out[m] = [(n, float(np.median(v)), float(np.percentile(v, 25)),
                   float(np.percentile(v, 75)), len(v)) for n, v in sorted(by_n.items())]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", required=True)
    ap.add_argument("--pr-csv", default="pr_curve.csv",
                    help="PR curve filename inside --results")
    ap.add_argument("--pr-title", default="B. Hero PR, 10 m census (N = 20)")
    ap.add_argument("--metric", default="f1")
    ap.add_argument("--filter", action="append", default=[],
                    help="column=value applied to sweep.csv and pr_curve.csv rows")
    ap.add_argument("--pr-filter", action="append", default=[],
                    help="extra column=value for pr_curve.csv only (method, seed)")
    ap.add_argument("--op-precision", type=float, default=None)
    ap.add_argument("--op-recall", type=float, default=None)
    ap.add_argument("--op-label", default="Default threshold (0.50)")
    ap.add_argument("--op2-precision", type=float, default=None)
    ap.add_argument("--op2-recall", type=float, default=None)
    ap.add_argument("--op2-label", default="Dev-tuned (0.35)")
    ap.add_argument("--methods", default="",
                    help="optional comma-separated method keys to include in panel A")
    ap.add_argument("--highlight-n", type=int, default=20)
    ap.add_argument("--title", default="Twenty examples get most of the way")
    ap.add_argument("--subtitle", default=None,
                    help="default: states the seeds and band meaning")
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    res = Path(a.results)

    filt = dict(f.split("=", 1) for f in a.filter)
    sweep = sweep_summary(read_csv(res / "sweep.csv"), a.metric, filt)
    want = [m.strip() for m in a.methods.split(",") if m.strip()] if a.methods else list(METHOD_STYLE)
    sweep = {m: sweep[m] for m in want if m in sweep}
    seeds = max(t[4] for s in sweep.values() for t in s)
    if a.subtitle is None:
        a.subtitle = (f"Lines: median of {seeds} random draws of examples. "
                      "Bands: middle half of the draws.")
    prf = dict(filt, **dict(f.split("=", 1) for f in a.pr_filter))
    for drop_k in ("year", "variant", "census", "hn_variant"):
        prf.pop(drop_k, None)
    pr_all = read_csv(res / a.pr_csv)
    pr = [r for r in pr_all if all(str(r.get(k)) == str(v) for k, v in prf.items())]
    noskill = [r for r in pr_all if str(r.get("method", "")).startswith("no_skill")]

    fig, (ax1, ax2) = style.figure(style.H_3_2, ncols=2,
                                   gridspec_kw={"width_ratios": [1.25, 1]})
    hdr = style.headline(fig, a.title, a.subtitle)
    ftr = style.source_line(fig, a.source)
    fig.subplots_adjust(left=0.095, right=0.97, top=hdr - style.inch_y(fig, 0.58),
                        bottom=ftr + style.inch_y(fig, 0.58), wspace=0.30)

    # Left: label-count curve.
    all_n = sorted({n for s in sweep.values() for n, *_ in s})
    for m, s in sweep.items():
        lab, col, mk, ls = METHOD_STYLE.get(m, (m, style.MUTED, "o", "-"))
        n = np.array([t[0] for t in s])
        mean = np.array([t[1] for t in s])
        lo = np.array([t[2] for t in s])
        hi = np.array([t[3] for t in s])
        ax1.fill_between(n, lo, hi, color=col, alpha=0.15, lw=0)
        ax1.plot(n, mean, color=col, marker=mk, ms=4.5, ls=ls, lw=1.8, label=lab)
    ax1.set_xscale("log")
    ax1.set_xticks(all_n)
    ax1.set_xticklabels([str(n) for n in all_n])
    ax1.minorticks_off()
    ax1.set_ylim(0, 1)
    ax1.axvline(a.highlight_n, color=style.MUTED, lw=0.9, ls=":")
    ax1.set_xlabel("Labeled solar examples")
    ax1.set_ylabel("F1 score")
    ax1.set_title("A. F1 by number of examples", fontsize=10.5)
    h, l = ax1.get_legend_handles_labels()
    fig.legend(h, l, loc="upper left", ncol=len(l),
               bbox_to_anchor=(0.015, hdr + style.inch_y(fig, 0.02)),
               handlelength=2.0, columnspacing=1.1, frameon=False)

    # Right: precision-recall curve with operating points.
    if not pr:
        raise SystemExit(f"no pr_curve rows match {prf}")
    rec = np.array([float(r["recall"]) for r in pr])
    prec = np.array([float(r["precision"]) for r in pr])
    ok = np.isfinite(rec) & np.isfinite(prec)
    order = np.argsort(rec[ok])
    ax2.plot(rec[ok][order], prec[ok][order], color=style.OI_BLUE, lw=1.8)
    if noskill:
        p0 = float(noskill[0]["precision"])
        ax2.axhline(p0, color=style.MUTED, lw=1.0, ls=":")
        ax2.text(0.03, p0 + 0.03, "Random guess", fontsize=style.MIN_PT, color=style.MUTED)
    arr_kw = dict(arrowstyle="-", color=style.MUTED, lw=0.8, shrinkA=2, shrinkB=5)
    if a.op_precision is not None:
        ax2.plot(a.op_recall, a.op_precision, "o", ms=7, mfc=style.OI_VERMILLION,
                 mec="white", mew=1.2, zorder=5)
        ax2.annotate(f"{a.op_label}\nP {a.op_precision:.2f}, R {a.op_recall:.2f}",
                     xy=(a.op_recall, a.op_precision), xytext=(0.04, 0.66),
                     textcoords="data", ha="left", va="center",
                     arrowprops=arr_kw, fontsize=style.MIN_PT, color=style.INK)
    if a.op2_precision is not None:
        ax2.plot(a.op2_recall, a.op2_precision, "o", ms=6.5, mfc="white",
                 mec=style.OI_VERMILLION, mew=1.8, zorder=5)
        ax2.annotate(f"{a.op2_label}\nP {a.op2_precision:.2f}, R {a.op2_recall:.2f}",
                     xy=(a.op2_recall, a.op2_precision), xytext=(0.04, 0.36),
                     textcoords="data", ha="left", va="center",
                     arrowprops=arr_kw, fontsize=style.MIN_PT, color=style.MUTED)
    ax2.set_xlim(0, 1)
    ax2.set_ylim(0, 1.02)
    ax2.set_xlabel("Recall")
    ax2.set_ylabel("Precision")
    ax2.set_title(a.pr_title, fontsize=10.5)

    style.save(fig, a.out)
    print("wrote", a.out)


if __name__ == "__main__":
    main()
