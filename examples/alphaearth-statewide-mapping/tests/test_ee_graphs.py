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
"""Offline graph tests for the Earth Engine wrappers with a recording fake ee.

These build the protocol and hero graphs end to end without a server. They
catch key errors, argument shapes, and naming mistakes that only show up on
the first live call.
"""

import json
import pathlib
import types

import pytest

import fake_ee
from alphaearth_mapping import plan

REPO = pathlib.Path(__file__).resolve().parents[1]
PARAMS = json.loads((REPO / "configs" / "nc_solar_params.json").read_text(encoding="utf-8"))
ROOT = "projects/test-project/assets/alphaearth_nc_solar"
BANDS = [f"A{i:02d}" for i in range(64)]


def _square(lon, lat, d=0.002):
    return {
        "type": "Polygon",
        "coordinates": [[[lon, lat], [lon + d, lat], [lon + d, lat + d], [lon, lat + d], [lon, lat]]],
    }


@pytest.fixture
def reference(tmp_path):
    """Tiny USPVDB GeoJSON in North Carolina: persistent, new, and excluded builds."""
    feats = [
        {"type": "Feature", "geometry": _square(-78.6, 35.5), "properties": {"case_id": 101, "p_year": 2015, "p_county": "Wake"}},
        {"type": "Feature", "geometry": _square(-77.9, 35.0), "properties": {"case_id": 102, "p_year": 2020, "p_county": "Duplin"}},
        {"type": "Feature", "geometry": _square(-79.1, 35.9), "properties": {"case_id": 103, "p_year": 2024, "p_county": "Orange"}},
    ]
    path = tmp_path / "uspvdb_tiny.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return path


def _rows():
    rows = []
    for i in range(3):
        rows.append({"pid": f"p{i}", "lon": -78.0 + i / 100, "lat": 35.0, "label": 1, "case_id": 101 + i,
                     **{b: 0.125 for b in BANDS}})
        rows.append({"pid": f"n{i}", "lon": -79.0 + i / 100, "lat": 35.5, "label": 0,
                     **{b: -0.125 for b in BANDS}})
    return rows


def _model(method, seed):
    model = {"seed": seed, "rows": _rows(), "n_pos_used": 3, "n_neg_used": 3, "dropped_no_data": 0}
    if method == "centroid":
        model.update(centroid=[0.125] * 64, threshold=0.8 + seed / 100)
    else:
        model["threshold"] = 0.5
    return model


class _Exports:
    """Records export_image and export_table calls, returns fake tasks."""

    def __init__(self):
        self.images = []
        self.tables = []

    def image(self, image, asset_id, region, pyramiding="mean", props=None):
        self.images.append({"asset_id": asset_id, "pyramiding": pyramiding, "props": props})
        return types.SimpleNamespace(id=f"task-img-{len(self.images)}")

    def table(self, fc, asset_id):
        self.tables.append({"asset_id": asset_id})
        return types.SimpleNamespace(id=f"task-tab-{len(self.tables)}")


class _Recorder:
    """Wraps a module function: records its arguments, then calls it."""

    def __init__(self, fn, returns=None):
        self.fn = fn
        self.calls = []
        self.returns = returns

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        out = self.fn(*args, **kwargs)
        return out if self.returns is None else self.returns


@pytest.fixture
def ee_env(monkeypatch):
    """Fake ee, fresh EE modules, recorded exports and census features."""
    from unittest import mock

    fake = fake_ee.make_fake_ee({f"{ROOT}/uspvdb_v4_0_nc": {}})
    with fake_ee.installed(fake) as mods:
        ep = mods["ee_protocol"]
        exports = _Exports()
        monkeypatch.setattr(ep, "export_image", exports.image)
        monkeypatch.setattr(ep, "export_table", exports.table)
        census_out = mock.MagicMock(name="census_feature_result")
        census = _Recorder(ep.census_feature, returns=census_out)
        monkeypatch.setattr(ep, "census_feature", census)
        fp_cand = _Recorder(ep.fp_candidates)
        monkeypatch.setattr(ep, "fp_candidates", fp_cand)
        yield types.SimpleNamespace(
            fake=fake, mods=mods, ep=ep, exports=exports, census=census,
            census_out=census_out, fp_candidates=fp_cand,
        )


# Protocol.run_collection -------------------------------------------------------


@pytest.mark.parametrize("method", ["centroid", "rf"])
@pytest.mark.parametrize("rnd", [1, 2])
def test_run_collection_graph(ee_env, reference, tmp_path, method, rnd):
    pr = ee_env.mods["protocol_run"]
    proto = pr.Protocol(PARAMS, reference, tmp_path / "out", ROOT)
    key = plan.RunKey(2024, method, 20, rnd, hn="none" if rnd == 1 else "ref")
    models = {0: _model(method, 0), 1: _model(method, 1)}
    proto.run_collection(key, models, "fp0123abcd")

    assert len(ee_env.census.calls) == 1
    (bands, region, specs, scores), _ = ee_env.census.calls[0]
    assert sorted(bands) == ["p0", "p1", "s0", "s1"]
    assert sorted(scores) == ["neg0", "neg1", "pos0", "pos1"]
    spec = pr.HIST["centroid"] if method == "centroid" else pr.HIST["prob"]
    assert specs == {b: spec for b in ("pos0", "neg0", "pos1", "neg1")}
    assert spec == ((-2.0, 2.0, 1600) if method == "centroid" else (0.0, 1.01, 101))

    (props,), _ = ee_env.census_out.set.call_args
    assert props["run"] == key.name and props["fingerprint"] == "fp0123abcd"
    offsets = json.loads(props["offsets_json"])
    for seed in (0, 1):
        want = models[seed]["threshold"] if method == "centroid" else 0.0
        assert offsets[f"pos{seed}"] == want and offsets[f"neg{seed}"] == want

    if rnd == 1:
        n_cand = PARAMS["examples"]["hard_negatives"]["candidate_multiplier"] * 20
        got = [(a[4], a[5], a[6]) for a, _ in ee_env.fp_candidates.calls]
        assert got == [(n_cand, 0, {"seed": 0}), (n_cand, 1, {"seed": 1})]
    else:
        assert ee_env.fp_candidates.calls == []

    # The real census_feature ran against the fake: one fixedHistogram per score band.
    hist_calls = fake_ee.calls_named(ee_env.fake, "Reducer.fixedHistogram")
    assert sorted(c[1] for c in hist_calls) == [spec] * 4


def test_run_collection_scores_threshold_shift(ee_env, reference, tmp_path):
    """Centroid score bands subtract the threshold before histogramming."""
    pr = ee_env.mods["protocol_run"]
    proto = pr.Protocol(PARAMS, reference, tmp_path / "out", ROOT)
    key = plan.RunKey(2024, "centroid", 20, 1)
    proto.run_collection(key, {3: _model("centroid", 3)}, "fp")
    subtract = fake_ee.calls_named(ee_env.fake, "subtract")
    assert any(len(c[1]) == 1 and isinstance(c[1][0], float) and c[1][0] == pytest.approx(0.83) for c in subtract)


# HeroRun phases -----------------------------------------------------------------


def _hero(ee_env, reference, tmp_path, method, seed=4):
    hr = ee_env.mods["hero_run"]
    out = tmp_path / "out"
    key = plan.RunKey(2024, method, PARAMS["examples"]["n_pos_hero"], 2, hn="interp")
    path = out / "models" / f"{key.name}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"key": key.name, "fingerprint": "runfp00001", "models": {str(seed): _model(method, seed)}}))
    return hr.HeroRun(PARAMS, reference, out, ROOT, method=method, seed=seed)


def _names(records, fp):
    return sorted(r["asset_id"].replace(f"{ROOT}/", "").replace(f"_{fp}", "_<fp>") for r in records)


@pytest.mark.parametrize("method", ["centroid", "rf"])
def test_hero_phase_a_b_exports(ee_env, reference, tmp_path, method):
    run = _hero(ee_env, reference, tmp_path, method)
    run.phase_a()
    run.phase_b()
    images = _names(ee_env.exports.images, run.fp)
    assert images == sorted([
        "nc_solar_score_2024_<fp>", "nc_uspvdb_ref_2024_<fp>", "nc_solar_score_2017_<fp>", "nc_uspvdb_ref_2017_<fp>",
        "nc_embedding_change_2017_2024_<fp>", "nc_solar_2024_<fp>", "nc_solar_2017_<fp>",
    ])
    assert all(r["props"] == {"fingerprint": run.fp} for r in ee_env.exports.images)
    modes = {r["asset_id"].rsplit("/", 1)[-1].replace(f"_{run.fp}", ""): r["pyramiding"] for r in ee_env.exports.images}
    assert modes["nc_solar_2024"] == "mode" and modes["nc_uspvdb_ref_2024"] == "mode"
    assert modes["nc_solar_score_2024"] == "mean"
    assert _names(ee_env.exports.tables, run.fp) == ["hero_annual_<fp>"]
    state = json.loads((tmp_path / "out" / "state.json").read_text())
    assert state["hero"]["fingerprint"] == run.fp
    assert len([k for k in state["tasks"] if k.startswith("hero:")]) == 8


def test_hero_phase_a_requires_reference_asset(ee_env, reference, tmp_path):
    run = _hero(ee_env, reference, tmp_path, "centroid")
    ee_env.fake.data.getAsset.side_effect = fake_ee.EEException("none")
    with pytest.raises(RuntimeError, match="uspvdb_v4_0_nc"):
        run.phase_a()


@pytest.mark.parametrize("method", ["centroid", "rf"])
def test_hero_phase_c_graph(ee_env, reference, tmp_path, monkeypatch, method):
    hero = ee_env.mods["hero"]
    county = _Recorder(hero.county_table)
    strata = _Recorder(hero.strata_image)
    sample = _Recorder(hero.stratified_sample)
    monkeypatch.setattr(hero, "county_table", county)
    monkeypatch.setattr(hero, "strata_image", strata)
    monkeypatch.setattr(hero, "stratified_sample", sample)
    run = _hero(ee_env, reference, tmp_path, method)
    t = run.model["threshold"]
    run.phase_c()

    assert _names(ee_env.exports.images, run.fp) == ["nc_solar_change_2017_2024_<fp>", "nc_solar_error_2024_<fp>"]
    assert _names(ee_env.exports.tables, run.fp) == sorted([
        "hero_census_<fp>", "hero_county_<fp>", "hero_facilities_<fp>", "hero_components_<fp>", "hero_sample_<fp>",
    ])

    # Stratified sample: classes 1 to 6 with integer counts from the params.
    (_, _, _, counts, seed), _ = sample.calls[0]
    assert counts == {"s1": 100, "s2": 200, "s3": 150, "s4": 300, "s5": 150, "s6": 50}
    assert seed == PARAMS["sample"]["seed"]
    ss = [c for c in fake_ee.calls_named(ee_env.fake, "stratifiedSample") if c[2].get("classBand") == "stratum"]
    assert len(ss) == 1
    kw = ss[0][2]
    assert kw["classValues"] == [1, 2, 3, 4, 5, 6]
    assert kw["classPoints"] == [100, 200, 150, 300, 150, 50]
    assert all(type(v) is int for v in kw["classPoints"])
    assert kw["numPoints"] == 0 and kw["geometries"] is True and kw["seed"] == 20241

    # Near-miss rule and near buffer from params.
    args, _ = strata.calls[0]
    near_miss, near_m = args[6], args[7]
    want = t - PARAMS["sample"]["near_miss"]["centroid_delta"] if method == "centroid" else PARAMS["sample"]["near_miss"]["prob_min"]
    assert near_miss == pytest.approx(want)
    assert near_m == PARAMS["sample"]["near_buffer_m"]

    # Components: combined max+mean reducer split over the 2 bands after the first.
    fe = fake_ee.calls_named(ee_env.fake, "Reducer.max().combine().forEach")
    assert [c[1] for c in fe] == [(["score", "near"],)]
    rtv = fake_ee.calls_named(ee_env.fake, "reduceToVectors")
    assert len(rtv) == 1 and rtv[0][2]["reducer"] is ee_env.fake.Reducer.max.return_value.combine.return_value.forEach.return_value
    assert rtv[0][2]["eightConnected"] is True and rtv[0][2]["crs"] == "EPSG:5070"

    # County table: display totals and agreement-set columns for both years.
    (images, fips), _ = county.calls[0]
    assert sorted(images) == sorted(
        f"{c}_{y}" for c in ("mapped_ha", "ref_all_ha", "mapped_eval_ha", "ref_eval_ha") for y in (2017, 2024)
    )
    assert fips == "37"

    # Hero census: band names, offsets, fingerprint.
    (bands, _, specs, scores), _ = ee_env.census.calls[0]
    assert sorted(bands) == sorted(
        [f"{n}_{y}" for n in ("primary_mmu", "strict_mmu", "primary_raw") for y in (2024, 2017)] + ["change", "domain", "leak_code_2024"]
    )
    assert sorted(scores) == sorted(f"{n}_raw_{y}" for n in ("pos", "neg") for y in (2024, 2017))
    assert set(specs) == set(scores)
    (props,), _ = ee_env.census_out.set.call_args
    assert props["run"] == "hero" and props["fingerprint"] == run.fp
    offsets = json.loads(props["offsets_json"])
    assert set(offsets.values()) == {t if method == "centroid" else 0.0}


def test_hero_refuses_changed_fingerprint(ee_env, reference, tmp_path):
    _hero(ee_env, reference, tmp_path, "centroid", seed=4)
    hr = ee_env.mods["hero_run"]
    key = plan.RunKey(2024, "centroid", PARAMS["examples"]["n_pos_hero"], 2, hn="interp")
    path = tmp_path / "out" / "models" / f"{key.name}.json"
    data = json.loads(path.read_text())
    data["fingerprint"] = "otherfp000"
    path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="hero fingerprint changed"):
        hr.HeroRun(PARAMS, reference, tmp_path / "out", ROOT, method="centroid", seed=4)


def test_hero_rejects_existing_asset_with_other_fingerprint(ee_env, reference, tmp_path):
    run = _hero(ee_env, reference, tmp_path, "centroid")
    existing = {f"{ROOT}/uspvdb_v4_0_nc": {}, f"{ROOT}/nc_solar_score_2024_{run.fp}": {"fingerprint": "stale00000"}}
    ee_env.fake.data.getAsset.side_effect = fake_ee.make_fake_ee(existing).data.getAsset.side_effect
    with pytest.raises(RuntimeError, match="stale00000"):
        run.phase_a()


def test_fake_is_removed_after_tests():
    import sys

    assert not isinstance(sys.modules.get("ee"), type(fake_ee.make_fake_ee()))
