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

# Validate Cloud Optimized GeoTIFFs (COGs) for Earth Engine

`validate_cog_for_ee.py` checks a Cloud Optimized GeoTIFF (COG) against Google
Earth Engine's COG constraints before calling `ee.Image.loadGeoTIFF()` or
registering a COG-backed asset (`ee.data.startExternalImageIngestion()` /
`earthengine upload external_image`).

<!-- disableFinding(LINK_RELATIVE_G3DOC) -->
For Zarr v2 stores, see
[validate_zarr_for_ee.py](../zarr_validation/README.md).

## What it checks

- **Cloud Storage (`gs://`) bucket location and access**:
  - Supports `gs://bucket/object` (including optional `#<generation>` suffix),
    HTTP(S) URLs (using `Range` requests), and local file paths.
  - Verifies the bucket location (or custom placement `dataLocations` / `+`
    dual-region components) includes `US`, `US-CENTRAL1`, or `NAM4`.
  - Reports read permission guidance when `roles/storage.objectViewer` or
    `roles/storage.bucketViewer` access is missing.
- **TIFF / BigTIFF header, ghost area, and 10 MB metadata budget**:
  - Byte order (`II` little-endian or `MM` big-endian) and version (`42` Classic
    TIFF or `43` BigTIFF with `offset_size=8, reserved=0`).
  - First IFD must immediately follow the TIFF header (offset `8` or `16`) OR
    follow a valid 43-byte GDAL header ghost area prefix
    (`GDAL_STRUCTURAL_METADATA_SIZE=XXXXXX bytes\n`).
  - All IFDs and all tag value payloads (including unknown tags) must fit within
    the first `10,000,000` bytes (10 MB decimal). Warns when the header exceeds
    one `512 KiB` read chunk or extends past the first tile's pixel data.
- **IFD chain and structural limits**:
  - At most `63` IFDs total, monotonically increasing IFD offsets, at most
    `65,535` tags per IFD, strictly ascending tag order within each IFD (no
    duplicates), and at most `1,000,000` values per inspected tag (including
    `TileOffsets` / `TileByteCounts`).
  - Strict TIFF field data types on core structural tags and rejection of
    unsupported TIFF data type codes.
- **CRS and affine geotransform (IFD 0)**:
  - `GeoKeyDirectoryTag` (`34735`) with `GTModelTypeGeoKey` (`1024`) set to
    Projected (`1`) or Geographic (`2`), valid EPSG code or user-defined
    GeoKeys / `PCSCitationGeoKey` (`3073`) `"ESRI PE String = "` WKT fallback,
    and `GTRasterTypeGeoKey` (`1025`) of `1` (`PixelIsArea`) or `2`
    (`PixelIsPoint`).
  - Invertible affine transform from `(ModelTiepointTag 33922 +
    ModelPixelScaleTag 33550)` or `ModelTransformationTag (34264)`, reported in
    Earth Engine's 6-element `crsTransform` order
    `[x_scale, x_shearing, x_translation, y_shearing, y_scale, y_translation]`.
  - Optional `--override-crs` and `--override-transform` flags for COG asset
    registration manifests that supply overrides externally.
- **Bands, pixel types, `GDALMetadata`, and `GDAL_NODATA`**:
  - `BitsPerSample` (`258`) and `SampleFormat` (`339`) must have equal lengths
    and uniform values across all bands (catching the subtle Earth Engine
    rejection when `SampleFormat` is omitted on multi-band images), mapping to
    one of the 9 supported types: `uint8`, `int8`, `uint16`, `int16`, `uint32`,
    `int32`, `int64`, `float`, or `double`.
  - `GDALMetadata` (`42112`) must be ASCII and well-formed XML; validates band
    `DESCRIPTION` names against Earth Engine band naming rules and warns when
    Earth Engine will fall back to `B0, B1, ...` or ignore `SCALE`/`OFFSET`
    items.
  - Parses `GDAL_NODATA` (`42113`) identically to Earth Engine and warns when a
    tag value is unparseable, decimal-formatted on an integer band, or out of
    range (silently ignored by Earth Engine).
- **Internal tiling, compression, predictors, overviews, and masks**:
  - Every IFD must have `FillOrder=1`, valid positive `int32` dimensions,
    internal tiling (`TileWidth == TileLength`, power of 2 from `16` to
    `2048`), matching `TileOffsets`/`TileByteCounts` lengths for the declared
    `PlanarConfiguration` (pixel vs. band interleave), and in-bounds tile
    ranges (sparse tiles with `byte_count=0` are supported).
  - Supported compressions: `NONE` (`1`), `LZW` (`5`), `JPEG` (`7`, `uint8`
    only), `ZLIB` (`8`), `PACKBITS` (`32773`), `DEFLATE` (`32946`), and `ZSTD`
    (`50000`).
  - Supported predictors: `1` (`NONE`), `2` (`HORIZONTAL_DIFFERENCING`), and `3`
    (`FLOATING_POINT`, floating-point pixel types only).
  - Power-of-two overview dimensions, consistent band count / pixel type /
    interleaving across data overviews, and 1-to-1 matching 1-bit Deflate/ZLIB
    internal transparency masks.

## Usage

### Using `uv` (recommended for `gs://` COGs)

The script embeds [PEP 723](https://peps.python.org/pep-0723/) metadata, so
`uv` installs `google-auth` and `google-cloud-storage` automatically in an
isolated environment. You can run it directly from GitHub without downloading or
cloning the repository:

```bash
uv run https://raw.githubusercontent.com/google/earthengine-community/master/guides/linked/cog_validation/validate_cog_for_ee.py gs://BUCKET/image.tif
```

Or from a local checkout:

```bash
uv run validate_cog_for_ee.py gs://BUCKET/image.tif
```

### Using `python3`

For local files or HTTP(S) URLs, only Python 3.10+ standard library modules are
required. Without a local checkout, download the script first with `curl` (or
`wget`):

```bash
curl -fsSLO https://raw.githubusercontent.com/google/earthengine-community/master/guides/linked/cog_validation/validate_cog_for_ee.py
python3 validate_cog_for_ee.py /path/to/image.tif
python3 validate_cog_for_ee.py https://example.com/image.tif
```

> **Note:** Earth Engine COG loading and registration only accept Cloud Storage
> `gs://` URIs in `US`, `US-CENTRAL1`, or a US dual-region containing
> `US-CENTRAL1` (such as `NAM4`). Local file paths and HTTP(S) URLs validate
> file structure only.

For `gs://` URIs with `python3`, install the Cloud Storage dependencies and
authenticate Application Default Credentials:

```bash
pip install google-auth google-cloud-storage
gcloud auth application-default login
python3 validate_cog_for_ee.py gs://BUCKET/image.tif
```

### Options

- `uri`: Local path, `gs://` URI (optional `#generation`), or HTTP(S) URL.
- `--project PROJECT`: Optional Google Cloud project ID for `gs://` requests.
- `--override-crs`: Skip requiring CRS GeoKeys in IFD 0 (for manifest
  overrides).
- `--override-transform`: Skip requiring geotransform tags in IFD 0 (for
  manifest overrides).
- `--strict`: Treat warnings as failures (exit code `2`).
- `--json`: Emit a structured JSON report instead of plain text.

## Exit codes

| Code | Meaning |
| :--- | :--- |
| `0` | GeoTIFF passed Earth Engine COG validation. |
| `1` | Access, authentication, URI, or network/runtime error. |
| `2` | GeoTIFF failed validation (or emitted warnings with `--strict`). |
