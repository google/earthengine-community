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
"""Earth Engine building blocks for the statewide solar protocol (method.md).

Hard invariants (method.md 2.1):
  * Every reduction and export runs in EPSG:5070 on a 10 m grid aligned to
    multiples of 10 m (crsTransform [10, 0, 0, 0, -10, 0]).
  * Scores are computed from native 10 m embeddings. Nothing here reduces an
    embedding image at a coarser scale.
"""

from __future__ import annotations

import datetime
import json
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from typing import Any

import ee

EMBEDDING = "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL"
BANDS = [f"A{i:02d}" for i in range(64)]
CRS = "EPSG:5070"
TRANSFORM = [10, 0, 0, 0, -10, 0]
SCALE = 10
STATES = "TIGER/2018/States"
COUNTIES = "TIGER/2018/Counties"
NLCD = "USGS/NLCD_RELEASES/2021_REL/NLCD"
S2 = "COPERNICUS/S2_SR_HARMONIZED"
CS_PLUS = "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED"
S2_BANDS = ["B2", "B3", "B4", "B5", "B6", "B7", "B8", "B8A", "B11", "B12"]
MAX_PIXELS = 1e13
TILE_SCALE = 4


def init(project: str, gcloud_token: bool = False) -> None:
    """Initializes Earth Engine.

    Args:
      project: Google Cloud project registered for Earth Engine.
      gcloud_token: Use `gcloud auth print-access-token` (user login) and
        re-read it before it expires, for long sweeps. Otherwise use the
        default Earth Engine credentials.
    """
    if not project or project == "YOUR_PROJECT_ID":
        raise ValueError("pass --project or set EE_PROJECT")
    if gcloud_token:
        ee.Initialize(credentials=gcloud_credentials(), project=project)
    else:
        ee.Initialize(project=project)


def _gcloud_token() -> tuple[str, Any]:
    gcloud = shutil.which("gcloud") or "gcloud"
    token = subprocess.run(
        [gcloud, "auth", "print-access-token"], check=True, capture_output=True, text=True, timeout=60
    ).stdout.strip()
    # Tokens last about 60 minutes. Refresh after 45 to stay clear of expiry.
    expiry = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=45)
    return token, expiry


def gcloud_credentials():
    """OAuth credentials that re-read the gcloud user token when it expires."""
    from google.oauth2 import credentials as oauth

    token, expiry = _gcloud_token()

    def refresh_handler(_request, _scopes):
        return _gcloud_token()

    return oauth.Credentials(token=token, expiry=expiry, refresh_handler=refresh_handler)


def proj() -> ee.Projection:
    return ee.Projection(CRS, TRANSFORM)


def region_kwargs() -> dict[str, Any]:
    """Shared keyword arguments that pin a reduction to the 10 m grid."""
    return {"crs": CRS, "crsTransform": TRANSFORM, "maxPixels": MAX_PIXELS, "tileScale": TILE_SCALE}


# Domain and reference -------------------------------------------------------


def state(fips: str) -> ee.Geometry:
    return ee.Feature(ee.FeatureCollection(STATES).filter(ee.Filter.eq("STATEFP", fips)).first()).geometry()


def counties(fips: str) -> ee.FeatureCollection:
    return ee.FeatureCollection(COUNTIES).filter(ee.Filter.eq("STATEFP", fips))


def nlcd_2021() -> ee.Image:
    return ee.Image(ee.ImageCollection(NLCD).filter(ee.Filter.eq("system:index", "2021")).first())


def domain(fips: str) -> ee.Image:
    """1 inside the state and off open water (NLCD 2021 class 11), masked elsewhere."""
    land = nlcd_2021().select("landcover").neq(11)
    return ee.Image(1).byte().clip(state(fips)).updateMask(land).rename("domain")


def paint(fc: ee.FeatureCollection) -> ee.Image:
    """1 at pixel centers inside any polygon, 0 elsewhere (unmasked)."""
    return ee.Image(0).byte().paint(fc, 1).rename("v")


def buffered(fc: ee.FeatureCollection, meters: float) -> ee.FeatureCollection:
    return fc.map(lambda f: ee.Feature(f).buffer(meters, 1))


def buffer_mask(mask: ee.Image, meters: float) -> ee.Image:
    """1 where a pixel is within `meters` of a 1-pixel in `mask` (EPSG:5070 10 m).

    Uses fastDistanceTransform on the raster instead of vector polygon
    buffering, which is orders of magnitude cheaper at 10 m over 760 polygons.
    """
    neighborhood = max(32, int(meters / SCALE) + 8)
    dist_px = mask.unmask(0).fastDistanceTransform(neighborhood, "pixels", "squared_euclidean").sqrt()
    return dist_px.multiply(SCALE).lte(meters).reproject(proj())


def reference(polys: ee.FeatureCollection, year: int, dom: ee.Image) -> dict[str, ee.Image]:
    """Reference layers for map year Y (method.md Section 3).

    Returns dict with:
      ref: 1 inside polygons with p_year <= Y-1, 0 outside all polygons,
        masked outside the domain and in the excluded set.
      edge: 1 in the 1-pixel band on each side of each ref polygon boundary.
      excluded: 1 inside polygons with p_year in {Y, Y+1} buffered 100 m.
    """
    pos = paint(polys.filter(ee.Filter.lte("p_year", year - 1))).reproject(proj())
    excl_raw = paint(polys.filter(ee.Filter.inList("p_year", [year, year + 1]))).reproject(proj())
    excl = buffer_mask(excl_raw, 100.0)
    fmax = pos.focalMax(1, "square", "pixels")
    fmin = pos.focalMin(1, "square", "pixels")
    edge = fmax.neq(fmin).rename("edge")
    ref = pos.rename("ref").updateMask(dom).updateMask(excl.Not())
    return {"ref": ref, "edge": edge, "excluded": excl.rename("excluded")}


def far_from_polygons(polys: ee.FeatureCollection, meters: float) -> ee.Image:
    """1 where a pixel is more than `meters` from every polygon of any year."""
    return buffer_mask(paint(polys).reproject(proj()), meters).Not().rename("far")


def sweep_grid() -> ee.Image:
    """1 on the 1-in-9 systematic subsample: floor(x/10) % 3 == 0 and floor(y/10) % 3 == 0."""
    xy = ee.Image.pixelCoordinates(proj())
    gx = xy.select("x").divide(SCALE).floor().mod(3).eq(0)
    gy = xy.select("y").divide(SCALE).floor().mod(3).eq(0)
    return gx.And(gy).rename("grid")


# Features --------------------------------------------------------------------


def embeddings(year: int, region: ee.Geometry) -> ee.Image:
    return (
        ee.ImageCollection(EMBEDDING)
        .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
        .filterBounds(region)
        .mosaic()
        .select(BANDS)
    )


def s2_median(year: int, region: ee.Geometry, cs_min: float = 0.60) -> ee.Image:
    """Annual Sentinel-2 median with Cloud Score+ masking (baseline B1)."""
    cs = ee.ImageCollection(CS_PLUS)
    col = (
        ee.ImageCollection(S2)
        .filterBounds(region)
        .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
        .linkCollection(cs, ["cs_cdf"])
        .map(lambda img: img.updateMask(img.select("cs_cdf").gte(cs_min)))
    )
    return col.select(S2_BANDS).median().toInt16()


def unit_norm_sample(year: int, region: ee.Geometry, n: int, seed: int, scale: int) -> list[float]:
    """Embedding vector norms at n random points, reduced at `scale` meters.

    At 10 m the norms must be 1 within 1e-3. At coarser scales Earth Engine
    reads averaged pyramid levels, and the norms drop below 1.
    """
    emb = embeddings(year, region)
    norm = emb.pow(2).reduce(ee.Reducer.sum()).sqrt().rename("norm")
    pts = ee.FeatureCollection.randomPoints(region, n, seed)
    vals = norm.reduceRegions(pts, ee.Reducer.first(), scale=scale, crs=CRS).aggregate_array("first")
    return [float(v) for v in vals.getInfo() if v is not None]


def sample_points(image: ee.Image, rows: Sequence[dict[str, Any]], props: Sequence[str]) -> list[dict[str, Any]]:
    """Reads image bands at client points on the 10 m grid. Keeps the row order.

    Rows need lon, lat, and a unique 'pid'.
    """
    fc = ee.FeatureCollection(
        [ee.Feature(ee.Geometry.Point([r["lon"], r["lat"]]), {"pid": r["pid"]}) for r in rows]
    )
    out = image.reduceRegions(fc, ee.Reducer.first().forEachBand(image), crs=CRS, crsTransform=TRANSFORM).getInfo()
    by_pid = {f["properties"]["pid"]: f["properties"] for f in out["features"]}
    result = []
    for r in rows:
        p = by_pid.get(r["pid"], {})
        result.append({**r, **{k: p.get(k) for k in props}})
    return result


# Models ----------------------------------------------------------------------


def centroid_score(emb: ee.Image, vector: Sequence[float]) -> ee.Image:
    """Cosine similarity to a unit centroid: dot(e, c)."""
    c = ee.Image.constant(list(vector)).rename(BANDS)
    return emb.multiply(c).reduce(ee.Reducer.sum()).reproject(proj())


def linear_score(features: ee.Image, weights: Sequence[float], bias: float, bands: Sequence[str] = BANDS) -> ee.Image:
    """Logistic probability sigmoid(dot(w, e) + b) for M4 pu_linear (method.md v1.3)."""
    w = ee.Image.constant(list(weights)).rename(list(bands))
    logit = features.select(list(bands)).multiply(w).reduce(ee.Reducer.sum()).add(float(bias))
    # Clamp logit to [-40, 40] to avoid exp overflow, matching sweep_offline.sigmoid.
    prob = logit.clamp(-40, 40).multiply(-1).exp().add(1).pow(-1)
    return prob.reproject(proj())


def train_fc(rows: Sequence[dict[str, Any]], bands: Sequence[str]) -> ee.FeatureCollection:
    return ee.FeatureCollection(
        [ee.Feature(None, {**{b: float(r[b]) for b in bands}, "label": int(r["label"])}) for r in rows]
    )


def classifier(method: str, seed: int) -> ee.Classifier:
    if method == "knn":
        return ee.Classifier.smileKNN(k=3, searchMethod="AUTO", metric="EUCLIDEAN").setOutputMode("PROBABILITY")
    if method in ("rf", "rf_s2"):
        return ee.Classifier.smileRandomForest(
            numberOfTrees=100, minLeafPopulation=1, bagFraction=0.5, seed=seed
        ).setOutputMode("PROBABILITY")
    raise ValueError(method)


def prob_score(features: ee.Image, rows: Sequence[dict[str, Any]], bands: Sequence[str], method: str, seed: int) -> ee.Image:
    trained = classifier(method, seed).train(train_fc(rows, bands), "label", list(bands))
    return features.select(list(bands)).classify(trained).rename("score").reproject(proj())


def score_image(
    method: str,
    features: ee.Image,
    model: dict[str, Any],
    bands: Sequence[str],
) -> tuple[ee.Image, ee.Image]:
    """(score, pred) for one trained model. pred = score >= threshold."""
    if method == "centroid":
        score = centroid_score(features, model["centroid"])
    elif method in ("pu_linear", "pu_linear_s2"):
        score = linear_score(features, model["weights"], model["bias"], bands)
    else:
        score = prob_score(features, model["rows"], bands, method, model["seed"])
    return score.rename("score"), score.gte(model["threshold"]).rename("pred").toByte()


def mmu(pred: ee.Image, min_px: int = 50) -> ee.Image:
    """Removes 8-connected components smaller than min_px pixels."""
    count = pred.selfMask().connectedPixelCount(min_px, True).reproject(proj())
    return pred.And(count.gte(min_px).unmask(0)).rename("pred").toByte()


def leakage_mask(polys: ee.FeatureCollection, case_ids: Sequence[int], neg_rows: Sequence[dict[str, Any]], disc_m: float) -> ee.Image:
    """1 where a pixel must be dropped from evaluation for this run."""
    fac = paint(polys.filter(ee.Filter.inList("case_id", list(case_ids))))
    pts = ee.FeatureCollection([ee.Feature(ee.Geometry.Point([r["lon"], r["lat"]]).buffer(disc_m, 1)) for r in neg_rows])
    disc = paint(pts)
    return fac.Or(disc).reproject(proj()).rename("leak")


# Census reductions -------------------------------------------------------------


def census_feature(
    bands: dict[str, ee.Image],
    region: ee.Geometry,
    hist_specs: dict[str, tuple[float, float, int]] | None = None,
    score_bands: dict[str, ee.Image] | None = None,
) -> ee.Feature:
    """One feature with JSON-encoded histograms as string properties.

    bands: name -> code image (2 * pred + ref), already masked to the
      evaluation set. Reduced with frequencyHistogram.
    score_bands: name -> masked continuous score. Reduced with fixedHistogram
      using hist_specs[name] = (min, max, bins).
    """
    img = ee.Image.cat([b.rename(name) for name, b in bands.items()])
    freq = img.reduceRegion(ee.Reducer.frequencyHistogram(), region, **region_kwargs())
    props = {"kind": "census", "freq_json": ee.String.encodeJSON(freq)}
    if score_bands:
        hists = {}
        for name, simg in score_bands.items():
            lo, hi, nb = hist_specs[name]
            h = simg.rename("s").reduceRegion(ee.Reducer.fixedHistogram(lo, hi, nb), region, **region_kwargs())
            hists[name] = h.get("s")
        props["hist_json"] = ee.String.encodeJSON(ee.Dictionary(hists))
    return ee.Feature(None, props)


def fp_candidates(
    pred: ee.Image,
    ref: ee.Image,
    far: ee.Image,
    region: ee.Geometry,
    n: int,
    seed: int,
    tag: dict[str, Any],
) -> ee.FeatureCollection:
    """Up to n false-positive pixels (pred 1, ref 0, far from any polygon)."""
    fp = pred.eq(1).And(ref.eq(0)).And(far).rename("fp").selfMask()
    pts = fp.stratifiedSample(
        numPoints=0,
        classBand="fp",
        region=region,
        scale=SCALE,
        projection=proj(),
        seed=seed,
        classValues=[1],
        classPoints=[n],
        dropNulls=True,
        tileScale=TILE_SCALE,
        geometries=True,
    )
    return pts.map(lambda f: f.set({"kind": "fp_candidate", **tag}))


# Batch export helpers ----------------------------------------------------------
#
# Outputs go either to Earth Engine assets ("projects/.../assets/...") or to a
# Cloud Storage prefix ("gs://BUCKET/path"). With Cloud Storage, tables are
# GeoJSON files and rasters are Cloud Optimized GeoTIFFs read back with
# ee.Image.loadGeoTIFF. Fingerprints live in the names in both cases.

_GCS: dict[str, Any] = {"client": None, "project": None}


def set_gcs_project(project: str) -> None:
    _GCS["project"] = project


def _gcs_client():
    if _GCS["client"] is None:
        from google.cloud import storage  # pylint: disable=import-outside-toplevel

        _GCS["client"] = storage.Client(project=_GCS["project"], credentials=gcloud_credentials())
    return _GCS["client"]


def _split(path: str) -> tuple[str, str]:
    bucket, _, prefix = path[len("gs://") :].partition("/")
    return bucket, prefix


def gcs_blobs(path: str, suffix: str) -> list[str]:
    """Object names under a gs:// prefix that end with suffix, sorted."""
    bucket, prefix = _split(path)
    names = [b.name for b in _gcs_client().list_blobs(bucket, prefix=prefix)]
    pattern = re.compile(r"(-\d+)*" + re.escape(suffix))
    return sorted(n for n in names if pattern.fullmatch(n[len(prefix) :]))


def asset_exists(asset_id: str) -> bool:
    if asset_id.startswith("gs://"):
        return bool(gcs_blobs(asset_id, ".geojson") or gcs_blobs(asset_id, ".tif"))
    try:
        ee.data.getAsset(asset_id)
        return True
    except ee.EEException:
        return False


def ensure_folder(folder: str) -> None:
    if folder.startswith("gs://"):
        return
    if not asset_exists(folder):
        ee.data.createAsset({"type": "FOLDER"}, folder)


def _description(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.,:;-]", "_", path.rsplit("/", 1)[-1])[:100]


def export_table(fc: ee.FeatureCollection, asset_id: str) -> ee.batch.Task:
    if asset_id.startswith("gs://"):
        bucket, prefix = _split(asset_id)
        task = ee.batch.Export.table.toCloudStorage(
            collection=fc, description=_description(asset_id), bucket=bucket, fileNamePrefix=prefix, fileFormat="GeoJSON"
        )
    else:
        task = ee.batch.Export.table.toAsset(collection=fc, description=_description(asset_id), assetId=asset_id)
    task.start()
    return task


def export_image(image: ee.Image, asset_id: str, region: ee.Geometry, pyramiding: str = "mean", props: dict | None = None) -> ee.batch.Task:
    common = {"image": image, "description": _description(asset_id), "region": region, "crs": CRS, "crsTransform": TRANSFORM, "maxPixels": MAX_PIXELS}
    if asset_id.startswith("gs://"):
        bucket, prefix = _split(asset_id)
        task = ee.batch.Export.image.toCloudStorage(
            bucket=bucket, fileNamePrefix=prefix, fileFormat="GeoTIFF", formatOptions={"cloudOptimized": True}, **common
        )
    else:
        if props:
            common["image"] = image.set(props)
        task = ee.batch.Export.image.toAsset(assetId=asset_id, pyramidingPolicy={".default": pyramiding}, **common)
    task.start()
    return task


def load_image(asset_id: str, bands: Sequence[str]) -> ee.Image:
    """An exported raster as an ee.Image with the given band names.

    Cloud Storage exports may be split into several GeoTIFF shards, which are
    mosaicked. Reductions always pass the 10 m grid explicitly, so the mosaic's
    default projection never matters.
    """
    if not asset_id.startswith("gs://"):
        return ee.Image(asset_id).select(list(range(len(bands))), list(bands))
    bucket, _ = _split(asset_id)
    shards = gcs_blobs(asset_id, ".tif")
    if not shards:
        raise RuntimeError(f"no GeoTIFF under {asset_id}")
    images = [ee.Image.loadGeoTIFF(f"gs://{bucket}/{name}").rename(list(bands)) for name in shards]
    return images[0] if len(images) == 1 else ee.ImageCollection(images).mosaic().rename(list(bands))


def task_record(status: dict[str, Any]) -> dict[str, Any]:
    """runtime.csv row from an Earth Engine task status dict."""
    start = status.get("start_timestamp_ms")
    end = status.get("update_timestamp_ms")
    return {
        "task": status.get("id"),
        "description": status.get("description"),
        "state": status.get("state"),
        "start_utc": _iso(start),
        "end_utc": _iso(end),
        "wall_s": (end - start) / 1000 if start and end else None,
        "eecu_s": status.get("batch_eecu_usage_seconds"),
    }


def _iso(ms: int | None) -> str | None:
    if not ms:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def read_table(asset_id: str) -> list[dict[str, Any]]:
    """All features of a small table, with *_json string properties decoded."""
    if asset_id.startswith("gs://"):
        bucket, _ = _split(asset_id)
        names = gcs_blobs(asset_id, ".geojson")
        features = []
        for name in names:
            text = _gcs_client().bucket(bucket).blob(name).download_as_text()
            features += json.loads(text)["features"]
        info = {"features": features}
    else:
        info = ee.FeatureCollection(asset_id).getInfo()
    out = []
    for f in info["features"]:
        props = dict(f.get("properties") or {})
        for k in list(props):
            if k.endswith("_json") and isinstance(props[k], str):
                props[k[:-5]] = json.loads(props.pop(k))
        if f.get("geometry") and f["geometry"].get("type") == "Point":
            props["lon"], props["lat"] = f["geometry"]["coordinates"][:2]
        out.append(props)
    return out
