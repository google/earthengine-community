<!--
Copyright 2026 The Google Earth Engine Community Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# Map any land feature statewide from 20 examples with AlphaEarth

This is not an officially supported Google product.

This repository is sample code for a reusable pattern. You label about 20
points on a land feature (plus optional counter-examples off it). The code
samples 2,000 random background pixels across the state, fits a positive-
unlabeled L2 logistic regression on the 64-band AlphaEarth embeddings, and
scores every 10 m pixel in Earth Engine with a single linear dot product at the
label-free P >= 0.50 cutoff. It uses the
[AlphaEarth Foundations Satellite Embedding dataset](https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_SATELLITE_EMBEDDING_V1_ANNUAL)
in Earth Engine (`GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL`: 64 bands, 10 m,
annual layers 2017 to 2024, unit-length vectors).

The repository also holds the full study behind the blog post: utility-scale
solar arrays in North Carolina, checked against the USGS US Large-Scale Solar
Photovoltaic Database (USPVDB). The study measures accuracy pixel by pixel
over the whole state, compares against Sentinel-2 baselines (same linear head
and random forest), draws a 950-point stratified sample with blind imagery
review, and reports Jeffreys and Stehman confidence intervals.

## Quickstart

```bash
git clone https://github.com/google/earthengine-community
cd alphaearth-statewide-mapping
pip install -e .
earthengine authenticate
python -m alphaearth_mapping.quickstart --points examples/nc_solar_demo_points.geojson --state-fips 37 --year 2024 --project YOUR_PROJECT_ID --preview=-77.56,36.44,-77.45,36.53
```

Use a virtual environment (`python3 -m venv .venv`) if you are not in Colab.
For a reproducible install with hashes, run
`pip install -r requirements.txt` and then `pip install --no-deps -e .`.

`examples/nc_solar_demo_points.geojson` holds 20 positive solar points and 20
reviewed counter-examples (`label` = 1 on the feature, 0 off it). Swap in your
own GeoJSON to map another feature. The run writes
`results/quickstart/model.json` (the 64 linear weights, bias, and metadata) and
`results/quickstart/preview.png` (the mapped feature in the preview box at
10 m). Add `--export-asset projects/YOUR_PROJECT_ID/assets/my_map` (or a
`gs://YOUR_BUCKET/prefix/my_map` URI) to start a statewide 10 m export. Pass
`--method centroid` to run the cosine-centroid baseline instead.

The notebook [notebooks/statewide_mapping.ipynb](notebooks/statewide_mapping.ipynb)
runs the same steps in Colab with a demo set of 20 solar points, then walks
through the full study.

Pass the project with `--project` or the `EE_PROJECT` environment variable.
Never commit a project ID or credentials.

## Reproduce the full study

```bash
python -m alphaearth_mapping.fetch_reference --params configs/nc_solar_params.json --out data/uspvdb_nc.geojson
COMMON="--params configs/nc_solar_params.json --reference data/uspvdb_nc.geojson --project YOUR_PROJECT_ID --out results"
python -m alphaearth_mapping.protocol_run check $COMMON     # unit-norm test, dataset IDs
python -m alphaearth_mapping.protocol_run prep $COMMON      # reference table, negative pool, S2 composite
python -m alphaearth_mapping.protocol_run launch $COMMON    # rerun until all runs have started
python -m alphaearth_mapping.protocol_run collect $COMMON   # sweep.csv, method and seed selection
python -m alphaearth_mapping.hero_run phase-a $COMMON --method <chosen> --seed <chosen>   # then phase-b, phase-c
```

`fetch_reference` downloads USPVDB v4.0 from USGS, checks its SHA-256 hash,
and keeps the 760 North Carolina facilities. Every command is idempotent.
Every Earth Engine output carries a fingerprint of the model and examples
that made it, and a command refuses to reuse an output whose fingerprint
differs.

| Step | What happens |
| :--- | :--- |
| Examples | Positives are one seeded random point inside each of N random USPVDB arrays (operating the whole year). Random negatives are spread over five NLCD 2021 land cover groups, at least 100 m from any array. One review pass adds N counter-examples from the first map's false alarms. |
| Models | Positive-unlabeled L2 logistic regression (`pu_linear`), cosine centroid, k-nearest neighbors, and random forest on the 64 embedding bands. Baselines: `pu_linear` and random forest on a 2024 Sentinel-2 median. |
| Sweep | N in 5, 10, 20, 50, 100, seeds 0 to 9 on a frozen 235,830-point stratified statewide frame (verified at 1.000 binary parity against Earth Engine at 1,000 points). |
| Selection | The method is chosen on 2023 data. The hero seed is the 5th best of 10 on 2024, never the best. Both rules were fixed before any results. |
| Hero map | Full 10 m census, a 0.5 ha minimum mapping unit, facility detection by size, 2017 to 2024 change, county roll-up, and a 950-point stratified sample with blind imagery labels and Jeffreys intervals. |

## Outputs

| File | Contents |
| :--- | :--- |
| `sweep.csv`, `method_selection_dev2023.csv` | One row per run, seed, and census type: counts, precision, recall, F1, IoU, AP, oracle F1 |
| `learning_curve.csv` | Median and quartiles across seeds per method and N |
| `selection.json` | Chosen method and seed, with the ranking behind each |
| `metrics.json` | Hero census, sample estimates with 95% intervals, change, county fit, runtime |
| `county_rollup.csv` | Mapped and reference hectares per county (5-digit GEOID), 2017 and 2024 |
| `runtime.csv` | Wall time and Earth Engine compute (EECU seconds) per batch task |
| `audit_chips/` | Blind imagery chips for the sample review |

## Invariants

- Every score is computed from native 10 m embeddings in EPSG:5070. The code
  never reduces an embedding image at a coarser scale, because averaged
  embeddings are not unit length. `protocol_run check` tests the norm.
- Training points and their surroundings (training arrays and 200 m around
  each negative) are removed from every evaluation.
- Thresholds come from the training points only. The best threshold on the
  reference is reported separately as an upper bound.

## Limits

- Annual layers end in 2024. This is an inventory and planning tool, not
  near-real-time monitoring.
- USPVDB lists ground-mounted facilities of 1 MW or more. Smaller arrays the
  map finds count as errors against it, which is why the study adds a sample
  with imagery review.
- Accuracy measured against a reference that was a training target of the
  embedding model (for example NLCD or CDL) can read high. USPVDB is not a
  listed training source.
- Very small or narrow features (under about 0.5 ha) are below the reliable
  size at 10 m.

## Cost and license

- Earth Engine is free for noncommercial research and teaching, for example
  at universities. Universities doing paid work for a government need a
  commercial license. Government agencies and companies need a commercial
  license for prototyping, repeated data production, or maintained datasets.
  See [Earth Engine noncommercial use](https://earthengine.google.com/noncommercial/)
  and [Earth Engine pricing](https://cloud.google.com/earth-engine/pricing).
  `results/runtime.csv` records the compute each task used.
- The AlphaEarth Foundations Satellite Embedding dataset is produced by
  Google and Google DeepMind. It is licensed under
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Keep this
  attribution with any map you publish. The exporter writes it into every
  JSON output.
- USPVDB is a USGS data release (https://doi.org/10.5066/P9IA3TUS) with no
  listed use constraints. This repository does not redistribute it.
- The optional far-zone check (`fetch_osm`, then `hero_run --osm`) queries
  OpenStreetMap at run time. OpenStreetMap data is ODbL 1.0, so this
  repository never stores it, and any figure or number derived from it needs
  the credit "© OpenStreetMap contributors".
- Code in this repository is licensed under the Apache License 2.0. See
  [LICENSE](LICENSE).

## Development

```bash
pip install -r requirements-dev.txt && pip install --no-deps -e .
pytest
```

The tests run offline. They check the Stehman (2014) estimator against the
Olofsson et al. (2014) formulas, Jeffreys interval coverage on a simulated
population with known truth, histogram and census agreement, the
leave-one-out threshold rule, seeded example selection, and the
pre-registered selection rules.

## References

- Brown, C. F., Kazmierski, M. R., Pasquarella, V. J., et al. (2025).
  AlphaEarth Foundations: An embedding field model for accurate and efficient
  global mapping from sparse label data. arXiv:2507.22291.
- Fujita, K. S., et al. United States Large-Scale Solar Photovoltaic Database
  (ver. 4.0, April 2026). USGS data release. https://doi.org/10.5066/P9IA3TUS
- Olofsson, P., Foody, G. M., Herold, M., Stehman, S. V., Woodcock, C. E., and
  Wulder, M. A. (2014). Good practices for estimating area and assessing
  accuracy of land change. Remote Sensing of Environment 148, 42 to 57.
  https://doi.org/10.1016/j.rse.2014.02.015
- Stehman, S. V. (2014). Estimating area and map accuracy for stratified
  random sampling when the strata are different from the map classes.
  International Journal of Remote Sensing 35(13).
  https://doi.org/10.1080/01431161.2014.930207
