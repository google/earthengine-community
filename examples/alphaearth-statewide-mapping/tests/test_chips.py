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
"""Offline tests for the blind chip exporter (method.md Section 7.2)."""

import csv
import io
import threading
import urllib.error

import numpy as np
import pytest
from PIL import Image

from alphaearth_mapping import chips

FILL = (40, 120, 60)
S2_FILL = (90, 90, 200)


def _png(size: int, rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (size, size), rgb).save(buf, format="PNG")
    return buf.getvalue()


class FakeFetcher:
    """Solid-color chips. Records every call so tests can see what it was given."""

    def __init__(self, fail_lon: float | None = None) -> None:
        self.calls: list[tuple[float, float]] = []
        self.lock = threading.Lock()
        self.fail_lon = fail_lon

    def __call__(self, lon: float, lat: float) -> chips.FetchedChip:
        with self.lock:
            self.calls.append((lon, lat))
        if self.fail_lon is not None and lon == self.fail_lon:
            raise RuntimeError("no imagery")
        return chips.FetchedChip(_png(chips.NAIP_PX, FILL), _png(chips.S2_PX, S2_FILL), "2022-06-01")


def _points(n: int = 60) -> list[dict]:
    strata = ["s1", "s2", "s3", "s4", "s5", "s6"]
    return [
        {"point_id": f"p{i:04d}", "lon": -80.0 + i * 0.001, "lat": 35.0, "stratum": strata[i * 6 // n], "map_label": i % 2}
        for i in range(n)
    ]


def _read_csv(path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# Chip ids and shuffling ---------------------------------------------------------


def test_assign_is_seeded_and_unique():
    pts = _points()
    a, ka = chips.assign_chip_ids(pts, seed=7)
    b, kb = chips.assign_chip_ids(pts, seed=7)
    c, _ = chips.assign_chip_ids(pts, seed=8)
    assert a == b and ka == kb
    assert [r["point_id"] for r in a] != [r["point_id"] for r in c]
    ids = [r["chip_id"] for r in a]
    assert len(set(ids)) == len(ids)
    assert all(len(i) == 6 and i[0] == "C" and i[1:].isdigit() for i in ids)
    assert sorted(r["point_id"] for r in a) == sorted(p["point_id"] for p in pts)
    assert {(k["chip_id"], k["point_id"]) for k in ka} == {(r["chip_id"], r["point_id"]) for r in a}


def test_shuffle_mixes_strata():
    a, _ = chips.assign_chip_ids(_points(), seed=3)
    first = [r["stratum"] for r in a[:25]]
    assert len(set(first)) >= 4  # sorted input would give s1 and s2 only
    strata = [r["stratum"] for r in a]
    assert strata != sorted(strata)
    # chip_id carries no stratum order
    by_id = [r["stratum"] for r in sorted(a, key=lambda r: r["chip_id"])]
    assert by_id != sorted(by_id)


def test_ordered_candidates_keep_order_with_random_ids():
    pts = _points(30)
    a, _ = chips.assign_chip_ids(pts, seed=1, shuffle=False)
    assert [r["point_id"] for r in a] == [p["point_id"] for p in pts]
    ids = [r["chip_id"] for r in a]
    assert ids != sorted(ids)


def test_exclude_and_duplicate_guard():
    pts = _points(20)
    a, _ = chips.assign_chip_ids(pts, seed=1)
    b, _ = chips.assign_chip_ids(pts, seed=1, exclude=[r["chip_id"] for r in a])
    assert not {r["chip_id"] for r in a} & {r["chip_id"] for r in b}
    with pytest.raises(ValueError):
        chips.assign_chip_ids(pts + pts[:1], seed=1)


def test_repeat_set_is_ten_percent_with_new_ids():
    a, _ = chips.assign_chip_ids(_points(95), seed=2)
    r1, k1 = chips.repeat_set(a, seed=5)
    r2, _ = chips.repeat_set(a, seed=5)
    assert r1 == r2 and len(r1) == 10
    assert not {r["chip_id"] for r in r1} & {r["chip_id"] for r in a}
    assert {r["point_id"] for r in r1} <= {r["point_id"] for r in a}
    first_pass_order = [r["point_id"] for r in a if r["point_id"] in {x["point_id"] for x in r1}]
    assert [r["point_id"] for r in r1] != first_pass_order
    assert {k["point_id"] for k in k1} == {r["point_id"] for r in r1}


# Files and blindness ------------------------------------------------------------


def test_export_layout_and_blind_files(tmp_path):
    out, key = tmp_path / "results" / "audit_chips", tmp_path / "results" / "audit_key" / "chip_key.csv"
    fetch = FakeFetcher()
    s = chips.export_chips(_points(60), fetch, seed=11, out_dir=out, key_path=key)
    assert [p.name for p in s["montages"]] == ["montage_001.png", "montage_002.png", "montage_003.png"]
    assert s["n_chips"] == 60 and s["failed"] == []
    for p in s["montages"]:
        assert Image.open(p).size == chips.montage_size()
    idx = _read_csv(out / "chips_index.csv")
    assert list(idx[0]) == ["chip_id", "montage", "cell", "naip_date"]
    assert [r["chip_id"] for r in idx] == [r["chip_id"] for r in s["chipped"]]
    assert [int(r["cell"]) for r in idx[:25]] == list(range(1, 26))
    assert [r["montage"] for r in idx].count("montage_003.png") == 10
    assert {r["naip_date"] for r in idx} == {"2022-06-01"}
    ans = _read_csv(out / "answer_sheet.csv")
    assert list(ans[0]) == ["chip_id", "label"] and all(r["label"] == "" for r in ans)
    assert len(list((out / "single").glob("C*.png"))) == 60
    # Key lives outside the chip folder and only there.
    assert key.exists() and out not in key.parents
    assert chips.read_key(key) == {r["chip_id"]: r["point_id"] for r in s["chipped"]}
    leak_words = ["point_id", "stratum", "map_label", "p0001", "s1", "s6", "-80.0"]
    for path in out.rglob("*"):
        if path.suffix in (".csv", ".txt"):
            text = path.read_text(encoding="utf-8")
            assert not any(w in text for w in leak_words), path
    # The fetcher sees only coordinates.
    assert len(fetch.calls) == 60


def test_montage_pixels_do_not_depend_on_stratum(tmp_path):
    pts = _points(30)
    swapped = [dict(p, stratum="s9", map_label=1 - p["map_label"]) for p in pts]
    a = chips.export_chips(pts, FakeFetcher(), seed=4, out_dir=tmp_path / "a", key_path=tmp_path / "ka.csv")
    b = chips.export_chips(swapped, FakeFetcher(), seed=4, out_dir=tmp_path / "b", key_path=tmp_path / "kb.csv")
    for pa, pb in zip(a["montages"], b["montages"]):
        assert pa.read_bytes() == pb.read_bytes()


def test_key_inside_chip_folder_is_refused(tmp_path):
    out = tmp_path / "audit_chips"
    with pytest.raises(ValueError):
        chips.export_chips(_points(5), FakeFetcher(), seed=1, out_dir=out, key_path=out / "chip_key.csv")
    assert not (out / "chip_key.csv").exists()


def test_hard_negative_and_repeat_batches_share_folder(tmp_path):
    out, keys = tmp_path / "audit_chips", tmp_path / "audit_key"
    main = chips.export_chips(_points(40), FakeFetcher(), seed=1, out_dir=out, key_path=keys / "chip_key.csv")
    used = [r["chip_id"] for r in main["chipped"]]
    cands = [{"point_id": f"hn_s0_{i}", "lon": -79.0 - i * 0.01, "lat": 36.0} for i in range(12)]
    hn = chips.export_chips(
        cands, FakeFetcher(), seed=0, out_dir=out, key_path=keys / "hn_key.csv", shuffle=False, prefix="hn_s0", exclude=used
    )
    assert [r["point_id"] for r in hn["chipped"]] == [c["point_id"] for c in cands]
    assert [p.name for p in hn["montages"]] == ["hn_s0_001.png"]
    assert (out / "hn_s0_chips_index.csv").exists() and (out / "hn_s0_answer_sheet.csv").exists()
    used += [r["chip_id"] for r in hn["chipped"]]
    rep = chips.export_repeat(main["chipped"], FakeFetcher(), seed=9, out_dir=out, key_path=keys / "rep_key.csv", exclude=used)
    assert rep["n_chips"] == 4 and [p.name for p in rep["montages"]] == ["repeat_001.png"]
    assert not set(used) & {r["chip_id"] for r in rep["chipped"]}
    assert (out / "chips_index.csv").exists()  # main batch untouched


def test_failed_fetch_becomes_gray_chip(tmp_path):
    pts = _points(6)
    s = chips.export_chips(pts, FakeFetcher(fail_lon=pts[2]["lon"]), seed=1, out_dir=tmp_path / "c", key_path=tmp_path / "k.csv")
    bad = [r["chip_id"] for r in s["chipped"] if r["point_id"] == "p0002"]
    assert s["failed"] == bad
    idx = {r["chip_id"]: r for r in _read_csv(tmp_path / "c" / "chips_index.csv")}
    assert idx[bad[0]]["naip_date"] == chips.MISSING_DATE
    single = Image.open(tmp_path / "c" / "single" / f"{bad[0]}.png")
    assert single.getpixel((5, 5)) == (128, 128, 128)


# Outlines and layout --------------------------------------------------------------


def test_naip_outline_marks_central_cell():
    img = chips.render_naip(_png(chips.NAIP_PX, FILL))
    assert chips.cell_box(chips.NAIP_PX, chips.NAIP_M, chips.CELL_M) == (110, 110, 129, 129)
    for xy in [(108, 120), (109, 115), (130, 120), (131, 125), (120, 108), (120, 131), (108, 108)]:
        assert img.getpixel(xy) == chips.OUTLINE_RGB, xy
    for xy in [(110, 110), (120, 120), (129, 129), (107, 120), (132, 120), (5, 5)]:
        assert img.getpixel(xy) == FILL, xy


def test_s2_outline_marks_naip_footprint():
    img = chips.render_s2(_png(chips.S2_PX, S2_FILL))
    assert chips.cell_box(chips.S2_PX, chips.S2_M, chips.NAIP_M) == (95, 95, 154, 154)
    for xy in [(93, 125), (94, 125), (155, 125), (156, 125), (125, 93), (125, 156)]:
        assert img.getpixel(xy) == chips.OUTLINE_RGB, xy
    for xy in [(95, 95), (125, 125), (154, 154), (92, 125), (157, 125)]:
        assert img.getpixel(xy) == S2_FILL, xy


def test_resized_input_and_pair_layout():
    pair = chips.render_pair(chips.FetchedChip(_png(100, FILL), _png(80, S2_FILL)))
    assert pair.size == (chips.NAIP_PX + chips.GAP + chips.S2_PX, chips.S2_PX)
    assert pair.getpixel((120, 120)) == FILL
    assert pair.getpixel((chips.NAIP_PX + 2, 120)) == (255, 255, 255)
    assert pair.getpixel((chips.NAIP_PX + chips.GAP + 125, 125)) == S2_FILL


def test_montage_cells_and_label_strip():
    pair = chips.render_pair(chips.FetchedChip(_png(chips.NAIP_PX, FILL), _png(chips.S2_PX, S2_FILL)))
    m = chips.build_montage([("C00001", pair)] * 25)
    for cell in (1, 5, 21, 25):
        x, y = chips.cell_origin(cell)
        assert m.getpixel((x + 108, y + 120)) == chips.OUTLINE_RGB
        assert m.getpixel((x + 115, y + 115)) == FILL
        strip = np.asarray(m.crop((x, y + chips.S2_PX, x + 120, y + chips.S2_PX + chips.LABEL_H)))
        assert (strip != 255).any()  # chip_id text drawn
    x25, y25 = chips.cell_origin(25)
    w, h = chips.montage_size()
    assert x25 + chips.NAIP_PX + chips.GAP + chips.S2_PX + chips.PAD == w
    assert y25 + chips.S2_PX + chips.LABEL_H + chips.PAD == h
    with pytest.raises(ValueError):
        chips.build_montage([("C00001", pair)] * 26)


# Download and fetch helpers ---------------------------------------------------------


class _Resp:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self.data


def test_download_refuses_non_https():
    def opener(*a, **k):
        raise AssertionError("must not open")

    for url in ["http://earthengine.googleapis.com/x", "file:///etc/passwd", "ftp://x/y", "earthengine.googleapis.com/x"]:
        with pytest.raises(ValueError):
            chips.download(url, opener=opener)


def test_download_retries_then_succeeds_with_timeout():
    seen: list[float] = []
    sleeps: list[float] = []

    def opener(url, timeout):
        seen.append(timeout)
        if len(seen) < 3:
            raise urllib.error.HTTPError(url, 503, "busy", {}, None)
        return _Resp(b"png")

    assert chips.download("https://x/y", timeout=9, retries=3, opener=opener, sleep=sleeps.append) == b"png"
    assert seen == [9, 9, 9] and sleeps == [2.0, 4.0]


def test_download_gives_up_and_does_not_retry_client_errors():
    calls = []

    def busy(url, timeout):
        calls.append(1)
        raise urllib.error.URLError("down")

    with pytest.raises(RuntimeError):
        chips.download("https://x/y", retries=2, opener=busy, sleep=lambda s: None)
    assert len(calls) == 3

    def forbidden(url, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(url, 403, "no", {}, None)

    calls.clear()
    with pytest.raises(urllib.error.HTTPError):
        chips.download("https://x/y", retries=2, opener=forbidden, sleep=lambda s: None)
    assert len(calls) == 1


def test_nearest_year_and_snap():
    assert chips.nearest_year([2016, 2018, 2020, 2022], 2024) == 2022
    assert chips.nearest_year([2022, 2026], 2024) == 2026
    assert chips.nearest_year([], 2024) is None
    assert chips.snap_center(1234.0, -567.8) == (1235.0, -565.0)
    assert chips.snap_center(1240.0, 10.0) == (1245.0, 15.0)


def test_ee_fetcher_snaps_to_albers_grid(monkeypatch):
    f = chips.EEChipFetcher()
    seen = {}

    def naip(cx, cy):
        seen["naip"] = (cx, cy)
        return _png(chips.NAIP_PX, FILL), "2022-06-01"

    def s2(cx, cy):
        seen["s2"] = (cx, cy)
        return _png(chips.S2_PX, S2_FILL)

    monkeypatch.setattr(f, "naip", naip)
    monkeypatch.setattr(f, "s2", s2)
    got = f(-79.0, 35.5)
    cx, cy = seen["naip"]
    assert seen["s2"] == (cx, cy) and cx % 10 == 5 and cy % 10 == 5
    x, y = f._to_albers.transform(-79.0, 35.5)
    assert abs(cx - x) <= 5 and abs(cy - y) <= 5
    assert got.naip_date == "2022-06-01"


def test_fetch_all_uses_pool_and_keeps_order():
    rows, _ = chips.assign_chip_ids(_points(20), seed=1)
    fetch = FakeFetcher()
    got, failed = chips.fetch_all(rows, fetch, workers=8)
    assert len(got) == 20 and failed == []
    assert sorted(fetch.calls) == sorted((r["lon"], r["lat"]) for r in rows)


def test_answer_sheet_validation(tmp_path):
    p = tmp_path / "a.csv"
    p.write_text("chip_id,label\nC00001,1\nC00002,0\nC00003,U\n", encoding="utf-8")
    ans = chips.read_answer_sheet(p)
    assert ans == {"C00001": "1", "C00002": "0", "C00003": "u"}
    assert chips.join_labels({"C00001": "p1", "C00003": "p3"}, ans) == {"p1": "1", "p3": "u"}
    with pytest.raises(ValueError):
        chips.join_labels({"C00009": "p9"}, ans)
    p.write_text("chip_id,label\nC00001,yes\n", encoding="utf-8")
    with pytest.raises(ValueError):
        chips.read_answer_sheet(p)
    p.write_text("chip_id,label\nC00001,\n", encoding="utf-8")
    assert chips.read_answer_sheet(p, allow_blank=True) == {"C00001": ""}
