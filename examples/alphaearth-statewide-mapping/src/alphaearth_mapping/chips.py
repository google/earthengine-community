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
"""Blind imagery chips for photo interpretation (method.md Section 7.2).

Each chip is a NAIP RGB view of 120 m by 120 m centered on the 10 m grid cell
that holds the point, with that cell outlined, next to a Sentinel-2 true-color
context view of 500 m by 500 m with the 120 m footprint outlined. Chips carry
only a random chip_id. The chip_id to point_id key goes to a separate file
outside the chip folder, so the interpreter never sees point_id, stratum, map
label, or reference label.

The same functions serve the 950 sample points (shuffled), the ordered
hard-negative candidates (order kept, random chip_ids), and the seeded 10%
repeat set (new chip_ids, new shuffled montage).

The Earth Engine fetcher is injectable. Tests pass a fake fetcher and run
offline.
"""

from __future__ import annotations

import concurrent.futures
import csv
import dataclasses
import datetime
import io
import math
import pathlib
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

from alphaearth_mapping import export

NAIP = "USDA/NAIP/DOQQ"
CRS = "EPSG:5070"
CELL_M = 10
NAIP_M = 120
S2_M = 500
NAIP_PX = 240  # 0.5 m per pixel
S2_PX = 250  # 2 m per pixel
OUTLINE_RGB = (255, 0, 255)
OUTLINE_W = 2
GRID = 5
PER_MONTAGE = GRID * GRID
GAP = 6
PAD = 10
LABEL_H = 26
LABELS = ("1", "0", "u")
MISSING_DATE = "none"
DEFAULT_OUT = pathlib.Path("results/audit_chips")
DEFAULT_KEY = pathlib.Path("results/audit_key/chip_key.csv")
DEFAULT_REPEAT_KEY = DEFAULT_KEY.with_name("chip_key_repeat.csv")

INSTRUCTIONS = """Blind imagery labels (method.md Section 7.2)

Each cell shows one chip: NAIP (left, 120 m by 120 m) and Sentinel-2 2024
(right, 500 m by 500 m). The magenta square on NAIP outlines the central
10 m cell. The magenta square on Sentinel-2 outlines the 120 m NAIP footprint.

Fill answer_sheet.csv, one label per chip_id:
  1  at least half of the central 10 m cell is PV panels or inter-row space
     inside an array boundary
  0  otherwise
  u  imagery unusable, or NAIP and Sentinel-2 disagree on presence

naip_date per chip is in chips_index.csv. Do not open the key file.
"""


# Chip ids and key -------------------------------------------------------------


def _draw_ids(rng: np.random.Generator, n: int, exclude: Iterable[str]) -> list[str]:
    used = {int(c[1:]) for c in exclude if len(c) == 6 and c[0] == "C" and c[1:].isdigit()}
    pool = np.setdiff1d(np.arange(100000), np.fromiter(used, dtype=int, count=len(used)))
    if n > pool.size:
        raise ValueError(f"need {n} chip ids, only {pool.size} unused")
    return [f"C{int(v):05d}" for v in rng.choice(pool, size=n, replace=False)]


def assign_chip_ids(
    points: Sequence[dict[str, Any]],
    seed: int,
    *,
    shuffle: bool = True,
    exclude: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Gives every point a random unique chip_id and (optionally) shuffles them.

    Args:
      points: Rows with at least point_id, lon, lat. Other fields (stratum,
        labels) stay on the returned rows for internal use and never reach a
        chip, the index, or the answer sheet.
      seed: Seed for numpy default_rng. Same seed, same order and ids.
      shuffle: True for sample points (order mixed across strata). False for
        ordered hard-negative candidates (order kept, ids still random).
      exclude: chip_ids already used in the same chip folder.

    Returns:
      (chipped, key_rows). chipped is the display order with chip_id added.
      key_rows are {chip_id, point_id} for chip_key.csv.
    """
    ids = [str(p["point_id"]) for p in points]
    if len(set(ids)) != len(ids):
        raise ValueError("point_id values must be unique")
    rng = np.random.default_rng(seed)
    order = rng.permutation(len(points)) if shuffle else np.arange(len(points))
    chip_ids = _draw_ids(rng, len(points), exclude)
    chipped = [dict(points[int(i)], chip_id=c) for i, c in zip(order, chip_ids)]
    key_rows = [{"chip_id": r["chip_id"], "point_id": r["point_id"]} for r in chipped]
    return chipped, key_rows


def repeat_set(
    chipped: Sequence[dict[str, Any]],
    seed: int,
    frac: float = 0.10,
    *,
    exclude: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Seeded repeat subset (ceil(frac * n) points) with new chip_ids and order.

    New ids keep the second pass blind to the first. Pass every chip_id already
    in use as exclude.
    """
    if not 0 < frac <= 1:
        raise ValueError("frac must be in (0, 1]")
    rng = np.random.default_rng(seed)
    k = math.ceil(frac * len(chipped))
    pick = sorted(int(i) for i in rng.choice(len(chipped), size=k, replace=False))
    base = [{k2: v for k2, v in chipped[i].items() if k2 != "chip_id"} for i in pick]
    used = set(exclude) | {str(r["chip_id"]) for r in chipped}
    return assign_chip_ids(base, seed + 1, shuffle=True, exclude=used)


def write_key(key_rows: Sequence[dict[str, Any]], path: str | pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["chip_id", "point_id"])
        w.writeheader()
        w.writerows({"chip_id": r["chip_id"], "point_id": r["point_id"]} for r in key_rows)
    return path


def read_key(path: str | pathlib.Path) -> dict[str, str]:
    with pathlib.Path(path).open(newline="", encoding="utf-8") as f:
        return {r["chip_id"]: r["point_id"] for r in csv.DictReader(f)}


def _check_key_outside(key_path: pathlib.Path, out_dir: pathlib.Path) -> None:
    k, o = key_path.resolve(), out_dir.resolve()
    if k == o or o in k.parents:
        raise ValueError(f"key file {key_path} must not be inside the chip folder {out_dir}")


# Fetching ---------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class FetchedChip:
    """Raw imagery for one point. None means no imagery was returned."""

    naip_png: bytes | None
    s2_png: bytes | None
    naip_date: str = MISSING_DATE


Fetcher = Callable[[float, float], FetchedChip]
Opener = Callable[..., Any]


def download(
    url: str,
    *,
    timeout: float = 60.0,
    retries: int = 3,
    backoff: float = 2.0,
    opener: Opener | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    """GETs an https URL with a timeout and retries on transient errors."""
    if urllib.parse.urlparse(url).scheme != "https":
        raise ValueError(f"refusing non-https URL: {url[:40]}")
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            if opener is not None:
                with opener(url, timeout=timeout) as resp:
                    return resp.read()
            return export.https_get(url, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504):
                raise
            last = e
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status not in (429, 500, 502, 503, 504):
                raise
            last = e
        except (urllib.error.URLError, requests.RequestException, TimeoutError, ConnectionError) as e:
            last = e
        if attempt < retries:
            sleep(backoff * 2**attempt)
    raise RuntimeError(f"download failed after {retries + 1} attempts") from last


def snap_center(x: float, y: float) -> tuple[float, float]:
    """Center of the 10 m EPSG:5070 grid cell (multiples of 10 m) holding x, y."""
    return (math.floor(x / CELL_M) * CELL_M + CELL_M / 2, math.floor(y / CELL_M) * CELL_M + CELL_M / 2)


def nearest_year(years: Iterable[int], target: int) -> int | None:
    """Closest year to target. Ties go to the later year (newer imagery)."""
    ys = sorted(set(years))
    if not ys:
        return None
    return min(ys, key=lambda y: (abs(y - target), -y))


class EEChipFetcher:
    """Fetches NAIP and Sentinel-2 chips with Earth Engine getThumbURL.

    Call ee.Initialize (ee_protocol.init) first. Instances are thread safe.
    """

    def __init__(
        self,
        target_year: int = 2024,
        s2_year: int = 2024,
        cs_min: float = 0.60,
        timeout: float = 60.0,
        retries: int = 3,
        opener: Opener | None = None,
    ) -> None:
        import pyproj

        self.target_year = target_year
        self.s2_year = s2_year
        self.cs_min = cs_min
        self.timeout = timeout
        self.retries = retries
        self.opener = opener
        self._to_albers = pyproj.Transformer.from_crs("EPSG:4326", CRS, always_xy=True)

    def _box(self, cx: float, cy: float, size_m: float) -> Any:
        import ee

        h = size_m / 2
        return ee.Geometry.Rectangle([cx - h, cy - h, cx + h, cy + h], CRS, False)

    def _get(self, url: str) -> bytes:
        return download(url, timeout=self.timeout, retries=self.retries, opener=self.opener)

    def naip(self, cx: float, cy: float) -> tuple[bytes | None, str]:
        import ee

        region = self._box(cx, cy, NAIP_M)
        col = ee.ImageCollection(NAIP).filterBounds(region)
        stamps = col.aggregate_array("system:time_start").getInfo() or []
        dates = [datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).date() for ms in stamps]
        year = nearest_year((d.year for d in dates), self.target_year)
        if year is None:
            return None, MISSING_DATE
        naip_date = ";".join(sorted({d.isoformat() for d in dates if d.year == year}))
        img = col.filterDate(f"{year}-01-01", f"{year + 1}-01-01").mosaic().select(["R", "G", "B"])
        url = img.getThumbURL(
            {"region": region, "crs": CRS, "dimensions": f"{NAIP_PX}x{NAIP_PX}", "min": 0, "max": 255, "format": "png"}
        )
        return self._get(url), naip_date

    def s2(self, cx: float, cy: float) -> bytes:
        from alphaearth_mapping import ee_protocol

        region = self._box(cx, cy, S2_M)
        img = ee_protocol.s2_median(self.s2_year, region, self.cs_min).select(["B4", "B3", "B2"])
        url = img.getThumbURL(
            {"region": region, "crs": CRS, "dimensions": f"{S2_PX}x{S2_PX}", "min": 0, "max": 3000, "gamma": 1.2, "format": "png"}
        )
        return self._get(url)

    def __call__(self, lon: float, lat: float) -> FetchedChip:
        cx, cy = snap_center(*self._to_albers.transform(lon, lat))
        naip_png, naip_date = self.naip(cx, cy)
        return FetchedChip(naip_png=naip_png, s2_png=self.s2(cx, cy), naip_date=naip_date)


def fetch_all(
    rows: Sequence[dict[str, Any]], fetcher: Fetcher, workers: int = 8
) -> tuple[list[FetchedChip], list[str]]:
    """Fetches chips in a thread pool, in row order.

    The fetcher sees only lon and lat. A failed fetch becomes an empty chip
    (drawn gray, labeled u by the interpreter) and its chip_id is returned in
    the second list.
    """

    def one(r: dict[str, Any]) -> FetchedChip | None:
        try:
            return fetcher(float(r["lon"]), float(r["lat"]))
        except Exception:  # noqa: BLE001 - one bad chip must not stop the batch
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        got = list(pool.map(one, rows))
    failed = [str(r["chip_id"]) for r, g in zip(rows, got) if g is None]
    return [g or FetchedChip(None, None) for g in got], failed


# Rendering --------------------------------------------------------------------


def cell_box(px: int, size_m: float, inner_m: float) -> tuple[int, int, int, int]:
    """Inclusive pixel box (x0, y0, x1, y1) of a centered square of inner_m meters."""
    side = round(px * inner_m / size_m)
    lo = (px - side) // 2
    return lo, lo, lo + side - 1, lo + side - 1


def _decode(png: bytes | None, px: int) -> Image.Image:
    if png is None:
        return Image.new("RGB", (px, px), (128, 128, 128))
    img = Image.open(io.BytesIO(png)).convert("RGB")
    if img.size != (px, px):
        img = img.resize((px, px), Image.Resampling.BILINEAR)
    return img


def _outline(img: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    """Draws the outline just outside box, so the box interior stays visible."""
    x0, y0, x1, y1 = box
    ImageDraw.Draw(img).rectangle(
        [x0 - OUTLINE_W, y0 - OUTLINE_W, x1 + OUTLINE_W, y1 + OUTLINE_W], outline=OUTLINE_RGB, width=OUTLINE_W
    )
    return img


def render_naip(png: bytes | None) -> Image.Image:
    return _outline(_decode(png, NAIP_PX), cell_box(NAIP_PX, NAIP_M, CELL_M))


def render_s2(png: bytes | None) -> Image.Image:
    return _outline(_decode(png, S2_PX), cell_box(S2_PX, S2_M, NAIP_M))


def render_pair(chip: FetchedChip) -> Image.Image:
    """NAIP chip (left) and S2 context chip (right) side by side, no text."""
    h = max(NAIP_PX, S2_PX)
    img = Image.new("RGB", (NAIP_PX + GAP + S2_PX, h), (255, 255, 255))
    img.paste(render_naip(chip.naip_png), (0, 0))
    img.paste(render_s2(chip.s2_png), (NAIP_PX + GAP, 0))
    return img


def cell_origin(cell: int) -> tuple[int, int]:
    """Top-left pixel of montage cell 1..25 (row-major)."""
    r, c = divmod(cell - 1, GRID)
    w, h = NAIP_PX + GAP + S2_PX, max(NAIP_PX, S2_PX) + LABEL_H
    return PAD + c * (w + PAD), PAD + r * (h + PAD)


def montage_size() -> tuple[int, int]:
    w, h = NAIP_PX + GAP + S2_PX, max(NAIP_PX, S2_PX) + LABEL_H
    return PAD + GRID * (w + PAD), PAD + GRID * (h + PAD)


def _font() -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=20)
    except TypeError:
        return ImageFont.load_default()


def build_montage(pairs: Sequence[tuple[str, Image.Image]]) -> Image.Image:
    """Lays out up to 25 (chip_id, pair image) cells, chip_id printed under each."""
    if len(pairs) > PER_MONTAGE:
        raise ValueError(f"at most {PER_MONTAGE} chips per montage")
    img = Image.new("RGB", montage_size(), (255, 255, 255))
    draw, font = ImageDraw.Draw(img), _font()
    for i, (chip_id, pair) in enumerate(pairs, start=1):
        x, y = cell_origin(i)
        img.paste(pair, (x, y))
        draw.text((x + 2, y + max(NAIP_PX, S2_PX) + 3), chip_id, fill=(0, 0, 0), font=font)
    return img


# Export -----------------------------------------------------------------------


def export_montages(
    chipped: Sequence[dict[str, Any]],
    fetcher: Fetcher,
    out_dir: str | pathlib.Path = DEFAULT_OUT,
    *,
    prefix: str = "montage",
    workers: int = 8,
    singles: bool = True,
) -> dict[str, Any]:
    """Writes montages, chips_index.csv, answer_sheet.csv, and single chips.

    Writes only chip_id, montage file, cell, and naip_date. Nothing else from
    the rows reaches out_dir.

    Returns:
      {"montages": [...paths], "index": path, "answers": path,
       "n_chips": int, "failed": [chip_id, ...]}
    """
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    fetched, failed = fetch_all(chipped, fetcher, workers)
    if singles:
        (out / "single").mkdir(exist_ok=True)
    index_rows: list[dict[str, Any]] = []
    montages: list[pathlib.Path] = []
    for m in range(math.ceil(len(chipped) / PER_MONTAGE)):
        lo = m * PER_MONTAGE
        batch = list(zip(chipped[lo : lo + PER_MONTAGE], fetched[lo : lo + PER_MONTAGE]))
        name = f"{prefix}_{m + 1:03d}.png"
        pairs = []
        for cell, (row, chip) in enumerate(batch, start=1):
            pair = render_pair(chip)
            chip_id = str(row["chip_id"])
            if singles:
                pair.save(out / "single" / f"{chip_id}.png")
            pairs.append((chip_id, pair))
            index_rows.append({"chip_id": chip_id, "montage": name, "cell": cell, "naip_date": chip.naip_date})
        build_montage(pairs).save(out / name)
        montages.append(out / name)
    index = out / f"{prefix}_chips_index.csv" if prefix != "montage" else out / "chips_index.csv"
    answers = out / f"{prefix}_answer_sheet.csv" if prefix != "montage" else out / "answer_sheet.csv"
    with index.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["chip_id", "montage", "cell", "naip_date"])
        w.writeheader()
        w.writerows(index_rows)
    with answers.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["chip_id", "label"])
        w.writerows([r["chip_id"], ""] for r in index_rows)
    (out / "INSTRUCTIONS.txt").write_text(INSTRUCTIONS, encoding="utf-8")
    return {"montages": montages, "index": index, "answers": answers, "n_chips": len(index_rows), "failed": failed}


def export_chips(
    points: Sequence[dict[str, Any]],
    fetcher: Fetcher,
    seed: int,
    out_dir: str | pathlib.Path = DEFAULT_OUT,
    key_path: str | pathlib.Path = DEFAULT_KEY,
    *,
    shuffle: bool = True,
    prefix: str = "montage",
    exclude: Iterable[str] = (),
    workers: int = 8,
    singles: bool = True,
) -> dict[str, Any]:
    """assign_chip_ids, then write the key outside out_dir, then export_montages.

    Sample points: shuffle=True. Hard-negative candidates: shuffle=False with a
    distinct prefix (e.g. "hn_y2024_n20_s0") and the used ids in exclude.

    Returns the export_montages summary plus "key" (path) and "chipped" (rows).
    """
    out, key = pathlib.Path(out_dir), pathlib.Path(key_path)
    _check_key_outside(key, out)
    chipped, key_rows = assign_chip_ids(points, seed, shuffle=shuffle, exclude=exclude)
    write_key(key_rows, key)
    summary = export_montages(chipped, fetcher, out, prefix=prefix, workers=workers, singles=singles)
    return {**summary, "key": key, "chipped": chipped}


def export_repeat(
    chipped: Sequence[dict[str, Any]],
    fetcher: Fetcher,
    seed: int,
    out_dir: str | pathlib.Path = DEFAULT_OUT,
    key_path: str | pathlib.Path = DEFAULT_REPEAT_KEY,
    *,
    frac: float = 0.10,
    prefix: str = "repeat",
    exclude: Iterable[str] = (),
    workers: int = 8,
    singles: bool = True,
) -> dict[str, Any]:
    """Seeded 10% repeat set in a new shuffled montage with new chip_ids."""
    out, key = pathlib.Path(out_dir), pathlib.Path(key_path)
    _check_key_outside(key, out)
    rep, key_rows = repeat_set(chipped, seed, frac, exclude=exclude)
    write_key(key_rows, key)
    summary = export_montages(rep, fetcher, out, prefix=prefix, workers=workers, singles=singles)
    return {**summary, "key": key, "chipped": rep}


# Labels back -------------------------------------------------------------------


def read_answer_sheet(path: str | pathlib.Path, *, allow_blank: bool = False) -> dict[str, str]:
    """chip_id -> label. Raises on labels outside {1, 0, u} or duplicate ids."""
    out: dict[str, str] = {}
    with pathlib.Path(path).open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            cid, lab = r["chip_id"].strip(), (r.get("label") or "").strip().lower()
            if cid in out:
                raise ValueError(f"duplicate chip_id {cid}")
            if lab not in LABELS and not (allow_blank and lab == ""):
                raise ValueError(f"chip {cid}: label {lab!r} not in {LABELS}")
            out[cid] = lab
    return out


def join_labels(key: dict[str, str], answers: dict[str, str]) -> dict[str, str]:
    """point_id -> label. Every keyed chip must have an answer."""
    missing = sorted(set(key) - set(answers))
    if missing:
        raise ValueError(f"{len(missing)} chips have no label, first {missing[:3]}")
    return {key[c]: answers[c] for c in key}
