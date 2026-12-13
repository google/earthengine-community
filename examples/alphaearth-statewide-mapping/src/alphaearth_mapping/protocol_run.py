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
"""Orchestrates the statewide solar protocol (method.md) on Earth Engine.

    python -m alphaearth_mapping.protocol_run --params configs/nc_solar_params.json \
        --reference data/uspvdb_nc.geojson --project YOUR_PROJECT_ID --out results/ <command>

Commands, in order: check, prep, launch (repeat until all runs are started),
collect. Every command is idempotent. State lives in <out>/state.json, and
every Earth Engine output carries a fingerprint of the inputs that made it, so
a changed model never reuses a stale asset.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import statistics
import sys
from collections.abc import Sequence
from typing import Any

from alphaearth_mapping import examples as ex
from alphaearth_mapping import export
from alphaearth_mapping import plan
from alphaearth_mapping import reference as refmod

POOL_SIZE = 20_000
POOL_SEED = 12_345
CHUNK = 1_000
KNN_THRESHOLD = 0.66  # k = 3: score in {0, 1/3, 2/3, 1}, majority means >= 2/3
RF_THRESHOLD = 0.5
# Centroid histograms are of (score - threshold), so the threshold is a bin
# edge (0) and histogram counts at the threshold equal the census exactly.
# Bin width 0.0025 matches 800 bins on [-1, 1]. "offsets" in the census
# row records the shift per band so readers can add it back.
HIST = {"centroid": (-2.0, 2.0, 1600), "prob": (0.0, 1.01, 101)}
# Probability scores are multiples of 0.01 (RF with 100 trees) or 1/3 (k=3).
# Floating point puts some k/100 one bin low, so prob histograms add this
# nudge before binning. It crosses no true edge, and the offset stays 0.
PROB_NUDGE = 1e-6


def hist_input(score, method: str, threshold: float):
    """(image to histogram, offset to add back) for a score image."""
    if method == "centroid":
        return score.subtract(threshold), float(threshold)
    return score.add(PROB_NUDGE), 0.0


class State:
    """JSON-backed run state."""

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {"runs": {}, "tasks": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)


class Protocol:
    def __init__(self, params: dict[str, Any], reference_path: pathlib.Path, out: pathlib.Path, asset_root: str):
        from alphaearth_mapping import ee_protocol as ep  # pylint: disable=import-outside-toplevel

        self.ep = ep
        self.p = params
        self.out = out
        self.cache = out / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.root = asset_root.rstrip("/")
        self.state = State(out / "state.json")
        self.facilities = refmod.load(reference_path)
        self.fips = params["state"]["statefp"]
        self.region = ep.state(self.fips)
        self._ctx: dict[int, dict[str, Any]] = {}

    # Paths ----------------------------------------------------------------
    def asset(self, name: str) -> str:
        return f"{self.root}/{name}"

    @property
    def polys_asset(self) -> str:
        return self.asset("uspvdb_v4_0_nc")

    def s2_image(self):
        return self.ep.load_image(self.asset("nc_s2_median_2024"), self.ep.S2_BANDS)

    def polys_fc(self):
        """USPVDB polygons as an Earth Engine FeatureCollection.

        With Earth Engine assets, reads the uploaded table. With Cloud Storage,
        sends the polygons inline, simplified by 0.2 m (well under a pixel).
        """
        import ee  # pylint: disable=import-outside-toplevel

        if not self.root.startswith("gs://"):
            return ee.FeatureCollection(self.polys_asset)
        if getattr(self, "_polys_fc", None) is None:
            fc = refmod.feature_collection(self.facilities, simplify_deg=2e-6)
            self._polys_fc = ee.FeatureCollection(fc)
        return self._polys_fc

    # check ----------------------------------------------------------------
    def check(self) -> dict[str, Any]:
        """Live checks: unit norm at 10 m (and 30 m for contrast), dataset IDs."""
        ep = self.ep
        tol_raw = self.p["embedding"]["unit_norm_tol"]
        tol = float(tol_raw["max"]) if isinstance(tol_raw, dict) else float(tol_raw)
        out: dict[str, Any] = {"unit_norm": {}}
        for year in (2017, 2023, 2024):
            for scale in (10, 30):
                norms = ep.unit_norm_sample(year, self.region, 1000, seed=year, scale=scale)
                if not norms:
                    out["unit_norm"][f"{year}_{scale}m"] = {"n": 0, "pass": False}
                    continue
                dev = max(abs(n - 1) for n in norms)
                out["unit_norm"][f"{year}_{scale}m"] = {
                    "n": len(norms),
                    "max_abs_dev": dev,
                    "min": min(norms),
                    "mean": statistics.fmean(norms),
                    "pass": dev < tol,
                }
        import ee  # pylint: disable=import-outside-toplevel

        out["nlcd_2021_id"] = ee.Image(ep.nlcd_2021()).get("system:id").getInfo()
        out["s2_2024_count_nc"] = ee.ImageCollection(ep.S2).filterBounds(self.region).filterDate("2024-01-01", "2025-01-01").size().getInfo()
        naip = ee.ImageCollection("USDA/NAIP/DOQQ").filterBounds(self.region)
        out["naip_years_nc"] = sorted(set(naip.aggregate_array("system:time_start").map(lambda t: ee.Date(t).get("year")).distinct().getInfo()))
        emb = ee.ImageCollection(ep.EMBEDDING).filterBounds(self.region)
        out["embedding_dataset_version"] = emb.first().get("DATASET_VERSION").getInfo() if emb.size().getInfo() else None
        export.write_json(self.out / "checks.json", out)
        return out

    # prep -----------------------------------------------------------------
    def prep(self) -> dict[str, Any]:
        """Uploads the reference table, builds the negative pool, starts the S2 composite."""
        ep = self.ep
        import ee  # pylint: disable=import-outside-toplevel

        ep.ensure_folder(self.root)
        started = {}
        if not self.root.startswith("gs://") and not ep.asset_exists(self.polys_asset):
            fc = ee.FeatureCollection(refmod.feature_collection(self.facilities))
            started["uspvdb"] = ep.export_table(fc, self.polys_asset).id
        state_path = self.cache / "state_geom.geojson"
        if not state_path.exists():
            state_path.write_text(json.dumps(self.region.getInfo()))
        pool_path = self.cache / "negative_pool.json"
        if not pool_path.exists():
            from shapely import geometry as sgeom  # pylint: disable=import-outside-toplevel

            geom = refmod.to_albers(sgeom.shape(json.loads(state_path.read_text())))
            pool = plan.candidate_pool(geom, self.facilities, POOL_SIZE, POOL_SEED, self.p["examples"]["negative_min_dist_to_any_polygon_m"])
            nlcd = ep.nlcd_2021().select("landcover")
            strata = self.p["examples"]["negative_strata"]["classes"]
            rows = []
            for i in range(0, len(pool), CHUNK):
                rows += ep.sample_points(nlcd, pool[i : i + CHUNK], ["landcover"])
            for r in rows:
                r["stratum"] = plan.nlcd_stratum(r.get("landcover"), strata)
            pool_path.write_text(json.dumps(rows))
        s2_id = self.asset("nc_s2_median_2024")
        if not ep.asset_exists(s2_id) and "s2" not in self.state.data["tasks"]:
            task = ep.export_image(ep.s2_median(2024, self.region).clip(self.region), s2_id, self.region, "mean")
            started["s2"] = task.id
        for k, v in started.items():
            self.state.data["tasks"][k] = v
        self.state.save()
        pool = json.loads(pool_path.read_text())
        counts = {s: sum(1 for r in pool if r["stratum"] == s) for s in ex.NEGATIVE_STRATA}
        return {"started": started, "pool": len(pool), "pool_strata": counts}

    # vectors --------------------------------------------------------------
    def vectors(self, rows: list[dict[str, Any]], kind: str, year: int) -> list[dict[str, Any]]:
        """Adds feature values to rows, from a per-(kind, year) cache keyed by pid."""
        ep = self.ep

        path = self.cache / f"vectors_{kind}_{year}.json"
        cache = json.loads(path.read_text()) if path.exists() else {}
        bands = ep.BANDS if kind == "emb" else ep.S2_BANDS
        missing = [r for r in plan.unique_points(rows) if r["pid"] not in cache]
        if missing:
            image = ep.embeddings(year, self.region) if kind == "emb" else self.s2_image()
            for i in range(0, len(missing), CHUNK):
                for r in ep.sample_points(image, missing[i : i + CHUNK], bands):
                    vals = [r.get(b) for b in bands]
                    cache[r["pid"]] = None if any(v is None for v in vals) else vals
            path.write_text(json.dumps(cache))
        out = []
        for r in rows:
            vals = cache.get(r["pid"])
            if vals is None:
                continue  # no data at this point (edge of coverage)
            out.append({**r, **dict(zip(bands, vals))})
        return out

    # models ---------------------------------------------------------------
    def examples_round1(self, key: plan.RunKey, seed: int) -> list[dict[str, Any]]:
        county = "Duplin" if key.variant == "local_duplin" else None
        pos = refmod.sample_positives(self.facilities, key.year, key.n_pos, seed, self.p["examples"]["positive_inner_buffer_m"], county)
        for r in pos:
            r["pid"] = f"pos_{key.year}_{seed}_{key.n_pos}_{r['case_id']}_{key.variant}"
        pool = json.loads((self.cache / "negative_pool.json").read_text())
        neg = plan.pick_random_negatives(pool, key.n_pos, seed)
        return pos + neg

    def fit(self, key: plan.RunKey, rows: list[dict[str, Any]], seed: int) -> dict[str, Any]:
        """Model dict for one seed: rows with features, threshold, centroid."""
        kind = "s2" if key.method == "rf_s2" else "emb"
        year = 2024 if kind == "s2" else key.year
        feat_rows = self.vectors(rows, kind, year)
        bands = self.ep.S2_BANDS if kind == "s2" else self.ep.BANDS
        pos = [[r[b] for b in bands] for r in feat_rows if r["label"] == 1]
        neg = [[r[b] for b in bands] for r in feat_rows if r["label"] == 0]
        model: dict[str, Any] = {
            "seed": seed,
            "rows": feat_rows,
            "n_pos_used": len(pos),
            "n_neg_used": len(neg),
            "dropped_no_data": len(rows) - len(feat_rows),
        }
        if key.method == "centroid":
            loo = ex.loo_threshold(pos, neg)
            model.update(centroid=ex.centroid(pos), threshold=loo["threshold"], separable=loo["separable"], youden_j=loo["j"])
        elif key.method == "knn":
            model["threshold"] = KNN_THRESHOLD
        else:
            model["threshold"] = RF_THRESHOLD
        return model

    def _context(self, year: int) -> dict[str, Any]:
        if year not in self._ctx:
            ep = self.ep

            polys = self.polys_fc()
            dom = ep.domain(self.fips)
            self._ctx[year] = {
                "polys": polys,
                "dom": dom,
                "ref": ep.reference(polys, year, dom),
                "far": ep.far_from_polygons(polys, self.p["examples"]["hard_negatives"]["min_dist_to_any_polygon_m"]),
                "grid": ep.sweep_grid(),
            }
        return self._ctx[year]

    def run_collection(self, key: plan.RunKey, models: dict[int, dict[str, Any]], fingerprint: str):
        """FeatureCollection to export for one run: census plus FP candidates."""
        ep = self.ep
        import ee  # pylint: disable=import-outside-toplevel

        ctx = self._context(key.year)
        ref, edge = ctx["ref"]["ref"], ctx["ref"]["edge"]
        if key.method == "rf_s2":
            features, bands = self.s2_image(), ep.S2_BANDS
        else:
            features, bands = ep.embeddings(key.year, self.region), ep.BANDS
        code_bands, score_bands, specs, offsets = {}, {}, {}, {}
        candidates = []
        disc = self.p["examples"]["leakage_mask"]["negative_disc_m"]
        for seed, model in sorted(models.items()):
            score, pred = ep.score_image(key.method, features, model, bands)
            pos_ids = [r["case_id"] for r in model["rows"] if r["label"] == 1]
            negs = [r for r in model["rows"] if r["label"] == 0]
            leak = ep.leakage_mask(ctx["polys"], pos_ids, negs, disc)
            code = pred.multiply(2).add(ref).updateMask(leak.Not())
            if key.grid:
                code = code.updateMask(ctx["grid"])
            primary = code.updateMask(edge.Not())
            code_bands[f"p{seed}"] = primary
            code_bands[f"s{seed}"] = code
            spec = HIST["centroid"] if key.method == "centroid" else HIST["prob"]
            hscore, offset = hist_input(score, key.method, model["threshold"])
            for lbl, name in ((1, "pos"), (0, "neg")):
                band = f"{name}{seed}"
                score_bands[band] = hscore.updateMask(primary.mask()).updateMask(ref.eq(lbl))
                specs[band] = spec
                offsets[band] = offset
            if key.round == 1:
                n_cand = self.p["examples"]["hard_negatives"]["candidate_multiplier"] * key.n_pos
                candidates.append(ep.fp_candidates(pred, ref, ctx["far"], self.region, n_cand, seed, {"seed": seed}))
        feature = ep.census_feature(code_bands, self.region, specs, score_bands).set(
            {"run": key.name, "fingerprint": fingerprint, "offsets_json": json.dumps(offsets)}
        )
        fc = ee.FeatureCollection([feature])
        for c in candidates:
            fc = fc.merge(c)
        return fc

    def _models_path(self, key: plan.RunKey) -> pathlib.Path:
        return self.out / "models" / f"{key.name}.json"

    def build_models(self, key: plan.RunKey, seeds: Sequence[int]) -> dict[int, dict[str, Any]] | None:
        """Round 1 models, or round 2 once its round 1 candidates exist."""
        models = {}
        for seed in seeds:
            rows = self.examples_round1(key, seed)
            if key.round == 2:
                r1 = self.state.data["runs"].get(key.round1().name)
                if not r1 or r1.get("status") != "COMPLETED":
                    return None
                ordered = self.ordered_candidates(key, seed)
                review: dict[str, Any] = {}
                if key.hn == "ref":
                    hard = ordered[: key.n_pos]
                else:
                    labels = self.hn_labels(key, seed)
                    if labels is None:
                        return None
                    hard, review = select_interp(ordered, labels, key.n_pos)
                rows += hard
                model = self.fit(key, rows, seed)
                model.update(review)
                models[seed] = model
                continue
            models[seed] = self.fit(key, rows, seed)
        return models

    def ordered_candidates(self, key: plan.RunKey, seed: int) -> list[dict[str, Any]]:
        """Round-1 false-positive candidates for a seed, ordered by greedy spacing."""
        r1 = self.state.data["runs"][key.round1().name]
        cands = [c for c in self.candidates(r1["asset"]) if int(c["seed"]) == seed]
        ordered = plan.pick_hard_negatives(cands, len(cands), self.p["examples"]["hard_negatives"]["min_spacing_m"])
        for i, h in enumerate(ordered):
            h["order"] = i
            h["pid"] = f"hard_{key.round1().name}_{seed}_{i}"
        return ordered

    def hn_labels(self, key: plan.RunKey, seed: int) -> dict[int, str] | None:
        """Imagery labels for ordered candidates: {order: '1' | '0' | 'u'}, or None if missing."""
        path = self.out / "hn_labels.csv"
        if not path.exists():
            return None
        labels = {}
        for row in export.read_csv(path):
            if int(row["year"]) == key.year and int(row["n_pos"]) == key.n_pos and int(row["seed"]) == seed:
                labels[int(row["order"])] = row["interp_label"].strip()
        return labels or None

    def hn_chips(self, key: plan.RunKey, seeds: Sequence[int]) -> dict[str, Any]:
        """Blind chips of the ordered round-1 candidates for an hn_interp run.

        Writes hn_candidates.csv (order, lon, lat, chip_id per seed) and one
        montage batch per seed, in candidate order, with fresh chip ids.
        """
        from alphaearth_mapping import chips  # pylint: disable=import-outside-toplevel

        fetcher = chips.EEChipFetcher()
        rows, used, out = [], [], {}
        for seed in seeds:
            ordered = self.ordered_candidates(key, seed)
            # Label up to 3N candidates, enough for N not-solar unless more than 2N are solar.
            batch = [{"point_id": f"{key.year}_{key.n_pos}_{seed}_{c['order']}", "lon": c["lon"], "lat": c["lat"]} for c in ordered[: 3 * key.n_pos]]
            prefix = f"hn_y{key.year}_n{key.n_pos}_s{seed}"
            summary = chips.export_chips(
                batch, fetcher, 1000 + seed, self.out / "audit_chips", self.out / "audit_key" / f"{prefix}_key.csv",
                shuffle=False, prefix=prefix, exclude=used,
            )
            used += [r["chip_id"] for r in summary["chipped"]]
            for c, chipped in zip(ordered, summary["chipped"]):
                rows.append({"year": key.year, "n_pos": key.n_pos, "seed": seed, "order": c["order"], "lon": c["lon"], "lat": c["lat"], "chip_id": chipped["chip_id"]})
            out[seed] = {"n_chips": summary["n_chips"], "failed": summary["failed"]}
        export.write_csv(self.out / "hn_candidates.csv", rows)
        return out

    def hn_labels_from_answers(self) -> int:
        """Joins hn answer sheets to hn_candidates.csv and writes hn_labels.csv."""
        from alphaearth_mapping import chips  # pylint: disable=import-outside-toplevel

        cand = export.read_csv(self.out / "hn_candidates.csv")
        answers: dict[str, str] = {}
        for sheet in sorted((self.out / "audit_chips").glob("hn_*_answer_sheet.csv")):
            answers.update(chips.read_answer_sheet(sheet, allow_blank=True))
        rows = []
        for c in cand:
            label = answers.get(c["chip_id"], "")
            if label:
                rows.append({**c, "interp_label": label})
        export.write_csv(self.out / "hn_labels.csv", rows)
        return len(rows)

    def candidates(self, asset_id: str) -> list[dict[str, Any]]:
        path = self.cache / f"table_{asset_id.rsplit('/', 1)[-1]}.json"
        if not path.exists():
            path.write_text(json.dumps(self.ep.read_table(asset_id)))
        return [r for r in json.loads(path.read_text()) if r.get("kind") == "fp_candidate"]

    # launch ---------------------------------------------------------------
    def launch(self, keys: Sequence[plan.RunKey], seeds: Sequence[int], max_new: int) -> list[str]:
        ep = self.ep
        started = []
        for key in keys:
            if len(started) >= max_new:
                break
            models = self.build_models(key, seeds)
            if models is None:
                continue
            fp = run_fingerprint(key, models, self.p)
            run = self.state.data["runs"].get(key.name)
            if run and run.get("fingerprint") == fp and run.get("status") in ("READY", "RUNNING", "COMPLETED"):
                continue
            if run and run.get("fingerprint") != fp:
                print(f"{key.name}: inputs changed ({run.get('fingerprint')} -> {fp}), relaunching")
            asset_id = self.asset(f"census_{key.name}_{fp}")
            path = self._models_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"key": key.name, "fingerprint": fp, "models": models}))
            if not ep.asset_exists(asset_id):
                task = ep.export_table(self.run_collection(key, models, fp), asset_id)
                self.state.data["runs"][key.name] = {"asset": asset_id, "fingerprint": fp, "task": task.id, "status": "READY"}
            else:
                self.state.data["runs"][key.name] = {"asset": asset_id, "fingerprint": fp, "task": None, "status": "COMPLETED"}
            self.state.save()
            started.append(key.name)
        return started

    def refresh(self) -> dict[str, int]:
        """Updates task states and appends runtime rows."""
        import ee  # pylint: disable=import-outside-toplevel

        counts: dict[str, int] = {}
        runtime = []
        ids = {name: r["task"] for name, r in self.state.data["runs"].items() if r.get("task")}
        ids.update({f"task:{k}": v for k, v in self.state.data["tasks"].items()})
        statuses = {s["id"]: s for s in ee.data.getTaskList()} if ids else {}
        for name, tid in ids.items():
            st = statuses.get(tid) or ee.data.getTaskStatus(tid)[0]
            runtime.append(self.ep.task_record(st))
            if name in self.state.data["runs"]:
                self.state.data["runs"][name]["status"] = st.get("state")
                if st.get("state") == "FAILED":
                    self.state.data["runs"][name]["error"] = st.get("error_message")
            counts[st.get("state", "?")] = counts.get(st.get("state", "?"), 0) + 1
        self.state.save()
        export.write_csv(self.out / "runtime.csv", runtime)
        return counts


def run_fingerprint(key: plan.RunKey, models: dict[int, dict[str, Any]], params: dict[str, Any]) -> str:
    """Hash of everything that determines a census table.

    Covers the spec version, the full params file (disc, MMU, hist specs,
    strata), the run key, every seed's threshold and centroid, and the IDs
    and coordinates of every training point.
    """
    return plan.fingerprint(
        {
            "spec": plan.SPEC_VERSION,
            "params": plan.fingerprint(params),
            "hist": HIST,
            "key": key.name,
            "models": {
                s: {k: v for k, v in m.items() if k != "rows"}
                | {"points": [(r["pid"], round(r["lon"], 7), round(r["lat"], 7), r["label"]) for r in m["rows"]]}
                for s, m in models.items()
            },
        }
    )


def collect_all(proto: "Protocol") -> dict[str, Any]:
    """Parses every completed census table into sweep.csv and selections."""
    from alphaearth_mapping import collect  # pylint: disable=import-outside-toplevel

    rows: list[dict[str, Any]] = []
    for name, run in sorted(proto.state.data["runs"].items()):
        if run.get("status") != "COMPLETED":
            continue
        cache = proto.cache / f"table_{run['asset'].rsplit('/', 1)[-1]}.json"
        if not cache.exists():
            cache.write_text(json.dumps(proto.ep.read_table(run["asset"])))
        table = json.loads(cache.read_text())
        model_file = json.loads(proto._models_path(collect.parse_run(name)).read_text())  # pylint: disable=protected-access
        rows += collect.sweep_rows(table, model_file, run["asset"])
    export.write_csv(proto.out / "sweep.csv", [r for r in rows if int(r["year"]) != 2023])
    export.write_csv(proto.out / "method_selection_dev2023.csv", [r for r in rows if int(r["year"]) == 2023])
    export.write_csv(proto.out / "learning_curve.csv", collect.learning_curve(rows))
    out: dict[str, Any] = {"n_rows": len(rows)}
    for key, fn in (("method_selection", collect.method_selection), ("hero_seed", collect.hero_seed_choice), ("hn_gap", collect.hn_gap)):
        try:
            out[key] = fn(rows)
        except (ValueError, KeyError) as err:  # not enough runs yet
            out[key] = {"pending": str(err)}
    export.write_json(proto.out / "selection.json", out)
    return out


def select_interp(
    ordered: Sequence[dict[str, Any]], labels: dict[int, str], n: int
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keeps the first n ordered candidates labeled not-solar ('0').

    Candidates labeled '1' (solar) or 'u' (unusable) are skipped. Returns the
    kept rows and the review log (candidates reviewed, dropped as solar,
    unusable). Raises if the labels run out before n are kept.
    """
    kept: list[dict[str, Any]] = []
    reviewed = dropped = unusable = 0
    for row in ordered:
        if len(kept) >= n:
            break
        label = labels.get(int(row["order"]))
        if label is None:
            raise ValueError(f"candidate {row['order']} has no imagery label")
        reviewed += 1
        if label == "0":
            kept.append(dict(row))
        elif label == "1":
            dropped += 1
        else:
            unusable += 1
    if len(kept) < n:
        raise ValueError(f"only {len(kept)} not-solar candidates, need {n}")
    return kept, {"hn_candidates_reviewed": reviewed, "hn_dropped_as_solar": dropped, "hn_unusable": unusable}


def default_root(args: argparse.Namespace) -> str:
    """Output root: --asset-root, else gs://<bucket>/alphaearth_nc_solar, else the EE asset folder."""
    from alphaearth_mapping import ee_protocol as ep

    ep.set_gcs_project(args.project)
    if args.asset_root:
        return args.asset_root.rstrip("/")
    if args.bucket:
        bucket = args.bucket.strip().rstrip("/")
        if bucket.startswith("gs://"):
            return bucket
        if "/" in bucket:
            raise ValueError(f"--bucket expects a bare bucket name or gs:// URI, got {args.bucket!r}")
        return f"gs://{bucket}/alphaearth_nc_solar"
    return f"projects/{args.project}/assets/alphaearth_nc_solar"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "prep", "launch", "refresh", "collect", "hn-chips", "hn-labels", "plan"])
    parser.add_argument("--params", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--project", default=os.environ.get("EE_PROJECT"))
    parser.add_argument("--asset-root", default=None, help="default projects/<project>/assets/alphaearth_nc_solar")
    parser.add_argument("--out", default="results")
    parser.add_argument("--seeds", default=None, help="comma list, default from params")
    parser.add_argument("--only", default=None, help="comma list of run-name substrings to launch")
    parser.add_argument("--max-new", type=int, default=100)
    parser.add_argument("--hero-method", default=None, help="adds the hn_interp hero run once E1 picks the method")
    parser.add_argument("--gcloud-token", action="store_true", help="authenticate with gcloud auth print-access-token")
    parser.add_argument("--bucket", default=os.environ.get("EE_BUCKET"), help="write outputs to gs://BUCKET instead of EE assets")
    args = parser.parse_args(argv)
    params = json.loads(pathlib.Path(args.params).read_text())
    seeds = [int(s) for s in args.seeds.split(",")] if args.seeds else params["examples"]["seeds"]
    keys = plan.experiment_grid(params, hero=args.hero_method)
    if args.only:
        subs = args.only.split(",")
        keys = [k for k in keys if any(s in k.name for s in subs)]
    if args.command == "plan":
        print(json.dumps({"runs": [k.name for k in keys], "seeds": seeds}, indent=1))
        return 0
    from alphaearth_mapping import ee_protocol as ep  # pylint: disable=import-outside-toplevel

    ep.init(args.project, gcloud_token=args.gcloud_token)
    root = default_root(args)
    proto = Protocol(params, pathlib.Path(args.reference), pathlib.Path(args.out), root)
    if args.command == "check":
        result = proto.check()
    elif args.command == "prep":
        result = proto.prep()
    elif args.command == "launch":
        proto.refresh()
        result = {"started": proto.launch(keys, seeds, args.max_new)}
    elif args.command in ("hn-chips", "hn-labels"):
        if not args.hero_method:
            raise SystemExit("--hero-method is required")
        key = plan.RunKey(params["years"]["test"], args.hero_method, params["examples"]["n_pos_hero"], 2, hn="interp")
        result = proto.hn_chips(key, seeds) if args.command == "hn-chips" else {"labels": proto.hn_labels_from_answers()}
    elif args.command == "collect":
        proto.refresh()
        result = collect_all(proto)
    else:
        result = proto.refresh()
    print(json.dumps(result, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
