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

# Figures

Scripts that render every figure in the blog post from Earth Engine pixels and
the files in `results/`. No figure uses synthetic or stock imagery.

## Setup

```bash
python3 -m venv .venv-viz && . .venv-viz/bin/activate
pip install -r viz/requirements.txt
earthengine authenticate   # or gcloud auth application-default login
export EE_PROJECT=YOUR_PROJECT_ID
```

## Render

| Figure | Command (from the repo root) |
| :--- | :--- |
| F1 hero map | `python viz/fig_maps.py hero --asset-root projects/YOUR_PROJECT_ID/assets/<folder> --inset-aoi W,S,E,N ...` |
| F2 method sequence | `python viz/fig_maps.py sequence --results results --zoom-aoi W,S,E,N ...` |
| F3 accuracy | `python viz/fig_accuracy.py --results results --filter year=2024 ...` |
| F4 change and GIF | `python viz/fig_maps.py change ...` and `python viz/fig_maps.py gif ...` |
| F5 county roll-up | `python viz/fig_counties.py --rollup results/county_rollup.csv --statefp 37 --value mapped_ha_2024 ...` |
| F6 architecture | `python viz/diagram/gen_architecture.py fig6.drawio`, then render with draw.io |
| F7 failure case | `python viz/fig_maps.py failure --zoom-aoi W,S,E,N --reason "..."` |

`viz/make_figures.sh` holds the exact arguments used for the post.

Pixels are pulled with `ee.data.computePixels` on a fixed grid in a
state-fitted Albers projection and cached in `viz/.cache/` (gitignored), so a
second run works offline. Statewide maps read the 10 m map assets through
their mean pyramids, which gives the fraction of mapped pixels per display
cell. They never score averaged embeddings.

## Style

- 1600 px wide (6.4 in at 250 dpi), 16:9 or 3:2.
- Roboto. The smallest text is 9.5 pt, which displays at 14 px or more in a
  700 px column.
- Okabe-Ito blue and vermillion or orange for categories, single-hue
  sequential ramps for scores and counts.
- Every map has a scale bar, a north arrow, a legend, and a source line.

## Attribution

Data: The AlphaEarth Foundations Satellite Embedding dataset is produced by
Google and Google DeepMind (CC BY 4.0). Sentinel-2 imagery: contains modified
Copernicus Sentinel data. Reference: USGS U.S. Large-Scale Solar Photovoltaic
Database (USPVDB) v4.0. Boundaries: U.S. Census Bureau cartographic boundary
files. Terrain: NASA SRTM.

## Tests

```bash
python -m pytest -q viz/tests
```
