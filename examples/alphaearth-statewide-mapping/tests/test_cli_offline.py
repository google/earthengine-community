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
"""Offline tests for export, quickstart, fetch_reference, similarity, and hn selection."""

import io
import json
import random
import zipfile

import pytest

from alphaearth_mapping import export
from alphaearth_mapping import fetch_reference as fr
from alphaearth_mapping import protocol_run as pr
from alphaearth_mapping import quickstart as qs
from alphaearth_mapping import similarity

BANDS = [f"A{i:02d}" for i in range(64)]


def test_write_json_cleans_nan_and_adds_attribution(tmp_path):
    path = export.write_json(tmp_path / "m.json", {"a": float("nan"), "b": (1, 2), "c": {"d": float("inf")}})
    data = json.loads(path.read_text())
    assert data["a"] is None and data["b"] == [1, 2] and data["c"]["d"] is None
    assert "Google DeepMind" in data["attribution"]


def test_write_csv_round_trip(tmp_path):
    rows = [{"geoid": "37001", "share": 0.123456789}, {"geoid": "37003", "extra": float("nan")}]
    back = export.read_csv(export.write_csv(tmp_path / "t.csv", rows))
    assert list(back[0].keys()) == ["geoid", "share", "extra"]
    assert back[0]["share"] == "0.123457" and back[1]["extra"] == ""


@pytest.mark.parametrize("url", ["http://example.com/x.png", "file:///etc/passwd"])
def test_download_rejects_non_https(tmp_path, url):
    with pytest.raises(ValueError):
        export.download(url, tmp_path / "x.png")


def _points_file(tmp_path, labels):
    feats = [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78 + i * 0.01, 35.5]}, "properties": {"label": lab}}
        for i, lab in enumerate(labels)
    ]
    path = tmp_path / "pts.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return path


def test_read_points_and_validation(tmp_path):
    rows = qs.read_points(_points_file(tmp_path, [1, 1, 0]))
    assert [r["label"] for r in rows] == [1, 1, 0] and rows[0]["pid"] == "q0"
    with pytest.raises(ValueError):
        qs.read_points(_points_file(tmp_path, [1, 0]))  # one positive
    with pytest.raises(ValueError):
        qs.read_points(_points_file(tmp_path, [1, 1, 2]))


def test_quickstart_fit_matches_loo_rule():
    rng = random.Random(1)
    cp = similarity.normalize([1.0] * 4 + [0.0] * 60)
    cn = similarity.normalize([0.0] * 4 + [1.0] * 4 + [0.0] * 56)
    rows = []
    for lab, c in ((1, cp), (0, cn)):
        for _ in range(20):
            v = similarity.normalize([x + rng.gauss(0, 0.02) for x in c])
            rows.append({"label": lab, **dict(zip(BANDS, v))})
    model = qs.fit(rows, BANDS)
    assert model["separable"] and model["n_pos"] == 20 and model["n_neg"] == 20
    assert similarity.norm(model["centroid"]) == pytest.approx(1.0)
    assert -1 < model["threshold"] < 1


def test_quickstart_fit_pu_linear_and_demo_points():
    import pathlib

    demo = pathlib.Path(__file__).resolve().parents[1] / "examples" / "nc_solar_demo_points.geojson"
    demo_rows = qs.read_points(demo)
    assert sum(r["label"] == 1 for r in demo_rows) == 20
    assert sum(r["label"] == 0 for r in demo_rows) == 20

    rng = random.Random(2)
    cp = similarity.normalize([1.0] * 4 + [0.0] * 60)
    cn = similarity.normalize([0.0] * 4 + [1.0] * 4 + [0.0] * 56)
    pos = [{"label": 1, **dict(zip(BANDS, similarity.normalize([x + rng.gauss(0, 0.02) for x in cp])))} for _ in range(10)]
    bg = [dict(zip(BANDS, similarity.normalize([x + rng.gauss(0, 0.05) for x in cn]))) for _ in range(100)]
    model = qs.fit_pu_linear(pos, bg, BANDS)
    assert model["method"] == "pu_linear" and model["threshold"] == 0.5
    assert len(model["weights"]) == 64 and model["n_pos"] == 10 and model["n_bg"] == 100
    pos_logit = sum(w * pos[0][b] for w, b in zip(model["weights"], BANDS)) + model["bias"]
    bg_logit = sum(w * bg[0][b] for w, b in zip(model["weights"], BANDS)) + model["bias"]
    assert pos_logit > 0.0 and bg_logit < 0.0


def test_parse_box():
    assert qs.parse_box("-77.56,36.44,-77.45,36.53") == [-77.56, 36.44, -77.45, 36.53]
    with pytest.raises(ValueError):
        qs.parse_box("1,2,0,3")


def test_fetch_reference_extract_and_subset():
    gj = {"type": "FeatureCollection", "features": [{"properties": {"p_state": "NC"}}, {"properties": {"p_state": "CA"}}]}
    raw = json.dumps(gj).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("folder/uspvdb.geojson", raw)
    assert fr.extract_geojson(buf.getvalue(), "uspvdb.geojson") == raw
    with pytest.raises(FileNotFoundError):
        fr.extract_geojson(buf.getvalue(), "other.geojson")
    assert len(fr.subset(raw, "NC")["features"]) == 1
    assert fr.sha256(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    with pytest.raises(ValueError):
        fr.fetch("http://example.com/x.zip")


def test_select_interp_keeps_first_n_not_solar_and_logs():
    ordered = [{"order": i, "pid": str(i)} for i in range(8)]
    labels = {0: "1", 1: "0", 2: "u", 3: "0", 4: "1", 5: "0", 6: "0", 7: "0"}
    kept, log = pr.select_interp(ordered, labels, 3)
    assert [r["order"] for r in kept] == [1, 3, 5]
    assert log == {"hn_candidates_reviewed": 6, "hn_dropped_as_solar": 2, "hn_unusable": 1}
    with pytest.raises(ValueError):
        pr.select_interp(ordered, labels, 6)
    with pytest.raises(ValueError):
        pr.select_interp(ordered, {0: "0"}, 2)  # label missing for order 1


def test_similarity_basics():
    v = similarity.normalize([3.0, 4.0])
    assert v == pytest.approx([0.6, 0.8])
    assert similarity.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        similarity.normalize([0.0, 0.0])
    with pytest.raises(ValueError):
        similarity.prototype([])
