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
"""Hero map orchestration (method.md E4, E5, E6, E8, E9, 7.1).

    python -m alphaearth_mapping.hero_run --params ... --reference ... \
        --project YOUR_PROJECT_ID --out results/ --method centroid --seed 4 phase-a

Run phase-a, then phase-b when its tasks finish, then phase-c. Each phase
skips assets that already exist with the same fingerprint, and refuses to
reuse an asset whose fingerprint differs.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from collections.abc import Sequence
from typing import Any

from alphaearth_mapping import plan
from alphaearth_mapping import protocol_run as pr


class HeroRun(pr.Protocol):
    """Builds and exports the hero products for one (method, seed)."""

    def __init__(self, *args, method: str, seed: int, hn: str = "interp", osm_path: str | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.osm_path = osm_path
        self.method = method
        self.seed = seed
        self.key = plan.RunKey(self.p["years"]["test"], method, self.p["examples"]["n_pos_hero"], 2, hn=hn)
        mfile = json.loads(self._models_path(self.key).read_text())
        self.model = mfile["models"][str(seed)]
        self.fp = plan.fingerprint({"run": mfile["fingerprint"], "seed": seed, "mmu": self.p["preregistered"]["mmu_px"]})
        hero_state = self.state.data.setdefault("hero", {})
        if hero_state.get("fingerprint") not in (None, self.fp):
            raise RuntimeError(
                f"hero fingerprint changed ({hero_state['fingerprint']} -> {self.fp}). "
                "Delete the hero assets or use a new --asset-root."
            )
        hero_state.update(method=method, seed=seed, run=self.key.name, fingerprint=self.fp, threshold=self.model["threshold"])
        self.state.save()

    # helpers ---------------------------------------------------------------
    def _start(self, name: str, task) -> None:
        self.state.data["tasks"][f"hero:{name}"] = task.id
        self.state.save()

    def _check_or_skip(self, asset_id: str) -> bool:
        """True if the asset exists with our fingerprint. Raises on a mismatch."""
        import ee  # pylint: disable=import-outside-toplevel

        if not self.ep.asset_exists(asset_id):
            return False
        if asset_id.startswith("gs://"):
            return True  # fingerprint is embedded in the GCS prefix name
        props = ee.data.getAsset(asset_id).get("properties", {})
        if props.get("fingerprint") != self.fp:
            raise RuntimeError(f"{asset_id} has fingerprint {props.get('fingerprint')}, expected {self.fp}")
        return True

    def _image(self, name, image, pyramiding="mean"):
        aid = self.asset(f"{name}_{self.fp}")
        if not self._check_or_skip(aid):
            self._start(name, self.ep.export_image(image, aid, self.region, pyramiding, {"fingerprint": self.fp}))
        return aid

    def _table(self, name, fc):
        aid = self.asset(f"{name}_{self.fp}")
        if not self.ep.asset_exists(aid):
            self._start(name, self.ep.export_table(fc, aid))
        return aid

    @property
    def osm_asset(self) -> str:
        """Private copy of the OSM-only solar polygons (ODbL, never published)."""
        return self.asset("osm_solar_not_uspvdb")

    def img(self, name: str, bands: list[str]):
        """A hero raster written by an earlier phase (name carries the fingerprint)."""
        return self.ep.load_image(self.asset(f"{name}_{self.fp}"), bands)

    def osm_fc(self):
        """OSM-only solar polygons (ODbL): inline from --osm with Cloud Storage, else the private asset."""
        import ee  # pylint: disable=import-outside-toplevel

        if self.root.startswith("gs://"):
            return ee.FeatureCollection(json.loads(pathlib.Path(self.osm_path).read_text())) if self.osm_path else None
        return ee.FeatureCollection(self.osm_asset) if self.ep.asset_exists(self.osm_asset) else None

    def leak(self):
        ctx = self._context(self.key.year)
        pos_ids = [r["case_id"] for r in self.model["rows"] if r["label"] == 1]
        negs = [r for r in self.model["rows"] if r["label"] == 0]
        return self.ep.leakage_mask(ctx["polys"], pos_ids, negs, self.p["examples"]["leakage_mask"]["negative_disc_m"])

    # phases -----------------------------------------------------------------
    def phase_a(self) -> dict[str, str]:
        from alphaearth_mapping import hero  # pylint: disable=import-outside-toplevel

        ep = self.ep
        ep.ensure_folder(self.root)
        prereqs = [] if self.root.startswith("gs://") else [self.polys_asset]
        for prereq in prereqs:
            if not ep.asset_exists(prereq):
                raise RuntimeError(f"missing {prereq}. Run protocol_run prep first.")
        s2 = self.asset("nc_s2_median_2024")
        out = {}
        if self.osm_path and not self.root.startswith("gs://") and not ep.asset_exists(self.osm_asset):
            import ee  # pylint: disable=import-outside-toplevel

            fc = ee.FeatureCollection(json.loads(pathlib.Path(self.osm_path).read_text()))
            self._start("osm", ep.export_table(fc, self.osm_asset))
            out["osm"] = self.osm_asset
        for year in (2024, 2017):
            score = hero.score_for_year(self.method, self.model, year, self.region, s2)
            out[f"score_{year}"] = self._image(f"nc_solar_score_{year}", score.updateMask(self._context(year)["dom"]))
            ref = self._context(year)["ref"]["ref"].toByte().rename("ref")
            out[f"ref_{year}"] = self._image(f"nc_uspvdb_ref_{year}", ref, "mode")
        d = hero.embedding_change(self.region).updateMask(self._context(2024)["dom"])
        out["embedding_change"] = self._image("nc_embedding_change_2017_2024", d)
        years = self.p["years"]["annual_series"]
        if self.method != "rf_s2":
            feat = hero.annual_counts(self.method, self.model, years, self.region, self._context(2024)["dom"])
            import ee  # pylint: disable=import-outside-toplevel

            out["annual"] = self._table("hero_annual", ee.FeatureCollection([feat]))
        return out

    def phase_b(self) -> dict[str, str]:
        from alphaearth_mapping import hero  # pylint: disable=import-outside-toplevel

        t = self.model["threshold"]
        mmu = self.p["preregistered"]["mmu_px"]
        out = {}
        for year in (2024, 2017):
            solar = hero.solar_map(self.img(f"nc_solar_score_{year}", ["score"]), t, self._context(year)["dom"], mmu)
            out[f"solar_{year}"] = self._image(f"nc_solar_{year}", solar, "mode")
        return out

    def phase_c(self) -> dict[str, str]:
        import ee  # pylint: disable=import-outside-toplevel

        from alphaearth_mapping import hero  # pylint: disable=import-outside-toplevel

        ep, p = self.ep, self.p
        t = self.model["threshold"]
        solar = {y: self.img(f"nc_solar_{y}", ["solar"]) for y in (2024, 2017)}
        score = {y: self.img(f"nc_solar_score_{y}", ["score"]) for y in (2024, 2017)}
        out = {}
        out["change"] = self._image("nc_solar_change_2017_2024", hero.change_map(solar[2017], solar[2024]), "mode")
        ctx24, ctx17 = self._context(2024), self._context(2017)
        out["error"] = self._image("nc_solar_error_2024", hero.error_map(solar[2024], ctx24["ref"]["ref"]), "mode")

        leak = self.leak()
        bands, scores, specs, offsets = {}, {}, {}, {}
        for year, ctx in ((2024, ctx24), (2017, ctx17)):
            codes = hero.census_codes(solar[year], ctx["ref"]["ref"], ctx["ref"]["edge"], leak)
            bands[f"primary_mmu_{year}"] = codes["primary"]
            bands[f"strict_mmu_{year}"] = codes["strict"]
            raw = hero.raw_map(score[year], t, ctx["dom"])
            raw_codes = hero.census_codes(raw, ctx["ref"]["ref"], ctx["ref"]["edge"], leak)
            bands[f"primary_raw_{year}"] = raw_codes["primary"]
            spec = pr.HIST["centroid"] if self.method == "centroid" else pr.HIST["prob"]
            hscore, offset = pr.hist_input(score[year], self.method, t)
            for lbl, name in ((1, "pos"), (0, "neg")):
                band = f"{name}_raw_{year}"
                scores[band] = hscore.updateMask(raw_codes["primary"].mask()).updateMask(ctx["ref"]["ref"].eq(lbl))
                specs[band] = spec
                offsets[band] = offset
        # Optional secondary dev-carried operating point (e.g. prob >= 0.35) on the same 2024 score raster.
        t_dev = self.model.get("threshold_dev")
        if t_dev is not None:
            solar_dev = hero.solar_map(score[2024], float(t_dev), ctx24["dom"], p["preregistered"]["mmu_px"])
            dev_codes = hero.census_codes(solar_dev, ctx24["ref"]["ref"], ctx24["ref"]["edge"], leak)
            bands["primary_mmu_2024_dev"] = dev_codes["primary"]
            bands["strict_mmu_2024_dev"] = dev_codes["strict"]
        bands["domain"] = ctx24["dom"]  # frequency of value 1 = domain_px
        # Census of the leak region (training arrays and negative discs), so area
        # totals can add back what the leak-masked strata leave out.
        bands["leak_code_2024"] = solar[2024].unmask(0).multiply(2).add(ctx24["ref"]["ref"]).updateMask(leak)
        ref_change = hero.change_reference(ctx24["polys"], ctx24["dom"], p)
        map_change = hero.change_map(solar[2017], solar[2024])
        bands["change"] = map_change.multiply(10).add(ref_change).updateMask(leak.Not())
        census = ep.census_feature(bands, self.region, specs, scores).set(
            {"run": "hero", "fingerprint": self.fp, "offsets_json": json.dumps(offsets)}
        )
        d = self.img("nc_embedding_change_2017_2024", ["d"])
        emb_stats = hero.embedding_change_stats(d, ref_change, self.region)
        out["census"] = self._table("hero_census", ee.FeatureCollection([census, emb_stats]))

        # method.md Section 10: display totals over the domain, and one common
        # agreement mask (domain minus the year's excluded zone minus leakage).
        county_images = {}
        for year, ctx in ((2017, ctx17), (2024, ctx24)):
            dom = ctx["dom"]
            ref_all = ep.paint(ctx["polys"].filter(ee.Filter.lte("p_year", year))).reproject(ep.proj()).updateMask(dom)
            agree = dom.updateMask(ctx["ref"]["excluded"].Not()).updateMask(leak.Not())
            county_images[f"mapped_ha_{year}"] = solar[year]
            county_images[f"ref_all_ha_{year}"] = ref_all
            county_images[f"mapped_eval_ha_{year}"] = solar[year].unmask(0).updateMask(agree)
            county_images[f"ref_eval_ha_{year}"] = ctx["ref"]["ref"].unmask(0).updateMask(agree)
        out["county"] = self._table("hero_county", hero.county_table(county_images, self.fips))
        train_ids = {r["case_id"] for r in self.model["rows"] if r["label"] == 1}
        eval_ids = [f.case_id for f in self.facilities if f.p_year <= 2023 and f.case_id not in train_ids]
        out["facilities"] = self._table(
            "hero_facilities",
            hero.facility_table(ctx24["polys"], eval_ids, {"frac_mapped_2024": solar[2024], "frac_mapped_2017": solar[2017]}),
        )
        out["components"] = self._table(
            "hero_components",
            hero.components(solar[2024], score[2024], ctx24["polys"], self.region, p["objects"]["component_match_buffer_m"]),
        )
        nm = p["sample"]["near_miss"]
        near_miss = t - nm["centroid_delta"] if self.method == "centroid" else nm["prob_min"]
        strata = hero.strata_image(
            solar[2024], score[2024], ctx24["ref"]["ref"], ctx24["ref"]["excluded"], ctx24["polys"], ctx24["dom"],
            near_miss, p["sample"]["near_buffer_m"],
        ).updateMask(leak.Not())  # one population for N_h and the sample, without training pixels
        strata_census = ee.Feature(
            None,
            {
                "kind": "strata_census",
                "freq_json": ee.String.encodeJSON(strata.reduceRegion(ee.Reducer.frequencyHistogram(), self.region, **ep.region_kwargs())),
            },
        )
        osm_fc = self.osm_fc()
        if osm_fc is not None:
            # External far-zone check: stratum mix of the area of OSM solar parts that USPVDB lacks.
            osm = ep.paint(osm_fc).reproject(ep.proj())
            osm_freq = strata.updateMask(osm).reduceRegion(ee.Reducer.frequencyHistogram(), self.region, **ep.region_kwargs())
            strata_census = strata_census.set("osm_freq_json", ee.String.encodeJSON(osm_freq))
        extra = solar[2024].unmask(0).rename("map_label").addBands(score[2024]).addBands(ctx24["ref"]["ref"].rename("uspvdb_label"))
        counts = {k: int(v["n"]) for k, v in p["sample"]["strata"].items()}
        sample = hero.stratified_sample(strata, extra, self.region, counts, p["sample"]["seed"])
        out["sample"] = self._table("hero_sample", ee.FeatureCollection([strata_census]).merge(sample.map(lambda f: f.set("kind", "sample"))))
        return out


    # sample -----------------------------------------------------------------
    def table(self, name: str) -> list[dict[str, Any]]:
        """Rows of a finished hero table (cached locally)."""
        aid = self.asset(f"{name}_{self.fp}")
        cache = self.cache / f"table_{aid.rsplit('/', 1)[-1]}.json"
        if not cache.exists():
            cache.write_text(json.dumps(self.ep.read_table(aid)))
        return json.loads(cache.read_text())

    def sample_export(self, seed: int = 7) -> dict[str, Any]:
        """Writes sample_points.csv and blind chips for every sample point.

        The chip key goes to <out>/audit_key/, outside <out>/audit_chips/.
        """
        from alphaearth_mapping import chips  # pylint: disable=import-outside-toplevel
        from alphaearth_mapping import export  # pylint: disable=import-outside-toplevel

        rows = self.table("hero_sample")
        strata_census = next(r for r in rows if r.get("kind") == "strata_census")
        n_h = {f"s{int(float(k))}": int(v) for k, v in strata_census["freq"]["stratum"].items()}
        points = []
        for i, r in enumerate(sorted((r for r in rows if r.get("kind") == "sample"), key=lambda r: (r["stratum"], r["lon"], r["lat"]))):
            h = f"s{int(r['stratum'])}"
            points.append(
                {
                    "point_id": f"P{i:04d}",
                    "lon": r["lon"],
                    "lat": r["lat"],
                    "stratum": h,
                    "N_h": n_h.get(h),
                    "map_label": r.get("map_label"),
                    "score": r.get("score"),
                    "uspvdb_label": r.get("uspvdb_label"),
                }
            )
        export.write_csv(self.out / "sample_points_raw.csv", points)
        fetcher = chips.EEChipFetcher()
        blind = [{"point_id": p["point_id"], "lon": p["lon"], "lat": p["lat"]} for p in points]
        summary = chips.export_chips(blind, fetcher, seed, self.out / "audit_chips", self.out / "audit_key" / "chip_key.csv")
        used = [r["chip_id"] for r in summary["chipped"]]
        rep = chips.export_repeat(summary["chipped"], fetcher, seed + 1, self.out / "audit_chips", self.out / "audit_key" / "chip_key_repeat.csv", exclude=used)
        return {"n_points": len(points), "N_h": n_h, "n_chips": summary["n_chips"], "failed": summary["failed"], "repeat_chips": rep["n_chips"]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phase", choices=["phase-a", "phase-b", "phase-c", "sample"])
    parser.add_argument("--params", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--project", default=os.environ.get("EE_PROJECT"))
    parser.add_argument("--asset-root", default=None)
    parser.add_argument("--out", default="results")
    parser.add_argument("--method", required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--hn", default="interp", choices=["interp", "ref"])
    parser.add_argument("--gcloud-token", action="store_true")
    parser.add_argument("--bucket", default=os.environ.get("EE_BUCKET"))
    parser.add_argument("--osm", default=None, help="OSM-only solar GeoJSON from fetch_osm (uploaded privately)")
    args = parser.parse_args(argv)
    from alphaearth_mapping import ee_protocol as ep  # pylint: disable=import-outside-toplevel

    ep.init(args.project, gcloud_token=args.gcloud_token)
    params = json.loads(pathlib.Path(args.params).read_text())
    root = pr.default_root(args)
    run = HeroRun(params, pathlib.Path(args.reference), pathlib.Path(args.out), root, method=args.method, seed=args.seed, hn=args.hn, osm_path=args.osm)
    result = {"phase-a": run.phase_a, "phase-b": run.phase_b, "phase-c": run.phase_c, "sample": run.sample_export}[args.phase]()
    print(json.dumps({k: v.rsplit("/", 1)[-1] if isinstance(v, str) else v for k, v in result.items()}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
