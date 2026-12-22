# Copyright 2026 The Google Earth Engine Community Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "google-auth>=2,<3",
#     "google-cloud-storage>=2,<4",
# ]
# ///
"""Validates Zarr v2 stores against Google Earth Engine's reader constraints.

Checks consolidated metadata (.zmetadata), flat 1-level hierarchy, Cloud Storage
bucket location and IAM access, array schemas (.zarray / .zattrs), dtype, codec,
and filter constraints, 1D X/Y coordinate arrays, and derived affine transforms
before calling ee.Image.loadZarrV2Array() or
ee.ImageCollection.loadZarrV2Array(). Note that Earth Engine requires the caller
to supply `proj` explicitly and does not read CRS metadata from `.zattrs`.
"""

from __future__ import annotations

import argparse
import array
from collections.abc import Mapping, Sequence
import dataclasses
import gzip
import http.client
import io
import json
import math
import re
import struct
import sys
import types
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

MAX_ZMETADATA_SIZE_BYTES = 1_000_000
MAX_COORDINATE_CHUNK_SIZE_BYTES = 10_000_000
MAX_LOCAL_COORDINATE_DECODE_BYTES = 100_000_000
MAX_DECOMPRESSED_CHUNK_SIZE_BYTES = 1_000_000_000
MIN_SPATIAL_CHUNK_LENGTH = 64
MAX_RANK = 10
MAX_JSON_NESTING_DEPTH = 10
MAX_CHUNK_PLANE_COUNT = 64
MAX_INT32 = 2_147_483_647
MAX_INT64 = 9_223_372_036_854_775_807
MAX_FLOAT64_EXACT_INT = 2**53

SUPPORTED_GCS_LOCATIONS = frozenset({'US', 'US-CENTRAL1', 'NAM4'})
SUPPORTED_COMPRESSOR_IDS = frozenset({'blosc', 'gzip', 'lz4', 'zlib', 'zstd'})
SUPPORTED_BLOSC_CNAMES = frozenset({'lz4', 'lz4hc', 'zlib', 'zstd'})
SUPPORTED_DIMENSION_SEPARATORS = frozenset({'.', '/'})
EXPECTED_ZMETADATA_TOP_KEYS = frozenset(
    {'zarr_consolidated_format', 'metadata'}
)
EXPECTED_ZGROUP_KEYS = frozenset({'zarr_format'})
REQUIRED_ZARRAY_KEYS = (
    'zarr_format',
    'shape',
    'chunks',
    'dtype',
    'compressor',
    'fill_value',
    'order',
    'filters',
)

_BLOSC_HEADER_BYTES = 16
_BLOSC_FLAG_MEMCPY = 0x02
_BLOSC_FLAG_BIT_SHUFFLE = 0x04
_BLOSC_FLAG_RESERVED_BIT_3 = 0x08
_BLOSC_CNAME_BY_CODE = types.MappingProxyType({
    0: 'blosclz',
    1: 'lz4',
    2: 'snappy',
    3: 'zlib',
    4: 'zstd',
})

_VALID_METADATA_PATH_RE = re.compile(r'^(?:|.*/)\.(?:zarray|zattrs|zgroup)\Z')

_DTYPE_STRUCT_MAP = types.MappingProxyType({
    ('u', '1'): ('uint8', 1, 'B'),
    ('u', '2'): ('uint16', 2, 'H'),
    ('u', '4'): ('uint32', 4, 'I'),
    ('i', '1'): ('int8', 1, 'b'),
    ('i', '2'): ('int16', 2, 'h'),
    ('i', '4'): ('int32', 4, 'i'),
    ('i', '8'): ('int64', 8, 'q'),
    ('f', '4'): ('float', 4, 'f'),
    ('f', '8'): ('double', 8, 'd'),
})


@dataclasses.dataclass(frozen=True)
class ResolvedZarrUri:
  """Resolved store root, .zmetadata path, and optional variable name.

  Attributes:
    store_uri: Normalized root URI or local path of the Zarr v2 store.
    zmetadata_uri: URI or path to the store's consolidated `.zmetadata` file.
    variable: Optional target data array name to validate.
    zarray_uri: URI or path to `<variable>/.zarray` when `variable` is set.
  """

  store_uri: str
  zmetadata_uri: str
  variable: str | None
  zarray_uri: str | None


@dataclasses.dataclass(frozen=True)
class DtypeInfo:
  """Parsed Zarr v2 dtype metadata and Earth Engine pixel type mapping.

  Attributes:
    valid: Whether the Zarr v2 dtype string is supported by Earth Engine.
    error: Validation error message when `valid` is False.
    dtype: Original Zarr v2 dtype string when valid.
    ee_type: Corresponding Earth Engine pixel type name (such as `'float'`).
    itemsize: Size of a single element in bytes.
    struct_format: Python `struct` format string with endian prefix.
  """

  valid: bool
  error: str | None = None
  dtype: str | None = None
  ee_type: str | None = None
  itemsize: int = 0
  struct_format: str | None = None


@dataclasses.dataclass(frozen=True)
class CoordinateDecode:
  """Decoded X or Y coordinate chunk-0 affine parameters.

  Attributes:
    decoded: Whether coordinate values were decoded locally.
    translate: First coordinate value (`chunk[0]`) used as origin offset.
    scale: Linear spacing between endpoints `(last - first) / last_index`.
    error: Schema or chunk validation error detected during coordinate load.
    note: Informational note (for example when external codec binary is absent).
    irregular_spacing: Whether intermediate coordinates deviate from `scale`.
    zero_spacing: Whether the derived linear scale is 0.0 (`first == last`).
    intermediate_nonfinite: Whether any non-endpoint value is NaN or Inf.
    runtime_error: Access, credential, or transport failure reading chunk `0`.
  """

  decoded: bool
  translate: float | None = None
  scale: float | None = None
  error: str | None = None
  note: str | None = None
  irregular_spacing: bool = False
  zero_spacing: bool = False
  intermediate_nonfinite: bool = False
  runtime_error: str | None = None


@dataclasses.dataclass(frozen=True)
class ArrayValidation:
  """Validation report for a single Zarr v2 data or coordinate array.

  Attributes:
    array_name: Array key relative to the store root.
    zarray_uri: URI or path to the array's `.zarray` metadata object.
    valid: Whether the array passed all Earth Engine validation checks.
    rank: Number of dimensions in `shape`.
    shape: Array shape tuple when parsed as 32-bit integers.
    chunks: Chunk shape tuple when parsed as 32-bit integers.
    dtype: Raw `dtype` metadata value.
    ee_pixel_type: Mapped Earth Engine pixel type name, if valid.
    compressor: Summary string of the array compressor configuration.
    fill_value: Raw `fill_value` metadata value.
    order: Raw `order` metadata value (`'C'` expected).
    filters: Raw `filters` metadata value (`None` expected).
    dimension_separator: Raw `dimension_separator` value (`'.'` or `'/'`).
    dimension_names: Axis names from `_ARRAY_DIMENSIONS` in `.zattrs`.
    decompressed_chunk_bytes: Uncompressed byte size of one chunk.
    total_chunks: Total chunk count across the full array shape.
    derived_affine_transform: 6-element Earth Engine `crsTransform`-order affine
      transform `(x_scale, 0.0, x_translate, 0.0, y_scale, y_translate)` derived
      from X/Y coordinate chunk `0`, or `None` if unavailable.
    errors: Blocking validation errors for this array.
    warnings: Non-blocking advisories for this array.
  """

  array_name: str
  zarray_uri: str
  valid: bool
  rank: int
  shape: tuple[int, ...]
  chunks: tuple[int, ...]
  dtype: Any
  ee_pixel_type: str | None
  compressor: str
  fill_value: Any
  order: Any
  filters: Any
  dimension_separator: Any
  dimension_names: tuple[str, ...]
  decompressed_chunk_bytes: int
  total_chunks: int
  derived_affine_transform: tuple[float, ...] | None
  errors: tuple[str, ...]
  warnings: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class StoreValidationReport:
  """Top-level validation report for a Zarr v2 store.

  Attributes:
    valid: Whether the store and all inspected arrays passed validation.
    exit_code: Process exit status (`0` valid, `1` access/URI/runtime error, `2`
      Zarr v2 schema or validation failure).
    store_uri: Normalized root URI or local path of the store.
    zmetadata_uri: URI or path to `.zmetadata`.
    zmetadata_size_bytes: Byte size read for `.zmetadata`, if readable.
    bucket_locations: Uppercase Cloud Storage bucket location strings, if GCS.
    available_data_arrays: Sorted names of >=2D data arrays found.
    coordinate_arrays: Sorted names of 1D coordinate candidate arrays found.
    inspected_arrays: Mapping of inspected array name to its validation report.
    errors: Unique store-wide and array validation errors.
    warnings: Unique store-wide and array warnings.
  """

  valid: bool
  exit_code: int
  store_uri: str
  zmetadata_uri: str
  zmetadata_size_bytes: int | None
  bucket_locations: tuple[str, ...]
  available_data_arrays: tuple[str, ...]
  coordinate_arrays: tuple[str, ...]
  inspected_arrays: Mapping[str, ArrayValidation]
  errors: tuple[str, ...]
  warnings: tuple[str, ...]


def _is_int(value: Any) -> bool:
  return isinstance(value, int) and not isinstance(value, bool)


def _is_int32(value: Any) -> bool:
  return _is_int(value) and -MAX_INT32 - 1 <= value <= MAX_INT32


def _max_json_nesting_depth(value: Any) -> int:
  """Computes maximum JSON object/array nesting depth iteratively."""
  if not isinstance(value, (Mapping, list)):
    return 0
  max_depth = 0
  stack: list[tuple[Any, int]] = [(value, 1)]
  while stack:
    current, depth = stack.pop()
    if depth > max_depth:
      max_depth = depth
    children = current.values() if isinstance(current, Mapping) else current
    for child in children:
      if isinstance(child, (Mapping, list)):
        stack.append((child, depth + 1))
  return max_depth


def _reject_json_constant(constant: str) -> Any:
  raise ValueError(
      f'Non-standard JSON constant {constant!r} is not allowed in .zmetadata.'
  )


def _to_json_compatible(value: Any) -> Any:
  """Converts dataclasses, mappings, and non-finite floats for json.dumps."""
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return {
        field.name: _to_json_compatible(getattr(value, field.name))
        for field in dataclasses.fields(value)
    }
  if isinstance(value, float) and not math.isfinite(value):
    return str(value)
  if isinstance(value, Mapping):
    return {k: _to_json_compatible(v) for k, v in value.items()}
  if isinstance(value, (list, tuple)):
    return [_to_json_compatible(item) for item in value]
  return value


def parse_zarr_dtype(dtype_value: Any) -> DtypeInfo:
  """Validates a Zarr v2 dtype string against Earth Engine supported pixel types.

  Args:
    dtype_value: Raw `dtype` metadata value from `.zarray`.

  Returns:
    A `DtypeInfo` describing validity, Earth Engine pixel type, item size, and
    struct format string.
  """
  if not isinstance(dtype_value, str) or len(dtype_value) != 3:
    return DtypeInfo(
        valid=False,
        error=(
            "'dtype' must be a 3-character string: '<', '>', or '|' followed "
            "by 'i', 'u', or 'f' and then 1, 2, 4, or 8 (for 'i'), 1, 2, or 4 "
            f"(for 'u'), or 4 or 8 (for 'f'). Got {dtype_value!r}."
        ),
    )

  endian_char, kind_char, bytes_char = (
      dtype_value[0],
      dtype_value[1],
      dtype_value[2],
  )
  if endian_char not in ('<', '>', '|'):
    return DtypeInfo(
        valid=False,
        error=(
            f'Invalid byte-order prefix {endian_char!r} in dtype '
            f'{dtype_value!r}. Must be "<", ">", or "|".'
        ),
    )

  parsed = _DTYPE_STRUCT_MAP.get((kind_char, bytes_char))
  if parsed is None:
    return DtypeInfo(
        valid=False,
        error=(
            f'Unsupported Zarr v2 dtype {dtype_value!r}. Supported dtypes are '
            'u1, u2, u4, i1, i2, i4, i8, f4, and f8.'
        ),
    )

  ee_type, itemsize, struct_code = parsed
  if endian_char == '|' and itemsize > 1:
    return DtypeInfo(
        valid=False,
        error=(
            "'dtype' that is not '|i1' or '|u1' cannot have irrelevant byte"
            " order '|'. The byte order must be '<' or '>'. Got"
            f' {dtype_value!r}.'
        ),
    )

  struct_prefix = '<' if endian_char == '<' else '>'
  return DtypeInfo(
      valid=True,
      dtype=dtype_value,
      ee_type=ee_type,
      itemsize=itemsize,
      struct_format=f'{struct_prefix}{struct_code}',
  )


def _join_store_uri(base_uri: str, *segments: str) -> str:
  """Appends child segments to a local path, gs:// URI, or HTTP(S) URL."""
  if base_uri.startswith(('http://', 'https://')):
    parsed = urllib.parse.urlsplit(base_uri)
    encoded = [urllib.parse.quote(seg, safe='') for seg in segments]
    base_path = parsed.path.rstrip('/')
    joined_path = f"{base_path}/{'/'.join(encoded)}"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, joined_path, parsed.query, '')
    )
  prefix = '' if base_uri == '/' else base_uri.rstrip('/')
  return f"{prefix}/{'/'.join(segments)}"


def resolve_zarr_uris(uri: str, variable: str | None = None) -> ResolvedZarrUri:
  """Resolves store root, .zmetadata path, and array name from a user URI.

  Args:
    uri: Local directory/file path, `gs://` URI, or HTTP(S) URL pointing to a
      Zarr store root, `.zmetadata`, or `<variable>/.zarray`.
    variable: Explicit variable name override.

  Returns:
    A `ResolvedZarrUri` with normalized URIs.

  Raises:
    ValueError: If `uri` is empty, unsupported, scheme-only, or malformed.
  """
  stripped = uri.strip()
  if not stripped:
    raise ValueError(
        f'Invalid store URI {uri!r}: expected a path, gs:// URI, or HTTP(S)'
        ' URL.'
    )

  inferred_var = variable

  if stripped.startswith(('http://', 'https://')):
    parsed = urllib.parse.urlsplit(stripped)
    if not parsed.netloc or parsed.netloc in ('.zmetadata', '.zarray'):
      raise ValueError(
          f'Invalid HTTP(S) store URI {uri!r}: expected a host and store path.'
      )
    clean_path = parsed.path.rstrip('/')
    if clean_path.endswith('/.zmetadata'):
      store_path = clean_path[: -len('/.zmetadata')]
    elif clean_path.endswith('/.zarray'):
      parent_path = clean_path[: -len('/.zarray')]
      slash_idx = parent_path.rfind('/')
      raw_var = parent_path[slash_idx + 1 :] if slash_idx >= 0 else ''
      if slash_idx < 0 or not raw_var:
        raise ValueError(
            f"Invalid .zarray URI '{uri}': expected a store directory above"
            ' the array directory (for example,'
            ' https://example.com/store.zarr/var/.zarray).'
        )
      store_path = parent_path[:slash_idx]
      if not inferred_var:
        inferred_var = urllib.parse.unquote(raw_var)
    else:
      store_path = clean_path
    store_uri = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, store_path, parsed.query, '')
    )
    zmetadata_uri = _join_store_uri(store_uri, '.zmetadata')
  elif stripped.startswith('gs://'):
    without_scheme = stripped[len('gs://') :].rstrip('/')
    parts = without_scheme.split('/')
    bucket = parts[0] if parts else ''
    if (
        not bucket
        or bucket in ('.zmetadata', '.zarray')
        or any(not seg for seg in parts)
    ):
      raise ValueError(
          f'Invalid gs:// store URI {uri!r}: expected bucket name and path.'
      )
    if len(parts) >= 2 and parts[-1] == '.zmetadata':
      store_parts = parts[:-1]
    elif len(parts) >= 2 and parts[-1] == '.zarray':
      if len(parts) < 3:
        raise ValueError(
            f"Invalid .zarray URI '{uri}': expected a store directory above"
            ' the array directory (for example,'
            ' gs://bucket/store.zarr/var/.zarray).'
        )
      store_parts = parts[:-2]
      if not inferred_var:
        inferred_var = parts[-2]
    else:
      store_parts = parts
    store_uri = 'gs://' + '/'.join(store_parts)
    zmetadata_uri = _join_store_uri(store_uri, '.zmetadata')
  elif '://' in stripped or stripped.startswith(
      ('file:', 'gs:', 'http:', 'https:')
  ):
    raise ValueError(
        f'Unsupported store URI {uri!r}: expected a local path, gs:// URI, or'
        ' HTTP(S) URL.'
    )
  else:
    cleaned = stripped.rstrip('/')
    if not cleaned:
      raise ValueError(
          f'Invalid store URI {uri!r}: expected a path, gs:// URI, or HTTP(S)'
          ' URL.'
      )
    if cleaned == '.zmetadata':
      store_uri = '.'
      zmetadata_uri = '.zmetadata'
    elif cleaned.endswith('/.zmetadata'):
      store_uri = cleaned[: -len('/.zmetadata')]
      zmetadata_uri = cleaned
    elif cleaned == '.zarray':
      raise ValueError(
          f"Invalid .zarray URI '{uri}': expected a store directory above"
          ' the array directory (for example,'
          ' /path/to/store.zarr/var/.zarray).'
      )
    elif cleaned.endswith('/.zarray'):
      parent = cleaned[: -len('/.zarray')]
      slash_idx = parent.rfind('/')
      raw_var = parent[slash_idx + 1 :] if slash_idx >= 0 else ''
      store_candidate = parent[:slash_idx].rstrip('/') if slash_idx > 0 else ''
      if slash_idx <= 0 or not raw_var or not store_candidate:
        raise ValueError(
            f"Invalid .zarray URI '{uri}': expected a store directory above"
            ' the array directory (for example,'
            ' /path/to/store.zarr/var/.zarray).'
        )
      store_uri = store_candidate
      if not inferred_var:
        inferred_var = raw_var
      zmetadata_uri = _join_store_uri(store_uri, '.zmetadata')
    else:
      store_uri = cleaned
      zmetadata_uri = _join_store_uri(store_uri, '.zmetadata')

  zarray_uri = (
      _join_store_uri(store_uri, inferred_var, '.zarray')
      if inferred_var
      else None
  )
  return ResolvedZarrUri(
      store_uri=store_uri,
      zmetadata_uri=zmetadata_uri,
      variable=inferred_var,
      zarray_uri=zarray_uri,
  )


@dataclasses.dataclass
class _GcsSessionCache:
  """Per-run cache for GCS storage client and bucket metadata lookups."""

  client: Any | None = None
  buckets: dict[tuple[str | None, str], Any] = dataclasses.field(
      default_factory=dict
  )


def _extract_gcs_locations(bucket: Any) -> tuple[str, ...]:
  """Extracts uppercase Cloud Storage locations (custom placement or split)."""
  custom_locs = getattr(bucket, 'data_locations', None) or []
  if custom_locs:
    return tuple(str(loc).upper() for loc in custom_locs if loc)
  raw_loc = getattr(bucket, 'location', None) or ''
  return tuple(
      part.strip().upper() for part in raw_loc.split('+') if part.strip()
  )


def _is_valid_gcs_locations(locations: Sequence[str]) -> bool:
  if not locations:
    return True
  return any(loc.upper() in SUPPORTED_GCS_LOCATIONS for loc in locations)


def _read_gcs_bytes(
    uri: str,
    max_bytes: int,
    project: str | None = None,
    gcs_cache: _GcsSessionCache | None = None,
) -> tuple[bytes, tuple[str, ...]]:
  """Reads up to max_bytes from a gs:// URI and retrieves bucket locations."""
  without_scheme = uri[len('gs://') :]
  parts = without_scheme.split('/', 1)
  if len(parts) != 2 or not parts[0] or not parts[1]:
    raise RuntimeError(f'Invalid Cloud Storage URI: {uri}')
  bucket_name, blob_name = parts[0], parts[1]

  try:
    # Keep GCS SDK imports lazy so local and HTTP(S) stores run with stdlib.
    # pylint: disable=g-import-not-at-top
    from google import auth
    from google.auth import exceptions as auth_exceptions
    from google.cloud import exceptions as cloud_exceptions
    from google.cloud import storage
    # pylint: enable=g-import-not-at-top
  except ImportError as err:
    raise RuntimeError(
        'Reading gs:// URIs requires google-auth and google-cloud-storage. '
        'Install them or run with `uv run validate_zarr_for_ee.py`.'
    ) from err

  client = gcs_cache.client if gcs_cache is not None else None
  if client is None:
    try:
      credentials, default_project = auth.default()
    except auth_exceptions.DefaultCredentialsError as err:
      raise RuntimeError(
          'Application Default Credentials (ADC) not found. Run '
          '`gcloud auth application-default login`.'
      ) from err
    except auth_exceptions.GoogleAuthError as err:
      raise RuntimeError(
          'Failed to load Google Cloud credentials; run '
          f'`gcloud auth application-default login`: {err}'
      ) from err

    client = storage.Client(
        project=project or default_project, credentials=credentials
    )
    if gcs_cache is not None:
      gcs_cache.client = client

  bucket_key = (project, bucket_name)
  bucket = gcs_cache.buckets.get(bucket_key) if gcs_cache is not None else None
  if bucket is None:
    try:
      bucket = client.get_bucket(bucket_name)
    except cloud_exceptions.NotFound as err:
      raise RuntimeError(f'GCS bucket not found: gs://{bucket_name}') from err
    except (cloud_exceptions.Forbidden, cloud_exceptions.Unauthorized) as err:
      raise RuntimeError(
          f'Permission denied reading bucket gs://{bucket_name} (Earth Engine '
          'and bucket checks require roles/storage.bucketViewer): '
          f'{err}'
      ) from err
    except (
        auth_exceptions.RefreshError,
        auth_exceptions.GoogleAuthError,
    ) as err:
      raise RuntimeError(
          'Google Cloud credentials failed or expired; run '
          f'`gcloud auth application-default login`: {err}'
      ) from err
    except (cloud_exceptions.GoogleCloudError, OSError) as err:
      raise RuntimeError(
          f'Failed to inspect bucket gs://{bucket_name}: {err}'
      ) from err
    if gcs_cache is not None:
      gcs_cache.buckets[bucket_key] = bucket

  locations = _extract_gcs_locations(bucket)

  try:
    blob = bucket.get_blob(blob_name)
    if blob is None:
      raise FileNotFoundError(f'GCS object not found: {uri}')
    if blob.size == 0:
      return b'', locations
    end_byte = (
        min(blob.size - 1, max_bytes - 1)
        if blob.size is not None
        else max_bytes - 1
    )
    return blob.download_as_bytes(start=0, end=end_byte), locations
  except FileNotFoundError:
    raise
  except cloud_exceptions.NotFound as err:
    raise FileNotFoundError(f'GCS object not found: {uri}') from err
  except cloud_exceptions.RequestRangeNotSatisfiable as err:
    blob_obj = bucket.get_blob(blob_name)
    if blob_obj is None:
      raise FileNotFoundError(f'GCS object not found: {uri}') from err
    if blob_obj.size == 0:
      return b'', locations
    raise RuntimeError(f'Range error reading {uri}: {err}') from err
  except (cloud_exceptions.Forbidden, cloud_exceptions.Unauthorized) as err:
    raise RuntimeError(
        f'Permission denied reading {uri} (Earth Engine requires '
        'roles/storage.objectViewer and roles/storage.bucketViewer): '
        f'{err}'
    ) from err
  except (auth_exceptions.RefreshError, auth_exceptions.GoogleAuthError) as err:
    raise RuntimeError(
        'Google Cloud credentials failed or expired; run '
        f'`gcloud auth application-default login`: {err}'
    ) from err
  except (cloud_exceptions.GoogleCloudError, OSError) as err:
    raise RuntimeError(f'Failed to read {uri}: {err}') from err


def _read_http_bytes(uri: str, max_bytes: int) -> tuple[bytes, tuple[str, ...]]:
  """Reads up to max_bytes from an HTTP or HTTPS URL."""
  req = urllib.request.Request(
      uri,
      headers={
          'Range': f'bytes=0-{max_bytes - 1}',
          'User-Agent': 'validate-zarr-for-ee/1.0',
      },
  )
  try:
    with urllib.request.urlopen(req, timeout=15) as resp:
      return resp.read(max_bytes), ()
  except urllib.error.HTTPError as err:
    try:
      if err.code == 404:
        raise FileNotFoundError(
            f'HTTP resource not found (404): {uri}'
        ) from err
      if err.code == 416:
        content_range = (
            err.headers.get('Content-Range', '') if err.headers else ''
        )
        if content_range.strip().endswith('/0'):
          return b'', ()
      raise RuntimeError(f'HTTP error {err.code} reading {uri}: {err}') from err
    finally:
      err.close()
  except (
      urllib.error.URLError,
      http.client.HTTPException,
      OSError,
      ValueError,
  ) as err:
    raise RuntimeError(f'URL error reading {uri}: {err}') from err


def _read_local_bytes(
    uri: str, max_bytes: int
) -> tuple[bytes, tuple[str, ...]]:
  """Reads up to max_bytes from a local filesystem path."""
  try:
    with open(uri, 'rb') as file_handle:
      return file_handle.read(max_bytes), ()
  except FileNotFoundError:
    raise
  except (OSError, ValueError) as err:
    raise RuntimeError(f'Failed to read local file {uri}: {err}') from err


def _read_bytes_from_uri(
    uri: str,
    max_bytes: int,
    project: str | None = None,
    gcs_cache: _GcsSessionCache | None = None,
) -> tuple[bytes, tuple[str, ...]]:
  """Reads up to max_bytes from a local path, gs:// URI, or HTTP(S) URL."""
  if uri.startswith('gs://'):
    return _read_gcs_bytes(uri, max_bytes, project=project, gcs_cache=gcs_cache)
  if uri.startswith(('http://', 'https://')):
    return _read_http_bytes(uri, max_bytes)
  return _read_local_bytes(uri, max_bytes)


def _is_valid_metadata_path(path: str) -> bool:
  """Checks .zmetadata key suffix and rejects bad segments or NUL bytes."""
  if (
      not _VALID_METADATA_PATH_RE.fullmatch(path)
      or '\\' in path
      or '\x00' in path
  ):
    return False
  segments = path.split('/')
  return all(seg and seg not in ('.', '..') for seg in segments[:-1])


def _validate_metadata_paths(
    metadata: Mapping[str, Any], errors: list[str]
) -> set[str]:
  """Checks consolidated metadata key suffixes and parent-child structure."""
  valid_paths: list[str] = []
  for path in sorted(metadata.keys()):
    if not _is_valid_metadata_path(path):
      errors.append(
          f'{path!r} is invalid in .zmetadata. Paths must end with '
          "'.zarray', '.zattrs', or '.zgroup' and cannot contain empty, '.', "
          "'..', backslash, or NUL bytes."
      )
      continue
    valid_paths.append(path)

  parents: set[str] = set()
  for path in valid_paths:
    slash_idx = path.rfind('/')
    parents.add(path[: slash_idx + 1] if slash_idx >= 0 else '')

  for parent in sorted(parents):
    has_zarray = f'{parent}.zarray' in metadata
    has_zgroup = f'{parent}.zgroup' in metadata
    if has_zarray == has_zgroup:
      errors.append(
          f"Exactly one of '{parent}.zarray' or '{parent}.zgroup' must be "
          'present in .zmetadata.'
      )
    if parent and has_zgroup:
      errors.append(
          f"Found unexpected nested group node '{parent}.zgroup'. Flat "
          '1-level hierarchy is required (all root children must be arrays).'
      )
    if has_zarray:
      for path in valid_paths:
        if len(path) > len(parent) + 7 and path.startswith(parent):
          errors.append(
              f"An array cannot have child nodes: '{path}' cannot descend "
              f"from '{parent}.zarray'."
          )
    if parent:
      trimmed = parent[:-1]
      gp_slash = trimmed.rfind('/')
      grandparent = trimmed[: gp_slash + 1] if gp_slash >= 0 else ''
      if f'{grandparent}.zgroup' not in metadata:
        errors.append(f"'{grandparent}.zgroup' is missing in .zmetadata.")
  return parents


def validate_hierarchy_and_root(
    zmetadata_obj: Mapping[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
  """Validates .zmetadata root keys, nesting depth, and flat 1-level hierarchy.

  Args:
    zmetadata_obj: Decoded JSON mapping from `.zmetadata`.

  Returns:
    Tuple `(errors, array_nodes)` where `array_nodes` maps top-level array names
    to `{'zarray': ..., 'zattrs': ...}` dictionaries.
  """
  errors: list[str] = []
  if _max_json_nesting_depth(zmetadata_obj) > MAX_JSON_NESTING_DEPTH:
    errors.append(
        f'Invalid JSON: Nesting limit of {MAX_JSON_NESTING_DEPTH} exceeded.'
    )

  unexpected_top = sorted(
      set(zmetadata_obj.keys()) - EXPECTED_ZMETADATA_TOP_KEYS
  )
  if unexpected_top:
    errors.append(f'Unexpected top-level keys in .zmetadata: {unexpected_top}.')

  if zmetadata_obj.get('zarr_consolidated_format') != 1 or isinstance(
      zmetadata_obj.get('zarr_consolidated_format'), bool
  ):
    errors.append(
        "'zarr_consolidated_format' in .zmetadata must be 1, got "
        f"{zmetadata_obj.get('zarr_consolidated_format')!r}."
    )

  metadata = zmetadata_obj.get('metadata')
  if not isinstance(metadata, Mapping):
    errors.append("'.zmetadata' must contain a 'metadata' object.")
    return errors, {}

  if '.zgroup' not in metadata or '.zarray' in metadata:
    errors.append(
        "'.zmetadata' metadata must contain root '.zgroup' and must not "
        "contain root '.zarray'."
    )
    return errors, {}

  root_zgroup = metadata.get('.zgroup')
  if not isinstance(root_zgroup, Mapping):
    errors.append("Root '.zgroup' must be a JSON object.")
  else:
    if root_zgroup.get('zarr_format') != 2 or isinstance(
        root_zgroup.get('zarr_format'), bool
    ):
      errors.append(
          "Root '.zgroup' must have 'zarr_format': 2, got "
          f"{root_zgroup.get('zarr_format')!r}. Zarr v3 is not supported."
      )
    extra_zgroup = sorted(set(root_zgroup.keys()) - EXPECTED_ZGROUP_KEYS)
    if extra_zgroup:
      errors.append(f"Root '.zgroup' has unexpected keys: {extra_zgroup}.")

  if '.zattrs' in metadata and not isinstance(metadata['.zattrs'], Mapping):
    errors.append("Root '.zattrs' must be a JSON object.")

  parents = _validate_metadata_paths(metadata, errors)

  array_nodes: dict[str, dict[str, Any]] = {}
  for parent in sorted(parents):
    if not parent or '/' in parent[:-1]:
      continue
    if f'{parent}.zarray' in metadata:
      arr_name = parent[:-1]
      zarray_val = metadata.get(f'{parent}.zarray')
      has_zattrs = f'{parent}.zattrs' in metadata
      zattrs_val = metadata.get(f'{parent}.zattrs')
      if not isinstance(zarray_val, Mapping):
        errors.append(f"'{arr_name}/.zarray' must be a JSON object.")
      elif has_zattrs and not isinstance(zattrs_val, Mapping):
        errors.append(f"'{arr_name}/.zattrs' must be a JSON object.")
      else:
        array_nodes[arr_name] = {
            'zarray': dict(zarray_val),
            'zattrs': (
                dict(zattrs_val) if isinstance(zattrs_val, Mapping) else {}
            ),
        }

  return errors, array_nodes


def _validate_zattrs_keys(
    array_name: str, zattrs: Mapping[str, Any], errors: list[str]
) -> None:
  """Checks Earth Engine property naming rules on data array .zattrs."""
  for key, val in zattrs.items():
    if not key or '.' in key:
      errors.append(
          f"'{array_name}/.zattrs': Invalid property name {key!r} (keys must "
          "be non-empty and cannot contain '.')."
      )
    if key == 'system:index' and val is not None and not isinstance(val, str):
      errors.append(
          f"'{array_name}/.zattrs': Value of property 'system:index' must be a "
          'string.'
      )


def _validate_compressor(
    array_name: str,
    compressor: Any,
    itemsize: int | None,
    errors: list[str],
    warnings: list[str],
) -> str:
  """Validates .zarray compressor config against supported codecs and Blosc rules."""
  if compressor is None:
    return 'none'
  if not isinstance(compressor, Mapping):
    errors.append(
        f"'{array_name}/.zarray': 'compressor' must be a JSON object or null."
    )
    return str(compressor)

  comp_id = compressor.get('id')
  if not isinstance(comp_id, str):
    errors.append(f"'{array_name}/.zarray': 'compressor.id' must be a string.")
    return str(comp_id)

  if comp_id not in SUPPORTED_COMPRESSOR_IDS:
    errors.append(
        f"'{array_name}/.zarray': The compression codec {comp_id!r} is "
        'unsupported. Supported codecs are '
        "['blosc', 'gzip', 'lz4', 'zlib', 'zstd']."
    )
    return comp_id

  if comp_id != 'blosc':
    return comp_id

  cname = compressor.get('cname')
  shuffle = compressor.get('shuffle', 1)
  summary = f'blosc(cname={cname}, shuffle={shuffle})'
  if not isinstance(cname, str) or cname not in SUPPORTED_BLOSC_CNAMES:
    errors.append(
        f"'{array_name}/.zarray': The Blosc meta-compression codec {cname!r} "
        'is not supported. Supported Blosc codecs are '
        "['lz4', 'lz4hc', 'zlib', 'zstd']."
    )
  if shuffle == 2:
    errors.append(
        f"'{array_name}/.zarray': Blosc bit-shuffle (shuffle=2) is not "
        'supported. Use shuffle=1 (byte-shuffle) or shuffle=0 (no shuffle).'
    )
  elif shuffle == -1 and itemsize == 1:
    warnings.append(
        f"'{array_name}/.zarray': Blosc auto-shuffle (shuffle=-1) on 1-byte "
        'types can encode chunks with bit-shuffle (shuffle=2), which Earth '
        'Engine rejects.'
    )
  return summary


def _validate_shape_and_chunks(
    array_name: str,
    zarray: Mapping[str, Any],
    is_coordinate: bool,
    errors: list[str],
) -> tuple[tuple[int, ...], tuple[int, ...]]:
  """Validates array shape/chunk lists and returns validated tuples."""
  raw_shape = zarray.get('shape')
  raw_chunks = zarray.get('chunks')
  shape: tuple[int, ...] | None = None
  chunks: tuple[int, ...] | None = None

  if 'shape' in zarray:
    if not isinstance(raw_shape, list) or not all(
        _is_int32(x) for x in raw_shape
    ):
      errors.append(
          f"'{array_name}/.zarray': 'shape' must be an array of 32-bit"
          ' integers.'
      )
    else:
      shape = tuple(raw_shape)

  if 'chunks' in zarray:
    if not isinstance(raw_chunks, list) or not all(
        _is_int32(x) for x in raw_chunks
    ):
      errors.append(
          f"'{array_name}/.zarray': 'chunks' must be an array of 32-bit"
          ' integers.'
      )
    else:
      chunks = tuple(raw_chunks)

  if shape is None:
    return (), chunks or ()

  rank = len(shape)
  if is_coordinate:
    if rank != 1:
      errors.append(
          f"'{array_name}/.zarray': 'shape' (length {rank}) must define 1 "
          'dimension (length 1) for a coordinate array.'
      )
    elif shape[0] <= 1:
      errors.append(
          f"'{array_name}/.zarray': 'shape' must have > 1 element for a "
          'coordinate array.'
      )
    if chunks is not None and len(chunks) == 1 and chunks[0] <= 1:
      errors.append(
          f"'{array_name}/.zarray': 'chunks' must have > 1 element for a "
          'coordinate array.'
      )
  else:
    if rank < 2:
      errors.append(
          f"'{array_name}/.zarray': 'shape' (length {rank}) must define at "
          'least 2 dimensions (length >= 2).'
      )
    elif rank > MAX_RANK:
      errors.append(
          f"'{array_name}/.zarray': 'shape' (length {rank}) may define at "
          f'most {MAX_RANK} dimensions (length <= {MAX_RANK}).'
      )

  for idx, s_val in enumerate(shape):
    if s_val <= 0:
      errors.append(
          f"'{array_name}/.zarray': 'shape' elements must be positive. "
          f'Got {s_val} at index {idx}.'
      )

  if chunks is None:
    return shape, ()

  if len(chunks) != rank:
    errors.append(
        f"'{array_name}/.zarray': 'chunks' (length {len(chunks)}) must have "
        f"the same length as 'shape' (length {rank})."
    )
    return shape, chunks

  for idx, c_val in enumerate(chunks):
    if c_val <= 0:
      errors.append(
          f"'{array_name}/.zarray': 'chunks' elements must be positive. "
          f'Got {c_val} at index {idx}.'
      )
  return shape, chunks


def _validate_chunk_budgets(
    array_name: str,
    shape: tuple[int, ...],
    chunks: tuple[int, ...],
    itemsize: int | None,
    is_coordinate: bool,
    errors: list[str],
    warnings: list[str],
) -> tuple[int, int]:
  """Checks total elements, decompressed chunk size, chunk counts, and tiles."""
  rank = len(shape)
  if (
      not shape
      or len(chunks) != rank
      or (is_coordinate and rank != 1)
      or (not is_coordinate and not 2 <= rank <= MAX_RANK)
      or not all(s > 0 for s in shape)
      or not all(c > 0 for c in chunks)
  ):
    return 0, 0

  if math.prod(shape) > MAX_INT64:
    errors.append(
        f"'{array_name}/.zarray': Total elements in 'shape' exceed 2^63 - 1."
    )

  decompressed_chunk_bytes = 0
  if itemsize is not None:
    decompressed_chunk_bytes = math.prod(chunks) * itemsize
    if decompressed_chunk_bytes > MAX_DECOMPRESSED_CHUNK_SIZE_BYTES:
      errors.append(
          f"'{array_name}/.zarray': Decompressed chunk size "
          f'({decompressed_chunk_bytes} bytes) exceeds maximum '
          f'({MAX_DECOMPRESSED_CHUNK_SIZE_BYTES} bytes).'
      )

  total_chunks = math.prod(math.ceil(s / c) for s, c in zip(shape, chunks))
  if total_chunks > MAX_INT32:
    errors.append(
        f"'{array_name}/.zarray': Total chunk count ({total_chunks}) exceeds "
        '2^31 - 1.'
    )

  if not is_coordinate and rank >= 2:
    shape_h, shape_w = shape[-2], shape[-1]
    chunk_h, chunk_w = chunks[-2], chunks[-1]
    min_h = min(shape_h, MIN_SPATIAL_CHUNK_LENGTH)
    min_w = min(shape_w, MIN_SPATIAL_CHUNK_LENGTH)
    if chunk_h < min_h or chunk_w < min_w:
      errors.append(
          f"'{array_name}/.zarray': Spatial chunk dimensions ({chunk_h}, "
          f'{chunk_w}) must be >= ({min_h}, {min_w}) for shape '
          f'({shape_h}, {shape_w}).'
      )

    if rank > 2:
      planes = math.prod(
          math.ceil(s / c) for s, c in zip(shape[:-2], chunks[:-2])
      )
      if planes > MAX_CHUNK_PLANE_COUNT:
        warnings.append(
            f"'{array_name}' has {planes} chunk planes along non-spatial "
            f'dimensions (> {MAX_CHUNK_PLANE_COUNT} limit per Image read); '
            'pass starts/ends slices or use '
            'ee.ImageCollection.loadZarrV2Array().'
        )

  return decompressed_chunk_bytes, total_chunks


def _validate_fill_value(
    array_name: str,
    fill_value: Any,
    ee_type: str | None,
    errors: list[str],
    warnings: list[str],
) -> None:
  """Validates fill_value type and emits masking or precision warnings."""
  if fill_value is None:
    return
  valid_fill = (
      (isinstance(fill_value, int) and not isinstance(fill_value, bool))
      or (isinstance(fill_value, float) and math.isfinite(fill_value))
      or (
          isinstance(fill_value, str)
          and fill_value in ('NaN', 'Infinity', '-Infinity')
      )
  )
  if not valid_fill:
    errors.append(
        f"'{array_name}/.zarray': 'fill_value' must be a finite number, 'NaN', "
        f"'Infinity', '-Infinity', or null. Got {fill_value!r}."
    )
    return
  if (
      ee_type == 'int64'
      and isinstance(fill_value, int)
      and not isinstance(fill_value, bool)
      and abs(fill_value) > MAX_FLOAT64_EXACT_INT
  ):
    warnings.append(
        f"'{array_name}/.zarray': int64 fill_value={fill_value} exceeds 2^53 "
        'and may lose precision because Earth Engine parses fill_value as '
        'double.'
    )


def _validate_linked_coordinates(
    array_name: str,
    shape: tuple[int, ...],
    dimension_names: tuple[str, ...],
    all_array_nodes: Mapping[str, Mapping[str, Any]],
    errors: list[str],
    warnings: list[str],
) -> None:
  """Validates linked 1D Y and X coordinate nodes for a >=2D data array."""
  rank = len(shape)
  if rank < 2 or len(dimension_names) != rank:
    return
  for axis_label, dim_name, expected_len in (
      ('Y', dimension_names[-2], shape[-2]),
      ('X', dimension_names[-1], shape[-1]),
  ):
    if dim_name not in all_array_nodes:
      errors.append(
          f"Coordinate array '{dim_name}/.zarray' (for {axis_label} "
          f"dimension '{dim_name}') must be present in .zmetadata."
      )
      continue
    coord_node = all_array_nodes[dim_name]
    coord_res = validate_array_node(
        dim_name, coord_node, all_array_nodes, is_coordinate=True
    )
    errors.extend(coord_res.errors)
    warnings.extend(coord_res.warnings)
    if coord_res.shape and coord_res.shape[0] != expected_len:
      errors.append(
          f"Coordinate array '{dim_name}/.zarray' has length "
          f'{coord_res.shape[0]}, expected {expected_len} matching '
          f"'{array_name}/.zarray'."
      )


def validate_array_node(
    array_name: str,
    array_node: Mapping[str, Any],
    all_array_nodes: Mapping[str, Mapping[str, Any]],
    is_coordinate: bool = False,
) -> ArrayValidation:
  """Validates a Zarr v2 array node against Earth Engine array constraints.

  Args:
    array_name: Key name of the array inside `.zmetadata`.
    array_node: Mapping with `'zarray'` and `'zattrs'` dicts.
    all_array_nodes: All top-level array nodes in the store.
    is_coordinate: True when validating a 1D spatial coordinate array.

  Returns:
    An `ArrayValidation` instance detailing pass/fail status, parsed metadata,
    errors, and warnings.
  """
  errors: list[str] = []
  warnings: list[str] = []
  zarray = array_node.get('zarray', {})
  zattrs = array_node.get('zattrs', {})

  for req_key in REQUIRED_ZARRAY_KEYS:
    if req_key not in zarray:
      errors.append(f"'{array_name}/.zarray': '{req_key}' must be present.")

  if 'zarr_format' in zarray and (
      zarray.get('zarr_format') != 2
      or isinstance(zarray.get('zarr_format'), bool)
  ):
    errors.append(
        f"'{array_name}/.zarray': 'zarr_format' must be 2, got "
        f"{zarray.get('zarr_format')!r}."
    )

  shape, chunks = _validate_shape_and_chunks(
      array_name, zarray, is_coordinate, errors
  )
  rank = len(shape)

  if 'dtype' in zarray:
    dtype_info = parse_zarr_dtype(zarray.get('dtype'))
    if not dtype_info.valid and dtype_info.error:
      errors.append(f"'{array_name}/.zarray': {dtype_info.error}")
  else:
    dtype_info = DtypeInfo(valid=False)
  itemsize = dtype_info.itemsize if dtype_info.valid else None

  decompressed_chunk_bytes, total_chunks = _validate_chunk_budgets(
      array_name, shape, chunks, itemsize, is_coordinate, errors, warnings
  )

  if 'compressor' in zarray:
    compressor_summary = _validate_compressor(
        array_name, zarray.get('compressor'), itemsize, errors, warnings
    )
  else:
    compressor_summary = 'missing'

  order = zarray.get('order')
  if 'order' in zarray and order != 'C':
    errors.append(
        f"'{array_name}/.zarray': 'order' must be 'C' (row-major), got "
        f'{order!r}.'
    )

  filters = zarray.get('filters')
  if 'filters' in zarray and filters is not None:
    errors.append(
        f"'{array_name}/.zarray': 'filters' must be null (even [] is "
        f'rejected). Got {filters!r}.'
    )

  dim_sep = zarray.get('dimension_separator', '.')
  if (
      not isinstance(dim_sep, str)
      or dim_sep not in SUPPORTED_DIMENSION_SEPARATORS
  ):
    errors.append(
        f"'{array_name}/.zarray': 'dimension_separator' must be '.' or '/'. "
        f'Got {dim_sep!r}.'
    )

  fill_value = zarray.get('fill_value')
  if 'fill_value' in zarray:
    _validate_fill_value(
        array_name, fill_value, dtype_info.ee_type, errors, warnings
    )

  if not is_coordinate:
    if not array_name or '.' in array_name:
      errors.append(
          f"'{array_name}/.zarray': Invalid band name {array_name!r} (data "
          "array names must be non-empty and cannot contain '.')."
      )
    _validate_zattrs_keys(array_name, zattrs, errors)

  raw_dims = zattrs.get('_ARRAY_DIMENSIONS')
  dimension_names: tuple[str, ...] = ()
  if not isinstance(raw_dims, list) or not all(
      isinstance(d, str) for d in raw_dims
  ):
    errors.append(
        f"'{array_name}/.zattrs': '_ARRAY_DIMENSIONS' must be present as an "
        'array of strings.'
    )
  elif shape and len(raw_dims) != rank:
    errors.append(
        f"'{array_name}/.zattrs': '_ARRAY_DIMENSIONS' (length {len(raw_dims)}) "
        f"must match 'shape' length ({rank})."
    )
  else:
    dimension_names = tuple(raw_dims)

  if not is_coordinate:
    _validate_linked_coordinates(
        array_name, shape, dimension_names, all_array_nodes, errors, warnings
    )
    if fill_value is not None:
      warnings.append(
          f"'{array_name}' defines fill_value={fill_value!r}. Earth Engine "
          'only auto-masks missing chunks (404) when fill_value is null; '
          'mask sentinel or NaN values explicitly in Earth Engine.'
      )
    if 'scale_factor' in zattrs or 'add_offset' in zattrs:
      scale_f = zattrs.get('scale_factor', 1.0)
      offset_f = zattrs.get('add_offset', 0.0)
      warnings.append(
          f"'{array_name}/.zattrs' has scale_factor={scale_f} and "
          f'add_offset={offset_f}. Earth Engine does not auto-apply them; '
          f'apply img.multiply({scale_f}).add({offset_f}) in Earth Engine.'
      )

  return ArrayValidation(
      array_name=array_name,
      zarray_uri='',
      valid=not errors,
      rank=rank,
      shape=shape,
      chunks=chunks,
      dtype=zarray.get('dtype'),
      ee_pixel_type=dtype_info.ee_type,
      compressor=compressor_summary,
      fill_value=fill_value,
      order=order,
      filters=filters,
      dimension_separator=dim_sep,
      dimension_names=dimension_names,
      decompressed_chunk_bytes=decompressed_chunk_bytes,
      total_chunks=total_chunks,
      derived_affine_transform=None,
      errors=tuple(errors),
      warnings=tuple(warnings),
  )


def _validate_and_maybe_unpack_blosc(
    coord_name: str,
    raw_bytes: bytes,
    compressor: Mapping[str, Any],
    expected_bytes: int,
) -> tuple[bytes | None, str | None]:
  """Validates a Blosc chunk header and extracts MEMCPY data if uncompressed."""
  if len(raw_bytes) < _BLOSC_HEADER_BYTES:
    return None, (
        f"Coordinate chunk '{coord_name}/0' Blosc payload is {len(raw_bytes)} "
        f'bytes, less than the {_BLOSC_HEADER_BYTES}-byte Blosc header.'
    )

  flags = raw_bytes[2]
  typesize = raw_bytes[3]
  if typesize not in (1, 2, 4, 8):
    return None, (
        f"Coordinate chunk '{coord_name}/0' has invalid Blosc typeSize "
        f'{typesize} (must be 1, 2, 4, or 8).'
    )

  nbytes, blocksize, cbytes = struct.unpack_from('<III', raw_bytes, 4)
  if nbytes != expected_bytes:
    return None, (
        f"Coordinate chunk '{coord_name}/0' Blosc header numBytes ({nbytes}) "
        f'does not match expected chunk byte size ({expected_bytes}).'
    )
  if cbytes != len(raw_bytes):
    return None, (
        f"Coordinate chunk '{coord_name}/0' Blosc header numCompressedBytes "
        f'({cbytes}) does not match actual chunk length ({len(raw_bytes)}).'
    )
  if flags & _BLOSC_FLAG_BIT_SHUFFLE:
    return None, (
        f"Coordinate chunk '{coord_name}/0' uses Blosc bit-shuffle (shuffle=2),"
        ' which Earth Engine does not support.'
    )
  if flags & _BLOSC_FLAG_RESERVED_BIT_3:
    return None, (
        f"Coordinate chunk '{coord_name}/0' has reserved Blosc flag bit 3 set "
        '(must be 0).'
    )

  comp_code = (flags >> 5) & 0x07
  header_cname = _BLOSC_CNAME_BY_CODE.get(comp_code)
  expected_cname = compressor.get('cname')
  cname_matches = header_cname == expected_cname or (
      header_cname == 'lz4' and expected_cname == 'lz4hc'
  )
  if header_cname is None or not cname_matches:
    return None, (
        f"Coordinate chunk '{coord_name}/0' Blosc header codec "
        f'{header_cname!r} does not match .zarray cname {expected_cname!r}.'
    )

  is_memcpy = bool(flags & _BLOSC_FLAG_MEMCPY)
  if nbytes > 0:
    if blocksize == 0 or blocksize > nbytes:
      return None, (
          f"Coordinate chunk '{coord_name}/0' has invalid Blosc blocksize "
          f'{blocksize} for numBytes {nbytes}.'
      )
    if not is_memcpy:
      num_blocks = math.ceil(nbytes / blocksize)
      required_offset_bytes = num_blocks * 4
      remaining = len(raw_bytes) - _BLOSC_HEADER_BYTES
      if remaining < required_offset_bytes:
        return None, (
            f"Coordinate chunk '{coord_name}/0' compressed Blosc payload "
            f'needs {required_offset_bytes} bytes for {num_blocks} block '
            f'offset(s), got {remaining} bytes.'
        )
      offset_view = memoryview(raw_bytes)[
          _BLOSC_HEADER_BYTES : _BLOSC_HEADER_BYTES + required_offset_bytes
      ]
      for block_idx, (block_start,) in enumerate(
          struct.iter_unpack('<i', offset_view)
      ):
        if block_start < 0 or block_start >= cbytes:
          return None, (
              f"Coordinate chunk '{coord_name}/0' has out-of-bounds Blosc "
              f'block {block_idx} start offset {block_start} '
              f'(cbytes={cbytes}).'
          )

  if is_memcpy:
    payload = raw_bytes[_BLOSC_HEADER_BYTES:]
    if len(payload) != nbytes:
      return None, (
          f"Coordinate chunk '{coord_name}/0' Blosc MEMCPY payload length "
          f'({len(payload)}) does not match numBytes ({nbytes}).'
      )
    return payload, None
  return None, None


def _decompress_zlib_bounded(raw_bytes: bytes, max_bytes: int) -> bytes | None:
  """Decompresses zlib bytes up to max_bytes, returning None if exceeded."""
  bounded_max = min(max(max_bytes, 0), MAX_DECOMPRESSED_CHUNK_SIZE_BYTES)
  limit = bounded_max + 1
  decomp = zlib.decompressobj()
  chunks: list[bytes] = []
  remaining = limit
  data = raw_bytes
  while data:
    out = decomp.decompress(data, max_length=remaining)
    chunks.append(out)
    remaining -= len(out)
    if remaining <= 0 or decomp.eof:
      break
    data = decomp.unconsumed_tail
  if remaining <= 0 or decomp.unconsumed_tail:
    return None
  tail = decomp.flush()
  if tail:
    chunks.append(tail)
  if not decomp.eof:
    raise zlib.error('incomplete or truncated zlib stream')
  if decomp.unused_data:
    raise zlib.error('trailing data after zlib stream')
  total = b''.join(chunks)
  return None if len(total) > bounded_max else total


def _decompress_gzip_bounded(raw_bytes: bytes, max_bytes: int) -> bytes | None:
  """Decompresses gzip bytes up to max_bytes, returning None if exceeded."""
  bounded_max = min(max(max_bytes, 0), MAX_DECOMPRESSED_CHUNK_SIZE_BYTES)
  limit = bounded_max + 1
  with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz_file:
    payload = gz_file.read(limit)
  return None if len(payload) > bounded_max else payload


def _decompress_coordinate_chunk0(
    coord_name: str,
    raw_bytes: bytes,
    compressor: Any,
    expected_bytes: int,
) -> tuple[bytes | None, CoordinateDecode | None]:
  """Decompresses coordinate chunk 0 when supported by Python stdlib."""
  if compressor is None:
    return raw_bytes, None

  if not isinstance(compressor, Mapping):
    return None, CoordinateDecode(
        decoded=False,
        error=f"Invalid compressor configuration on coordinate '{coord_name}'.",
    )

  comp_id = compressor.get('id')
  try:
    if comp_id == 'zlib':
      payload = _decompress_zlib_bounded(raw_bytes, expected_bytes)
    elif comp_id == 'gzip':
      payload = _decompress_gzip_bounded(raw_bytes, expected_bytes)
    else:
      payload = None
  except (zlib.error, gzip.BadGzipFile, EOFError, OSError) as err:
    return None, CoordinateDecode(
        decoded=False,
        error=f"Failed to decompress coordinate chunk '{coord_name}/0': {err}",
    )

  if comp_id in ('zlib', 'gzip'):
    if payload is None:
      return None, CoordinateDecode(
          decoded=False,
          error=(
              f"Coordinate chunk '{coord_name}/0' decompressed output "
              f'exceeds expected {expected_bytes} bytes.'
          ),
      )
    return payload, None

  if comp_id == 'blosc':
    payload, blosc_err = _validate_and_maybe_unpack_blosc(
        coord_name, raw_bytes, compressor, expected_bytes
    )
    if blosc_err is not None:
      return None, CoordinateDecode(decoded=False, error=blosc_err)
    if payload is not None:
      return payload, None

  return None, CoordinateDecode(
      decoded=False,
      note=(
          f"Coordinate chunk '{coord_name}/0' uses {comp_id!r}; "
          'skipped local binary decode.'
      ),
  )


def _scan_coordinate_values(
    coord_name: str,
    decompressed: bytes,
    dtype_info: DtypeInfo,
    last_index: int,
) -> CoordinateDecode:
  """Computes translate, scale, and spacing checks from coordinate chunk 0."""
  fmt = dtype_info.struct_format
  assert fmt is not None
  itemsize = dtype_info.itemsize
  count = last_index + 1
  slice_mv = memoryview(decompressed)[: count * itemsize]

  first_val = float(struct.unpack_from(fmt, slice_mv, 0)[0])
  last_val = float(struct.unpack_from(fmt, slice_mv, last_index * itemsize)[0])
  for endpoint_idx, endpoint_val in ((0, first_val), (last_index, last_val)):
    if not math.isfinite(endpoint_val):
      return CoordinateDecode(
          decoded=False,
          error=(
              f"Coordinate chunk '{coord_name}/0' contains non-finite endpoint "
              f'value {endpoint_val!r} at index {endpoint_idx}.'
          ),
      )

  scale = (last_val - first_val) / float(last_index)
  if not math.isfinite(scale):
    return CoordinateDecode(
        decoded=False,
        error=f"Coordinate chunk '{coord_name}/0' scale overflows float64.",
    )
  zero_spacing = scale == 0.0
  tol = max(1e-6 * abs(scale), 1e-12)

  # C-level equality avoids Python iteration on huge uniform coordinate chunks.
  if zero_spacing and slice_mv[:-itemsize] == slice_mv[itemsize:]:
    return CoordinateDecode(
        decoded=True,
        translate=first_val,
        scale=scale,
        irregular_spacing=False,
        zero_spacing=True,
        intermediate_nonfinite=False,
    )

  is_float = fmt[1] in ('f', 'd')
  arr = array.array(fmt[1])
  if arr.itemsize == itemsize:
    arr.frombytes(slice_mv[itemsize:])
    native_endian = '<' if sys.byteorder == 'little' else '>'
    if itemsize > 1 and fmt[0] != native_endian:
      arr.byteswap()
    values_iter: Any = arr
  else:
    values_iter = (v[0] for v in struct.iter_unpack(fmt, slice_mv[itemsize:]))

  irregular = False
  intermediate_nonfinite = False
  prev_val = first_val
  for idx, raw_val in enumerate(values_iter, start=1):
    if idx == last_index:
      break
    cur_val = raw_val if is_float else float(raw_val)
    if is_float and not math.isfinite(cur_val):
      intermediate_nonfinite = True
      irregular = True
      prev_val = cur_val
      continue
    if not irregular and (
        not math.isfinite(prev_val) or abs((cur_val - prev_val) - scale) > tol
    ):
      irregular = True
    if irregular and (not is_float or intermediate_nonfinite):
      break
    prev_val = cur_val

  if not irregular and (
      not math.isfinite(prev_val) or abs((last_val - prev_val) - scale) > tol
  ):
    irregular = True

  return CoordinateDecode(
      decoded=True,
      translate=first_val,
      scale=scale,
      irregular_spacing=irregular,
      zero_spacing=zero_spacing,
      intermediate_nonfinite=intermediate_nonfinite,
  )


def _decode_coordinate_chunk0(
    store_uri: str,
    coord_name: str,
    coord_zarray: Mapping[str, Any],
    project: str | None = None,
    gcs_cache: _GcsSessionCache | None = None,
) -> CoordinateDecode:
  """Reads chunk '0' of a valid 1D coordinate array and derives translate/scale."""
  if (
      not coord_name
      or '/' in coord_name
      or '\\' in coord_name
      or '\x00' in coord_name
      or coord_name in ('.', '..')
  ):
    return CoordinateDecode(
        decoded=False,
        error=f'Invalid coordinate array name {coord_name!r}.',
    )

  chunk0_uri = _join_store_uri(store_uri, coord_name, '0')
  try:
    raw_bytes, _ = _read_bytes_from_uri(
        chunk0_uri,
        MAX_COORDINATE_CHUNK_SIZE_BYTES + 1,
        project=project,
        gcs_cache=gcs_cache,
    )
  except FileNotFoundError:
    return CoordinateDecode(
        decoded=False,
        error=(
            f"Coordinate chunk '{coord_name}/0' not found ({chunk0_uri}). "
            'Earth Engine requires chunk 0 of each X/Y coordinate array.'
        ),
    )
  except RuntimeError as err:
    return CoordinateDecode(decoded=False, runtime_error=str(err))

  if len(raw_bytes) > MAX_COORDINATE_CHUNK_SIZE_BYTES:
    return CoordinateDecode(
        decoded=False,
        error=(
            f"Coordinate chunk '{coord_name}/0' exceeds maximum size of "
            f'{MAX_COORDINATE_CHUNK_SIZE_BYTES} bytes.'
        ),
    )

  dtype_info = parse_zarr_dtype(coord_zarray.get('dtype'))
  if not dtype_info.valid or not dtype_info.struct_format:
    return CoordinateDecode(
        decoded=False, error=f"Invalid coordinate '{coord_name}' dtype."
    )

  shape_size = int(coord_zarray['shape'][0])
  chunk_size = int(coord_zarray['chunks'][0])
  itemsize = dtype_info.itemsize
  expected_bytes = chunk_size * itemsize
  if expected_bytes <= 0 or expected_bytes > MAX_DECOMPRESSED_CHUNK_SIZE_BYTES:
    return CoordinateDecode(
        decoded=False,
        error=(
            f'Invalid expected coordinate chunk size ({expected_bytes} bytes) '
            f"for '{coord_name}/0'."
        ),
    )
  if expected_bytes > MAX_LOCAL_COORDINATE_DECODE_BYTES:
    return CoordinateDecode(
        decoded=False,
        note=(
            f"Coordinate chunk '{coord_name}/0' expected decompressed size "
            f'({expected_bytes} bytes) exceeds local decode limit of '
            f'{MAX_LOCAL_COORDINATE_DECODE_BYTES} bytes; skipped local binary '
            'decode.'
        ),
    )

  decompressed, early_result = _decompress_coordinate_chunk0(
      coord_name, raw_bytes, coord_zarray.get('compressor'), expected_bytes
  )
  if early_result is not None or decompressed is None:
    return early_result or CoordinateDecode(decoded=False)

  if len(decompressed) != expected_bytes:
    return CoordinateDecode(
        decoded=False,
        error=(
            f"Coordinate chunk '{coord_name}/0' decompressed to "
            f'{len(decompressed)} bytes, expected {expected_bytes} bytes.'
        ),
    )

  last_index = min(shape_size, chunk_size) - 1
  if last_index <= 0:
    return CoordinateDecode(
        decoded=False,
        error=f"Coordinate chunk '{coord_name}/0' must have length > 1.",
    )

  return _scan_coordinate_values(
      coord_name, decompressed, dtype_info, last_index
  )


def _check_missing_zmetadata(
    store_uri: str,
    zmetadata_uri: str,
    project: str | None,
    gcs_cache: _GcsSessionCache | None = None,
) -> tuple[int, list[str]]:
  """Distinguishes Zarr v3 stores from missing .zmetadata files."""
  zarr_v3_uri = _join_store_uri(store_uri, 'zarr.json')
  try:
    _read_bytes_from_uri(
        zarr_v3_uri, 1024, project=project, gcs_cache=gcs_cache
    )
    return 2, [
        f"Found Zarr v3 metadata ('{zarr_v3_uri}'), but '{zmetadata_uri}' is "
        'missing. Earth Engine supports Zarr v2 only with consolidated '
        'metadata (.zmetadata).'
    ]
  except FileNotFoundError:
    return 2, [
        f"Consolidated metadata '{zmetadata_uri}' was not found. Earth "
        'Engine requires consolidated .zmetadata at the store root.'
    ]
  except RuntimeError as err:
    return 1, [
        f"Consolidated metadata '{zmetadata_uri}' was not found, and probing "
        f"'{zarr_v3_uri}' failed: {err}"
    ]


def _is_coordinate_candidate(node: Mapping[str, Any]) -> bool:
  raw_shape = node['zarray'].get('shape')
  return isinstance(raw_shape, list) and len(raw_shape) == 1


def _enrich_with_coordinate_transform(
    resolved: ResolvedZarrUri,
    report: ArrayValidation,
    array_nodes: Mapping[str, Mapping[str, Any]],
    coord_validations: dict[str, ArrayValidation],
    coord_cache: dict[str, CoordinateDecode],
    project: str | None,
    decode_coordinates: bool,
    gcs_cache: _GcsSessionCache | None = None,
) -> tuple[ArrayValidation, list[str]]:
  """Decodes linked Y/X chunk 0 when valid and attaches derived affine transform."""
  arr_errors = list(report.errors)
  arr_warnings = list(report.warnings)
  runtime_errors: list[str] = []
  affine: tuple[float, ...] | None = None

  if (
      decode_coordinates
      and len(report.shape) == len(report.dimension_names) >= 2
  ):
    dim_y, dim_x = report.dimension_names[-2], report.dimension_names[-1]
    expected_y, expected_x = report.shape[-2], report.shape[-1]
    if dim_x in array_nodes and dim_y in array_nodes:
      matched_dims: dict[str, bool] = {}
      for dim_name, expected_len in ((dim_x, expected_x), (dim_y, expected_y)):
        if dim_name not in coord_validations:
          coord_validations[dim_name] = validate_array_node(
              dim_name, array_nodes[dim_name], array_nodes, is_coordinate=True
          )
        coord_val = coord_validations[dim_name]
        len_matches = (
            bool(coord_val.shape) and coord_val.shape[0] == expected_len
        )
        matched_dims[dim_name] = coord_val.valid and len_matches
        if matched_dims[dim_name] and dim_name not in coord_cache:
          coord_cache[dim_name] = _decode_coordinate_chunk0(
              resolved.store_uri,
              dim_name,
              array_nodes[dim_name]['zarray'],
              project=project,
              gcs_cache=gcs_cache,
          )

      x_dec = coord_cache.get(dim_x) if matched_dims.get(dim_x) else None
      y_dec = coord_cache.get(dim_y) if matched_dims.get(dim_y) else None
      for dec in (d for d in (x_dec, y_dec) if d is not None):
        if dec.runtime_error:
          runtime_errors.append(dec.runtime_error)
          arr_errors.append(dec.runtime_error)
        elif dec.error:
          arr_errors.append(dec.error)
        elif dec.note:
          arr_warnings.append(dec.note)
        if dec.intermediate_nonfinite:
          arr_warnings.append(
              f"Spatial coordinate chunk for '{report.array_name}' contains "
              'non-finite intermediate values; Earth Engine only reads '
              'endpoints (index 0 and lastIndex) for the affine transform.'
          )
        if dec.irregular_spacing:
          arr_warnings.append(
              'Spatial coordinates appear non-uniformly spaced; Earth Engine '
              'derives scale linearly from the first and last values in '
              'chunk 0.'
          )
        if dec.zero_spacing:
          arr_warnings.append(
              'Spatial coordinates in chunk 0 have zero spacing (scale=0.0).'
          )

      if (
          x_dec is not None
          and y_dec is not None
          and x_dec.decoded
          and y_dec.decoded
          and x_dec.scale is not None
          and x_dec.translate is not None
          and y_dec.scale is not None
          and y_dec.translate is not None
      ):
        affine = (
            x_dec.scale,
            0.0,
            x_dec.translate,
            0.0,
            y_dec.scale,
            y_dec.translate,
        )

  updated = dataclasses.replace(
      report,
      zarray_uri=_join_store_uri(
          resolved.store_uri, report.array_name, '.zarray'
      ),
      valid=not arr_errors,
      derived_affine_transform=affine,
      errors=tuple(dict.fromkeys(arr_errors)),
      warnings=tuple(dict.fromkeys(arr_warnings)),
  )
  return updated, runtime_errors


def inspect_zarr_store(
    uri: str,
    variable: str | None = None,
    project: str | None = None,
    decode_coordinates: bool = True,
) -> StoreValidationReport:
  """Inspects a Zarr v2 store and validates it against Earth Engine rules.

  Args:
    uri: Local path, `gs://` URI, or HTTP(S) URL to a store, `.zmetadata`, or
      variable `.zarray`.
    variable: Optional array name to inspect (inspects all >=2D arrays if None).
    project: Optional Google Cloud project ID for `gs://` requests.
    decode_coordinates: Whether to fetch chunk `0` of X/Y coordinate arrays.

  Returns:
    A `StoreValidationReport` containing exit code, findings, and transforms.
  """
  try:
    resolved = resolve_zarr_uris(uri, variable=variable)
  except ValueError as err:
    return StoreValidationReport(
        valid=False,
        exit_code=1,
        store_uri=uri,
        zmetadata_uri='',
        zmetadata_size_bytes=None,
        bucket_locations=(),
        available_data_arrays=(),
        coordinate_arrays=(),
        inspected_arrays=types.MappingProxyType({}),
        errors=(str(err),),
        warnings=(),
    )

  errors: list[str] = []
  warnings: list[str] = []
  gcs_cache = _GcsSessionCache()
  try:
    raw_zmeta, bucket_locations = _read_bytes_from_uri(
        resolved.zmetadata_uri,
        MAX_ZMETADATA_SIZE_BYTES + 1,
        project=project,
        gcs_cache=gcs_cache,
    )
  except FileNotFoundError:
    exit_code, missing_errors = _check_missing_zmetadata(
        resolved.store_uri,
        resolved.zmetadata_uri,
        project,
        gcs_cache=gcs_cache,
    )
    return StoreValidationReport(
        valid=False,
        exit_code=exit_code,
        store_uri=resolved.store_uri,
        zmetadata_uri=resolved.zmetadata_uri,
        zmetadata_size_bytes=None,
        bucket_locations=(),
        available_data_arrays=(),
        coordinate_arrays=(),
        inspected_arrays=types.MappingProxyType({}),
        errors=tuple(missing_errors),
        warnings=(),
    )
  except RuntimeError as err:
    return StoreValidationReport(
        valid=False,
        exit_code=1,
        store_uri=resolved.store_uri,
        zmetadata_uri=resolved.zmetadata_uri,
        zmetadata_size_bytes=None,
        bucket_locations=(),
        available_data_arrays=(),
        coordinate_arrays=(),
        inspected_arrays=types.MappingProxyType({}),
        errors=(str(err),),
        warnings=(),
    )

  zmeta_size = len(raw_zmeta)
  oversized = zmeta_size > MAX_ZMETADATA_SIZE_BYTES
  if oversized:
    errors.append(
        f"Consolidated metadata '{resolved.zmetadata_uri}' exceeds maximum "
        f'size of {MAX_ZMETADATA_SIZE_BYTES} bytes.'
    )

  if bucket_locations and not _is_valid_gcs_locations(bucket_locations):
    errors.append(
        f'GCS bucket location {list(bucket_locations)} is not supported by '
        'Earth Engine. Bucket must be in US, US-CENTRAL1, or a US dual-region '
        'including US-CENTRAL1 (such as NAM4).'
    )

  if oversized:
    return StoreValidationReport(
        valid=False,
        exit_code=2,
        store_uri=resolved.store_uri,
        zmetadata_uri=resolved.zmetadata_uri,
        zmetadata_size_bytes=zmeta_size,
        bucket_locations=bucket_locations,
        available_data_arrays=(),
        coordinate_arrays=(),
        inspected_arrays=types.MappingProxyType({}),
        errors=tuple(errors),
        warnings=(),
    )

  parse_error: str | None = None
  zmetadata_obj: Any = None
  try:
    zmetadata_obj = json.loads(
        raw_zmeta.decode(), parse_constant=_reject_json_constant
    )
  except RecursionError:
    parse_error = (
        f"Error parsing '{resolved.zmetadata_uri}': Invalid JSON: "
        f'Nesting limit of {MAX_JSON_NESTING_DEPTH} exceeded.'
    )
  except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as err:
    parse_error = f"Error parsing '{resolved.zmetadata_uri}': {err}."

  if parse_error is None and not isinstance(zmetadata_obj, Mapping):
    parse_error = f"'{resolved.zmetadata_uri}' must be a JSON object."

  if parse_error is not None:
    errors.append(parse_error)
    return StoreValidationReport(
        valid=False,
        exit_code=2,
        store_uri=resolved.store_uri,
        zmetadata_uri=resolved.zmetadata_uri,
        zmetadata_size_bytes=zmeta_size,
        bucket_locations=bucket_locations,
        available_data_arrays=(),
        coordinate_arrays=(),
        inspected_arrays=types.MappingProxyType({}),
        errors=tuple(errors),
        warnings=(),
    )

  h_errors, array_nodes = validate_hierarchy_and_root(zmetadata_obj)
  errors.extend(h_errors)

  coord_candidates = {
      name
      for name, node in array_nodes.items()
      if _is_coordinate_candidate(node)
  }
  data_array_names = sorted(
      name for name in array_nodes if name not in coord_candidates
  )

  if resolved.variable:
    if resolved.variable not in array_nodes:
      errors.append(
          f"'{resolved.variable}/.zarray' was not found in "
          f"'{resolved.zmetadata_uri}'. Available data arrays: "
          f'{data_array_names}.'
      )
      inspected_names: list[str] = []
    else:
      inspected_names = [resolved.variable]
  else:
    inspected_names = data_array_names
    if not h_errors and not data_array_names:
      errors.append(
          f"No >=2D data arrays found in '{resolved.zmetadata_uri}'. "
          'Earth Engine requires data arrays with at least 2 dimensions.'
      )

  coord_validations: dict[str, ArrayValidation] = {}
  coord_cache: dict[str, CoordinateDecode] = {}
  inspected: dict[str, ArrayValidation] = {}
  runtime_errors: list[str] = []

  for arr_name in inspected_names:
    base_report = validate_array_node(
        arr_name, array_nodes[arr_name], array_nodes, is_coordinate=False
    )
    final_report, arr_runtime_errors = _enrich_with_coordinate_transform(
        resolved,
        base_report,
        array_nodes,
        coord_validations,
        coord_cache,
        project,
        decode_coordinates,
        gcs_cache=gcs_cache,
    )
    inspected[arr_name] = final_report
    errors.extend(final_report.errors)
    warnings.extend(final_report.warnings)
    runtime_errors.extend(arr_runtime_errors)

  unique_errors = tuple(dict.fromkeys(errors))
  unique_warnings = tuple(dict.fromkeys(warnings))
  is_valid = not unique_errors
  if is_valid:
    exit_code = 0
  elif runtime_errors and all(e in runtime_errors for e in unique_errors):
    exit_code = 1
  else:
    exit_code = 2

  return StoreValidationReport(
      valid=is_valid,
      exit_code=exit_code,
      store_uri=resolved.store_uri,
      zmetadata_uri=resolved.zmetadata_uri,
      zmetadata_size_bytes=zmeta_size,
      bucket_locations=bucket_locations,
      available_data_arrays=tuple(data_array_names),
      coordinate_arrays=tuple(sorted(coord_candidates)),
      inspected_arrays=types.MappingProxyType(inspected),
      errors=unique_errors,
      warnings=unique_warnings,
  )


def _format_text_report(report: StoreValidationReport) -> str:
  """Formats a StoreValidationReport as human-readable terminal text."""
  status = 'VALID' if report.valid else 'INVALID'
  lines = [
      f'Status: {status}',
      f'Store URI: {report.store_uri}',
      f'.zmetadata URI: {report.zmetadata_uri}',
  ]
  if report.zmetadata_size_bytes is not None:
    lines.append(
        f'.zmetadata size: {report.zmetadata_size_bytes:,} / '
        f'{MAX_ZMETADATA_SIZE_BYTES:,} bytes'
    )
  if report.bucket_locations:
    lines.append(f"GCS bucket locations: {', '.join(report.bucket_locations)}")
  if report.available_data_arrays:
    lines.append(
        f'Data arrays ({len(report.available_data_arrays)}): '
        f"{', '.join(report.available_data_arrays)}"
    )

  for arr_name, arr in report.inspected_arrays.items():
    arr_status = 'PASS' if arr.valid else 'FAIL'
    lines.append('')
    lines.append(
        f'[{arr_status}] {arr_name} | shape={list(arr.shape)} '
        f'chunks={list(arr.chunks)} dtype={arr.dtype} ({arr.ee_pixel_type}) '
        f'compressor={arr.compressor} dims={list(arr.dimension_names)}'
    )
    if arr.derived_affine_transform is not None:
      lines.append(f'  Affine transform: {list(arr.derived_affine_transform)}')
    for err in arr.errors:
      lines.append(f'  ERROR: {err}')
    for warn in arr.warnings:
      lines.append(f'  WARNING: {warn}')

  top_errors = [
      err
      for err in report.errors
      if not any(err in a.errors for a in report.inspected_arrays.values())
  ]
  top_warnings = [
      warn
      for warn in report.warnings
      if not any(warn in a.warnings for a in report.inspected_arrays.values())
  ]
  if top_errors or top_warnings:
    lines.append('')
    for err in top_errors:
      lines.append(f'ERROR: {err}')
    for warn in top_warnings:
      lines.append(f'WARNING: {warn}')

  return '\n'.join(lines)


def _build_parser() -> argparse.ArgumentParser:
  """Builds the command-line argument parser for the validator."""
  epilog = (
      'Examples:\n  uv run validate_zarr_for_ee.py gs://BUCKET/store.zarr\n  uv'
      ' run validate_zarr_for_ee.py --json gs://BUCKET/store.zarr\n  python3'
      ' validate_zarr_for_ee.py --strict --variable t2m'
      ' /path/to/store.zarr\n\nExit codes:\n  0  Store and inspected arrays'
      ' passed validation.\n  1  Access, authentication, URI, or'
      ' network/runtime error.\n  2  Store failed Earth Engine Zarr v2'
      ' validation (or --strict warnings).'
  )
  parser = argparse.ArgumentParser(
      description=(
          'Validate a Zarr v2 store against Google Earth Engine requirements.'
      ),
      epilog=epilog,
      formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
      'uri',
      help=(
          'Local path, gs:// URI, or HTTP(S) URL to a Zarr store, .zmetadata, '
          'or variable .zarray.'
      ),
  )
  parser.add_argument(
      '--variable',
      help='Validate only this variable/array name from .zmetadata.',
  )
  parser.add_argument(
      '--project',
      help='Optional Google Cloud project ID for gs:// requests.',
  )
  parser.add_argument(
      '--no-decode-coords',
      action='store_true',
      help='Skip reading chunk 0 of X/Y coordinate arrays.',
  )
  parser.add_argument(
      '--strict',
      action='store_true',
      help='Exit with code 2 if any warnings are emitted.',
  )
  parser.add_argument(
      '--json',
      action='store_true',
      dest='json_output',
      help='Emit JSON report instead of plain text.',
  )
  return parser


def main(argv: Sequence[str] | None = None) -> int:
  """Runs the Zarr v2 store validator CLI and returns the exit code.

  Args:
    argv: Optional CLI argument sequence (defaults to `sys.argv[1:]`).

  Returns:
    Exit code (`0` valid, `1` access/URI/runtime error, `2` validation failure
    or warnings under `--strict`).
  """
  parser = _build_parser()
  args = parser.parse_args(argv)
  report = inspect_zarr_store(
      args.uri,
      variable=args.variable,
      project=args.project,
      decode_coordinates=not args.no_decode_coords,
  )
  if args.strict and report.warnings and report.exit_code == 0:
    strict_error = (
        'Validation failed under --strict because warnings were emitted.'
    )
    report = dataclasses.replace(
        report,
        valid=False,
        exit_code=2,
        errors=report.errors + (strict_error,),
    )

  if args.json_output:
    payload = _to_json_compatible(report)
    print(json.dumps(payload, indent=2, allow_nan=False))
  else:
    print(_format_text_report(report))

  return report.exit_code


if __name__ == '__main__':
  sys.exit(main())
