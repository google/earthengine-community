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
"""Security boundary and contract regression tests."""

from __future__ import annotations

import argparse
import io
import json
import pathlib
import sys
import types
import zipfile

import pytest

from alphaearth_mapping import export
from alphaearth_mapping import fetch_osm
from alphaearth_mapping import protocol_run as pr
from alphaearth_mapping import quickstart as qs


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_https_get_blocks_non_https_and_downgrade_redirect(monkeypatch):
    for bad in ("http://example.com/a", "file:///etc/passwd", "ftp://example.com/a", "https:///nohost"):
        with pytest.raises(ValueError, match="https"):
            export.https_get(bad)

    class _FakeResp:
        is_redirect = True
        is_permanent_redirect = False
        headers = {"Location": "http://169.254.169.254/latest/meta-data/"}
        content = b""

        def raise_for_status(self):
            pass

    monkeypatch.setattr(export.requests, "get", lambda *a, **kw: _FakeResp())
    with pytest.raises(ValueError, match="https"):
        export.https_get("https://example.com/start")


def test_fetch_osm_rejects_overpass_ql_injection():
    for bad_iso in ('US-NC"];out;//', "US-NC;drop", "../etc", "us-nc", "US-12345"):
        with pytest.raises(ValueError, match="ISO3166-2"):
            fetch_osm.fetch(bad_iso)


def test_read_points_allows_positive_only_for_pu_linear(tmp_path):
    p = tmp_path / "pos_only.geojson"
    p.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"label": 1}, "geometry": {"type": "Point", "coordinates": [-78.0, 35.5]}},
                    {"type": "Feature", "properties": {"label": 1}, "geometry": {"type": "Point", "coordinates": [-78.1, 35.6]}},
                ],
            }
        ),
        encoding="utf-8",
    )
    rows = qs.read_points(p)
    assert len(rows) == 2 and all(r["label"] == 1 for r in rows)
    with pytest.raises(ValueError, match="negative"):
        qs.read_points(p, require_negatives=True)
    with pytest.raises(ValueError, match="negative"):
        qs.fit([{"label": 1, "A00": 1.0}, {"label": 1, "A00": 1.0}], ["A00"])


def test_default_root_handles_gs_prefix_without_doubling(monkeypatch):
    monkeypatch.setitem(sys.modules, "ee", types.SimpleNamespace())
    from alphaearth_mapping import ee_protocol as ep

    monkeypatch.setattr(ep, "set_gcs_project", lambda _p: None)
    args = argparse.Namespace(project="demo", asset_root=None, bucket="gs://my-bucket/prefix/")
    assert pr.default_root(args) == "gs://my-bucket/prefix"
    args_bare = argparse.Namespace(project="demo", asset_root=None, bucket="my-bucket")
    assert pr.default_root(args_bare) == "gs://my-bucket/alphaearth_nc_solar"


def test_unit_norm_tol_dict_parsed_cleanly():
    params = json.loads(
        (pathlib.Path(__file__).resolve().parents[1] / "configs" / "nc_solar_params.json").read_text(encoding="utf-8")
    )
    tol_raw = params["embedding"]["unit_norm_tol"]
    assert isinstance(tol_raw, dict) and float(tol_raw["max"]) > 0
    raw_text = json.dumps(params)
    assert "ee-engineer" not in raw_text
    assert "geo-scientist" not in raw_text


def test_viz_geo_zipslip_and_name_validation(tmp_path, monkeypatch):
    viz_dir = pathlib.Path(__file__).resolve().parents[1] / "viz"
    monkeypatch.setitem(sys.modules, "shapefile", types.SimpleNamespace())
    sys.path.insert(0, str(viz_dir))
    try:
        import ee_render  # type: ignore[import-not-found]
        import geo  # type: ignore[import-not-found]
    finally:
        if str(viz_dir) in sys.path:
            sys.path.remove(str(viz_dir))

    with pytest.raises(ValueError, match="invalid Census"):
        geo._ensure_shapefile(tmp_path, "../escape")
    evil_zip = _make_zip({"../../evil.shp": b"bad"})
    with pytest.raises(ValueError, match="unsafe zip"):
        geo._safe_extract_shapefile(evil_zip, tmp_path / "dest")
    good_zip = _make_zip({"ok.shp": b"123", "ignored.exe": b"nope"})
    geo._safe_extract_shapefile(good_zip, tmp_path / "dest")
    assert (tmp_path / "dest" / "ok.shp").read_bytes() == b"123"
    assert not (tmp_path / "dest" / "ignored.exe").exists()

    monkeypatch.setattr(ee_render, "CACHE", tmp_path / "cache")
    for bad_key in ("../escape", "sub/dir", ".."):
        with pytest.raises(ValueError, match="invalid cache key"):
            ee_render.fetch(bad_key, None, None)
