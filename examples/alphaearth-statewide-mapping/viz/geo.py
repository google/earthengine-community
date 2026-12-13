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
"""Geometry helpers: state-fitted Albers projection, Census shapes, raster grids.

Boundaries come from the US Census Bureau cartographic boundary files
(cb_2018, 1:5,000,000), which match the GEOIDs in TIGER/2018/Counties in the
Earth Engine catalog. They are public domain.
"""

from __future__ import annotations

import io
import re
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import requests
import shapefile  # pyshp
from pyproj import CRS, Transformer
from shapely.geometry import box, shape
import shapely

CENSUS_URL = "https://www2.census.gov/geo/tiger/GENZ2018/shp/{name}.zip"
_SHAPEFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ALLOWED_SHP_EXTS = {".shp", ".shx", ".dbf", ".prj", ".cpg", ".xml"}


def _safe_extract_shapefile(zip_bytes: bytes, dest: Path) -> None:
    dest_resolved = dest.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_path = Path(info.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"unsafe zip member path: {info.filename!r}")
            if member_path.suffix.lower() not in _ALLOWED_SHP_EXTS:
                continue
            target = (dest_resolved / member_path).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"zip member escapes target dir: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))


def _ensure_shapefile(cache: Path, name: str) -> Path:
    if not _SHAPEFILE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid Census shapefile name: {name!r}")
    dest = cache / name
    shp = dest / f"{name}.shp"
    if not shp.exists():
        url = CENSUS_URL.format(name=name)
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "www2.census.gov":
            raise ValueError(f"refusing unexpected Census URL: {url!r}")
        resp = requests.get(url, timeout=60, allow_redirects=False)
        resp.raise_for_status()
        _safe_extract_shapefile(resp.content, dest)
    return shp


def read_shapes(cache: Path, name: str, statefp: str):
    """Returns [(record_dict, shapely_geom_lonlat)] for one state."""
    rd = shapefile.Reader(str(_ensure_shapefile(cache, name)))
    fields = [f[0] for f in rd.fields[1:]]
    out = []
    for sr in rd.iterShapeRecords():
        rec = dict(zip(fields, sr.record))
        if rec["STATEFP"] == statefp:
            out.append((rec, shape(sr.shape.__geo_interface__)))
    return out


def state_albers(geom_lonlat) -> CRS:
    """Albers equal-area fitted to a state (parallels at 1/6 and 5/6 of its span)."""
    minx, miny, maxx, maxy = geom_lonlat.bounds
    span = maxy - miny
    return CRS.from_proj4(
        f"+proj=aea +lat_1={miny + span / 6:.4f} +lat_2={maxy - span / 6:.4f} "
        f"+lat_0={(miny + maxy) / 2:.4f} +lon_0={(minx + maxx) / 2:.4f} "
        "+x_0=0 +y_0=0 +datum=WGS84 +units=m +no_defs")


def project(geom, crs: CRS):
    tr = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    return shapely.transform(geom, lambda x, y: tr.transform(x, y), interleaved=False)


@dataclass
class Grid:
    """A north-up raster grid in a projected CRS."""
    crs: CRS
    x0: float      # left edge (m)
    y0: float      # top edge (m)
    scale: float   # meters per pixel
    width: int
    height: int

    @property
    def extent(self):
        """(left, right, bottom, top) for matplotlib imshow."""
        return (self.x0, self.x0 + self.width * self.scale,
                self.y0 - self.height * self.scale, self.y0)

    def ee_grid(self) -> dict:
        return {
            "dimensions": {"width": self.width, "height": self.height},
            "affineTransform": {"scaleX": self.scale, "shearX": 0,
                                "translateX": self.x0, "shearY": 0,
                                "scaleY": -self.scale, "translateY": self.y0},
            "crsWkt": self.crs.to_wkt(version="WKT1_GDAL"),
        }

    def bbox_geom(self):
        l, r, b, t = self.extent
        return box(l, b, r, t)


def grid_for(geom_proj, crs: CRS, width_px: int, pad_frac: float = 0.03) -> Grid:
    """Grid that covers a projected geometry with a small margin."""
    minx, miny, maxx, maxy = geom_proj.bounds
    pad = pad_frac * max(maxx - minx, maxy - miny)
    minx, miny, maxx, maxy = minx - pad, miny - pad, maxx + pad, maxy + pad
    scale = (maxx - minx) / width_px
    height = int(np.ceil((maxy - miny) / scale))
    return Grid(crs, minx, maxy, scale, width_px, height)


def grid_for_lonlat_box(lon0, lat0, lon1, lat1, crs: CRS, width_px: int) -> Grid:
    return grid_for(project(box(lon0, lat0, lon1, lat1), crs), crs, width_px, 0.0)


def plot_geom(ax, geom, **kw):
    """Draws polygon outlines (and optional fill) of a shapely geometry."""
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MPath
    polys = getattr(geom, "geoms", [geom])
    for p in polys:
        verts, codes = [], []
        for ring in [p.exterior, *p.interiors]:
            xy = np.asarray(ring.coords)
            verts.extend(xy)
            codes.extend([MPath.MOVETO] + [MPath.LINETO] * (len(xy) - 2) + [MPath.CLOSEPOLY])
        ax.add_patch(PathPatch(MPath(np.asarray(verts), codes), **kw))


def nice_scalebar_km(width_m: float) -> int:
    """Picks a round scale-bar length near 1/5 of the map width."""
    target = width_m / 5 / 1000
    for v in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500):
        if v >= target * 0.7:
            return v
    return 1000


def scalebar(ax, grid_extent, color="#202124", loc=(0.05, 0.05), fontsize=9.5,
             halo: str | None = None):
    import matplotlib.patheffects as pe
    left, right, bottom, top = grid_extent
    km = nice_scalebar_km(right - left)
    x = left + loc[0] * (right - left)
    y = bottom + loc[1] * (top - bottom)
    eff = [pe.withStroke(linewidth=2.5, foreground=halo)] if halo else None
    ax.plot([x, x + km * 1000], [y, y], color=color, lw=2.2, solid_capstyle="butt",
            path_effects=eff, zorder=8)
    ax.text(x + km * 500, y + 0.015 * (top - bottom), f"{km} km", ha="center",
            va="bottom", fontsize=fontsize, color=color, fontweight="medium",
            path_effects=eff, zorder=8)
