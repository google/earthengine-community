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
# The core of the method as shown in the blog post (positive-unlabeled linear model).
import ee
from sklearn.linear_model import LogisticRegression
ee.Initialize(project="YOUR_PROJECT_ID")
nc = ee.FeatureCollection("TIGER/2018/States").filter(ee.Filter.eq("STATEFP", "37")).geometry()
emb = (ee.ImageCollection("GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL")
       .filterDate("2024-01-01", "2025-01-01").filterBounds(nc).mosaic())
bands = emb.bandNames().getInfo()
pts = emb.sampleRegions(ee.FeatureCollection("projects/YOUR_PROJECT_ID/assets/nc_solar_examples"), scale=10).getInfo()["features"]
bg = emb.sampleRegions(ee.FeatureCollection.randomPoints(nc, 2000, 42), scale=10, tileScale=4).getInfo()["features"]
X = [[f["properties"][b] for b in bands] for f in pts + bg]
y = [int(f["properties"]["label"]) for f in pts] + [0] * len(bg)
clf = LogisticRegression(C=50.0, max_iter=1000).fit(X, y)
w = ee.Image.constant(clf.coef_[0].tolist()).rename(bands)
score = emb.multiply(w).reduce(ee.Reducer.sum()).add(float(clf.intercept_[0]))
solar = score.gte(0.0).selfMask()  # P >= 0.50. View at zoom 13+ or export at scale=10 (zoomed-out views average embeddings).
