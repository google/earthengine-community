#!/usr/bin/env bash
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
#
# Renders every figure for the North Carolina utility-scale solar post.
#
# Usage:
#   EE_PROJECT=YOUR_PROJECT_ID \
#   ASSET_ROOT=gs://YOUR_BUCKET/alphaearth_nc_solar \
#   FINGERPRINT=4a8fe7a2cb \
#   RESULTS=results \
#   OUT=figures \
#   bash viz/make_figures.sh

set -euo pipefail

PYTHON="${PYTHON:-python3}"
EE_PROJECT="${EE_PROJECT:-YOUR_PROJECT_ID}"
ASSET_ROOT="${ASSET_ROOT:-gs://YOUR_BUCKET/alphaearth_nc_solar}"
FP="${FINGERPRINT:-4a8fe7a2cb}"
RESULTS="${RESULTS:-results}"
OUT="${OUT:-figures}"
export EE_PROJECT

mkdir -p "$OUT"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

AE="Data: The AlphaEarth Foundations Satellite Embedding dataset is produced by Google and Google DeepMind (CC BY 4.0)."
REF="Reference: USGS USPVDB v4.0."
BND="Boundaries: U.S. Census Bureau."
S2_24="Contains modified Copernicus Sentinel data 2024."
S2_BOTH="Contains modified Copernicus Sentinel data 2017, 2024."

# F1: Hero statewide map with Duplin County 10 m inset
"$PYTHON" "$SCRIPT_DIR/fig_maps.py" hero \
  --statefp 37 --year 2024 --dilate 1 \
  --asset-root "$ASSET_ROOT" \
  --state-map-name "nc_solar_2024_500m_max_${FP}.tif" \
  --map-name "nc_solar_2024_${FP}.tif" \
  --ref-name "nc_uspvdb_all_2024_${FP}.tif" \
  --inset-aoi=-77.82,34.88,-77.765,34.925 \
  --inset-pos 0.025,0.14,0.19 \
  --inset-label "Inset" \
  --inset-title "Duplin County (10 m)" \
  --title "Utility-scale solar across North Carolina from 20 examples" \
  --subtitle "2024 statewide 10 m classification (500 m display cells dilated 1 px for visibility)." \
  --source "$AE $S2_24 $REF $BND" \
  --out "$OUT/fig1_hero.png"

# F2: Four-panel workflow sequence (statewide examples + Duplin zoom)
"$PYTHON" "$SCRIPT_DIR/fig_maps.py" sequence \
  --statefp 37 --year 2024 --results "$RESULTS" \
  --asset-root "$ASSET_ROOT" \
  --score-name "nc_solar_score_2024_${FP}*.tif" \
  --score-title "B. Model score" \
  --map-name "nc_solar_2024_${FP}.tif" \
  --ref-name "nc_uspvdb_all_2024_${FP}.tif" \
  --zoom-aoi=-77.82,34.88,-77.765,34.925 \
  --title "From 20 examples to a 10-meter map" \
  --subtitle "20 solar examples, 20 reviewed counter-examples, and 2,000 unlabeled background pixels." \
  --source "$AE $S2_24 $REF $BND" \
  --out "$OUT/fig2_sequence.png"

# F3: Accuracy learning curve (235k frame) + hero PR curve (wall-to-wall 10 m raw scores)
"$PYTHON" "$SCRIPT_DIR/fig_accuracy.py" \
  --results "$RESULTS" \
  --pr-csv pr_curve_hero_10m.csv \
  --pr-title "B. Hero PR, 10 m raw (N = 20)" \
  --metric f1 \
  --filter year=2024 --filter variant=base --filter round=2 --filter hn_variant=ref --filter census=primary \
  --pr-filter method=pu_linear_10m_raw --pr-filter n_pos=20 --pr-filter seed=5 \
  --methods pu_linear,pu_linear_s2,rf_s2 \
  --op-precision 0.902743 --op-recall 0.470840 --op-label "Default (0.50)" \
  --op2-precision 0.7714 --op2-recall 0.6028 --op2-label "Dev-tuned (0.35)" \
  --title "Embeddings beat raw Sentinel-2 from 10 examples onward" \
  --subtitle "2024 NC solar (pre-MMU). A: 10-draw median and IQR (235k frame). B: wall-to-wall 10 m." \
  --source "$AE $REF $S2_24" \
  --out "$OUT/fig3_accuracy.png"

# F4: Change 2017 to 2024 (Catawba County static + GIF)
"$PYTHON" "$SCRIPT_DIR/fig_maps.py" change \
  --statefp 37 --years 2017 2024 \
  --asset-root "$ASSET_ROOT" \
  --change-name "nc_solar_change_2017_2024_${FP}.tif" \
  --ref-name "nc_uspvdb_all_2024_${FP}.tif" \
  --zoom-aoi=-81.195,35.575,-81.135,35.625 \
  --title "Utility-scale solar growth in Catawba County, 2017 to 2024" \
  --subtitle "Same 2024 model applied directly to 2017 embeddings with zero retraining." \
  --source "$AE $S2_BOTH $REF" \
  --out "$OUT/fig4_change.png"

"$PYTHON" "$SCRIPT_DIR/fig_maps.py" gif \
  --statefp 37 --years 2017 2024 \
  --asset-root "$ASSET_ROOT" \
  --map-names "nc_solar_2017_${FP}.tif" "nc_solar_2024_${FP}.tif" \
  --zoom-aoi=-81.195,35.575,-81.135,35.625 \
  --title "Catawba County solar change, 2017 to 2024" \
  --source "AlphaEarth Foundations (Google / Google DeepMind, CC BY 4.0) | Sentinel-2" \
  --out "$OUT/fig4_change.gif"

# F5: County roll-up choropleth
"$PYTHON" "$SCRIPT_DIR/fig_counties.py" \
  --rollup "$RESULTS/county_rollup.csv" \
  --statefp 37 --value mapped_ha_2024 --units hectares \
  --title "Mapped utility-scale solar area by county, 2024" \
  --subtitle "Map-based pixel totals across 100 counties (Pearson r = 0.74 vs. USPVDB on evaluated pixels)." \
  --source "$AE $REF $BND" \
  --out "$OUT/fig5_county_rollup.png"

# F6: Architecture diagram (.drawio source; render PNG with draw.io desktop or export3.html)
"$PYTHON" "$SCRIPT_DIR/diagram/gen_architecture.py" "$OUT/fig6_architecture.drawio"

# F7: Two-panel failure case (omission + false alarm)
"$PYTHON" "$SCRIPT_DIR/fig_maps.py" failure \
  --statefp 37 --year 2024 \
  --asset-root "$ASSET_ROOT" \
  --map-name "nc_solar_2024_${FP}.tif" \
  --ref-name "nc_uspvdb_all_2024_${FP}.tif" \
  --zoom-aoi=-77.56,36.44,-77.45,36.53 \
  --zoom-aoi2=-76.150,35.565,-76.115,35.595 \
  --panel-a-title "A. Omission: Northampton County" \
  --panel-b-title "B. False alarm: Hyde County" \
  --caption-a "Two large single-axis tracker arrays (245 and 221 ha) are missed beside a mapped 11.4 ha fixed-tilt array." \
  --caption-b "Drained dark organic soil with parallel ditches (5.4 ha) mimics solar rows at 10 m resolution." \
  --title "Where the 20-example map misses: subtype gap and lookalikes" \
  --subtitle "2024 hero map (P >= 0.50) vs. USGS USPVDB v4.0 on Sentinel-2 imagery." \
  --source "$AE $S2_24 $REF" \
  --out "$OUT/fig7_failure.png"
