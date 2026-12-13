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
"""Offline tests for assemble.py on a synthetic results directory."""

import csv
import json
import math
import pathlib

import pytest

from alphaearth_mapping import assemble
from alphaearth_mapping import reference as refmod

REPO = pathlib.Path(__file__).resolve().parents[1]
PARAMS = json.loads((REPO / "configs" / "nc_solar_params.json").read_text(encoding="utf-8"))
FP = "abc1234567"
RUN = "base_2024_centroid_n20_r2interp_grid"
T = 0.81

# Imagery design (hand values below): N_h, then per stratum (n usable, positives).
N_H = {"s1": 1000, "s2": 500, "s3": 400, "s4": 4000, "s5": 1_000_000, "s6": 200}
IMAGERY = {"s1": (10, 9), "s2": (20, 5), "s3": (10, 2), "s4": (10, 1), "s5": (10, 0), "s6": (5, 1)}
MAP = {"s1": 1, "s2": 1, "s3": 0, "s4": 0, "s5": 0, "s6": 0}
USP = {"s1": 1, "s2": 0, "s3": 1, "s4": 0, "s5": 0, "s6": None}


def _square(lon, lat, d):
    return {"type": "Polygon", "coordinates": [[[lon, lat], [lon + d, lat], [lon + d, lat + d], [lon, lat + d], [lon, lat]]]}


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def _freq(tp, fp, fn, tn):
    return {"3": tp, "2": fp, "1": fn, "0": tn}


@pytest.fixture
def results(tmp_path):
    out = tmp_path / "results"
    ref = tmp_path / "uspvdb.geojson"
    feats = [
        # Small (< 5 ha), medium (5 to 20 ha), large (> 20 ha) at about 35 N.
        {"type": "Feature", "geometry": _square(-78.6, 35.5, 0.002), "properties": {"case_id": 1, "p_year": 2015, "p_county": "Wake"}},
        {"type": "Feature", "geometry": _square(-77.9, 35.0, 0.004), "properties": {"case_id": 2, "p_year": 2020, "p_county": "Duplin"}},
        {"type": "Feature", "geometry": _square(-79.1, 35.9, 0.006), "properties": {"case_id": 3, "p_year": 2016, "p_county": "Orange"}},
        {"type": "Feature", "geometry": _square(-80.1, 35.2, 0.003), "properties": {"case_id": 4, "p_year": 2024, "p_county": "Union"}},
    ]
    _write(ref, {"type": "FeatureCollection", "features": feats})

    _write(out / "state.json", {
        "runs": {},
        "tasks": {"hero:nc_solar_score_2024": "T1", "hero:hero_census": "T2", "s2": "T9"},
        "hero": {"method": "centroid", "seed": 4, "run": RUN, "fingerprint": FP, "threshold": T},
    })
    rows = [{"role": "positive", "label": 1}] * 20 + [{"role": "negative_random", "label": 0}] * 20
    rows += [{"role": "negative_hard", "label": 0}] * 20
    _write(out / "models" / f"{RUN}.json", {"key": RUN, "fingerprint": "runfp", "models": {"4": {
        "threshold": T, "centroid": [0.125] * 64, "rows": rows,
        "hn_candidates_reviewed": 31, "hn_dropped_as_solar": 7,
    }}})

    freq = {"change": {"11": 50, "10": 20, "22": 300, "0": 100000}, "domain": {"1": 1_000_000}}
    # Leak region census: 2 * map + USPVDB. ref = 1 px = 300 + 1700, map = 1 px = 40 + 1700.
    freq["leak_code_2024"] = {"0": 5000, "1": 300, "2": 40, "3": 1700}
    for y in (2024, 2017):
        freq[f"primary_mmu_{y}"] = _freq(80, 20, 20, 9880)
        freq[f"strict_mmu_{y}"] = _freq(90, 30, 30, 9850)  # precision 0.75, recall 0.75
        freq[f"primary_raw_{y}"] = _freq(85, 25, 15, 9875)
    cache = out / "cache"
    _write(cache / f"table_hero_census_{FP}.json", [
        {"kind": "census", "run": "hero", "fingerprint": FP, "freq": freq, "hist": {}, "offsets": {}},
        {"kind": "embedding_change", "stats": {"groups": [{"ref_change": 1, "mean": 0.4, "median": 0.38}]}},
    ])
    _write(cache / f"table_hero_county_{FP}.json", [
        {"GEOID": "37001", "NAME": "Alamance", "mapped_ha_2017": 1.0, "mapped_ha_2024": 11.0, "ref_all_ha_2017": 2.0,
         "ref_all_ha_2024": 12.0, "mapped_eval_ha_2017": 1.0, "ref_eval_ha_2017": 2.0, "mapped_eval_ha_2024": 10.0,
         "ref_eval_ha_2024": 12.0},
        {"GEOID": 37003, "NAME": "Alexander", "mapped_ha_2017": 3.0, "mapped_ha_2024": 21.0, "ref_all_ha_2017": 3.0,
         "ref_all_ha_2024": 19.0, "mapped_eval_ha_2017": 3.0, "ref_eval_ha_2017": 3.0, "mapped_eval_ha_2024": 20.0,
         "ref_eval_ha_2024": 18.0},
        {"GEOID": "37005", "NAME": "Alleghany", "mapped_ha_2017": 5.0, "mapped_ha_2024": 31.0, "ref_all_ha_2017": 4.0,
         "ref_all_ha_2024": 34.0, "mapped_eval_ha_2017": 5.0, "ref_eval_ha_2017": 4.0, "mapped_eval_ha_2024": 30.0,
         "ref_eval_ha_2024": 33.0},
    ])
    _write(cache / f"table_hero_facilities_{FP}.json", [
        {"case_id": 1, "frac_mapped_2024": 0.2, "frac_mapped_2017": 0.1},
        {"case_id": 2, "frac_mapped_2024": 0.7, "frac_mapped_2017": 0.0},
        {"case_id": 3, "frac_mapped_2024": 0.9, "frac_mapped_2017": 0.6},
    ])
    _write(cache / f"table_hero_components_{FP}.json", [
        {"area_ha": 3.0, "max_score": 0.9, "near_polygon": 1, "lon": -78.0, "lat": 35.0},
        {"area_ha": 12.0, "max_score": 0.85, "near_polygon": 0, "lon": -79.0, "lat": 35.1},
        {"area_ha": 1.5, "max_score": 0.82, "near_polygon": None, "lon": -80.0, "lat": 35.2},
        {"area_ha": 40.0, "max_score": 0.95, "near_polygon": 1, "lon": -77.0, "lat": 35.3},
    ])
    osm_px = {"1": 100, "2": 50, "3": 0, "4": 250, "5": 600, "6": 0}
    _write(cache / f"table_hero_sample_{FP}.json", [
        {"kind": "strata_census", "freq": {"stratum": {str(i + 1): N_H[f"s{i + 1}"] for i in range(6)}},
         "osm_freq": {"stratum": osm_px}},
    ])
    _write(cache / f"table_hero_annual_{FP}.json", [{"kind": "annual", "counts": {"y2017": 100, "y2024": 1000}}])

    raw, key, answers, index = [], [], [], []
    i = 0
    for h, (n_use, pos) in IMAGERY.items():
        labels = ["1"] * pos + ["0"] * (n_use - pos) + (["u"] if h == "s1" else [])
        for lab in labels:
            pid, chip = f"P{i:04d}", f"C{50000 + i}"
            usp = USP[h]
            raw.append({"point_id": pid, "lon": -78.0 + i / 1000, "lat": 35.0, "stratum": h, "N_h": N_H[h],
                        "map_label": MAP[h], "score": 0.5, "uspvdb_label": "" if usp is None else usp})
            key.append({"chip_id": chip, "point_id": pid})
            answers.append({"chip_id": chip, "label": lab})
            index.append({"chip_id": chip, "montage": "montage_001.png", "cell": i % 25, "naip_date": "2024-06-01"})
            i += 1
    _write_csv(out / "sample_points_raw.csv", raw)
    _write_csv(out / "audit_key" / "chip_key.csv", key)
    _write_csv(out / "audit_chips" / "answer_sheet.csv", answers)
    _write_csv(out / "audit_chips" / "chips_index.csv", index)
    # Repeat labels for 3 points: P0000 (1) agrees, P0011 (s2 '1') agrees, P0020 (s2 '0') disagrees.
    _write_csv(out / "audit_key" / "chip_key_repeat.csv", [
        {"chip_id": "R1", "point_id": "P0000"}, {"chip_id": "R2", "point_id": "P0011"}, {"chip_id": "R3", "point_id": "P0020"},
    ])
    _write_csv(out / "audit_chips" / "repeat_answer_sheet.csv", [
        {"chip_id": "R1", "label": "1"}, {"chip_id": "R2", "label": "1"}, {"chip_id": "R3", "label": "1"},
    ])
    _write(out / "selection.json", {"method_selection": {
        "dev_year": 2023, "median_f1": {"centroid": 0.7, "knn": 0.71, "rf": 0.65}, "chosen": "centroid",
        "source": "projects/test-project/assets/alphaearth_nc_solar/census_x_123",
    }})
    _write_csv(out / "runtime.csv", [
        {"task": "T1", "description": "a", "state": "COMPLETED", "start_utc": "2026-12-12T10:00:00Z",
         "end_utc": "2026-12-12T10:30:00Z", "wall_s": 1800, "eecu_s": 100},
        {"task": "T2", "description": "b", "state": "COMPLETED", "start_utc": "2026-12-12T10:10:00Z",
         "end_utc": "2026-12-12T11:00:00Z", "wall_s": 3000, "eecu_s": 200},
        {"task": "T9", "description": "c", "state": "COMPLETED", "start_utc": "2026-12-12T09:00:00Z",
         "end_utc": "2026-12-12T09:10:00Z", "wall_s": 600, "eecu_s": 50},
    ])
    _write(out / "checks.json", {"embedding_dataset_version": "1.1"})
    osm = tmp_path / "osm.geojson"
    _write(osm, {"type": "FeatureCollection", "osm_base": "2026-12-12T12:51:16Z", "features": [{}, {}, {}]})
    return out, ref, osm


def test_full_assembly(results):
    out, ref, osm = results
    m = assemble.assemble(out, PARAMS, ref, osm)
    on_disk = json.loads((out / "metrics.json").read_text())
    assert on_disk["schema_version"] == "1.0"
    assert "attribution" in on_disk
    text = (out / "metrics.json").read_text()
    assert "projects/" not in text
    assert on_disk["method_selection"]["source"] == "census_x_123"
    assert m["method_selection"]["chosen"] == "centroid"

    run = m["run"]
    assert run["domain_px"] == 1_000_000 and run["domain_km2"] == pytest.approx(100.0)
    assert run["embedding_dataset_version"] == "1.1"
    assert run["state_fips"] == "37" and run["crs"] == "EPSG:5070" and run["scale_m"] == 10
    assert run["reference"]["doi"] == "10.5066/P9IA3TUS"


def test_hero_meta_and_census(results):
    out, ref, osm = results
    hero = assemble.assemble(out, PARAMS, ref, osm)["hero"]
    assert (hero["method"], hero["seed"], hero["threshold"], hero["year"], hero["n_pos"]) == ("centroid", 4, T, 2024, 20)
    assert (hero["n_neg_random"], hero["n_neg_hard"]) == (20, 20)
    assert hero["mmu_px"] == 50 and len(hero["centroid_vector"]) == 64
    assert (hero["hn_variant"], hero["hn_candidates_reviewed"], hero["hn_dropped_as_solar"]) == ("interp", 31, 7)
    assert hero["census"]["primary_mmu"]["f1"] == pytest.approx(0.8)
    assert set(hero["census"]) == {"primary_mmu", "strict_mmu", "primary_raw"}


def test_objects_and_facilities_csv(results):
    out, ref, osm = results
    m = assemble.assemble(out, PARAMS, ref, osm)
    obj = m["hero"]["objects"]
    assert (obj["facilities_eval"], obj["detected"]) == (3, 2)
    assert obj["detection_rate"] == pytest.approx(2 / 3)
    assert obj["by_size"] == [
        {"size_class": "<5 ha", "n": 1, "detected": 0, "detected_any_hit": 1},
        {"size_class": "5-20 ha", "n": 1, "detected": 1, "detected_any_hit": 1},
        {"size_class": ">20 ha", "n": 1, "detected": 1, "detected_any_hit": 1},
    ]
    assert obj["detected_any_hit"] == 3 and obj["detection_rate_any_hit"] == pytest.approx(1.0)
    # Components: 2 of 4 matched (None counts as unmatched).
    assert (obj["components"], obj["components_matched"], obj["component_precision"]) == (4, 2, 0.5)
    assert obj["precision_at_200"] == pytest.approx(0.5)
    assert obj["reviewer_hours_at_15s"] == pytest.approx(4 * 15 / 3600)
    unmatched = list(csv.DictReader((out / "unmatched_components.csv").open()))
    assert [r["area_ha"] for r in unmatched] == ["12", "1.5"]
    assert [r["component_id"] for r in unmatched] == ["C0002", "C0004"]
    fac = list(csv.DictReader((out / "facilities_eval.csv").open()))
    assert list(fac[0]) == ["case_id", "p_county", "p_year", "area_ha", "size_class", "frac_mapped_2024",
                            "detected_2024", "detected_any_hit_2024", "frac_mapped_2017", "detected_2017",
                            "detected_any_hit_2017"]
    # Facility 2 (built 2020) has no 2017 detection.
    assert fac[1]["detected_2017"] == "" and fac[2]["detected_2017"] == "1"
    tt = m["temporal_transfer"]
    assert tt["year"] == 2017 and tt["objects"]["facilities_eval"] == 2 and tt["objects"]["detected"] == 1


def test_size_class_edges():
    assert assemble.size_class(4.99) == "<5 ha"
    assert assemble.size_class(5.0) == "5-20 ha"
    assert assemble.size_class(20.0) == "5-20 ha"
    assert assemble.size_class(20.01) == ">20 ha"


def test_county_and_annual(results):
    out, ref, osm = results
    m = assemble.assemble(out, PARAMS, ref, osm)
    county = m["county"]
    # 2024 eval columns: mapped 10, 20, 30 vs ref 12, 18, 33.
    assert county["rmse_ha_2024"] == pytest.approx(math.sqrt(17 / 3))
    assert county["pearson_r_2024"] == pytest.approx(210 / math.sqrt(200 * 234))
    assert county["n_counties"] == 3
    rows = list(csv.DictReader((out / "county_rollup.csv").open()))
    assert list(rows[0]) == list(assemble.COUNTY_COLUMNS)
    assert [r["geoid"] for r in rows] == ["37001", "37003", "37005"]
    assert rows[0]["change_ha"] == "10"
    facs = refmod.load(ref)
    shp_2024 = sum(f.area_ha for f in facs if f.p_year <= 2024)
    assert county["ref_all_check_2024"]["shapely_ha"] == pytest.approx(shp_2024, rel=1e-9)

    annual = list(csv.DictReader((out / "annual_series.csv").open()))
    assert [r["year"] for r in annual] == ["2017", "2024"]
    assert float(annual[0]["mapped_km2"]) == pytest.approx(0.09)
    assert float(annual[1]["mapped_km2"]) == pytest.approx(0.9)
    a2016 = sum(f.area_ha for f in facs if f.p_year <= 2016) / 100
    a2023 = sum(f.area_ha for f in facs if f.p_year <= 2023) / 100
    assert float(annual[0]["ref_cum_km2"]) == pytest.approx(a2016, rel=1e-5)
    assert m["annual_series"]["mean_ratio"] == pytest.approx((0.09 / a2016 + 0.9 / a2023) / 2, rel=1e-5)


def test_change_block(results):
    out, ref, osm = results
    ch = assemble.assemble(out, PARAMS, ref, osm)["change_2017_2024"]
    assert ch["confusion_px"] == [[50, 0, 20], [0, 300, 0], [0, 0, 100000]]
    assert ch["embedding_change_d"]["ref_new"] == {"mean": 0.4, "median": 0.38}


def test_sample_vs_imagery_hand_values(results):
    out, ref, osm = results
    s = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]
    img = s["sample_vs_imagery"]
    # p = 0.9, 0.25, 0.2, 0.1, 0 (s5 dropped under A0), s6 0.2.
    # TP = 900 + 125 = 1025, T = 1025 + 80 + 400 = 1505, area px = 1505 + 40.
    assert img["assumption"] == "A0: no PV in s5" and img["headline"] == "a0"
    assert img["precision"]["est"] == pytest.approx(1025 / 1500)
    assert img["recall"]["est"] == pytest.approx(1025 / 1505)
    # Plus A_leak = 2,000 USPVDB px in the leak region = 0.2 km2.
    assert img["area_km2_nonleak"] == pytest.approx(1545 * 100 / 1e6)
    assert img["area_leak_census_km2"] == pytest.approx(0.2)
    assert img["area_km2"]["est"] == pytest.approx(0.1545 + 0.2)
    assert img["area_ha"]["est"] == pytest.approx(15.45 + 20.0)
    lo, hi = img["recall"]["ci95_jeffreys"]
    assert lo < img["recall"]["est"] < hi
    assert img["far_zone_positives"] == 0 and img["far_zone_n"] == 10
    assert img["far_zone_upper_km2_95"] == pytest.approx((1 - 0.05 ** 0.1) * 1_000_000 * 1e-4)
    # Stehman secondary: same plug-in values, so the SEs belong to these estimates.
    assert img["precision"]["se_stehman"] > 0 and img["area_km2"]["se_stehman"] > 0
    assert img["n_unusable"] == 1
    assert img["intra_rater_agreement"] == pytest.approx(2 / 3) and img["intra_rater_n"] == 3
    em = img["error_matrix_area_prop"]
    assert sum(map(sum, em)) == pytest.approx(1.0)
    assert any("s5: 0 reference positives" in w for w in img["warnings"])
    ext = s["a0_external"]
    assert ext["share_in_s5"] == pytest.approx(0.6) and ext["share_in_s4"] == pytest.approx(0.25)
    assert ext["share_mapped"] == pytest.approx(0.15)
    assert ext["polygons_not_in_uspvdb"] == 3 and ext["area_km2"] == pytest.approx(0.1)
    assert "OpenStreetMap" in ext["credit"]
    strata = {r["id"]: r for r in s["strata"]}
    assert strata["s1"] == {"id": "s1", "definition": "map1 usp1", "N_px": 1000, "n": 11, "n_usable": 10, "imagery_pos": 9}
    # Strata pixels plus the leak-region census (map 1,740 px, USPVDB 2,000 px).
    assert s["mapped_area_km2"] == pytest.approx(0.15 + 0.174)
    assert s["uspvdb_area_km2"] == pytest.approx(0.14 + 0.2)
    assert "include the leak region" in s["area_note"]


def test_sample_vs_uspvdb_and_census_check(results):
    out, ref, osm = results
    usp = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]["sample_vs_uspvdb"]
    # USPVDB at the points: s1 all 1, s2 all 0, s3 all 1, s4 and s5 all 0, s6 dropped.
    assert usp["precision"]["est"] == pytest.approx(1000 / 1500)
    assert usp["recall"]["est"] == pytest.approx(1000 / 1400)
    # Strict census precision 0.75 lies outside the degenerate CI at 2/3.
    assert usp["census_strict_inside_ci"] == {"precision": False, "recall": False}


def test_sample_points_csv(results):
    out, ref, osm = results
    assemble.assemble(out, PARAMS, ref, osm)
    rows = list(csv.DictReader((out / "sample_points.csv").open()))
    assert list(rows[0]) == ["point_id", "chip_id", "lon", "lat", "stratum", "N_h", "map_label", "score",
                             "uspvdb_label", "interp_label", "interp_label_repeat", "naip_date"]
    assert len(rows) == 66
    assert rows[0]["chip_id"] == "C50000" and rows[0]["interp_label_repeat"] == "1"
    assert rows[-1]["stratum"] == "s6" and rows[-1]["uspvdb_label"] == ""


def test_runtime_block(results):
    out, ref, osm = results
    rt = assemble.assemble(out, PARAMS, ref, osm)["runtime"]
    assert rt["hero_map_wall_s"] == 3600
    assert rt["hero_map_eecu_s"] == 300 and rt["total_eecu_s"] == 350
    assert rt["hero_tasks"] == 2


def test_far_zone_positive_switches_headline(results):
    out, ref, osm = results
    sheet = out / "audit_chips" / "answer_sheet.csv"
    rows = list(csv.DictReader(sheet.open()))
    raw = {r["point_id"]: r for r in csv.DictReader((out / "sample_points_raw.csv").open())}
    key = {r["chip_id"]: r["point_id"] for r in csv.DictReader((out / "audit_key" / "chip_key.csv").open())}
    s5 = next(r for r in rows if raw[key[r["chip_id"]]]["stratum"] == "s5")
    s5["label"] = "1"
    _write_csv(sheet, rows)
    img = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]["sample_vs_imagery"]
    assert img["headline"] == "with_far" and img["assumption"] is None
    assert img["a0_version"]["recall"]["est"] == pytest.approx(1025 / 1505)
    assert any("A0 fails" in w for w in img["warnings"])


def test_unlabeled_chips_make_imagery_pending(results):
    out, ref, osm = results
    sheet = out / "audit_chips" / "answer_sheet.csv"
    rows = list(csv.DictReader(sheet.open()))
    rows[3]["label"] = ""
    _write_csv(sheet, rows)
    s = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]
    assert "1 chips unlabeled" in s["sample_vs_imagery"]["pending"]
    assert "precision" in s["sample_vs_uspvdb"]


def test_empty_directory_writes_pending_blocks(tmp_path):
    m = assemble.assemble(tmp_path / "empty", PARAMS)
    assert (tmp_path / "empty" / "metrics.json").exists()
    for key in ("hero", "temporal_transfer", "change_2017_2024", "annual_series", "county", "method_selection", "runtime"):
        assert "pending" in m[key], key
    assert m["run"]["domain_px"] is None
    assert not (tmp_path / "empty" / "county_rollup.csv").exists()


def test_missing_reference_keeps_other_blocks(results):
    out, _, osm = results
    m = assemble.assemble(out, PARAMS, None, osm)
    assert "pending" in m["hero"]["objects"]["facilities"]
    assert m["hero"]["objects"]["components"] == 4
    assert "pending" in m["annual_series"]
    assert "pending" in m["county"]["ref_all_check"] and m["county"]["n_counties"] == 3


def test_scrub_reduces_asset_paths():
    got = assemble.scrub({
        "a": "projects/p/assets/root/hero_census_x",
        "b": ["ok", "projects/q/x", "gs://private-bucket/prefix/nc_solar_2024.tif"],
        "c": 1,
    })
    assert got == {"a": "hero_census_x", "b": ["ok", "x", "nc_solar_2024.tif"], "c": 1}


def test_dev_threshold_and_secondaries_loaded(results):
    out, ref, osm = results
    cpath = out / "cache" / f"table_hero_census_{FP}.json"
    table = json.loads(cpath.read_text())
    table[0]["freq"]["primary_mmu_2024_dev"] = _freq(88, 30, 12, 9870)
    cpath.write_text(json.dumps(table))
    _write(out / "secondaries.json", {"cotton_2024": {"f1_median": 0.72}})
    m = assemble.assemble(out, PARAMS, ref, osm)
    assert m["hero"]["census"]["primary_mmu_dev"]["tp"] == 88
    assert m["secondaries"]["cotton_2024"]["f1_median"] == 0.72


def test_cli(results, capsys):
    out, ref, osm = results
    params = REPO / "configs" / "nc_solar_params.json"
    assert assemble.main(["--out", str(out), "--params", str(params), "--reference", str(ref), "--osm", str(osm)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["pending_blocks"] == []
    assert (out / "metrics.json").exists()


def test_leak_census_adds_constant_to_area_and_draws(results):
    """Total area = non-leak estimate + A_leak, and the Jeffreys CI shifts by A_leak."""
    out, ref, osm = results
    with_leak = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]
    path = out / "cache" / f"table_hero_census_{FP}.json"
    table = json.loads(path.read_text())
    del table[0]["freq"]["leak_code_2024"]
    path.write_text(json.dumps(table))
    without = assemble.assemble(out, PARAMS, ref, osm)["hero"]["sample"]
    a, b = with_leak["sample_vs_imagery"], without["sample_vs_imagery"]
    leak = a["area_leak_census_km2"]
    assert a["area_km2"]["est"] == pytest.approx(b["area_km2"]["est"] + leak)
    assert a["area_km2"]["est"] == pytest.approx(a["area_km2_nonleak"] + leak)
    for i in (0, 1):
        assert a["area_km2"]["ci95_jeffreys"][i] == pytest.approx(b["area_km2"]["ci95_jeffreys"][i] + leak)
    assert a["area_km2"]["se_stehman"] == pytest.approx(b["area_km2"]["se_stehman"])
    for key in ("precision", "recall", "f1"):
        assert a[key] == b[key]
    assert b["area_leak_census_km2"] is None
    assert any("leak region" in w for w in b["warnings"])
    assert "exclude the leak region" in without["area_note"]
    assert without["mapped_area_km2"] == pytest.approx(0.15)
