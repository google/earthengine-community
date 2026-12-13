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
"""Assembles results/metrics.json and the result CSVs from local inputs. Offline.

    python -m alphaearth_mapping.assemble --out results/ \\
        --params configs/nc_solar_params.json --reference data/uspvdb_nc.geojson

Inputs, all under --out (method.md Section 11): state.json, models/<run>.json,
cache/table_<name>_<fp>.json for the hero tables, selection.json, runtime.csv,
checks.json, sample_points_raw.csv, audit_key/chip_key.csv (+ _repeat),
audit_chips/answer_sheet.csv (+ repeat_), audit_chips/chips_index.csv. The
USPVDB GeoJSON (--reference) gives facility year, county, and area. The OSM
GeoJSON (--osm, optional) gives the polygon count for the external A0 check.

Every block whose inputs are missing is written as {"pending": "<reason>"},
so the command can run at any stage. Asset paths are reduced to basenames.

Outputs: metrics.json, county_rollup.csv, facilities_eval.csv,
unmatched_components.csv, annual_series.csv, sample_points.csv.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import pathlib
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np

from alphaearth_mapping import chips, collect, export, histograms, stehman

SCHEMA_VERSION = "1.0"
PIXEL_AREA_M2 = 100.0
GRID_FACTOR = 9  # sweep grid keeps 1 pixel in 9
STRATA = ("s1", "s2", "s3", "s4", "s5", "s6")
ACCURACY_STRATA = ("s1", "s2", "s3", "s4", "s5")
STRATUM_MAP_LABEL = {"s1": 1, "s2": 1, "s3": 0, "s4": 0, "s5": 0, "s6": None}
OSM_CREDIT = "(c) OpenStreetMap contributors, ODbL 1.0"
COUNTY_COLUMNS = (
    "geoid", "county_name", "mapped_ha_2017", "mapped_ha_2024", "change_ha",
    "ref_all_ha_2017", "ref_all_ha_2024", "mapped_eval_ha_2017", "ref_eval_ha_2017",
    "mapped_eval_ha_2024", "ref_eval_ha_2024",
)
REPO = pathlib.Path(__file__).resolve().parents[2]


class Pending(Exception):
    """An input is not there yet. The block becomes {"pending": message}."""


def pending(message: str) -> dict[str, str]:
    return {"pending": message}


def _guard(fn: Callable[[], Any]) -> Any:
    """Runs fn. Missing inputs and inconsistent data become a pending block."""
    try:
        return fn()
    except Pending as err:
        return pending(str(err))
    except (ValueError, KeyError) as err:
        return pending(f"{type(err).__name__}: {err}")


def _read_json(path: pathlib.Path) -> Any:
    if not path.exists():
        raise Pending(f"missing {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))


def _read_csv(path: pathlib.Path) -> list[dict[str, str]]:
    if not path.exists():
        raise Pending(f"missing {path.name}")
    return export.read_csv(path)


def scrub(value: Any) -> Any:
    """Reduces any string holding an EE asset or GCS URI to its basename."""
    if isinstance(value, str):
        if "projects/" in value or value.startswith("gs://"):
            return value.rsplit("/", 1)[-1]
        return value
    if isinstance(value, Mapping):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    out = float(value)
    return None if math.isnan(out) else out


def _int01(value: Any) -> int | None:
    v = _num(value)
    return None if v is None else int(v)


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    x, y = np.asarray(xs, float), np.asarray(ys, float)
    if len(x) < 2 or np.std(x) == 0 or np.std(y) == 0:
        return float("nan")
    return float(np.corrcoef(x, y)[0, 1])


def rmse(xs: Sequence[float], ys: Sequence[float]) -> float:
    x, y = np.asarray(xs, float), np.asarray(ys, float)
    return float(np.sqrt(np.mean((x - y) ** 2))) if len(x) else float("nan")


class Inputs:
    """Lazy access to the files under --out."""

    def __init__(self, out: pathlib.Path, params: Mapping[str, Any], reference: pathlib.Path | None,
                 osm: pathlib.Path | None):
        self.out = pathlib.Path(out)
        self.p = params
        self.reference_path = reference
        self.osm_path = osm
        self._facilities = None

    def state(self) -> dict[str, Any]:
        return _read_json(self.out / "state.json")

    def hero_state(self) -> dict[str, Any]:
        hero = self.state().get("hero")
        if not hero or not hero.get("fingerprint"):
            raise Pending("no hero run in state.json")
        return hero

    def table(self, name: str) -> list[dict[str, Any]]:
        fp = self.hero_state()["fingerprint"]
        return _read_json(self.out / "cache" / f"table_{name}_{fp}.json")

    def model(self) -> dict[str, Any]:
        hero = self.hero_state()
        mfile = _read_json(self.out / "models" / f"{hero['run']}.json")
        return mfile["models"][str(hero["seed"])]

    def facilities(self):
        if self._facilities is None:
            if not self.reference_path or not pathlib.Path(self.reference_path).exists():
                raise Pending("no USPVDB GeoJSON (--reference)")
            from alphaearth_mapping import reference as refmod  # pylint: disable=import-outside-toplevel

            self._facilities = refmod.load(self.reference_path)
        return self._facilities


# run ---------------------------------------------------------------------------


def _git_sha(repo: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                             timeout=10, check=True)
        return res.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _ee_version() -> str | None:
    try:
        return importlib.metadata.version("earthengine-api")
    except importlib.metadata.PackageNotFoundError:
        return None


def _domain_px(census_rows: Sequence[Mapping[str, Any]]) -> int:
    census = collect.census_row(census_rows)
    dom = (census.get("freq") or {}).get("domain")
    if not dom:
        raise Pending("hero census has no domain band")
    return int(sum(float(c) for k, c in dom.items() if float(k) == 1))


def run_block(inp: Inputs, repo: pathlib.Path = REPO) -> dict[str, Any]:
    ref = inp.p.get("reference", {})
    checks = _guard(lambda: _read_json(inp.out / "checks.json"))
    block: dict[str, Any] = {
        "timestamp_utc": export.utc_now(),
        "git_sha": _git_sha(repo),
        "earthengine_api_version": _ee_version(),
        "embedding_asset": "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL",
        "embedding_dataset_version": checks.get("embedding_dataset_version") if "pending" not in checks else None,
        "reference": {"name": ref.get("name"), "version": ref.get("version"), "file": ref.get("file"),
                      "doi": ref.get("doi")},
        "state_fips": inp.p.get("state", {}).get("statefp"),
        "crs": inp.p.get("crs", "EPSG:5070"),
        "scale_m": inp.p.get("scale_m", 10),
    }
    try:
        px = _domain_px(inp.table("hero_census"))
        block["domain_px"] = px
        block["domain_km2"] = px * PIXEL_AREA_M2 / 1e6
    except Pending as err:
        block["domain_px"] = block["domain_km2"] = None
        block["domain_pending"] = str(err)
    return block


# objects -----------------------------------------------------------------------


def size_class(area_ha: float, edges: Sequence[float] = (5, 20)) -> str:
    lo, hi = edges
    if area_ha < lo:
        return f"<{lo:g} ha"
    if area_ha <= hi:
        return f"{lo:g}-{hi:g} ha"
    return f">{hi:g} ha"


def facility_rows(inp: Inputs) -> list[dict[str, Any]]:
    """facilities_eval.csv rows. detected_2017 only for facilities built by 2016."""
    table = inp.table("hero_facilities")
    by_id = {f.case_id: f for f in inp.facilities()}
    objs = inp.p.get("objects", {})
    detect = objs.get("detected_frac", 0.5)
    any_hit = objs.get("detected_any_hit_frac", 0.2)
    edges = objs.get("size_classes_ha", [5, 20])
    rows = []
    for r in sorted(table, key=lambda r: int(r["case_id"])):
        cid = int(r["case_id"])
        fac = by_id.get(cid)
        if fac is None:
            raise Pending(f"facility {cid} is not in the reference file")
        f24, f17 = _num(r.get("frac_mapped_2024")), _num(r.get("frac_mapped_2017"))
        in_2017 = fac.p_year <= 2016
        rows.append({
            "case_id": cid,
            "p_county": fac.county,
            "p_year": fac.p_year,
            "area_ha": fac.area_ha,
            "size_class": size_class(fac.area_ha, edges),
            "frac_mapped_2024": f24,
            "detected_2024": None if f24 is None else int(f24 >= detect),
            "detected_any_hit_2024": None if f24 is None else int(f24 >= any_hit),
            "frac_mapped_2017": f17 if in_2017 else None,
            "detected_2017": None if (f17 is None or not in_2017) else int(f17 >= detect),
            "detected_any_hit_2017": None if (f17 is None or not in_2017) else int(f17 >= any_hit),
        })
    return rows


def detection_summary(rows: Sequence[Mapping[str, Any]], year: int, edges: Sequence[float] = (5, 20)) -> dict[str, Any]:
    key = f"detected_{year}"
    any_key = f"detected_any_hit_{year}"
    rows = [r for r in rows if r.get(key) is not None]
    det = sum(int(r[key]) for r in rows)
    det_any = sum(int(r[any_key]) for r in rows) if all(r.get(any_key) is not None for r in rows) else None
    classes = [size_class(edges[0] - 1, edges), size_class(edges[0], edges), size_class(edges[1] + 1, edges)]
    by_size = []
    for c in classes:
        members = [r for r in rows if r["size_class"] == c]
        entry: dict[str, Any] = {"size_class": c, "n": len(members), "detected": sum(int(r[key]) for r in members)}
        if det_any is not None:
            entry["detected_any_hit"] = sum(int(r[any_key]) for r in members)
        by_size.append(entry)
    out: dict[str, Any] = {
        "facilities_eval": len(rows),
        "detected": det,
        "detection_rate": det / len(rows) if rows else float("nan"),
        "by_size": by_size,
    }
    if det_any is not None:
        out["detected_any_hit"] = det_any
        out["detection_rate_any_hit"] = det_any / len(rows) if rows else float("nan")
    return out


def component_rows(inp: Inputs) -> list[dict[str, Any]]:
    """All components, id C0001... in descending area order."""
    table = inp.table("hero_components")
    rows = sorted(table, key=lambda r: (-(_num(r.get("area_ha")) or 0.0), r.get("lon") or 0.0))
    out = []
    for i, r in enumerate(rows):
        max_s = _num(r.get("max_score"))
        if max_s is None:
            max_s = _num(r.get("score_max"))
        mean_s = _num(r.get("mean_score"))
        if mean_s is None:
            mean_s = _num(r.get("score_mean"))
        near = _num(r.get("near_polygon"))
        if near is None:
            near = _num(r.get("near_max"))
        out.append({
            "component_id": f"C{i + 1:04d}",
            "area_ha": _num(r.get("area_ha")),
            "lon": _num(r.get("lon")),
            "lat": _num(r.get("lat")),
            "max_score": max_s,
            "mean_score": mean_s,
            "matched": int((near or 0.0) >= 1),
        })
    return out


def component_summary(
    rows: Sequence[Mapping[str, Any]],
    top_k: int = 20,
    precision_ks: Sequence[int] = (200, 500),
    reviewer_s: float = 15.0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    matched = sum(r["matched"] for r in rows)
    unmatched = [
        {k: r[k] for k in ("component_id", "area_ha", "lon", "lat", "max_score", "mean_score")}
        for r in rows if not r["matched"]
    ][:top_k]
    ranked = sorted(
        rows,
        key=lambda r: (
            -(r["mean_score"] if r.get("mean_score") is not None else (r.get("max_score") or 0.0)),
            -(r.get("area_ha") or 0.0),
        ),
    )
    summary: dict[str, Any] = {
        "components": len(rows),
        "components_matched": matched,
        "component_precision": matched / len(rows) if rows else float("nan"),
        "reviewer_hours_at_15s": len(rows) * reviewer_s / 3600.0,
        "reviewer_seconds_per_candidate_assumption": reviewer_s,
    }
    for k in precision_ks:
        top = ranked[:k]
        summary[f"precision_at_{k}"] = sum(r["matched"] for r in top) / len(top) if top else float("nan")
        summary[f"matched_in_top_{k}"] = sum(r["matched"] for r in top)
    return summary, unmatched


# county and annual ----------------------------------------------------------------


def county_rows(inp: Inputs) -> list[dict[str, Any]]:
    out = []
    for r in inp.table("hero_county"):
        row: dict[str, Any] = {"geoid": str(r.get("GEOID", "")).zfill(5), "county_name": r.get("NAME")}
        for y in (2017, 2024):
            for c in ("mapped_ha", "ref_all_ha", "mapped_eval_ha", "ref_eval_ha"):
                row[f"{c}_{y}"] = _num(r.get(f"{c}_{y}")) or 0.0
        row["change_ha"] = row["mapped_ha_2024"] - row["mapped_ha_2017"]
        out.append({k: row[k] for k in COUNTY_COLUMNS})
    return sorted(out, key=lambda r: r["geoid"])


def _union_area_ha(facilities, max_year: int) -> float:
    from shapely import ops as sops  # pylint: disable=import-outside-toplevel

    geoms = [f.geom for f in facilities if f.p_year <= max_year]
    return sops.unary_union(geoms).area / 1e4 if geoms else 0.0


def county_summary(rows: Sequence[Mapping[str, Any]], inp: Inputs | None = None) -> dict[str, Any]:
    """Pearson r and RMSE from the agreement-set columns only (method.md 10)."""
    out: dict[str, Any] = {"n_counties": len(rows)}
    for y in (2024, 2017):
        m = [r[f"mapped_eval_ha_{y}"] for r in rows]
        f = [r[f"ref_eval_ha_{y}"] for r in rows]
        out[f"pearson_r_{y}"] = pearson(m, f)
        out[f"rmse_ha_{y}"] = rmse(m, f)
    if inp is not None:
        try:
            facs = inp.facilities()
            for y in (2024, 2017):
                ee_ha = sum(r[f"ref_all_ha_{y}"] for r in rows)
                shp = _union_area_ha(facs, y)
                out[f"ref_all_check_{y}"] = {
                    "ee_ha": ee_ha,
                    "shapely_ha": shp,
                    "rel_diff": (ee_ha - shp) / shp if shp else float("nan"),
                }
        except Pending as err:
            out["ref_all_check"] = pending(str(err))
    return out


def annual_rows(inp: Inputs) -> list[dict[str, Any]]:
    table = inp.table("hero_annual")
    row = next((r for r in table if r.get("kind") == "annual"), None)
    if row is None:
        raise Pending("hero_annual has no annual row")
    counts = row.get("counts") or {}
    facs = inp.facilities()
    out = []
    for key in sorted(counts):
        year = int(key.lstrip("y"))
        n = _num(counts[key]) or 0.0
        out.append({
            "year": year,
            "mapped_km2": n * GRID_FACTOR * PIXEL_AREA_M2 / 1e6,
            "ref_cum_km2": _union_area_ha(facs, year - 1) / 100.0,
        })
    return out


def annual_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    m = [r["mapped_km2"] for r in rows]
    f = [r["ref_cum_km2"] for r in rows]
    ratios = [a / b for a, b in zip(m, f) if b > 0]
    return {"pearson_r": pearson(m, f), "mean_ratio": float(np.mean(ratios)) if ratios else float("nan"),
            "n_years": len(rows)}


# sample ------------------------------------------------------------------------


def _strata_census(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    sc = next((r for r in rows if r.get("kind") == "strata_census"), None)
    if sc is None:
        raise Pending("hero_sample has no strata_census row")
    return sc


def _per_stratum(freq: Mapping[str, Any] | None) -> dict[str, int]:
    out = {h: 0 for h in STRATA}
    for k, v in ((freq or {}).get("stratum") or {}).items():
        out[f"s{int(float(k))}"] = int(float(v))
    return out


def a0_external(sample_table: Sequence[Mapping[str, Any]], osm_path: pathlib.Path | None) -> dict[str, Any]:
    """Stratum mix of OSM solar area that USPVDB lacks (method.md 7.3a)."""
    sc = _strata_census(sample_table)
    if not sc.get("osm_freq"):
        raise Pending("no OSM stratum histogram in hero_sample")
    px = _per_stratum(sc["osm_freq"])
    total = sum(px.values())
    out: dict[str, Any] = {
        "source": "OpenStreetMap",
        "credit": OSM_CREDIT,
        "polygons_not_in_uspvdb": None,
        "area_km2": total * PIXEL_AREA_M2 / 1e6,
        "share_mapped": (px["s1"] + px["s2"]) / total if total else float("nan"),
        "share_in_s3": px["s3"] / total if total else float("nan"),
        "share_in_s4": px["s4"] / total if total else float("nan"),
        "share_in_s5": px["s5"] / total if total else float("nan"),
        "share_in_s6": px["s6"] / total if total else float("nan"),
        "px_by_stratum": px,
    }
    if osm_path and pathlib.Path(osm_path).exists():
        fc = json.loads(pathlib.Path(osm_path).read_text(encoding="utf-8"))
        out["polygons_not_in_uspvdb"] = len(fc.get("features", []))
        out["osm_base"] = fc.get("osm_base")
    return out


def _labels(inp: Inputs, key_name: str, sheet_name: str) -> dict[str, str] | None:
    """point_id -> label from a key and an answer sheet, or None if absent."""
    key_path = inp.out / "audit_key" / key_name
    sheet = inp.out / "audit_chips" / sheet_name
    if not key_path.exists() or not sheet.exists():
        return None
    key = chips.read_key(key_path)
    answers = chips.read_answer_sheet(sheet, allow_blank=True)
    return chips.join_labels(key, answers)


def sample_points(inp: Inputs) -> list[dict[str, Any]]:
    """sample_points.csv rows: raw points joined with chip ids and imagery labels."""
    raw = _read_csv(inp.out / "sample_points_raw.csv")
    key_path = inp.out / "audit_key" / "chip_key.csv"
    chip_of = {p: c for c, p in chips.read_key(key_path).items()} if key_path.exists() else {}
    labels = _labels(inp, "chip_key.csv", "answer_sheet.csv") or {}
    repeat = _labels(inp, "chip_key_repeat.csv", "repeat_answer_sheet.csv") or {}
    index_path = inp.out / "audit_chips" / "chips_index.csv"
    naip = {r["chip_id"]: r.get("naip_date") for r in export.read_csv(index_path)} if index_path.exists() else {}
    out = []
    for r in raw:
        pid = r["point_id"]
        chip = chip_of.get(pid)
        out.append({
            "point_id": pid,
            "chip_id": chip,
            "lon": _num(r.get("lon")),
            "lat": _num(r.get("lat")),
            "stratum": r["stratum"],
            "N_h": _int01(r.get("N_h")),
            "map_label": _int01(r.get("map_label")),
            "score": _num(r.get("score")),
            "uspvdb_label": _int01(r.get("uspvdb_label")),
            "interp_label": labels.get(pid) or None,
            "interp_label_repeat": repeat.get(pid) or None,
            "naip_date": naip.get(chip) if chip else None,
        })
    return out


def _est_se_ci(e: stehman.Estimate) -> dict[str, Any]:
    lo, hi = e.ci95
    return {"est": e.est, "se": e.se, "ci95": [lo, hi]}


def sample_vs_uspvdb(points: Sequence[Mapping[str, Any]], sizes: Mapping[str, int],
                     census_strict: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stehman estimates with USPVDB labels at the sample points (s6 dropped)."""
    pts = [p for p in points if p["stratum"] in ACCURACY_STRATA]
    res = stehman.stehman_estimate(
        [p["stratum"] for p in pts], [p["map_label"] for p in pts], [p["uspvdb_label"] for p in pts],
        {h: sizes[h] for h in ACCURACY_STRATA},
    )
    out: dict[str, Any] = {
        "precision": _est_se_ci(res.precision),
        "recall": _est_se_ci(res.recall),
        "n_used": res.n_used,
    }
    if census_strict and "precision" in census_strict:
        out["census_strict_inside_ci"] = {
            k: bool(out[k]["ci95"][0] <= census_strict[k] <= out[k]["ci95"][1]) for k in ("precision", "recall")
        }
    else:
        out["census_strict_inside_ci"] = pending("no strict census")
    return out


def _imagery_value(label: Any) -> int | None:
    return {"1": 1, "0": 0}.get(str(label)) if label is not None else None


def intra_rater(points: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    pairs = [(p["interp_label"], p["interp_label_repeat"]) for p in points
             if p.get("interp_label") and p.get("interp_label_repeat")]
    agree = sum(a == b for a, b in pairs)
    return {"agreement": agree / len(pairs) if pairs else float("nan"), "n": len(pairs)}


def leak_census(census_rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Mapped and USPVDB pixel counts inside the leak mask (band leak_code_2024).

    The strata are leak-masked, so the training facilities and negative discs
    sit outside s1 to s6. method.md 7.3 adds their USPVDB area back as a
    census term with zero sampling variance.
    """
    census = collect.census_row(census_rows)
    band = (census.get("freq") or {}).get("leak_code_2024")
    if band is None:
        raise Pending("hero census has no leak_code_2024 band")
    conf = histograms.decode_code_histogram(band)
    return {"ref_px": conf.tp + conf.fn, "mapped_px": conf.tp + conf.fp, "px": conf.n}


def _shift_area(entry: Mapping[str, Any], add: float) -> dict[str, Any]:
    """Adds a constant (census) area to an estimate and its Jeffreys interval."""
    out = dict(entry)
    out["est"] = entry["est"] + add
    out["ci95_jeffreys"] = [v + add for v in entry["ci95_jeffreys"]]
    return out


def sample_vs_imagery(points: Sequence[Mapping[str, Any]], sizes: Mapping[str, int],
                      ci: Mapping[str, Any], leak_km2: float = 0.0) -> dict[str, Any]:
    """Jeffreys headline with the far-zone rule, Stehman SE as secondary.

    leak_km2 (A_leak) is added to the area estimate and to every Jeffreys
    draw, which shifts the interval by the same constant. It has no sampling
    variance, so se_stehman is unchanged. Precision, recall, and F1 never use
    the leak region.
    """
    if any(p["chip_id"] and not p["interp_label"] for p in points) or not any(p["interp_label"] for p in points):
        n_missing = sum(1 for p in points if p["chip_id"] and not p["interp_label"])
        raise Pending(f"imagery labels incomplete ({n_missing} chips unlabeled)")
    y = {h: 0 for h in STRATA}
    n = {h: 0 for h in STRATA}
    for p in points:
        v = _imagery_value(p["interp_label"])
        if v is None:
            continue
        n[p["stratum"]] += 1
        y[p["stratum"]] += v
    jf = stehman.jeffreys_far_zone(sizes, n, y, STRATUM_MAP_LABEL, far_stratum="s5",
                                   draws=int(ci.get("draws", 10000)), seed=int(ci.get("seed", 0)),
                                   pixel_area_m2=PIXEL_AREA_M2)
    head = jf[jf["headline"]]
    labeled = [p for p in points if _imagery_value(p["interp_label"]) is not None]
    acc = [p for p in labeled if p["stratum"] in ACCURACY_STRATA]
    st_acc = stehman.stehman_estimate(
        [p["stratum"] for p in acc], [p["map_label"] for p in acc],
        [_imagery_value(p["interp_label"]) for p in acc], {h: sizes[h] for h in ACCURACY_STRATA},
    )
    st_area = stehman.stehman_estimate(
        [p["stratum"] for p in labeled], [p["map_label"] for p in labeled],
        [_imagery_value(p["interp_label"]) for p in labeled], dict(sizes), pixel_area_m2=PIXEL_AREA_M2,
    )

    def jeff(key: str) -> dict[str, Any]:
        return {k: head[key][k] for k in ("est", "ci95_jeffreys", "brackets_est")}

    rater = intra_rater(points)
    warnings = stehman.sparse_strata_warnings({h: n[h] for h in ACCURACY_STRATA}, y) + jf["warnings"]
    return {
        "assumption": jf["assumption"],
        "headline": jf["headline"],
        "far_zone_positives": jf["far_zone_positives"],
        "far_zone_n": jf["far_zone_n"],
        "far_zone_upper_km2_95": jf["far_zone_km2_upper95"],
        "far_zone_p_upper_95": jf["far_zone_p_upper95"],
        "precision": {**jeff("precision"), "se_stehman": st_acc.precision.se},
        "recall": {**jeff("recall"), "se_stehman": st_acc.recall.se},
        "f1": jeff("f1"),
        "overall_accuracy": {"est": st_acc.overall_accuracy.est, "se_stehman": st_acc.overall_accuracy.se},
        "area_km2": {**_shift_area(jeff("area_km2"), leak_km2), "se_stehman": st_area.area_km2.se},
        "area_ha": _shift_area(jeff("area_ha"), leak_km2 * 100.0),
        "area_km2_nonleak": head["area_km2"]["est"],
        "area_leak_census_km2": leak_km2,
        "a0_version": None if jf["headline"] == "a0" else {
            **{k: jf["a0"][k] for k in ("precision", "recall", "f1")},
            "area_km2": _shift_area(jf["a0"]["area_km2"], leak_km2),
        },
        "error_matrix_area_prop": [list(row) for row in st_acc.error_matrix],
        "intra_rater_agreement": rater["agreement"],
        "intra_rater_n": rater["n"],
        "n_unusable": sum(1 for p in points if p["interp_label"] == "u"),
        "n_no_chip": sum(1 for p in points if not p["chip_id"]),
        "jeffreys": {"draws": head["draws"], "seed": head["seed"], "strata": head["strata"]},
        "warnings": warnings,
    }


def sample_block(inp: Inputs, census_strict: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    table = inp.table("hero_sample")
    sizes = _per_stratum(_strata_census(table).get("freq"))
    points = sample_points(inp)
    defs = inp.p.get("sample", {}).get("strata", {})
    strata = []
    for h in STRATA:
        members = [p for p in points if p["stratum"] == h]
        usable = [p for p in members if _imagery_value(p["interp_label"]) is not None]
        strata.append({
            "id": h,
            "definition": (defs.get(h) or {}).get("def", ""),
            "N_px": sizes[h],
            "n": len(members),
            "n_usable": len(usable),
            "imagery_pos": sum(_imagery_value(p["interp_label"]) for p in usable),
        })
    km2 = PIXEL_AREA_M2 / 1e6
    leak = _guard(lambda: leak_census(inp.table("hero_census")))
    leak_ok = "pending" not in leak
    leak_ref_km2 = leak["ref_px"] * km2 if leak_ok else 0.0
    imagery = _guard(lambda: sample_vs_imagery(points, sizes, inp.p.get("sample", {}).get("ci", {}), leak_ref_km2))
    if not leak_ok and "pending" not in imagery:
        imagery["area_leak_census_km2"] = None
        imagery["warnings"].append(f"area excludes the leak region (training sites): {leak['pending']}")
    block: dict[str, Any] = {
        "strata": strata,
        "sample_vs_uspvdb": _guard(lambda: sample_vs_uspvdb(points, sizes, census_strict)),
        "sample_vs_imagery": imagery,
        "mapped_area_km2": (sizes["s1"] + sizes["s2"] + (leak["mapped_px"] if leak_ok else 0)) * km2,
        "uspvdb_area_km2": (sizes["s1"] + sizes["s3"] + (leak["ref_px"] if leak_ok else 0)) * km2,
        "area_note": (
            "mapped_area_km2 and uspvdb_area_km2 include the leak region (census)" if leak_ok
            else f"mapped_area_km2 and uspvdb_area_km2 exclude the leak region: {leak['pending']}"
        ),
    }
    ext = _guard(lambda: a0_external(table, inp.osm_path))
    block["a0_external"] = ext
    if isinstance(block["sample_vs_imagery"], dict) and "pending" not in block["sample_vs_imagery"]:
        block["sample_vs_imagery"]["a0_external"] = ext
    return block, points


# runtime and hero ----------------------------------------------------------------


def runtime_block(inp: Inputs) -> dict[str, Any]:
    rows = _read_csv(inp.out / "runtime.csv")
    tasks = inp.state().get("tasks", {})
    hero_ids = {v for k, v in tasks.items() if k.startswith("hero:")}
    hero = [r for r in rows if r.get("task") in hero_ids]
    starts = [r["start_utc"] for r in hero if r.get("start_utc")]
    ends = [r["end_utc"] for r in hero if r.get("end_utc")]
    span = None
    if starts and ends:
        import datetime  # pylint: disable=import-outside-toplevel

        fmt = "%Y-%m-%dT%H:%M:%SZ"
        span = (datetime.datetime.strptime(max(ends), fmt) - datetime.datetime.strptime(min(starts), fmt)).total_seconds()
    return {
        "hero_map_wall_s": span,
        "hero_map_task_wall_s_sum": sum(_num(r.get("wall_s")) or 0.0 for r in hero),
        "hero_map_eecu_s": sum(_num(r.get("eecu_s")) or 0.0 for r in hero),
        "hero_tasks": len(hero),
        "total_eecu_s": sum(_num(r.get("eecu_s")) or 0.0 for r in rows),
        "tasks": len(rows),
    }


def hero_meta(inp: Inputs) -> dict[str, Any]:
    hero = inp.hero_state()
    model = inp.model()
    key = collect.parse_run(hero["run"])
    rows = model.get("rows") or []
    roles = [r.get("role") for r in rows]
    return {
        "feature": inp.p.get("feature", "utility_scale_solar"),
        "year": key.year,
        "method": hero["method"],
        "n_pos": key.n_pos,
        "n_neg_random": roles.count("negative_random") if rows else None,
        "n_neg_hard": roles.count("negative_hard") if rows else None,
        "seed": hero["seed"],
        "threshold": hero.get("threshold", model.get("threshold")),
        "threshold_dev": model.get("threshold_dev"),
        "mmu_px": inp.p.get("preregistered", {}).get("mmu_px"),
        "centroid_vector": list(model.get("centroid") or []),
        "linear_weights": list(model.get("weights") or []) if model.get("weights") is not None else None,
        "linear_bias": model.get("bias"),
        "hn_variant": key.hn,
        "hn_candidates_reviewed": model.get("hn_candidates_reviewed"),
        "hn_dropped_as_solar": model.get("hn_dropped_as_solar"),
        "fingerprint": hero["fingerprint"],
    }


# assemble ----------------------------------------------------------------------


def assemble(out: pathlib.Path, params: Mapping[str, Any], reference: pathlib.Path | None = None,
             osm: pathlib.Path | None = None, repo: pathlib.Path = REPO) -> dict[str, Any]:
    """Builds metrics.json and the CSVs under `out`. Returns the metrics dict."""
    inp = Inputs(out, params, reference, osm)
    out = inp.out
    metrics: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "run": run_block(inp, repo)}
    edges = params.get("objects", {}).get("size_classes_ha", [5, 20])

    census = _guard(lambda: collect.hero_census_summary(
        inp.table("hero_census"), inp.hero_state()["threshold"], inp.hero_state()["method"]))
    hero = _guard(lambda: hero_meta(inp))
    if "pending" not in census and "pending" not in hero:
        hero["census"] = census["hero"]["census"]
    elif "pending" not in hero:
        hero["census"] = census

    fac = _guard(lambda: facility_rows(inp))
    comp = _guard(lambda: component_rows(inp))
    objects: dict[str, Any] = {}
    if isinstance(fac, list):
        export.write_csv(out / "facilities_eval.csv", fac)
        objects.update(detection_summary(fac, 2024, edges))
    else:
        objects["facilities"] = fac
    if isinstance(comp, list):
        summary, unmatched = component_summary(comp, params.get("objects", {}).get("unmatched_top_k", 20))
        objects.update(summary)
        export.write_csv(out / "unmatched_components.csv", unmatched)
    else:
        objects["components"] = comp

    sample = _guard(lambda: sample_block(inp, census["hero"]["census"]["strict_mmu"] if "pending" not in census else None))
    if isinstance(sample, tuple):
        sample, points = sample
        export.write_csv(out / "sample_points.csv", points)
    if "pending" not in hero:
        hero["objects"] = objects
        hero["sample"] = sample
    metrics["hero"] = hero

    if "pending" in census:
        metrics["temporal_transfer"] = census
        metrics["change_2017_2024"] = census
    else:
        tt = dict(census["temporal_transfer"])
        tt["objects"] = detection_summary(fac, 2017, edges) if isinstance(fac, list) else fac
        metrics["temporal_transfer"] = tt
        metrics["change_2017_2024"] = census["change_2017_2024"]

    annual = _guard(lambda: annual_rows(inp))
    if isinstance(annual, list):
        export.write_csv(out / "annual_series.csv", annual)
        metrics["annual_series"] = annual_summary(annual)
    else:
        metrics["annual_series"] = annual
    county = _guard(lambda: county_rows(inp))
    if isinstance(county, list):
        export.write_csv(out / "county_rollup.csv", county)
        metrics["county"] = county_summary(county, inp)
    else:
        metrics["county"] = county

    selection = _guard(lambda: _read_json(out / "selection.json"))
    metrics["method_selection"] = selection.get("method_selection", pending("no method_selection")) \
        if "pending" not in selection else selection
    sec_path = out / "secondaries.json"
    if sec_path.exists():
        metrics["secondaries"] = _read_json(sec_path)
    else:
        metrics["secondaries"] = {"impervious_2021": pending("not run"), "cotton_2024": pending("not run")}
    metrics["runtime"] = _guard(lambda: runtime_block(inp))
    metrics = scrub(metrics)
    export.write_json(out / "metrics.json", metrics)
    return metrics


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="results")
    parser.add_argument("--params", required=True)
    parser.add_argument("--reference", default=None, help="USPVDB GeoJSON for facility attributes")
    parser.add_argument("--osm", default=None, help="OSM solar polygons not in USPVDB (count only)")
    args = parser.parse_args(argv)
    params = json.loads(pathlib.Path(args.params).read_text(encoding="utf-8"))
    ref = pathlib.Path(args.reference) if args.reference else None
    osm = pathlib.Path(args.osm) if args.osm else None
    metrics = assemble(pathlib.Path(args.out), params, ref, osm)
    pend = sorted(k for k, v in metrics.items() if isinstance(v, dict) and "pending" in v)
    print(json.dumps({"metrics": str(pathlib.Path(args.out) / "metrics.json"), "pending_blocks": pend}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
