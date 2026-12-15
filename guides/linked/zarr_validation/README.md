<!--
Copyright 2026 The Google Earth Engine Community Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# Validate Zarr v2 Stores for Earth Engine

`validate_zarr_for_ee.py` checks a Zarr v2 store against Google Earth Engine's
server-side reader constraints before calling
`ee.Image.loadZarrV2Array()` or `ee.ImageCollection.loadZarrV2Array()`.

## What it checks

- **Store root and consolidated metadata (`.zmetadata`)**:
  - `.zmetadata` exists and is at most 1,000,000 bytes (detects Zarr v3 stores
    with `zarr.json` when `.zmetadata` is missing).
  - `zarr_consolidated_format: 1`, JSON nesting depth <= 10, root `.zgroup` has
    `zarr_format: 2`, and a flat 1-level hierarchy (no nested subgroups).
- **Cloud Storage (`gs://`) bucket location and access**:
  - Verifies the bucket location (or custom placement `dataLocations` / `+`
    dual-region components) includes `US`, `US-CENTRAL1`, or `NAM4`.
  - Reports read permission guidance when `roles/storage.objectViewer` or
    `roles/storage.bucketViewer` access is missing.
- **Array metadata (`.zarray` and `.zattrs`)**:
  - Data array rank is `2` through `10`, spatial chunk lengths are at least
    `min(shape, 64)`, decompressed chunk size is <= 1 GB, and total chunk count
    is <= `2^31 - 1`.
  - Supported `dtype` (`u1`, `u2`, `u4`, `i1`, `i2`, `i4`, `i8`, `f4`, `f8` with
    matching endianness), `order: "C"`, `filters: null` (even `[]` is rejected),
    `dimension_separator` (`.` or `/`), and supported codecs (`blosc` with
    `lz4`/`lz4hc`/`zlib`/`zstd` and `shuffle` `0` or `1`, plus `gzip`, `lz4`,
    `zlib`, `zstd`, or `null`).
  - Property key rules in `.zattrs` (non-empty keys without `.`, string
    `system:index`), `_ARRAY_DIMENSIONS`, matching 1D `Y` and `X` coordinate
    arrays, and precision/masking/`scale_factor` warnings.
- **Coordinate arrays (`chunk 0`), CRS, projection, and geotransform**:
  - **No CRS/projection metadata check:** Earth Engine does not read CRS or
    CF `grid_mapping` metadata from `.zmetadata` or `.zattrs`, and does not
    assume `EPSG:4326`. You pass `proj` explicitly when calling
    `ee.Image.loadZarrV2Array()` or `ee.ImageCollection.loadZarrV2Array()`, and
    Earth Engine attaches the derived affine geotransform to that `proj`.
  - **Geotransform derived from chunk `0`:** Reads chunk `0` of the 1D `Y`
    (`_ARRAY_DIMENSIONS[-2]`) and `X` (`_ARRAY_DIMENSIONS[-1]`) coordinate
    arrays (missing, oversized, or corrupted chunk `0`, or non-finite
    endpoints at index `0` or `lastIndex`, is an error). Decodes
    uncompressed, `zlib`, `gzip`, or uncompressed `blosc` chunks locally to
    derive `translate = chunk[0]` and
    `scale = (chunk[lastIndex] - translate) / lastIndex` (with no half-pixel
    shift), warn on non-uniform spacing, zero scale (`scale=0.0`), or
    intermediate `NaN`/`Inf` values, and report the 6-element Earth Engine
    `crsTransform`-order affine transform
    `[x_scale, 0.0, x_translate, 0.0, y_scale, y_translate]`.

## Usage

### Using `uv` (recommended for `gs://` stores)

The script embeds [PEP 723](https://peps.python.org/pep-0723/) metadata, so
`uv` installs `google-auth` and `google-cloud-storage` automatically in an
isolated environment. You can run it directly from GitHub without downloading or
cloning the repository:

```bash
uv run https://raw.githubusercontent.com/google/earthengine-community/master/guides/linked/zarr_validation/validate_zarr_for_ee.py gs://BUCKET/store.zarr
```

Or from a local checkout:

```bash
uv run validate_zarr_for_ee.py gs://BUCKET/store.zarr
```

### Using `python3`

For local directories or HTTP(S) stores, only Python 3.10+ standard library
modules are required. Without a local checkout, download the script first with
`curl` (or `wget`):

```bash
curl -fsSLO https://raw.githubusercontent.com/google/earthengine-community/master/guides/linked/zarr_validation/validate_zarr_for_ee.py
python3 validate_zarr_for_ee.py /path/to/store.zarr
```

For `gs://` URIs with `python3`, install the Cloud Storage dependencies and
authenticate Application Default Credentials:

```bash
pip install google-auth google-cloud-storage
gcloud auth application-default login
python3 validate_zarr_for_ee.py gs://BUCKET/store.zarr
```

### Options

- `uri`: Local path, `gs://` URI, or HTTP(S) URL to a store root, `.zmetadata`,
  or a variable `.zarray`.
- `--variable VARIABLE`: Validate only this variable name from `.zmetadata`
  (also inferred automatically if `uri` ends with `/<variable>/.zarray`).
- `--project PROJECT`: Optional Google Cloud project ID for `gs://` requests.
- `--no-decode-coords`: Skip reading chunk `0` of X/Y coordinate arrays.
- `--strict`: Treat warnings as failures (exit code `2`).
- `--json`: Emit a structured JSON report instead of plain text.

## Exit codes

| Code | Meaning |
| :--- | :--- |
| `0` | Store and inspected arrays passed validation. |
| `1` | Access, authentication, URI, or network/runtime error. |
| `2` | Store failed Earth Engine Zarr v2 validation (or warnings with `--strict`). |
