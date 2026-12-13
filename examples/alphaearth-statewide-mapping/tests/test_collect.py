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
"""Offline tests for collect.py on synthetic census tables."""

import json
import math

import pytest

from alphaearth_mapping import collect

RUN = "base_2024_rf_s2_n20_r2interp_grid"
FP = "abc123def0"


def _hist(sparse, bins=101, width=0.01):
    """EE fixedHistogram rows with float edges i * width, as for (0, 1.01, 101)."""
    return [[i * width, sparse.get(i, 0)] for i in range(bins)]


# Seed 3: positives in bins 30, 60, 90; negatives in bins 10, 55, 70.
POS3 = _hist({30: 2, 60: 5, 90: 13})  # 20 positives
NEG3 = _hist({10: 900, 55: 6, 70: 4})  # 910 negatives
# At threshold 0.5: tp 18, fp 10, fn 2, tn 900.
FREQ_P3 = {"0": 900, "1": 2, "2": 10, "3": 18}
FREQ_S3 = {"0": 1000, "1": 2, "2": 12, "3": 19}


def _table(run=RUN, fingerprint=FP, freq=None, hist=None):
    census = {
        "kind": "census",
        "run": run,
        "freq": freq if freq is not None else {"p3": FREQ_P3, "s3": FREQ_S3},
        "hist": hist if hist is not None else {"pos3": POS3, "neg3": NEG3},
    }
    if fingerprint is not None:
        census["fingerprint"] = fingerprint
    cand = {"kind": "fp_candidate", "seed": 3, "lon": -78.0, "lat": 35.0}
    return [cand, census, cand]


def _model_file(key=RUN, fingerprint=FP, threshold=0.5, seeds=(3,)):
    models = {
        s: {"threshold": threshold, "seed": s, "hn_candidates_reviewed": 31, "hn_dropped_as_solar": 7}
        for s in seeds
    }
    # JSON round trip turns int seed keys into strings, as on disk.
    return json.loads(json.dumps({"key": key, "fingerprint": fingerprint, "models": models}))


@pytest.mark.parametrize(
    "name",
    [
        "base_2024_rf_s2_n20_r2ref_grid",
        "local_duplin_2024_centroid_n5_r1_full",
        "base_2023_knn_n100_r2interp_grid",
    ],
)
def test_parse_run_round_trips(name):
    assert collect.parse_run(name).name == name


def test_parse_run_fields_and_errors():
    key = collect.parse_run("local_duplin_2024_rf_s2_n20_r2ref_full")
    assert (key.variant, key.year, key.method, key.n_pos) == ("local_duplin", 2024, "rf_s2", 20)
    assert (key.round, key.hn, key.grid) == (2, "ref", False)
    with pytest.raises(ValueError):
        collect.parse_run("base_2024_rf_n20_r3_grid")


def test_sweep_rows_hand_values():
    rows = collect.sweep_rows(_table(), _model_file())
    assert [r["census"] for r in rows] == ["primary", "strict"]
    p, s = rows
    assert set(p) == set(collect.ALL_COLUMNS)
    assert (p["year"], p["method"], p["variant"], p["hn_variant"]) == (2024, "rf_s2", "base", "interp")
    assert (p["round"], p["n_pos"], p["seed"], p["threshold"]) == (2, 20, 3, 0.5)
    assert (p["tp"], p["fp"], p["fn"], p["tn"], p["eval_px"]) == (18, 10, 2, 900, 930)
    assert p["precision"] == pytest.approx(18 / 28)
    assert p["recall"] == pytest.approx(0.9)
    assert p["f1"] == pytest.approx(0.75)
    assert p["iou"] == pytest.approx(0.6)
    # AP: recall 0.65 at P = 1 (edge 0.90), +0.25 at P = 18/22 (edge 0.60),
    # +0.10 at P = 20/30 (edge 0.30).
    assert p["ap"] == pytest.approx(0.65 + 0.25 * 18 / 22 + 0.1 * 20 / 30)
    # Oracle F1 = 36/42 on edges 0.56 to 0.60; the lowest edge wins.
    assert p["f1_oracle"] == pytest.approx(36 / 42)
    assert p["threshold_oracle"] == pytest.approx(0.56)
    assert p["hn_candidates_reviewed"] == 31 and p["hn_dropped_as_solar"] == 7
    assert p["grid"] is True and p["fingerprint"] == FP
    assert p["hist_snapped"] and p["hist_consistent"] and p["hist_within_bin"]
    assert (p["hist_d_tp"], p["hist_d_fp"], p["hist_d_fn"], p["hist_d_tn"]) == (0, 0, 0, 0)
    assert p["hist_d_eval_px"] == 0
    assert (s["tp"], s["fp"], s["fn"], s["tn"], s["eval_px"]) == (19, 12, 2, 1000, 1033)
    assert s["ap"] is None and s["f1_oracle"] is None and s["hist_consistent"] is None


def test_sweep_rows_threshold_inside_bin_is_bracketed():
    # Threshold 0.555 sits in bin [0.55, 0.56). The census counts pixels with
    # score >= 0.555, so the 6 negatives in that bin may fall on either side.
    freq = {"p3": {"0": 903, "1": 2, "2": 7, "3": 18}, "s3": FREQ_S3}
    rows = collect.sweep_rows(_table(freq=freq), _model_file(threshold=0.555))
    p = rows[0]
    assert p["hist_snapped"] is False
    assert p["hist_threshold_used"] == pytest.approx(0.55)
    assert p["hist_within_bin"] is True
    assert p["hist_d_fp"] == 3 and p["hist_consistent"] is False


def test_sweep_rows_flags_inconsistent_census():
    freq = {"p3": {"0": 900, "1": 3, "2": 10, "3": 17}, "s3": FREQ_S3}
    p = collect.sweep_rows(_table(freq=freq), _model_file())[0]
    assert p["hist_consistent"] is False
    assert p["hist_d_tp"] == 1 and p["hist_d_fn"] == -1


def test_stale_fingerprint_raises():
    with pytest.raises(ValueError, match="stale table: fingerprint"):
        collect.sweep_rows(_table(fingerprint="0000000000"), _model_file())


def test_stale_run_raises():
    with pytest.raises(ValueError, match="stale table: run"):
        collect.sweep_rows(_table(), _model_file(key="base_2024_rf_s2_n20_r2ref_grid"))


def test_fingerprint_from_asset_id_or_missing():
    table = _table(fingerprint=None)
    asset = f"projects/p/assets/census_{RUN}_{FP}"
    assert collect.sweep_rows(table, _model_file(), asset_id=asset)[0]["fingerprint"] == FP
    with pytest.raises(ValueError, match="stale table: fingerprint"):
        collect.sweep_rows(table, _model_file(), asset_id=f"projects/p/assets/census_{RUN}_ffff")
    with pytest.raises(ValueError, match="no fingerprint"):
        collect.sweep_rows(table, _model_file())


def test_seed_mismatch_raises():
    with pytest.raises(ValueError, match="seed mismatch"):
        collect.sweep_rows(_table(), _model_file(seeds=(3, 4)))


def test_census_row_requires_exactly_one():
    with pytest.raises(ValueError, match="expected 1 census row"):
        collect.census_row([{"kind": "fp_candidate"}])
    table = _table()
    with pytest.raises(ValueError, match="expected 1 census row"):
        collect.census_row(table + [table[1]])


def test_sweep_rows_without_histograms_leaves_ap_empty():
    p = collect.sweep_rows(_table(hist={}), _model_file())[0]
    assert p["ap"] is None and p["hist_consistent"] is None
    assert p["f1"] == pytest.approx(0.75)


def _row(**kw):
    base = dict(year=2024, variant="base", method="centroid", hn_variant="ref", round=2,
                n_pos=20, census="primary", grid=True, seed=0, f1=0.5, precision=0.5, recall=0.5)
    base.update(kw)
    return base


def test_learning_curve_hand_values():
    rows = [_row(seed=s, f1=f) for s, f in enumerate([0.5, 0.1, 0.4, 0.2, 0.3])]
    rows.append(_row(seed=5, f1=float("nan")))
    rows.append(_row(seed=0, n_pos=5, f1=0.05))
    out = collect.learning_curve(rows)
    assert sorted(r["n_pos"] for r in out) == [5, 20]
    g = next(r for r in out if r["n_pos"] == 20)
    assert g["n_seeds"] == 6
    assert g["f1_median"] == pytest.approx(0.3)
    assert g["f1_q25"] == pytest.approx(0.2)
    assert g["f1_q75"] == pytest.approx(0.4)
    assert (g["f1_min"], g["f1_max"]) == (0.1, 0.5)
    assert g["precision_median"] == pytest.approx(0.5)


def test_method_selection_prefers_centroid_within_margin():
    rows = []
    for method, f1s in (("centroid", [0.68, 0.70, 0.72]), ("knn", [0.70, 0.71, 0.73]),
                        ("rf", [0.6, 0.65, 0.7]), ("rf_s2", [0.9, 0.9, 0.9])):
        rows += [_row(year=2023, method=method, seed=s, f1=f) for s, f in enumerate(f1s)]
    rows.append(_row(year=2024, method="knn", f1=0.99))  # test year is ignored
    out = collect.method_selection(rows)
    assert out["median_f1"] == {"centroid": 0.70, "knn": 0.71, "rf": 0.65}
    assert out["chosen"] == "centroid"
    rows.append(_row(year=2023, method="knn", seed=9, f1=0.95))
    rows.append(_row(year=2023, method="knn", seed=8, f1=0.95))
    assert collect.method_selection(rows)["chosen"] == "knn"
    with pytest.raises(ValueError):
        collect.method_selection(rows, dev_year=2020)


def test_hero_seed_choice_takes_fifth_ranked():
    f1s = [0.71, 0.75, 0.62, 0.80, 0.69, 0.73, 0.66, 0.77, 0.70, 0.64]
    rows = [_row(hn_variant="interp", seed=s, f1=f) for s, f in enumerate(f1s)]
    rows += [_row(hn_variant="ref", seed=s, f1=0.9) for s in range(10)]
    out = collect.hero_seed_choice(rows)
    # Descending: 0.80 (3), 0.77 (7), 0.75 (1), 0.73 (5), 0.71 (0).
    assert out["seed"] == 0
    assert out["method"] == "centroid" and out["hn_variant"] == "interp"
    assert [r["seed"] for r in out["ranked"][:5]] == [3, 7, 1, 5, 0]


def test_hero_seed_choice_fallback_and_ambiguity():
    rows = [_row(hn_variant="ref", seed=s, f1=0.5 + s / 100) for s in range(10)]
    with pytest.raises(ValueError):
        collect.hero_seed_choice(rows, method="centroid")
    out = collect.hero_seed_choice(rows, method="centroid", allow_ref_fallback=True)
    assert out["hn_variant"] == "ref" and out["seed"] == 5
    two = [_row(hn_variant="interp", method=m, seed=s) for m in ("knn", "rf") for s in range(5)]
    with pytest.raises(ValueError, match="pass method"):
        collect.hero_seed_choice(two)


def test_hn_gap_per_seed():
    rows = [_row(hn_variant="ref", seed=s, f1=0.6 + s / 10) for s in range(3)]
    rows += [_row(hn_variant="interp", seed=s, f1=0.7) for s in range(1, 4)]
    out = collect.hn_gap(rows)
    assert out["method"] == "centroid"
    assert [p["seed"] for p in out["per_seed"]] == [1, 2]
    assert out["per_seed"][0]["gap"] == pytest.approx(0.0)
    assert out["per_seed"][1]["gap"] == pytest.approx(0.1)
    assert out["median_gap"] == pytest.approx(0.05)


def test_pr_curve_rows_and_no_skill():
    rows = collect.pr_curve_rows(_table(), "rf_s2", 20, 3, 2, prevalence=0.001)
    curve = [r for r in rows if r["method"] == "rf_s2"]
    # Edges 0.00 to 0.90 predict something positive, edges above 0.90 do not.
    assert len(curve) == 91
    assert curve[0]["threshold"] == 0.0
    assert curve[0]["precision"] == pytest.approx(20 / 930) and curve[0]["recall"] == 1.0
    assert curve[-1]["threshold"] == pytest.approx(0.9)
    assert curve[-1]["precision"] == 1.0 and curve[-1]["recall"] == pytest.approx(0.65)
    skill = [r for r in rows if r["method"] == "no_skill"]
    assert [(r["precision"], r["recall"], r["threshold"]) for r in skill] == [
        (0.001, 0.0, None), (0.001, 1.0, None)
    ]
    default = collect.pr_curve_rows(_table()[1], "rf_s2", 20, 3, 2)
    assert default[-1]["precision"] == pytest.approx(20 / 930)
    with pytest.raises(ValueError, match="no score histograms"):
        collect.pr_curve_rows(_table(), "rf_s2", 20, 4, 2)
    assert all(not math.isnan(r["precision"]) for r in rows)


# Centroid run: histograms of (score - threshold) on (-2, 2, 1600 bins).
T_C = 0.8137
RUN_C = "base_2024_centroid_n20_r2ref_grid"


def _chist(sparse):
    return [[-2.0 + k * 0.0025, sparse.get(k, 0)] for k in range(1600)]


POS_C = _chist({780: 3, 800: 10, 820: 7})  # shifted score -0.05, 0.00, +0.05
NEG_C = _chist({400: 1000, 799: 5, 810: 2})
FREQ_C = {"0": 1005, "1": 3, "2": 2, "3": 17}  # tp 17, fp 2 at score >= T_C


def _centroid_table(offsets=None):
    return [{
        "kind": "census",
        "run": RUN_C,
        "fingerprint": FP,
        "freq": {"p0": FREQ_C, "s0": FREQ_C},
        "hist": {"pos0": POS_C, "neg0": NEG_C},
        "offsets": offsets if offsets is not None else {"pos0": T_C, "neg0": T_C},
    }]


def test_centroid_offsets_make_consistency_exact():
    model = _model_file(key=RUN_C, threshold=T_C, seeds=(0,))
    p = collect.sweep_rows(_centroid_table(), model)[0]
    assert p["hist_snapped"] is True and p["hist_consistent"] is True
    assert p["hist_threshold_used"] == pytest.approx(T_C, abs=1e-12)
    # Oracle F1 34/39 at the threshold edge, reported in score units.
    assert p["f1_oracle"] == pytest.approx(34 / 39)
    assert p["threshold_oracle"] == pytest.approx(T_C, abs=1e-12)
    assert p["ap"] == pytest.approx(0.35 + 0.5 * 17 / 19 + 0.15 * 20 / 27)


def test_centroid_without_offsets_is_not_snapped():
    model = _model_file(key=RUN_C, threshold=T_C, seeds=(0,))
    p = collect.sweep_rows(_centroid_table(offsets={}), model)[0]
    assert p["hist_snapped"] is False


def test_offset_mismatch_raises():
    model = _model_file(key=RUN_C, threshold=T_C, seeds=(0,))
    with pytest.raises(ValueError, match="offsets differ"):
        collect.sweep_rows(_centroid_table(offsets={"pos0": T_C, "neg0": 0.0}), model)


def test_pr_curve_rows_shift_edges_to_score_units():
    rows = collect.pr_curve_rows(_centroid_table(), "centroid", 20, 0, 2)
    curve = [r for r in rows if r["method"] == "centroid"]
    assert curve[0]["threshold"] == pytest.approx(-2.0 + T_C)
    at_t = next(r for r in curve if abs(r["threshold"] - T_C) < 1e-9)
    assert at_t["precision"] == pytest.approx(17 / 19) and at_t["recall"] == pytest.approx(0.85)


CHANGE = {
    "11": 50, "10": 20, "12": 5,
    "21": 8, "22": 300, "20": 40,
    "1": 30, "2": 60, "0": 100000,
    "30": 7, "32": 3, "31.0": 1,
}


def _hero_table():
    freq = {"change": CHANGE}
    for year, raw in ((2024, FREQ_P3), (2017, {"0": 905, "1": 10, "2": 5, "3": 10})):
        freq[f"primary_mmu_{year}"] = {"0": 950, "1": 4, "2": 6, "3": 16}
        freq[f"strict_mmu_{year}"] = {"0": 990, "1": 5, "2": 8, "3": 17}
        freq[f"primary_raw_{year}"] = raw
    hist = {"pos_raw_2024": POS3, "neg_raw_2024": NEG3}
    census = {"kind": "census", "run": "hero", "fingerprint": FP, "freq": freq, "hist": hist}
    emb = {"kind": "embedding_change", "stats": {"groups": [
        {"ref_change": 0, "mean": 0.10, "median": 0.08},
        {"ref_change": 1.0, "mean": 0.40, "median": 0.38},
        {"ref_change": 2, "mean": 0.12, "median": 0.11},
    ]}}
    return [emb, census]


def test_hero_census_summary_blocks():
    out = collect.hero_census_summary(_hero_table(), threshold=0.5, method="rf")
    hero = out["hero"]
    assert hero["method"] == "rf" and hero["threshold"] == 0.5
    mmu = hero["census"]["primary_mmu"]
    assert (mmu["tp"], mmu["fp"], mmu["fn"], mmu["tn"], mmu["eval_px"]) == (16, 6, 4, 950, 976)
    assert mmu["f1"] == pytest.approx(32 / 42)
    assert hero["census"]["strict_mmu"]["tp"] == 17
    raw = hero["census"]["primary_raw"]
    assert raw["f1"] == pytest.approx(0.75)
    assert raw["hist_consistent"] is True
    assert raw["f1_oracle"] == pytest.approx(36 / 42)
    tt = out["temporal_transfer"]
    assert tt["year"] == 2017
    assert tt["census"]["primary_raw"]["recall"] == pytest.approx(0.5)
    assert "ap" not in tt["census"]["primary_raw"]  # no 2017 histograms in this table
    assert out["fingerprint"] == FP


def test_change_summary_hand_values():
    ch = collect.hero_census_summary(_hero_table(), 0.5, "rf")["change_2017_2024"]
    assert ch["labels"] == ["new", "persistent", "absent"]
    assert ch["confusion_px"] == [[50, 5, 20], [8, 300, 40], [31, 63, 100007]]
    assert ch["lost_px"] == 11 and ch["lost_by_ref"] == [1, 3, 7]
    new = ch["new"]
    assert new["precision"] == pytest.approx(50 / 75)
    assert new["recall"] == pytest.approx(50 / 89)
    assert new["f1"] == pytest.approx(100 / 164)
    assert new["mapped_km2"] == pytest.approx(75 * 100 / 1e6)
    assert new["ref_km2"] == pytest.approx(89 * 100 / 1e6)
    emb = ch["embedding_change_d"]
    assert emb["ref_new"] == {"mean": 0.40, "median": 0.38}
    assert emb["ref_absent"]["median"] == 0.08
    assert emb["ref_persistent"]["mean"] == 0.12


def test_hero_census_summary_errors():
    table = _hero_table()
    del table[1]["freq"]["strict_mmu_2017"]
    with pytest.raises(ValueError, match="strict_mmu_2017"):
        collect.hero_census_summary(table, 0.5, "rf")
    with pytest.raises(ValueError, match="unexpected change code"):
        collect.change_summary({"41": 1})
    with pytest.raises(ValueError, match="unexpected change code"):
        collect.change_summary({"13": 1})
    assert collect.embedding_change_summary(None) == {
        "ref_new": {}, "ref_persistent": {}, "ref_absent": {}
    }


def test_hero_seed_choice_skips_nan_f1():
    f1s = [0.71, float("nan"), 0.62, 0.80, 0.69, 0.73, 0.66, 0.77, 0.70, 0.64]
    rows = [_row(hn_variant="interp", seed=s, f1=f) for s, f in enumerate(f1s)]
    out = collect.hero_seed_choice(rows)
    assert [r["seed"] for r in out["ranked"]] == [3, 7, 5, 0, 8, 4, 6, 9, 2]
    assert out["seed"] == 8
