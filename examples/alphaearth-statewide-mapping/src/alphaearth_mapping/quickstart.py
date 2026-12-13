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
"""Map your own feature from labeled points: the short path.

    python -m alphaearth_mapping.quickstart --points examples/nc_solar_demo_points.geojson \
        --state-fips 37 --year 2024 --project YOUR_PROJECT_ID --out results/quickstart \
        [--preview=-77.56,36.44,-77.45,36.53] [--export-asset projects/.../assets/my_map]

The points file holds Point features with a `label` property: 1 on the feature
and 0 on optional counter-examples. The default method (`pu_linear`) fits an L2
logistic regression against 2,000 random background pixels sampled across the
state, then scores every 10 m pixel with a single linear dot product at the
label-free P >= 0.50 cutoff. Pass `--method centroid` to run the cosine-centroid
baseline instead. The script never scores coarser (averaged) embeddings.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from collections.abc import Sequence
from typing import Any

from alphaearth_mapping import examples as ex
from alphaearth_mapping import export


def read_points(path: str | pathlib.Path, *, require_negatives: bool = False) -> list[dict[str, Any]]:
    """Rows with pid, lon, lat, label from a GeoJSON of Point features."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    rows = []
    for i, feat in enumerate(data["features"]):
        if feat["geometry"]["type"] != "Point":
            raise ValueError(f"feature {i} is not a Point")
        label = int(feat["properties"]["label"])
        if label not in (0, 1):
            raise ValueError(f"feature {i} label must be 0 or 1")
        lon, lat = feat["geometry"]["coordinates"][:2]
        rows.append({"pid": f"q{i}", "lon": float(lon), "lat": float(lat), "label": label})
    n_pos = sum(r["label"] for r in rows)
    if n_pos < 2:
        raise ValueError("need at least 2 positive points")
    if require_negatives and n_pos == len(rows):
        raise ValueError("need at least 2 positive and 1 negative points")
    return rows


def fit(rows_with_vectors: Sequence[dict[str, Any]], bands: Sequence[str]) -> dict[str, Any]:
    """Centroid and LOO threshold from rows that carry embedding bands."""
    pos = [[r[b] for b in bands] for r in rows_with_vectors if r["label"] == 1]
    neg = [[r[b] for b in bands] for r in rows_with_vectors if r["label"] == 0]
    if len(pos) < 2 or not neg:
        raise ValueError("centroid method requires at least 2 positive and 1 negative points")
    loo = ex.loo_threshold(pos, neg)
    return {
        "method": "centroid",
        "centroid": ex.centroid(pos),
        "threshold": loo["threshold"],
        "separable": loo["separable"],
        "youden_j": loo["j"],
        "n_pos": len(pos),
        "n_neg": len(neg),
    }


def fit_pu_linear(
    rows_with_vectors: Sequence[dict[str, Any]],
    bg_rows: Sequence[dict[str, Any]],
    bands: Sequence[str],
    c: float = 50.0,
) -> dict[str, Any]:
    """Positive-unlabeled L2 logistic regression on 64-D embeddings."""
    import numpy as np  # pylint: disable=import-outside-toplevel
    from sklearn.linear_model import LogisticRegression  # pylint: disable=import-outside-toplevel

    pos = [[r[b] for b in bands] for r in rows_with_vectors if r["label"] == 1]
    hard = [[r[b] for b in bands] for r in rows_with_vectors if r["label"] == 0]
    bg = [[r[b] for b in bands] for r in bg_rows]
    if len(pos) < 2 or not (bg or hard):
        raise ValueError("need at least 2 positive points and background or negative points")
    x = np.asarray(pos + hard + bg, dtype=np.float64)
    y = np.array([1] * len(pos) + [0] * (len(hard) + len(bg)), dtype=np.int32)
    clf = LogisticRegression(C=c, max_iter=1000, solver="lbfgs").fit(x, y)
    return {
        "method": "pu_linear",
        "weights": [float(v) for v in clf.coef_[0]],
        "bias": float(clf.intercept_[0]),
        "threshold": 0.5,
        "c": float(c),
        "n_pos": len(pos),
        "n_neg_user": len(hard),
        "n_bg": len(bg),
    }


def parse_box(text: str) -> list[float]:
    box = [float(v) for v in text.split(",")]
    if len(box) != 4 or box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError("box must be west,south,east,north")
    return box


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--points", required=True)
    parser.add_argument("--state-fips", required=True)
    parser.add_argument("--year", type=int, default=2024)
    parser.add_argument("--project", default=os.environ.get("EE_PROJECT"))
    parser.add_argument("--method", choices=("pu_linear", "centroid"), default="pu_linear")
    parser.add_argument("--n-bg", type=int, default=2000, help="random statewide background pixels for pu_linear")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default="results/quickstart")
    parser.add_argument("--preview", default=None, help="west,south,east,north box for a 10 m PNG")
    parser.add_argument("--export-asset", default=None, help="start a statewide 10 m export to this asset ID")
    parser.add_argument("--gcloud-token", action="store_true")
    args = parser.parse_args(argv)
    if not 2017 <= args.year <= 2024:
        raise SystemExit("AlphaEarth annual layers cover 2017 to 2024")
    rows = read_points(args.points)

    import ee  # pylint: disable=import-outside-toplevel

    from alphaearth_mapping import ee_protocol as ep  # pylint: disable=import-outside-toplevel

    ep.init(args.project, gcloud_token=args.gcloud_token)
    region = ep.state(str(args.state_fips).zfill(2))
    emb = ep.embeddings(args.year, region)
    sampled = [r for r in ep.sample_points(emb, rows, ep.BANDS) if all(r.get(b) is not None for b in ep.BANDS)]
    if args.method == "pu_linear":
        bg_pts = ee.FeatureCollection.randomPoints(region, args.n_bg, args.seed)
        bg_fc = emb.sampleRegions(collection=bg_pts, scale=ep.SCALE, tileScale=4, geometries=False)
        bg_rows = [f["properties"] for f in bg_fc.getInfo()["features"] if all(f["properties"].get(b) is not None for b in ep.BANDS)]
        model = fit_pu_linear(sampled, bg_rows, ep.BANDS)
        score = ep.linear_score(emb, model["weights"], model["bias"])
    else:
        model = fit(sampled, ep.BANDS)
        score = ep.centroid_score(emb, model["centroid"])
    model.update(year=args.year, state_fips=str(args.state_fips).zfill(2), n_points_no_data=len(rows) - len(sampled))
    out = pathlib.Path(args.out)
    export.write_json(out / "model.json", model)
    feature_map = score.gte(model["threshold"]).selfMask().rename("feature")
    if args.preview:
        w, s, e, n = parse_box(args.preview)
        box = ee.Geometry.Rectangle([w, s, e, n], proj=None, geodesic=False)
        # The box is small, so 1024 px stays close to 10 m and scoring stays native.
        url = feature_map.visualize(palette=["FFB000"]).getThumbURL({"region": box, "dimensions": 1024, "crs": ep.CRS, "format": "png"})
        export.download(url, out / "preview.png")
    if args.export_asset:
        task = ep.export_image(feature_map.toByte().unmask(0).clip(region), args.export_asset, region, "mode", {"threshold": model["threshold"]})
        print(f"started export task {task.id}")
    print(json.dumps({k: v for k, v in model.items() if k not in ("centroid", "weights")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
