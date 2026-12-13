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
"""Pulls Earth Engine pixels into numpy arrays on an exact grid, with a disk cache.

ee.data.computePixels returns raw values on the grid we ask for, so the
matplotlib overlays (boundaries, points, scale bars) line up pixel for pixel.
Arrays are cached as .npy files keyed by name, so figures re-render offline.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np

from geo import Grid

CACHE = Path(os.environ.get("VIZ_CACHE", Path(__file__).parent / ".cache"))
_CACHE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _build_gcloud_credentials():
    """Thin refresh wrapper around `gcloud auth print-access-token`."""
    import google.oauth2.credentials

    gcloud = shutil.which("gcloud") or "gcloud"

    class _Creds(google.oauth2.credentials.Credentials):
        def refresh(self, _request):
            self.token = subprocess.check_output(
                [gcloud, "auth", "print-access-token"], text=True, timeout=60
            ).strip()

    tok = subprocess.check_output(
        [gcloud, "auth", "print-access-token"], text=True, timeout=60
    ).strip()
    return _Creds(token=tok)


def init(project: str | None = None) -> None:
    import ee

    proj = project or os.environ.get("EE_PROJECT")
    if os.environ.get("EE_USE_GCLOUD_TOKEN") == "1":
        ee.Initialize(credentials=_build_gcloud_credentials(), project=proj)
        return
    try:
        ee.Initialize(project=proj)
    except Exception:
        ee.Initialize(credentials=_build_gcloud_credentials(), project=proj)


def fetch(name: str, image, grid: Grid, refresh: bool = False) -> np.ndarray:
    """Returns an (H, W) or (H, W, B) float array for image on grid.

    Masked pixels come back as NaN. image is an ee.Image, or None to read only
    from the cache.
    """
    if not _CACHE_KEY_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid cache key: {name!r}")
    cache_root = CACHE.resolve()
    path = (cache_root / f"{name}.npy").resolve()
    if not path.is_relative_to(cache_root):
        raise ValueError(f"cache path escapes CACHE root: {name!r}")
    if path.exists() and not refresh:
        return np.load(path)
    if image is None:
        raise FileNotFoundError(path)
    import ee
    img = ee.Image(image)
    # Unmask to a sentinel so masked pixels survive the NUMPY transfer.
    sentinel = -9999
    req = {
        "expression": img.toFloat().unmask(sentinel, False),
        "fileFormat": "NUMPY_NDARRAY",
        "grid": grid.ee_grid(),
    }
    try:
        bands = img.bandNames().getInfo()
        arr = ee.data.computePixels(req)
    except Exception as exc:
        if "401" not in str(exc) and "UNAUTHENTICATED" not in str(exc):
            raise
        init()
        bands = img.bandNames().getInfo()
        arr = ee.data.computePixels(req)
    out = np.stack([arr[b].astype("float32") for b in bands], axis=-1)
    out[out == sentinel] = np.nan
    if out.shape[-1] == 1:
        out = out[..., 0]
    CACHE.mkdir(parents=True, exist_ok=True)
    np.save(path, out)
    return out


def stretch(rgb: np.ndarray, lo: float, hi: float, gamma: float = 1.0) -> np.ndarray:
    out = np.clip((rgb - lo) / (hi - lo), 0, 1)
    if gamma != 1.0:
        out = out ** (1 / gamma)
    return np.nan_to_num(out, nan=1.0)
