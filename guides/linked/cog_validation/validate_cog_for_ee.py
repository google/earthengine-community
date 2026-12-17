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
"""Validates Cloud Optimized GeoTIFFs (COGs) against Earth Engine constraints.

Checks TIFF/BigTIFF headers, GDAL header ghost area, 10 MB header budget,
IFD chain ordering and tag constraints, Cloud Storage bucket location and IAM
access, CRS and affine transform tags, band pixel types and GDALMetadata band
names, GDAL_NODATA parsing, tiling, compression and predictor compatibility,
power-of-two overviews, and 1-bit internal transparency masks before calling
ee.Image.loadGeoTIFF(), ee.ImageCollection.loadGeoTIFFs(), or registering
COG-backed assets.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import dataclasses
import http.client
import json
import math
import os
import re
import struct
import sys
import types
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# Header budget and incremental read chunk size.
MAX_HEADER_SIZE_BYTES = 10_000_000  # 10 MB decimal (1e7).
HEADER_READ_CHUNK_BYTES = 512 * 1024  # 512 KiB per incremental GCS read.
_MAX_READ_REQUESTS = 256

# Structural IFD and tag limits enforced by Earth Engine.
MAX_IFD_COUNT = 63
MAX_TAG_COUNT = 65_535
MAX_FIELD_COUNT = 1_000_000
MAX_SAMPLES_PER_PIXEL = 65_535

# Per-IFD error and preview caps to bound memory/output on crafted TIFFs.
_MAX_ERRORS_PER_IFD = 50
_MAX_REPORTED_TAG_VALUES = 16

# Tile and image dimension limits enforced by Earth Engine.
MIN_TILE_SIZE = 16
MAX_TILE_SIZE = 2048
MAX_INT32 = 2_147_483_647
MAX_INT64 = 9_223_372_036_854_775_807
MIN_INT64 = -9_223_372_036_854_775_808
MAX_FLOAT64_EXACT_INT = 2**53

# User metadata limits for Earth Engine image properties.
MAX_METADATA_KEYS = 50
MAX_PROPERTY_VALUE_BYTES = 16_384
MAX_DESCRIPTION_VALUE_BYTES = 33_000

SUPPORTED_GCS_LOCATIONS = frozenset({'US', 'US-CENTRAL1', 'NAM4'})
TIFF_EXTENSIONS = frozenset({'.tif', '.tiff'})

# Baseline, GeoTIFF, and GDAL TIFF tag numbers.
TAG_NEW_SUBFILE_TYPE = 254
TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC_INTERPRETATION = 262
TAG_FILL_ORDER = 266
TAG_DOCUMENT_NAME = 269
TAG_IMAGE_DESCRIPTION = 270
TAG_MAKE = 271
TAG_MODEL = 272
TAG_STRIP_OFFSETS = 273
TAG_SAMPLES_PER_PIXEL = 277
TAG_ROWS_PER_STRIP = 278
TAG_STRIP_BYTE_COUNTS = 279
TAG_MIN_SAMPLE_VALUE = 280
TAG_MAX_SAMPLE_VALUE = 281
TAG_X_RESOLUTION = 282
TAG_Y_RESOLUTION = 283
TAG_PLANAR_CONFIGURATION = 284
TAG_PAGE_NAME = 285
TAG_RESOLUTION_UNIT = 296
TAG_SOFTWARE = 305
TAG_DATE_TIME = 306
TAG_ARTIST = 315
TAG_HOST_COMPUTER = 316
TAG_PREDICTOR = 317
TAG_COLOR_MAP = 320
TAG_TILE_WIDTH = 322
TAG_TILE_LENGTH = 323
TAG_TILE_OFFSETS = 324
TAG_TILE_BYTE_COUNTS = 325
TAG_SUB_IFDS = 330
TAG_EXTRA_SAMPLES = 338
TAG_SAMPLE_FORMAT = 339
TAG_JPEG_TABLES = 347
TAG_COPYRIGHT = 33432
TAG_MODEL_PIXEL_SCALE = 33550
TAG_MODEL_TIEPOINT = 33922
TAG_MODEL_TRANSFORMATION = 34264
TAG_GEO_KEY_DIRECTORY = 34735
TAG_GEO_DOUBLE_PARAMS = 34736
TAG_GEO_ASCII_PARAMS = 34737
TAG_GDAL_METADATA = 42112
TAG_GDAL_NODATA = 42113

# TIFF field data types.
TIFF_BYTE = 1
TIFF_ASCII = 2
TIFF_SHORT = 3
TIFF_LONG = 4
TIFF_RATIONAL = 5
TIFF_SBYTE = 6
TIFF_UNDEFINED = 7
TIFF_SSHORT = 8
TIFF_SLONG = 9
TIFF_SRATIONAL = 10
TIFF_FLOAT = 11
TIFF_DOUBLE = 12
TIFF_IFD = 13
TIFF_LONG8 = 16
TIFF_SLONG8 = 17
TIFF_IFD8 = 18

_TIFF_TYPE_SIZES = types.MappingProxyType({
    TIFF_BYTE: 1,
    TIFF_ASCII: 1,
    TIFF_SHORT: 2,
    TIFF_LONG: 4,
    TIFF_RATIONAL: 8,
    TIFF_SBYTE: 1,
    TIFF_UNDEFINED: 1,
    TIFF_SSHORT: 2,
    TIFF_SLONG: 4,
    TIFF_SRATIONAL: 8,
    TIFF_FLOAT: 4,
    TIFF_DOUBLE: 8,
    TIFF_IFD: 4,
    TIFF_LONG8: 8,
    TIFF_SLONG8: 8,
    TIFF_IFD8: 8,
})

_TIFF_TYPE_NAMES = types.MappingProxyType({
    TIFF_BYTE: 'BYTE',
    TIFF_ASCII: 'ASCII',
    TIFF_SHORT: 'SHORT',
    TIFF_LONG: 'LONG',
    TIFF_RATIONAL: 'RATIONAL',
    TIFF_SBYTE: 'SBYTE',
    TIFF_UNDEFINED: 'UNDEFINED',
    TIFF_SSHORT: 'SSHORT',
    TIFF_SLONG: 'SLONG',
    TIFF_SRATIONAL: 'SRATIONAL',
    TIFF_FLOAT: 'FLOAT',
    TIFF_DOUBLE: 'DOUBLE',
    TIFF_IFD: 'IFD',
    TIFF_LONG8: 'LONG8',
    TIFF_SLONG8: 'SLONG8',
    TIFF_IFD8: 'IFD8',
})

# TIFF field types supported on core inspected tags.
_EE_PARSEABLE_FIELD_TYPES = frozenset({
    TIFF_ASCII,
    TIFF_SHORT,
    TIFF_LONG,
    TIFF_UNDEFINED,
    TIFF_DOUBLE,
    TIFF_LONG8,
})

# Strict TIFF field type requirements on core structural tags.
_EE_STRICT_TAG_TYPES = types.MappingProxyType({
    TAG_NEW_SUBFILE_TYPE: ('NewSubfileType', frozenset({TIFF_LONG})),
    TAG_IMAGE_WIDTH: ('ImageWidth', frozenset({TIFF_SHORT, TIFF_LONG})),
    TAG_IMAGE_LENGTH: ('ImageLength', frozenset({TIFF_SHORT, TIFF_LONG})),
    TAG_BITS_PER_SAMPLE: ('BitsPerSample', frozenset({TIFF_SHORT})),
    TAG_COMPRESSION: ('Compression', frozenset({TIFF_SHORT})),
    TAG_STRIP_OFFSETS: (
        'StripOffsets',
        frozenset({TIFF_SHORT, TIFF_LONG, TIFF_LONG8}),
    ),
    TAG_SAMPLES_PER_PIXEL: ('SamplesPerPixel', frozenset({TIFF_SHORT})),
    TAG_ROWS_PER_STRIP: ('RowsPerStrip', frozenset({TIFF_SHORT, TIFF_LONG})),
    TAG_STRIP_BYTE_COUNTS: (
        'StripByteCounts',
        frozenset({TIFF_SHORT, TIFF_LONG, TIFF_LONG8}),
    ),
    TAG_PLANAR_CONFIGURATION: ('PlanarConfiguration', frozenset({TIFF_SHORT})),
    TAG_PREDICTOR: ('Predictor', frozenset({TIFF_SHORT})),
    TAG_TILE_WIDTH: ('TileWidth', frozenset({TIFF_SHORT, TIFF_LONG})),
    TAG_TILE_LENGTH: ('TileLength', frozenset({TIFF_SHORT, TIFF_LONG})),
    TAG_TILE_OFFSETS: ('TileOffsets', frozenset({TIFF_LONG, TIFF_LONG8})),
    TAG_TILE_BYTE_COUNTS: (
        'TileByteCounts',
        frozenset({TIFF_SHORT, TIFF_LONG, TIFF_LONG8}),
    ),
    TAG_SAMPLE_FORMAT: ('SampleFormat', frozenset({TIFF_SHORT})),
})

# Core TIFF/GeoTIFF tags validated for field type and value count limits.
_EE_INSPECTED_TAGS = frozenset({
    TAG_NEW_SUBFILE_TYPE,
    TAG_IMAGE_WIDTH,
    TAG_IMAGE_LENGTH,
    TAG_BITS_PER_SAMPLE,
    TAG_COMPRESSION,
    TAG_IMAGE_DESCRIPTION,
    TAG_STRIP_OFFSETS,
    TAG_SAMPLES_PER_PIXEL,
    TAG_ROWS_PER_STRIP,
    TAG_STRIP_BYTE_COUNTS,
    TAG_PLANAR_CONFIGURATION,
    TAG_PREDICTOR,
    TAG_TILE_WIDTH,
    TAG_TILE_LENGTH,
    TAG_TILE_OFFSETS,
    TAG_TILE_BYTE_COUNTS,
    TAG_EXTRA_SAMPLES,
    TAG_SAMPLE_FORMAT,
    TAG_JPEG_TABLES,
    TAG_MODEL_PIXEL_SCALE,
    TAG_MODEL_TIEPOINT,
    TAG_MODEL_TRANSFORMATION,
    TAG_GEO_KEY_DIRECTORY,
    TAG_GDAL_METADATA,
    TAG_GDAL_NODATA,
})

# TIFF compression scheme codes.
COMPRESSION_NONE = 1
COMPRESSION_LZW = 5
COMPRESSION_OJPEG = 6
COMPRESSION_JPEG = 7
COMPRESSION_ZLIB = 8
COMPRESSION_PACKBITS = 32773
COMPRESSION_DEFLATE = 32946
COMPRESSION_LERC = 34887
COMPRESSION_LZMA = 34925
COMPRESSION_ZSTD = 50000
COMPRESSION_WEBP = 50001

SUPPORTED_COMPRESSIONS = types.MappingProxyType({
    COMPRESSION_NONE: 'NONE',
    COMPRESSION_LZW: 'LZW',
    COMPRESSION_JPEG: 'JPEG',
    COMPRESSION_ZLIB: 'ZLIB',
    COMPRESSION_PACKBITS: 'PACKBITS',
    COMPRESSION_DEFLATE: 'DEFLATE',
    COMPRESSION_ZSTD: 'ZSTD',
})

KNOWN_COMPRESSION_NAMES = types.MappingProxyType({
    **SUPPORTED_COMPRESSIONS,
    2: 'CCITTRLE',
    3: 'CCITTFAX3',
    4: 'CCITTFAX4',
    COMPRESSION_OJPEG: 'OJPEG (old-style JPEG)',
    COMPRESSION_LERC: 'LERC',
    COMPRESSION_LZMA: 'LZMA',
    COMPRESSION_WEBP: 'WEBP',
})

SUPPORTED_PREDICTORS = types.MappingProxyType({
    1: 'NONE',
    2: 'HORIZONTAL_DIFFERENCING',
    3: 'FLOATING_POINT',
})

# PhotometricInterpretation and NewSubfileType constants.
PHOTOMETRIC_WHITE_IS_ZERO = 0
PHOTOMETRIC_BLACK_IS_ZERO = 1
PHOTOMETRIC_RGB = 2
PHOTOMETRIC_PALETTE = 3
PHOTOMETRIC_TRANSPARENCY_MASK = 4
PHOTOMETRIC_CMYK = 5
PHOTOMETRIC_YCBCR = 6

NEW_SUBFILE_TYPE_REDUCED_RESOLUTION = 1
NEW_SUBFILE_TYPE_TRANSPARENCY = 4
NEW_SUBFILE_TYPE_REDUCED_RESOLUTION_TRANSPARENCY = 5

PLANAR_CONFIGURATION_CHUNKY = 1
PLANAR_CONFIGURATION_PLANAR = 2

SAMPLE_FORMAT_UINT = 1
SAMPLE_FORMAT_INT = 2
SAMPLE_FORMAT_FLOAT = 3
SAMPLE_FORMAT_VOID = 4

# Supported (BitsPerSample, SampleFormat) pairs mapped to:
# (ee_name, nbytes, is_float, min_int, max_int).
_PIXEL_TYPE_MAP = types.MappingProxyType({
    (8, SAMPLE_FORMAT_UINT): ('uint8', 1, False, 0, 255),
    (8, SAMPLE_FORMAT_INT): ('int8', 1, False, -128, 127),
    (16, SAMPLE_FORMAT_UINT): ('uint16', 2, False, 0, 65_535),
    (16, SAMPLE_FORMAT_INT): ('int16', 2, False, -32_768, 32_767),
    (32, SAMPLE_FORMAT_UINT): ('uint32', 4, False, 0, 4_294_967_295),
    (32, SAMPLE_FORMAT_INT): ('int32', 4, False, -2_147_483_648, 2_147_483_647),
    (32, SAMPLE_FORMAT_FLOAT): ('float', 4, True, None, None),
    (64, SAMPLE_FORMAT_INT): ('int64', 8, False, MIN_INT64, MAX_INT64),
    (64, SAMPLE_FORMAT_FLOAT): ('double', 8, True, None, None),
})

# OGC GeoTIFF 1.1 GeoKey IDs and constants.
GEOKEY_GT_MODEL_TYPE = 1024
GEOKEY_GT_RASTER_TYPE = 1025
GEOKEY_GEOGRAPHIC_TYPE = 2048
GEOKEY_GEOG_GEODETIC_DATUM = 2050
GEOKEY_GEOG_ELLIPSOID = 2056
GEOKEY_PROJECTED_CS_TYPE = 3072
GEOKEY_PCS_CITATION = 3073
GEOKEY_PROJECTION = 3074
GEOKEY_PROJ_COORD_TRANS = 3075

MODEL_TYPE_PROJECTED = 1
MODEL_TYPE_GEOGRAPHIC = 2
MODEL_TYPE_GEOCENTRIC = 3

RASTER_PIXEL_IS_AREA = 1
RASTER_PIXEL_IS_POINT = 2
GEOKEY_USER_DEFINED = 32767

ESRI_PE_PREFIX = 'ESRI PE String = '

# GDAL header ghost area prefix pattern.
GDAL_GHOST_AREA_HEADER_LEN = 43
_GDAL_GHOST_AREA_RE = re.compile(
    rb'^GDAL_STRUCTURAL_METADATA_SIZE=(\d{6}) bytes\n\Z'
)

# Patterns for NoData, Earth Engine band names, properties, and timestamps.
_INFINITY_RE = re.compile(r'^([+-]?)(infinity|inf)\Z', re.IGNORECASE)
_INT_STRING_RE = re.compile(r'^[+-]?[0-9]+\Z')
_SAMPLE_INDEX_RE = re.compile(r'^-?[0-9]+\Z')
_INVALID_BAND_CHARS_RE = re.compile(r'[\\.+*?()|\[\]{}^$:]')
_ALLOWED_USER_PROPERTY_RE = re.compile(r'^[A-Za-z0-9_]{1,110}\Z')
_TIFF_DATETIME_RE = re.compile(
    r'^(\d{4}|\+\d{5,9}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})\Z'
)
_CONTENT_RANGE_RE = re.compile(
    r'^bytes\s+(\d+)-(\d+)/(\d+|\*)\Z', re.IGNORECASE
)
_XML_ENTITIES = types.MappingProxyType({
    'lt': '<',
    'gt': '>',
    'amp': '&',
    'quot': '"',
    'apos': "'",
})
_XML_ENTITY_RE = re.compile(r'&(#x[0-9A-Fa-f]+|#\d+|lt|gt|amp|quot|apos);')

# Standard TIFF tags supported as Earth Engine user metadata properties.
_USER_METADATA_TIFF_TAGS = types.MappingProxyType({
    'TIFFTAG_DOCUMENTNAME': (TAG_DOCUMENT_NAME, frozenset({TIFF_ASCII})),
    'TIFFTAG_IMAGEDESCRIPTION': (
        TAG_IMAGE_DESCRIPTION,
        frozenset({TIFF_ASCII}),
    ),
    'TIFFTAG_MAKE': (TAG_MAKE, frozenset({TIFF_ASCII})),
    'TIFFTAG_MODEL': (TAG_MODEL, frozenset({TIFF_ASCII})),
    'TIFFTAG_PAGENAME': (TAG_PAGE_NAME, frozenset({TIFF_ASCII})),
    'TIFFTAG_SOFTWARE': (TAG_SOFTWARE, frozenset({TIFF_ASCII})),
    'TIFFTAG_DATETIME': (TAG_DATE_TIME, frozenset({TIFF_ASCII})),
    'TIFFTAG_ARTIST': (TAG_ARTIST, frozenset({TIFF_ASCII})),
    'TIFFTAG_HOSTCOMPUTER': (TAG_HOST_COMPUTER, frozenset({TIFF_ASCII})),
    'TIFFTAG_COPYRIGHT': (TAG_COPYRIGHT, frozenset({TIFF_ASCII})),
    'TIFFTAG_XRESOLUTION': (TAG_X_RESOLUTION, frozenset({TIFF_RATIONAL})),
    'TIFFTAG_YRESOLUTION': (TAG_Y_RESOLUTION, frozenset({TIFF_RATIONAL})),
    'TIFFTAG_RESOLUTIONUNIT': (TAG_RESOLUTION_UNIT, frozenset({TIFF_SHORT})),
    'TIFFTAG_MINSAMPLEVALUE': (TAG_MIN_SAMPLE_VALUE, frozenset({TIFF_SHORT})),
    'TIFFTAG_MAXSAMPLEVALUE': (TAG_MAX_SAMPLE_VALUE, frozenset({TIFF_SHORT})),
})

# Tags retained in ParsedIfd.fields for validation; all other tags are bounds-
# checked via reader.touch() and discarded without retaining payloads.
_RETAINED_IFD_TAGS = frozenset({
    TAG_NEW_SUBFILE_TYPE,
    TAG_IMAGE_WIDTH,
    TAG_IMAGE_LENGTH,
    TAG_BITS_PER_SAMPLE,
    TAG_COMPRESSION,
    TAG_PHOTOMETRIC_INTERPRETATION,
    TAG_FILL_ORDER,
    TAG_STRIP_OFFSETS,
    TAG_SAMPLES_PER_PIXEL,
    TAG_PLANAR_CONFIGURATION,
    TAG_PREDICTOR,
    TAG_TILE_WIDTH,
    TAG_TILE_LENGTH,
    TAG_TILE_OFFSETS,
    TAG_TILE_BYTE_COUNTS,
    TAG_SUB_IFDS,
    TAG_SAMPLE_FORMAT,
    TAG_JPEG_TABLES,
})

_RETAINED_IFD0_TAGS = frozenset({
    TAG_COLOR_MAP,
    TAG_EXTRA_SAMPLES,
    TAG_MODEL_PIXEL_SCALE,
    TAG_MODEL_TIEPOINT,
    TAG_MODEL_TRANSFORMATION,
    TAG_GEO_KEY_DIRECTORY,
    TAG_GEO_DOUBLE_PARAMS,
    TAG_GEO_ASCII_PARAMS,
    TAG_GDAL_METADATA,
    TAG_GDAL_NODATA,
    *(tag_num for tag_num, _ in _USER_METADATA_TIFF_TAGS.values()),
})

# Tags checked only for presence whose payloads are never decoded.
_PRESENCE_ONLY_TAGS = frozenset({
    TAG_STRIP_OFFSETS,
    TAG_COLOR_MAP,
    TAG_SUB_IFDS,
})


@dataclasses.dataclass(frozen=True)
class PixelTypeInfo:
  """Earth Engine pixel type derived from BitsPerSample and SampleFormat."""

  ee_type: str
  nbytes: int
  is_float: bool
  min_int: int | None
  max_int: int | None


@dataclasses.dataclass(frozen=True)
class ParsedTiffField:
  """Raw parsed TIFF IFD field entry."""

  tag: int
  field_type: int
  count: int
  value_offset: int
  byte_length: int
  is_inline: bool
  payload_omitted: bool = False
  _inline_bytes: bytes = b''
  _reader: _BoundedHeaderReader | None = dataclasses.field(
      default=None, repr=False, compare=False
  )

  @property
  def raw_bytes(self) -> bytes:
    """Returns the field payload bytes, slicing lazily from the reader."""
    if self.payload_omitted:
      return b''
    if self.is_inline or self._reader is None:
      return self._inline_bytes
    return self._reader.slice_buffered(self.value_offset, self.byte_length)


@dataclasses.dataclass(frozen=True)
class ParsedIfd:
  """Parsed TIFF Image File Directory."""

  index: int
  offset: int
  next_ifd_offset: int
  end_offset: int
  tag_count: int
  fields: Mapping[int, ParsedTiffField]
  tag_order_errors: tuple[str, ...]
  field_errors: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class OverviewValidation:
  """Validation report for a single TIFF IFD (data overview or mask).

  `bits_per_sample` and `sample_format` retain at most
  `_MAX_REPORTED_TAG_VALUES` leading decoded entries; `bits_per_sample_count`
  and `sample_format_count` record the full decoded entry counts (0 when the
  tag is absent, omitted, or undecodable).
  """

  ifd_index: int
  ifd_offset: int
  is_mask: bool
  width: int | None
  length: int | None
  scale: int | None
  tile_width: int | None
  tile_length: int | None
  compression_code: int
  compression: str
  predictor_code: int
  predictor: str
  planar_configuration: int
  interleaving: str
  samples_per_pixel: int
  tile_band_count: int
  tile_count: int | None
  expected_tile_count: int | None
  sparse_tile_count: int
  bits_per_sample: tuple[int, ...]
  bits_per_sample_count: int
  sample_format: tuple[int, ...]
  sample_format_count: int
  fill_order: int
  new_subfile_type: int | None
  photometric_interpretation: int | None
  valid: bool
  errors: tuple[str, ...]
  warnings: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class CogValidationReport:
  """Top-level validation report for a Cloud Optimized GeoTIFF."""

  valid: bool
  exit_code: int
  uri: str
  file_size_bytes: int | None
  header_size_bytes: int | None
  bucket_locations: tuple[str, ...]
  endianness: str | None
  is_bigtiff: bool | None
  has_gdal_ghost_area: bool
  crs_summary: str | None
  raster_type: str | None
  affine_transform: tuple[float, ...] | None
  band_count: int | None
  band_names: tuple[str, ...]
  band_names_source: str | None
  ee_pixel_type: str | None
  no_data: Any
  user_metadata: Mapping[str, Any]
  data_overviews: tuple[OverviewValidation, ...]
  mask_overviews: tuple[OverviewValidation, ...]
  errors: tuple[str, ...]
  warnings: tuple[str, ...]


class _HeaderLimitExceededError(Exception):
  """Raised when reading TIFF metadata requires bytes past the 10 MB budget."""


class _UnexpectedEofError(Exception):
  """Raised when TIFF metadata points past EOF."""


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Restricts HTTP redirects to http:// and https:// schemes."""

  def redirect_request(
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> urllib.request.Request | None:
    parsed = urllib.parse.urlsplit(newurl)
    if parsed.scheme.lower() not in ('http', 'https'):
      raise urllib.error.HTTPError(
          req.full_url,
          code,
          f'Disallowed HTTP redirect to scheme {parsed.scheme!r}.',
          headers,
          fp,
      )
    return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTP_OPENER = urllib.request.build_opener(_HttpOnlyRedirectHandler)


def _parse_bounded_nonneg_int(
    text: str, max_digits: int = 20
) -> int | None:
  """Parses a bounded ASCII non-negative integer, or returns None."""
  if not text or not text.isascii() or not text.isdigit():
    return None
  stripped = text.lstrip('0') or '0'
  if len(stripped) > max_digits:
    return None
  return int(stripped)


class _BoundedHeaderReader:
  """Incrementally buffers prefix bytes up to MAX_HEADER_SIZE_BYTES.

  Tracks the maximum byte offset touched across all IFD and tag reads and
  fetches in 512 KiB chunks as needed.
  """

  def __init__(
      self,
      uri: str,
      *,
      max_bytes: int = MAX_HEADER_SIZE_BYTES,
      chunk_bytes: int = HEADER_READ_CHUNK_BYTES,
      project: str | None = None,
  ) -> None:
    self.uri = uri
    self.max_bytes = max_bytes
    self.chunk_bytes = chunk_bytes
    self.project = project
    self._buffer = bytearray()
    self._eof = False
    self.file_size_bytes: int | None = None
    self.bucket_locations: tuple[str, ...] = ()
    self.max_stream_position: int = 0
    self.read_requests: int = 0
    self._local_file: Any = None
    self._gcs_blob: Any = None
    self._http_supports_range = True

    if uri.startswith('gs://'):
      self._init_gcs(uri, project)
    elif uri.startswith(('http://', 'https://')):
      self._validate_http_uri(uri)
    elif '://' in uri or uri.startswith(('file:', 'gs:', 'http:', 'https:')):
      raise ValueError(
          f'Unsupported URI {uri!r}: expected a local path, gs:// URI, or '
          'HTTP(S) URL.'
      )
    else:
      self._init_local(uri)

  def close(self) -> None:
    if self._local_file is not None:
      try:
        self._local_file.close()
      finally:
        self._local_file = None

  def __enter__(self) -> _BoundedHeaderReader:
    return self

  def __exit__(self, *_: Any) -> None:
    self.close()

  def _validate_http_uri(self, uri: str) -> None:
    parsed = urllib.parse.urlsplit(uri)
    if not parsed.netloc:
      raise ValueError(
          f'Invalid HTTP(S) URI {uri!r}: expected a host and object path.'
      )

  def _init_local(self, path: str) -> None:
    try:
      self.file_size_bytes = os.path.getsize(path)
      self._local_file = open(path, 'rb')
    except FileNotFoundError:
      raise
    except (OSError, ValueError) as err:
      raise RuntimeError(f'Failed to open local file {path}: {err}') from err

  def _init_gcs(self, uri: str, project: str | None) -> None:
    """Initializes a Cloud Storage blob handle and bucket location metadata."""
    without_scheme = uri[len('gs://') :]
    parts = without_scheme.split('/', 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
      raise ValueError(
          f'Invalid gs:// URI {uri!r}: expected bucket name and object path.'
      )
    bucket_name, raw_blob = parts[0], parts[1]
    if '#' in bucket_name:
      raise ValueError(
          f'Invalid gs:// bucket name in {uri!r}: "#" is not allowed in '
          'bucket names.'
      )
    blob_name = raw_blob
    generation: int | None = None
    if '#' in raw_blob:
      blob_part, gen_part = raw_blob.split('#', 1)
      gen_val = _parse_bounded_nonneg_int(gen_part)
      if not blob_part or gen_val is None or gen_val > MAX_INT64:
        raise ValueError(
            f'Invalid GCS generation suffix in {uri!r}: "#" is only allowed '
            'before a trailing non-negative 64-bit integer generation.'
        )
      blob_name = blob_part
      generation = gen_val

    try:
      # Keep GCS SDK imports lazy so local and HTTP(S) files run with stdlib.
      # pylint: disable=g-import-not-at-top
      from google import auth
      from google.auth import exceptions as auth_exceptions
      from google.cloud import exceptions as cloud_exceptions
      from google.cloud import storage
      # pylint: enable=g-import-not-at-top
    except ImportError as err:
      raise RuntimeError(
          'Reading gs:// URIs requires google-auth and google-cloud-storage. '
          'Install them or run with `uv run validate_cog_for_ee.py`.'
      ) from err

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

    self.bucket_locations = _extract_gcs_locations(bucket)

    try:
      if generation is not None and generation > 0:
        blob = bucket.get_blob(blob_name, generation=generation)
      else:
        blob = bucket.get_blob(blob_name)
      if blob is None:
        raise FileNotFoundError(f'GCS object not found: {uri}')
      self._gcs_blob = blob
      self.file_size_bytes = blob.size
    except FileNotFoundError:
      raise
    except cloud_exceptions.NotFound as err:
      raise FileNotFoundError(f'GCS object not found: {uri}') from err
    except (cloud_exceptions.Forbidden, cloud_exceptions.Unauthorized) as err:
      raise RuntimeError(
          f'Permission denied reading {uri} (Earth Engine requires '
          'roles/storage.objectViewer and roles/storage.bucketViewer): '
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
      raise RuntimeError(f'Failed to inspect {uri}: {err}') from err

  def _fetch_next_chunk(self, target_end: int) -> None:
    """Extends the header buffer up to at least target_end in 512 KiB chunks."""
    if self._eof:
      return
    start = len(self._buffer)
    if start >= self.max_bytes:
      return
    # Round up to chunk_bytes to minimize HTTP/GCS round trips while honoring
    # the 10 MB header ceiling.
    chunks_needed = max(
        1, math.ceil((target_end - start) / self.chunk_bytes)
    )
    end_exclusive = min(
        self.max_bytes, start + chunks_needed * self.chunk_bytes
    )
    if self.file_size_bytes is not None:
      end_exclusive = min(end_exclusive, self.file_size_bytes)
    to_read = end_exclusive - start
    if to_read <= 0:
      self._eof = True
      return

    if self.read_requests >= _MAX_READ_REQUESTS:
      raise RuntimeError(
          f'Exceeded maximum of {_MAX_READ_REQUESTS} header read requests '
          f'reading {self.uri}.'
      )
    self.read_requests += 1
    if self._local_file is not None:
      try:
        self._local_file.seek(start)
        chunk = self._local_file.read(to_read)
      except (OSError, ValueError) as err:
        raise RuntimeError(
            f'Failed to read local file {self.uri}: {err}'
        ) from err
      self._buffer.extend(chunk)
      if len(chunk) < to_read or (
          self.file_size_bytes is not None
          and len(self._buffer) >= self.file_size_bytes
      ):
        self._eof = True
    elif self._gcs_blob is not None:
      self._fetch_gcs_range(start, end_exclusive - 1, to_read)
    else:
      self._fetch_http_range(start, end_exclusive - 1, to_read)

  def _fetch_gcs_range(
      self, start: int, end_inclusive: int, expected: int
  ) -> None:
    """Fetches an inclusive byte range from Cloud Storage into the buffer."""
    # pylint: disable=g-import-not-at-top
    from google.auth import exceptions as auth_exceptions
    from google.cloud import exceptions as cloud_exceptions
    # pylint: enable=g-import-not-at-top

    try:
      chunk = self._gcs_blob.download_as_bytes(start=start, end=end_inclusive)
    except cloud_exceptions.NotFound as err:
      raise FileNotFoundError(f'GCS object not found: {self.uri}') from err
    except cloud_exceptions.RequestRangeNotSatisfiable:
      self._eof = True
      return
    except (cloud_exceptions.Forbidden, cloud_exceptions.Unauthorized) as err:
      raise RuntimeError(
          f'Permission denied reading {self.uri} (Earth Engine requires '
          'roles/storage.objectViewer and roles/storage.bucketViewer): '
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
      raise RuntimeError(f'Failed to read {self.uri}: {err}') from err

    self._buffer.extend(chunk)
    if (
        not chunk
        or (
            self.file_size_bytes is not None
            and len(self._buffer) >= self.file_size_bytes
        )
        or (self.file_size_bytes is None and len(chunk) < expected)
    ):
      self._eof = True

  def _fetch_http_range(
      self, start: int, end_inclusive: int, expected: int
  ) -> None:
    """Fetches an inclusive byte range via HTTP(S) Range request."""
    if not self._http_supports_range:
      self._eof = True
      return
    req = urllib.request.Request(
        self.uri,
        headers={
            'Range': f'bytes={start}-{end_inclusive}',
            'Accept-Encoding': 'identity',
            'User-Agent': 'validate-cog-for-ee/1.0',
        },
    )
    try:
      with _HTTP_OPENER.open(req, timeout=15) as resp:
        status = getattr(resp, 'status', 200)
        content_range = resp.headers.get('Content-Range', '')
        content_length = resp.headers.get('Content-Length', '')
        if status == 206:
          cr_match = _CONTENT_RANGE_RE.fullmatch(content_range.strip())
          if cr_match is None:
            raise RuntimeError(
                f'HTTP 206 response missing or invalid Content-Range header '
                f'({content_range!r}) reading {self.uri}.'
            )
          range_start = _parse_bounded_nonneg_int(cr_match.group(1))
          range_end = _parse_bounded_nonneg_int(cr_match.group(2))
          if (
              range_start is None
              or range_end is None
              or range_start != start
              or range_end < range_start
          ):
            raise RuntimeError(
                f'HTTP 206 Content-Range {content_range!r} does not match '
                f'requested byte offset {start} reading {self.uri}.'
            )
          total_str = cr_match.group(3)
          if total_str != '*':
            total_val = _parse_bounded_nonneg_int(total_str)
            if total_val is not None:
              self.file_size_bytes = total_val
          to_read = min(expected, range_end - range_start + 1)
          chunk = resp.read(to_read)
          self._buffer.extend(chunk)
          if (
              not chunk
              or (
                  self.file_size_bytes is not None
                  and len(self._buffer) >= self.file_size_bytes
              )
              or (
                  self.file_size_bytes is None
                  and len(chunk) < expected
                  and (range_end - range_start + 1) >= expected
              )
          ):
            self._eof = True
        elif status == 200:
          # Server ignored Range and returned the full object (200 OK).
          self._http_supports_range = False
          content_encoding = (
              resp.headers.get('Content-Encoding', '').strip().lower()
          )
          if content_encoding in ('', 'identity'):
            cl_val = _parse_bounded_nonneg_int(content_length.strip())
            if cl_val is not None:
              self.file_size_bytes = cl_val
          chunk = resp.read(self.max_bytes)
          self._buffer = bytearray(chunk)
          self._eof = True
        else:
          raise RuntimeError(
              f'Unexpected HTTP status {status} reading {self.uri}.'
          )
    except urllib.error.HTTPError as err:
      try:
        if err.code == 404:
          raise FileNotFoundError(
              f'HTTP resource not found (404): {self.uri}'
          ) from err
        if err.code == 416:
          content_range = (
              err.headers.get('Content-Range', '') if err.headers else ''
          )
          if '/' in content_range:
            total_str = content_range.rsplit('/', 1)[-1].strip()
            total_val = _parse_bounded_nonneg_int(total_str)
            if total_val is not None:
              self.file_size_bytes = total_val
          self._eof = True
          return
        raise RuntimeError(
            f'HTTP error {err.code} reading {self.uri}: {err}'
        ) from err
      finally:
        err.close()
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        ValueError,
    ) as err:
      raise RuntimeError(f'URL error reading {self.uri}: {err}') from err

  def touch(self, offset: int, length: int) -> None:
    """Verifies `[offset, offset + length)` fits within the header budget."""
    if offset < 0 or length < 0:
      raise ValueError(
          f'Invalid read range: offset={offset}, length={length}.'
      )
    end = offset + length
    if end > self.max_bytes:
      raise _HeaderLimitExceededError(
          f'TIFF metadata requires reading up to byte {end:,}, which exceeds '
          f'Earth Engine\'s maximum header size of {self.max_bytes:,} bytes.'
      )
    while end > len(self._buffer) and not self._eof:
      prev_len = len(self._buffer)
      self._fetch_next_chunk(end)
      if len(self._buffer) <= prev_len:
        self._eof = True
        break
    if end > len(self._buffer):
      raise _UnexpectedEofError(
          f'Unexpected end of file reading {length} byte(s) at offset '
          f'{offset:,} (only {len(self._buffer):,} bytes available).'
      )
    if end > self.max_stream_position:
      self.max_stream_position = end

  def slice_buffered(self, offset: int, length: int) -> bytes:
    """Returns a copy of buffered bytes in `[offset, offset + length)`."""
    if offset < 0 or length < 0 or offset + length > len(self._buffer):
      raise ValueError(
          f'Buffered read out of range: offset={offset}, length={length}, '
          f'buffered={len(self._buffer)}.'
      )
    return bytes(self._buffer[offset : offset + length])

  def read_at(self, offset: int, length: int) -> bytes:
    """Reads `length` bytes at `offset`, enforcing the 10 MB header budget."""
    self.touch(offset, length)
    return bytes(self._buffer[offset : offset + length])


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


def _is_power_of_two(value: int) -> bool:
  return value > 0 and (value & (value - 1)) == 0


def _highest_one_bit_int32(value: int) -> int:
  """Returns the highest one-bit in the low 32 bits of value, or 0."""
  v = value & 0xFFFFFFFF
  if v == 0:
    return 0
  return 1 << (v.bit_length() - 1)


def _matches_scale(scale: int, image_size: int, overview_size: int) -> bool:
  if scale <= 0:
    return False
  return abs(overview_size * scale - image_size) < scale


def _compute_scale_1d(image_size: int, overview_size: int) -> int:
  """Computes the power-of-two scale factor along one axis, or 0 if invalid."""
  if overview_size <= 0:
    return 0
  ratio = image_size // overview_size
  # Truncate ratio to 32 bits before taking the highest one-bit.
  s = max(2, _highest_one_bit_int32(ratio))
  if s > MAX_INT32:
    return 0
  if _matches_scale(s, image_size, overview_size):
    return s
  doubled = 2 * s
  if (
      doubled <= MAX_INT32
      and _matches_scale(doubled, image_size, overview_size)
  ):
    return doubled
  return 0


def compute_overview_scale(
    image_width: int,
    image_length: int,
    overview_width: int,
    overview_length: int,
) -> int:
  """Returns the smallest power-of-2 reduction scale, or 0 if incompatible."""
  if overview_width == image_width and overview_length == image_length:
    return 1
  scale = _compute_scale_1d(image_width, overview_width)
  if not _matches_scale(scale, image_length, overview_length):
    scale = _compute_scale_1d(image_length, overview_length)
    if not _matches_scale(scale, image_width, overview_width):
      return 0
  return scale


def _unescape_xml(text: str) -> str:
  """Unescapes XML 1.0 predefined entities and numeric character references."""

  def _replace(match: re.Match[str]) -> str:
    token = match.group(1)
    if token.startswith('#x'):
      hex_digits = token[2:].lstrip('0') or '0'
      if len(hex_digits) > 6:
        return match.group(0)
      cp = int(hex_digits, 16)
    elif token.startswith('#'):
      dec_digits = token[1:].lstrip('0') or '0'
      if len(dec_digits) > 7:
        return match.group(0)
      cp = int(dec_digits, 10)
    else:
      return _XML_ENTITIES[token]
    if cp <= 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
      return match.group(0)
    return chr(cp)

  return _XML_ENTITY_RE.sub(_replace, text)


def _iter_descendants(root: ET.Element, tag: str) -> list[ET.Element]:
  """Iteratively collects descendant elements matching `tag` in document order."""
  matches: list[ET.Element] = []
  stack: list[ET.Element] = list(reversed(list(root)))
  while stack:
    elem = stack.pop()
    if elem.tag == tag:
      matches.append(elem)
    children = list(elem)
    if children:
      stack.extend(reversed(children))
  return matches


def _element_text(elem: ET.Element) -> str:
  """Iteratively collects text content inside `elem` in document order."""
  parts: list[str] = []
  if elem.text:
    parts.append(elem.text)
  stack: list[tuple[ET.Element, bool]] = [
      (child, False) for child in reversed(list(elem))
  ]
  while stack:
    node, emit_tail = stack.pop()
    if emit_tail:
      if node.tail:
        parts.append(node.tail)
      continue
    stack.append((node, True))
    if node.text:
      parts.append(node.text)
    children = list(node)
    if children:
      stack.extend((child, False) for child in reversed(children))
  return ''.join(parts)


def _is_leap_year(year: int) -> bool:
  return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_in_month(year: int, month: int) -> int:
  if month in (1, 3, 5, 7, 8, 10, 12):
    return 31
  if month in (4, 6, 9, 11):
    return 30
  if month == 2:
    return 29 if _is_leap_year(year) else 28
  return 0


def _days_from_civil(year: int, month: int, day: int) -> int:
  """Returns days since 1970-01-01 in the proleptic Gregorian calendar."""
  y = year - (1 if month <= 2 else 0)
  era = y // 400
  yoe = y - era * 400
  doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146_097 + doe - 719_468


_INT_FIELD_FORMATS = types.MappingProxyType({
    TIFF_BYTE: 'B',
    TIFF_SBYTE: 'b',
    TIFF_SHORT: 'H',
    TIFF_SSHORT: 'h',
    TIFF_LONG: 'I',
    TIFF_IFD: 'I',
    TIFF_SLONG: 'i',
    TIFF_LONG8: 'Q',
    TIFF_IFD8: 'Q',
    TIFF_SLONG8: 'q',
})


@dataclasses.dataclass(frozen=True)
class _IntFieldSummary:
  """Bounded summary of an integer TIFF field without unpacking all entries."""

  count: int
  preview: tuple[int, ...]
  is_uniform: bool


def _format_int_preview(
    values: Sequence[int],
    total_count: int | None = None,
    *,
    max_items: int = _MAX_REPORTED_TAG_VALUES,
) -> str:
  """Formats an integer sequence, truncating long arrays with total count."""
  count = len(values) if total_count is None else total_count
  shown = values[:max_items]
  if count <= len(shown):
    return str(list(shown))
  items = ', '.join(str(v) for v in shown)
  return f'[{items}, ... ({count:,} total)]'


def _summarize_int_field(
    field: ParsedTiffField,
    byte_order: str,
    *,
    max_preview: int = _MAX_REPORTED_TAG_VALUES,
) -> _IntFieldSummary:
  """Returns count, leading values, and uniformity for an integer field."""
  if field.payload_omitted:
    raise ValueError(f'Tag {field.tag} payload was omitted.')
  fmt_char = _INT_FIELD_FORMATS.get(field.field_type)
  if fmt_char is None:
    raise ValueError(
        f'Tag {field.tag} has non-integer TIFF type {field.field_type}.'
    )
  if field.count == 0:
    return _IntFieldSummary(count=0, preview=(), is_uniform=True)
  raw = field.raw_bytes
  elem_size = _TIFF_TYPE_SIZES[field.field_type]
  expected_bytes = field.count * elem_size
  if len(raw) != expected_bytes:
    raise ValueError(
        f'Tag {field.tag} payload length {len(raw)} does not match '
        f'{expected_bytes} expected bytes.'
    )
  preview_count = min(field.count, max_preview)
  preview = struct.unpack_from(f'{byte_order}{preview_count}{fmt_char}', raw)
  if field.count == 1:
    is_uniform = True
  else:
    with memoryview(raw) as mv:
      is_uniform = mv[:-elem_size] == mv[elem_size:]
  return _IntFieldSummary(
      count=field.count, preview=preview, is_uniform=is_uniform
  )


def _decode_first_ascii_string(raw_bytes: bytes) -> str:
  """Returns the first non-empty NUL-delimited TIFF ASCII string as UTF-8."""
  return (
      raw_bytes.lstrip(b'\x00')
      .split(b'\x00', 1)[0]
      .decode('utf-8', errors='replace')
  )


def _decode_field_ints(
    field: ParsedTiffField, byte_order: str
) -> tuple[int, ...]:
  """Decodes an integer TIFF field into a tuple of Python ints."""
  if field.payload_omitted:
    raise ValueError(f'Tag {field.tag} payload was omitted.')
  fmt_char = _INT_FIELD_FORMATS.get(field.field_type)
  if fmt_char is None:
    raise ValueError(
        f'Tag {field.tag} has non-integer TIFF type {field.field_type}.'
    )
  if field.count == 0:
    return ()
  return struct.unpack(f'{byte_order}{field.count}{fmt_char}', field.raw_bytes)


def _decode_field_doubles(
    field: ParsedTiffField, byte_order: str
) -> tuple[float, ...]:
  """Decodes a numeric TIFF field (float, double, rational, or int)."""
  if field.payload_omitted:
    raise ValueError(f'Tag {field.tag} payload was omitted.')
  if field.count == 0:
    return ()
  if field.field_type == TIFF_DOUBLE:
    return struct.unpack(f'{byte_order}{field.count}d', field.raw_bytes)
  if field.field_type == TIFF_FLOAT:
    return struct.unpack(f'{byte_order}{field.count}f', field.raw_bytes)
  if field.field_type == TIFF_RATIONAL:
    pairs = struct.iter_unpack(f'{byte_order}II', field.raw_bytes)
    result: list[float] = []
    for num, den in pairs:
      if den == 0:
        result.append(float('nan') if num == 0 else float('inf'))
      else:
        result.append(num / den)
    return tuple(result)
  if field.field_type == TIFF_SRATIONAL:
    pairs = struct.iter_unpack(f'{byte_order}ii', field.raw_bytes)
    result = []
    for num, den in pairs:
      if den == 0:
        if num == 0:
          result.append(float('nan'))
        else:
          result.append(float('inf') if num > 0 else float('-inf'))
      else:
        result.append(num / den)
    return tuple(result)
  return tuple(float(v) for v in _decode_field_ints(field, byte_order))


def _decode_field_single_int(
    ifd_index: int,
    fields: Mapping[int, ParsedTiffField],
    tag: int,
    byte_order: str,
    default: int,
    errors: list[str],
    tag_label: str,
) -> int:
  """Decodes an optional single-value integer tag (requires count == 1)."""
  field = fields.get(tag)
  if field is None or field.payload_omitted:
    return default
  if field.count != 1:
    errors.append(
        f'IFD {ifd_index}: TIFF tag {tag_label} ({tag}) must have count 1, '
        f'got {field.count}.'
    )
    return default
  try:
    values = _decode_field_ints(field, byte_order)
  except ValueError:
    errors.append(
        f'IFD {ifd_index}: TIFF tag {tag_label} ({tag}) has non-integer data '
        f'type {field.field_type}.'
    )
    return default
  return values[0]


def _decode_field_required_long(
    ifd_index: int,
    fields: Mapping[int, ParsedTiffField],
    tag: int,
    byte_order: str,
    errors: list[str],
    tag_label: str,
) -> int | None:
  """Decodes a required single-value integer TIFF tag."""
  field = fields.get(tag)
  if field is None:
    errors.append(
        f"IFD {ifd_index}: Required TIFF tag '{tag_label}' ({tag}) is missing. "
        'Earth Engine requires Cloud Optimized (internally tiled) GeoTIFFs.'
    )
    return None
  if field.payload_omitted:
    return None
  if field.count != 1:
    errors.append(
        f"IFD {ifd_index}: TIFF tag '{tag_label}' ({tag}) must have count 1, "
        f'got {field.count}.'
    )
    return None
  try:
    return _decode_field_ints(field, byte_order)[0]
  except ValueError:
    errors.append(
        f"IFD {ifd_index}: TIFF tag '{tag_label}' ({tag}) has non-integer "
        f'data type {field.field_type}.'
    )
    return None


def _decode_field_required_longs(
    ifd_index: int,
    fields: Mapping[int, ParsedTiffField],
    tag: int,
    byte_order: str,
    errors: list[str],
    tag_label: str,
) -> tuple[int, ...] | None:
  """Decodes a required integer array TIFF tag."""
  field = fields.get(tag)
  if field is None:
    errors.append(
        f"IFD {ifd_index}: Required TIFF tag '{tag_label}' ({tag}) is missing. "
        'Earth Engine requires Cloud Optimized (internally tiled) GeoTIFFs.'
    )
    return None
  if field.payload_omitted:
    return None
  try:
    return _decode_field_ints(field, byte_order)
  except ValueError:
    errors.append(
        f"IFD {ifd_index}: TIFF tag '{tag_label}' ({tag}) has non-integer "
        f'data type {field.field_type}.'
    )
    return None


def _parse_ifd(
    reader: _BoundedHeaderReader,
    ifd_index: int,
    ifd_offset: int,
    byte_order: str,
    is_bigtiff: bool,
) -> ParsedIfd:
  """Parses one TIFF/BigTIFF IFD and checks Earth Engine structural rules."""
  if is_bigtiff:
    count_bytes = reader.read_at(ifd_offset, 8)
    tag_count = struct.unpack(f'{byte_order}Q', count_bytes)[0]
    entry_size = 20
    entries_start = ifd_offset + 8
    inline_limit = 8
    next_ptr_size = 8
  else:
    count_bytes = reader.read_at(ifd_offset, 2)
    tag_count = struct.unpack(f'{byte_order}H', count_bytes)[0]
    entry_size = 12
    entries_start = ifd_offset + 2
    inline_limit = 4
    next_ptr_size = 4

  tag_order_errors: list[str] = []
  tag_order_errors_omitted = 0
  field_errors: list[str] = []
  field_errors_omitted = 0

  if tag_count > MAX_TAG_COUNT:
    field_errors.append(
        f'IFD {ifd_index}: Tag count {tag_count} exceeds Earth Engine '
        f'limit of {MAX_TAG_COUNT}.'
    )
    # Cap parsing to prevent runaway allocations on corrupt files.
    return ParsedIfd(
        index=ifd_index,
        offset=ifd_offset,
        next_ifd_offset=0,
        end_offset=entries_start,
        tag_count=tag_count,
        fields=types.MappingProxyType({}),
        tag_order_errors=tuple(tag_order_errors),
        field_errors=tuple(field_errors),
    )

  entries_blob = reader.read_at(entries_start, tag_count * entry_size)
  next_ptr_offset = entries_start + tag_count * entry_size
  next_ptr_bytes = reader.read_at(next_ptr_offset, next_ptr_size)
  next_ifd_offset = struct.unpack(
      f'{byte_order}{"Q" if is_bigtiff else "I"}', next_ptr_bytes
  )[0]
  end_offset = next_ptr_offset + next_ptr_size

  fields: dict[int, ParsedTiffField] = {}
  previous_tag = -1

  for entry_idx in range(tag_count):
    entry_pos = entry_idx * entry_size
    if is_bigtiff:
      tag, field_type, count = struct.unpack_from(
          f'{byte_order}HHQ', entries_blob, entry_pos
      )
      val_or_off_bytes = entries_blob[entry_pos + 12 : entry_pos + 20]
      val_or_off = struct.unpack(f'{byte_order}Q', val_or_off_bytes)[0]
    else:
      tag, field_type, count = struct.unpack_from(
          f'{byte_order}HHI', entries_blob, entry_pos
      )
      val_or_off_bytes = entries_blob[entry_pos + 8 : entry_pos + 12]
      val_or_off = struct.unpack(f'{byte_order}I', val_or_off_bytes)[0]

    # Entries must be in strictly ascending tag order (no duplicates).
    if tag <= previous_tag:
      if len(tag_order_errors) < _MAX_ERRORS_PER_IFD:
        tag_order_errors.append(
            f'IFD {ifd_index}: Entries must be sorted in strictly ascending '
            f'order by tag number (found tag {tag} after {previous_tag}).'
        )
      else:
        tag_order_errors_omitted += 1
    previous_tag = tag

    # BigTIFF counts must fit in a signed 32-bit integer.
    if count > MAX_INT32:
      if len(field_errors) < _MAX_ERRORS_PER_IFD:
        field_errors.append(
            f'IFD {ifd_index}: Tag {tag} has count {count} exceeding signed '
            f'32-bit integer limit ({MAX_INT32}).'
        )
      else:
        field_errors_omitted += 1
      continue

    type_size = _TIFF_TYPE_SIZES.get(field_type)
    if type_size is None:
      if len(field_errors) < _MAX_ERRORS_PER_IFD:
        field_errors.append(
            f'IFD {ifd_index}: Tag {tag} has unsupported TIFF data type '
            f'{field_type}.'
        )
      else:
        field_errors_omitted += 1
      continue

    is_oversized = False
    # Strict field count and type checks on core structural tags.
    if tag in _EE_INSPECTED_TAGS:
      if count == 0 and field_type not in (TIFF_UNDEFINED, TIFF_ASCII):
        if len(field_errors) < _MAX_ERRORS_PER_IFD:
          field_errors.append(
              f'IFD {ifd_index}: Tag {tag} has count 0 with type '
              f'{_TIFF_TYPE_NAMES.get(field_type, field_type)} (Earth Engine '
              'rejects empty non-ASCII/non-UNDEFINED fields).'
          )
        else:
          field_errors_omitted += 1
      if count > MAX_FIELD_COUNT:
        is_oversized = True
        if len(field_errors) < _MAX_ERRORS_PER_IFD:
          field_errors.append(
              f'IFD {ifd_index}: Tag {tag} has {count:,} entries, exceeding '
              f'Earth Engine limit of {MAX_FIELD_COUNT:,} values per field.'
          )
        else:
          field_errors_omitted += 1
      if field_type not in _EE_PARSEABLE_FIELD_TYPES:
        if len(field_errors) < _MAX_ERRORS_PER_IFD:
          field_errors.append(
              f'IFD {ifd_index}: Tag {tag} has TIFF type '
              f'{_TIFF_TYPE_NAMES.get(field_type, field_type)} ({field_type}), '
              'which is unsupported by Earth Engine on this tag.'
          )
        else:
          field_errors_omitted += 1
      strict_spec = _EE_STRICT_TAG_TYPES.get(tag)
      if strict_spec is not None:
        tag_name, allowed_types = strict_spec
        if field_type not in allowed_types:
          if len(field_errors) < _MAX_ERRORS_PER_IFD:
            allowed_names = ', '.join(
                f'{_TIFF_TYPE_NAMES[t]} ({t})' for t in sorted(allowed_types)
            )
            field_errors.append(
                f'IFD {ifd_index}: Tag {tag_name} ({tag}) has type '
                f'{_TIFF_TYPE_NAMES.get(field_type, field_type)} '
                f'({field_type}); Earth Engine requires {allowed_names}.'
            )
          else:
            field_errors_omitted += 1

    total_bytes = count * type_size
    if total_bytes <= inline_limit:
      inline_bytes = val_or_off_bytes[:total_bytes]
      is_inline = True
      value_offset = entries_start + entry_pos + (12 if is_bigtiff else 8)
    else:
      inline_bytes = b''
      is_inline = False
      value_offset = val_or_off
      # Earth Engine reads all IFD tag payloads (including unknown tags), so
      # every tag payload must fit within the 10 MB header budget.
      reader.touch(value_offset, total_bytes)

    should_retain = tag in _RETAINED_IFD_TAGS or (
        ifd_index == 0 and tag in _RETAINED_IFD0_TAGS
    )
    if not should_retain:
      continue

    skip_payload = is_oversized or tag in _PRESENCE_ONLY_TAGS
    fields[tag] = ParsedTiffField(
        tag=tag,
        field_type=field_type,
        count=count,
        value_offset=value_offset,
        byte_length=0 if skip_payload else total_bytes,
        is_inline=is_inline,
        payload_omitted=skip_payload,
        _inline_bytes=b'' if skip_payload else inline_bytes,
        _reader=None if (is_inline or skip_payload) else reader,
    )

  if tag_order_errors_omitted:
    tag_order_errors.append(
        f'IFD {ifd_index}: ... {tag_order_errors_omitted:,} additional tag '
        'order error(s) omitted.'
    )
  if field_errors_omitted:
    field_errors.append(
        f'IFD {ifd_index}: ... {field_errors_omitted:,} additional field '
        'error(s) omitted.'
    )

  return ParsedIfd(
      index=ifd_index,
      offset=ifd_offset,
      next_ifd_offset=next_ifd_offset,
      end_offset=end_offset,
      tag_count=tag_count,
      fields=types.MappingProxyType(fields),
      tag_order_errors=tuple(tag_order_errors),
      field_errors=tuple(field_errors),
  )


def _is_valid_band_name(name: str) -> bool:
  """Returns whether name is a valid Earth Engine band name."""
  if not name or name.startswith('_') or '.' in name:
    return False
  return _INVALID_BAND_CHARS_RE.search(name) is None


def _parse_gdal_metadata_xml(
    ifd0: ParsedIfd, errors: list[str]
) -> ET.Element | None:
  """Parses GDALMetadata (42112) XML strictly."""
  field = ifd0.fields.get(TAG_GDAL_METADATA)
  if field is None or field.payload_omitted:
    return None
  if field.field_type != TIFF_ASCII:
    errors.append(
        f'Invalid data type ({field.field_type}) for GDALMetadata tag (42112); '
        'must be ASCII (2).'
    )
    return None
  if field.count == 0:
    return None
  xml_str = _decode_first_ascii_string(field.raw_bytes)
  if not xml_str:
    errors.append(
        'Could not parse GDALMetadata (42112) XML: empty XML content.'
    )
    return None
  # Reject DOCTYPE/ENTITY declarations.
  if '<!DOCTYPE' in xml_str.upper() or '<!ENTITY' in xml_str.upper():
    errors.append(
        'Could not parse GDALMetadata (42112): XML DOCTYPE/ENTITY declarations '
        'are disallowed.'
    )
    return None
  try:
    return ET.fromstring(xml_str.encode('utf-8'))
  except (ET.ParseError, RecursionError) as err:
    errors.append(f'Could not parse GDALMetadata (42112) XML: {err}.')
    return None


def _parse_band_names(
    gdal_root: ET.Element | None,
    num_bands: int,
    warnings: list[str],
) -> tuple[tuple[str, ...], str]:
  """Extracts GDALMetadata band names or falls back to B0..Bn-1 with warning."""
  default_names = tuple(f'B{i}' for i in range(num_bands))
  if gdal_root is None:
    return default_names, 'default'

  band_names: list[str | None] = [None] * num_bands
  seen_names: set[str] = set()
  desc_items = [
      elem
      for elem in _iter_descendants(gdal_root, 'Item')
      if elem.attrib.get('name') == 'DESCRIPTION'
  ]
  if not desc_items:
    return default_names, 'default'

  num_found = 0
  fallback_reason: str | None = None
  for elem in desc_items:
    sample_str = elem.attrib.get('sample', '')
    if not _SAMPLE_INDEX_RE.fullmatch(sample_str):
      fallback_reason = (
          f'DESCRIPTION item has invalid or missing sample={sample_str!r}'
      )
      break
    sample_digits = sample_str.lstrip('-').lstrip('0') or '0'
    if len(sample_digits) > 10:
      fallback_reason = (
          f'DESCRIPTION item has out-of-range sample={sample_str!r} for '
          f'{num_bands} band(s)'
      )
      break
    sample = int(sample_str)
    if sample < 0 or sample >= num_bands:
      fallback_reason = (
          f'DESCRIPTION item has out-of-range sample={sample} for '
          f'{num_bands} band(s)'
      )
      break
    if band_names[sample] is not None:
      fallback_reason = f'duplicate DESCRIPTION item for sample={sample}'
      break
    description = _element_text(elem)
    if not _is_valid_band_name(description):
      fallback_reason = (
          f'band {sample} DESCRIPTION {description!r} is not a valid Earth '
          'Engine band name (cannot be empty, start with "_", or contain '
          '":", ".", or regex metacharacters)'
      )
      break
    if description in seen_names:
      fallback_reason = f'duplicate band name {description!r}'
      break
    band_names[sample] = description
    seen_names.add(description)
    num_found += 1

  if fallback_reason is None and num_found != num_bands:
    fallback_reason = (
        f'only {num_found} of {num_bands} band(s) have DESCRIPTION items'
    )

  if fallback_reason is not None:
    if num_bands <= 10:
      fallback_preview = str(list(default_names))
    else:
      fallback_preview = f"['B0', 'B1', ..., 'B{num_bands - 1}']"
    warnings.append(
        f'GDALMetadata band names will be ignored ({fallback_reason}); Earth '
        f'Engine will fall back to default names {fallback_preview}.'
    )
    return default_names, 'default'

  return tuple(name for name in band_names if name is not None), 'GDALMetadata'


def _check_gdal_scale_offset_warnings(
    gdal_root: ET.Element | None, warnings: list[str]
) -> None:
  """Warns if GDALMetadata declares SCALE or OFFSET (not auto-applied by EE)."""
  if gdal_root is None:
    return
  found_scale_offset = False
  for elem in _iter_descendants(gdal_root, 'Item'):
    name = elem.attrib.get('name', '').upper()
    role = elem.attrib.get('role', '').lower()
    if name in ('SCALE', 'OFFSET') or role in ('scale', 'offset'):
      found_scale_offset = True
      break
  if found_scale_offset:
    warnings.append(
        'GDALMetadata contains SCALE/OFFSET items. Earth Engine does not '
        'automatically apply GDAL scale or offset metadata; apply scaling '
        'explicitly in Earth Engine.'
    )


def _parse_pixel_type(
    bits_per_sample: int, sample_format: int
) -> PixelTypeInfo | None:
  spec = _PIXEL_TYPE_MAP.get((bits_per_sample, sample_format))
  if spec is None:
    return None
  return PixelTypeInfo(*spec)


def _parse_bands_and_pixel_type(
    ifd0: ParsedIfd,
    byte_order: str,
    gdal_root: ET.Element | None,
    errors: list[str],
    warnings: list[str],
) -> tuple[PixelTypeInfo | None, int | None, tuple[str, ...], str | None]:
  """Parses BitsPerSample, SampleFormat, SamplesPerPixel, and band names."""
  bps_field = ifd0.fields.get(TAG_BITS_PER_SAMPLE)
  sf_field = ifd0.fields.get(TAG_SAMPLE_FORMAT)
  if (bps_field is not None and bps_field.payload_omitted) or (
      sf_field is not None and sf_field.payload_omitted
  ):
    return None, None, (), None

  try:
    bps_summary = (
        _summarize_int_field(bps_field, byte_order)
        if bps_field is not None
        else _IntFieldSummary(count=1, preview=(1,), is_uniform=True)
    )
  except ValueError:
    errors.append('IFD 0: BitsPerSample (258) has non-integer data type.')
    return None, None, (), None

  try:
    sf_summary = (
        _summarize_int_field(sf_field, byte_order)
        if sf_field is not None
        else _IntFieldSummary(count=1, preview=(1,), is_uniform=True)
    )
  except ValueError:
    errors.append('IFD 0: SampleFormat (339) has non-integer data type.')
    return None, None, (), None

  samples_per_pixel = _decode_field_single_int(
      0,
      ifd0.fields,
      TAG_SAMPLES_PER_PIXEL,
      byte_order,
      1,
      errors,
      'SamplesPerPixel',
  )
  if samples_per_pixel <= 0 or samples_per_pixel > MAX_SAMPLES_PER_PIXEL:
    errors.append(
        f'IFD 0: SamplesPerPixel (277) must be between 1 and '
        f'{MAX_SAMPLES_PER_PIXEL:,}, got {samples_per_pixel}.'
    )
    return None, None, (), None

  if bps_summary.count == 0 or sf_summary.count == 0:
    errors.append(
        'IFD 0: BitsPerSample (258) and SampleFormat (339) cannot be empty.'
    )
    return None, samples_per_pixel, (), None

  if (
      bps_summary.count != sf_summary.count
      or not bps_summary.is_uniform
      or not sf_summary.is_uniform
  ):
    if sf_field is None and bps_summary.count > 1:
      errors.append(
          f'IFD 0: SampleFormat (339) is omitted on a {bps_summary.count}-band '
          'image. Earth Engine defaults a missing SampleFormat tag to [1] '
          f'(length 1), which does not match BitsPerSample length '
          f'{bps_summary.count} and fails with "All bands are not of the same '
          'type." Write SampleFormat explicitly for all bands (e.g. via GDAL).'
      )
    else:
      bps_str = _format_int_preview(bps_summary.preview, bps_summary.count)
      sf_str = _format_int_preview(sf_summary.preview, sf_summary.count)
      errors.append(
          'IFD 0: All bands must have the same BitsPerSample and SampleFormat '
          f'with matching lengths. Got BitsPerSample={bps_str}, '
          f'SampleFormat={sf_str}.'
      )
    return None, samples_per_pixel, (), None

  if bps_summary.count != samples_per_pixel:
    warnings.append(
        f'IFD 0: BitsPerSample length ({bps_summary.count}) differs from '
        f'SamplesPerPixel ({samples_per_pixel}). Earth Engine uses '
        'BitsPerSample[0], but this violates the TIFF 6.0 specification.'
    )

  pixel_type = _parse_pixel_type(bps_summary.preview[0], sf_summary.preview[0])
  if pixel_type is None:
    errors.append(
        f'IFD 0: Unsupported BitsPerSample and SampleFormat values: '
        f'({bps_summary.preview[0]}, {sf_summary.preview[0]}). Supported Earth '
        'Engine pixel types are uint8 (8,1), int8 (8,2), uint16 (16,1), int16 '
        '(16,2), uint32 (32,1), int32 (32,2), float32 (32,3), int64 (64,2), '
        'and float64 (64,3).'
    )
    return None, samples_per_pixel, (), None

  band_names, band_names_source = _parse_band_names(
      gdal_root, samples_per_pixel, warnings
  )
  return pixel_type, samples_per_pixel, band_names, band_names_source


def _parse_nodata(
    ifd0: ParsedIfd,
    pixel_type: PixelTypeInfo | None,
    warnings: list[str],
) -> Any:
  """Parses GDAL_NODATA (42113) and warns when Earth Engine ignores it."""
  field = ifd0.fields.get(TAG_GDAL_NODATA)
  if field is None or field.payload_omitted or pixel_type is None:
    return None
  if field.field_type != TIFF_ASCII:
    warnings.append(
        f'GDAL_NODATA tag (42113) has non-ASCII data type ({field.field_type}) '
        'and will be ignored by Earth Engine.'
    )
    return None
  if field.count == 0:
    return None

  raw_str = _decode_first_ascii_string(field.raw_bytes)
  stripped = raw_str.strip()
  if not stripped:
    warnings.append(
        'GDAL_NODATA tag (42113) is empty and will be ignored by Earth Engine.'
    )
    return None

  if pixel_type.is_float:
    if stripped.lower() == 'nan':
      return float('nan')
    inf_match = _INFINITY_RE.fullmatch(stripped)
    if inf_match:
      return (
          float('-inf') if inf_match.group(1) == '-' else float('inf')
      )
    if '_' in stripped:
      warnings.append(
          f'GDAL_NODATA value {raw_str!r} cannot be parsed as '
          f'{pixel_type.ee_type} and will be silently ignored by Earth Engine.'
      )
      return None
    try:
      val = float(stripped)
      if pixel_type.nbytes == 4:
        try:
          val = struct.unpack('<f', struct.pack('<f', val))[0]
        except OverflowError:
          val = float('-inf') if val < 0 else float('inf')
      return val
    except ValueError:
      warnings.append(
          f'GDAL_NODATA value {raw_str!r} cannot be parsed as '
          f'{pixel_type.ee_type} and will be silently ignored by Earth Engine.'
      )
      return None

  # Integer pixel types require base-10 int64 values within pixel bounds.
  if not _INT_STRING_RE.fullmatch(stripped):
    warnings.append(
        f'GDAL_NODATA value {raw_str!r} is not a base-10 integer for '
        f'{pixel_type.ee_type} bands (Earth Engine requires base-10 integers '
        'and silently ignores decimal strings like "-9999.0").'
    )
    return None
  assert pixel_type.min_int is not None and pixel_type.max_int is not None
  nodata_digits = stripped.lstrip('+-').lstrip('0') or '0'
  if len(nodata_digits) > 19:
    warnings.append(
        f'GDAL_NODATA value is out of range for {pixel_type.ee_type} '
        f'[{pixel_type.min_int}, {pixel_type.max_int}] and will be silently '
        'ignored by Earth Engine.'
    )
    return None
  val_int = int(stripped)
  if not (MIN_INT64 <= val_int <= MAX_INT64) or not (
      pixel_type.min_int <= val_int <= pixel_type.max_int
  ):
    warnings.append(
        f'GDAL_NODATA value {val_int} is out of range for '
        f'{pixel_type.ee_type} '
        f'[{pixel_type.min_int}, {pixel_type.max_int}] and will be silently '
        'ignored by Earth Engine.'
    )
    return None
  return val_int


def _parse_geokeys(
    ifd0: ParsedIfd,
    byte_order: str,
    errors: list[str],
) -> tuple[dict[int, int | float | str], bool]:
  """Parses GeoKeyDirectoryTag (34735) and referenced Double/ASCII params."""
  gk_field = ifd0.fields.get(TAG_GEO_KEY_DIRECTORY)
  if gk_field is None:
    return {}, False
  if gk_field.payload_omitted:
    return {}, True
  if gk_field.field_type != TIFF_SHORT:
    errors.append(
        f'IFD 0: GeoKeyDirectoryTag (34735) must have type SHORT (3), got '
        f'{gk_field.field_type}.'
    )
    return {}, True
  shorts = _decode_field_ints(gk_field, byte_order)
  if len(shorts) < 4:
    errors.append(
        f'IFD 0: GeoKeyDirectoryTag (34735) has only {len(shorts)} SHORT '
        'values (need at least 4 for the GeoKey header).'
    )
    return {}, True
  num_keys = shorts[3]
  if len(shorts) < 4 + num_keys * 4:
    errors.append(
        f'IFD 0: GeoKeyDirectoryTag (34735) declares {num_keys} GeoKeys but '
        f'only contains {len(shorts)} SHORT values.'
    )
    return {}, True

  double_params: tuple[float, ...] = ()
  dp_field = ifd0.fields.get(TAG_GEO_DOUBLE_PARAMS)
  has_dp = False
  if dp_field is not None and not dp_field.payload_omitted:
    if dp_field.field_type != TIFF_DOUBLE:
      errors.append(
          f'IFD 0: GeoDoubleParamsTag (34736) must have type DOUBLE (12), '
          f'got {dp_field.field_type}.'
      )
    else:
      double_params = _decode_field_doubles(dp_field, byte_order)
      has_dp = True

  ascii_params: str = ''
  ap_field = ifd0.fields.get(TAG_GEO_ASCII_PARAMS)
  has_ap = False
  if ap_field is not None and not ap_field.payload_omitted:
    if ap_field.field_type != TIFF_ASCII:
      errors.append(
          f'IFD 0: GeoAsciiParamsTag (34737) must have type ASCII (2), '
          f'got {ap_field.field_type}.'
      )
    else:
      ascii_params = _decode_first_ascii_string(ap_field.raw_bytes)
      has_ap = True

  geokeys: dict[int, int | float | str] = {}
  for idx in range(num_keys):
    base = 4 + idx * 4
    key_id, tag_loc, count, value_offset = shorts[base : base + 4]
    if key_id in geokeys:
      continue
    if tag_loc == 0:
      geokeys[key_id] = value_offset
    elif tag_loc == TAG_GEO_DOUBLE_PARAMS:
      if dp_field is None:
        errors.append(
            f'IFD 0: GeoKey {key_id} references missing GeoDoubleParamsTag '
            '(34736).'
        )
      elif has_dp:
        if value_offset < len(double_params):
          geokeys[key_id] = double_params[value_offset]
        else:
          errors.append(
              f'IFD 0: GeoKey {key_id} references out-of-bounds index '
              f'{value_offset} in GeoDoubleParamsTag (34736).'
          )
    elif tag_loc == TAG_GEO_ASCII_PARAMS:
      if ap_field is None:
        errors.append(
            f'IFD 0: GeoKey {key_id} references missing GeoAsciiParamsTag '
            '(34737).'
        )
      elif has_ap:
        end = value_offset + count - 1
        if (
            count >= 1
            and value_offset <= len(ascii_params)
            and end <= len(ascii_params)
        ):
          geokeys[key_id] = ascii_params[value_offset:end].rstrip('|\x00')
        else:
          errors.append(
              f'IFD 0: GeoKey {key_id} references out-of-bounds slice '
              f'[{value_offset}:{end}] in GeoAsciiParamsTag (34737).'
          )
    else:
      # Other external tag references are uncommon; keep raw offset.
      geokeys[key_id] = value_offset
  return geokeys, True


def _validate_crs_and_transform(
    ifd0: ParsedIfd,
    byte_order: str,
    width: int | None,
    length: int | None,
    *,
    override_crs: bool,
    override_transform: bool,
    errors: list[str],
    warnings: list[str],
) -> tuple[str | None, str | None, tuple[float, ...] | None]:
  """Validates GeoTIFF CRS GeoKeys and Raster-to-Model affine transform."""
  geokeys, has_geokeys = _parse_geokeys(ifd0, byte_order, errors)

  # GTRasterTypeGeoKey (1025): defaults to PixelIsArea (1); skipped when
  # transform is overridden externally.
  raster_type: str | None = None
  if not override_transform:
    raw_raster_type = geokeys.get(GEOKEY_GT_RASTER_TYPE, RASTER_PIXEL_IS_AREA)
    if raw_raster_type in (0, RASTER_PIXEL_IS_AREA):
      raster_type = 'PixelIsArea'
    elif raw_raster_type == RASTER_PIXEL_IS_POINT:
      raster_type = 'PixelIsPoint'
      warnings.append(
          'IFD 0 uses GTRasterTypeGeoKey=2 (PixelIsPoint). Earth Engine uses '
          'PixelIsArea internally and does not apply a half-pixel shift for '
          'PixelIsPoint GeoTIFFs; verify pixel alignment.'
      )
    else:
      errors.append(
          f'IFD 0: Unsupported GTRasterTypeGeoKey (1025) value '
          f'{raw_raster_type!r}. Must be 1 (PixelIsArea) or 2 (PixelIsPoint).'
      )

  # CRS validation.
  crs_summary: str | None = None
  is_geographic_crs = False
  if not override_crs:
    pcs_citation = geokeys.get(GEOKEY_PCS_CITATION)
    has_esri_pe_wkt = isinstance(pcs_citation, str) and pcs_citation.startswith(
        ESRI_PE_PREFIX
    )
    if not has_geokeys:
      errors.append(
          'IFD 0: Missing GeoKeyDirectoryTag (34735). Earth Engine requires '
          'CRS metadata in the first IFD (unless overridden in a COG asset '
          'registration manifest).'
      )
    else:
      model_type = geokeys.get(GEOKEY_GT_MODEL_TYPE)
      if model_type == MODEL_TYPE_PROJECTED:
        pcs_code = geokeys.get(GEOKEY_PROJECTED_CS_TYPE)
        if (
            isinstance(pcs_code, int)
            and pcs_code != GEOKEY_USER_DEFINED
            and pcs_code > 0
        ):
          crs_summary = f'EPSG:{pcs_code}'
        else:
          has_user_proj = (
              GEOKEY_PROJECTION in geokeys
              or GEOKEY_PROJ_COORD_TRANS in geokeys
          )
          if has_esri_pe_wkt:
            crs_summary = 'User-Defined Projected (ESRI PE WKT fallback)'
            warnings.append(
                'IFD 0 uses a user-defined Projected CRS with an ESRI PE WKT '
                'fallback in PCSCitationGeoKey; verify Earth Engine can parse '
                'this WKT and transform it to WGS84.'
            )
          elif has_user_proj:
            crs_summary = 'User-Defined Projected (GeoKeys)'
            warnings.append(
                'IFD 0 uses a user-defined Projected CRS (ProjectedCSTypeGeoKey'
                '=32767 or unset); verify Earth Engine supports these '
                'projection parameters and can transform them to WGS84.'
            )
          else:
            errors.append(
                'IFD 0: GTModelTypeGeoKey=1 (Projected) but no EPSG '
                'ProjectedCSTypeGeoKey (3072), user-defined projection '
                'GeoKeys (3074/3075), or ESRI PE WKT in PCSCitationGeoKey '
                '(3073) were found.'
            )
      elif model_type == MODEL_TYPE_GEOGRAPHIC:
        is_geographic_crs = True
        gcs_code = geokeys.get(GEOKEY_GEOGRAPHIC_TYPE)
        if (
            isinstance(gcs_code, int)
            and gcs_code != GEOKEY_USER_DEFINED
            and gcs_code > 0
        ):
          crs_summary = f'EPSG:{gcs_code}'
        else:
          has_user_datum = (
              GEOKEY_GEOG_GEODETIC_DATUM in geokeys
              or GEOKEY_GEOG_ELLIPSOID in geokeys
          )
          if has_esri_pe_wkt:
            crs_summary = 'User-Defined Geographic (ESRI PE WKT fallback)'
            warnings.append(
                'IFD 0 uses a user-defined Geographic CRS with an ESRI PE WKT '
                'fallback in PCSCitationGeoKey; verify Earth Engine can parse '
                'this WKT and transform it to WGS84.'
            )
          elif has_user_datum:
            crs_summary = 'User-Defined Geographic (GeoKeys)'
            warnings.append(
                'IFD 0 uses a user-defined Geographic CRS '
                '(GeographicTypeGeoKey=32767 or unset); verify Earth Engine '
                'can construct this CRS and transform it to WGS84.'
            )
          else:
            errors.append(
                'IFD 0: GTModelTypeGeoKey=2 (Geographic) but no EPSG '
                'GeographicTypeGeoKey (2048) or user-defined datum/ellipsoid '
                'GeoKeys (2050/2056) were found.'
            )
      elif has_esri_pe_wkt:
        crs_summary = 'ESRI PE WKT fallback (PCSCitationGeoKey)'
        warnings.append(
            'IFD 0 lacks a standard Projected/Geographic GTModelTypeGeoKey '
            '(1024), relying on PCSCitationGeoKey ESRI PE WKT fallback.'
        )
      elif model_type == MODEL_TYPE_GEOCENTRIC:
        errors.append(
            'IFD 0: GTModelTypeGeoKey=3 (Geocentric) is not supported by '
            'Earth Engine. Only Projected (1) and Geographic (2) systems are '
            'supported.'
        )
      else:
        errors.append(
            f'IFD 0: Missing or unsupported GTModelTypeGeoKey (1024): '
            f'{model_type!r}. Only Projected (1) and Geographic (2) systems '
            'are supported.'
        )

  # Affine transform validation.
  affine: tuple[float, ...] | None = None
  if not override_transform:
    tp_field = ifd0.fields.get(TAG_MODEL_TIEPOINT)
    ps_field = ifd0.fields.get(TAG_MODEL_PIXEL_SCALE)
    mt_field = ifd0.fields.get(TAG_MODEL_TRANSFORMATION)

    has_tiepoints = False
    tiepoints: tuple[float, ...] = ()
    if tp_field is not None and not tp_field.payload_omitted:
      if tp_field.field_type != TIFF_DOUBLE:
        errors.append(
            f'IFD 0: ModelTiepointTag (33922) must have type DOUBLE (12), '
            f'got {tp_field.field_type}.'
        )
      else:
        tiepoints = _decode_field_doubles(tp_field, byte_order)
        has_tiepoints = len(tiepoints) >= 6

    has_pixel_scales = False
    pixel_scales: tuple[float, ...] = ()
    if ps_field is not None and not ps_field.payload_omitted:
      if ps_field.field_type != TIFF_DOUBLE:
        errors.append(
            f'IFD 0: ModelPixelScaleTag (33550) must have type DOUBLE (12), '
            f'got {ps_field.field_type}.'
        )
      else:
        pixel_scales = _decode_field_doubles(ps_field, byte_order)
        has_pixel_scales = len(pixel_scales) >= 2 and all(
            math.isfinite(v) for v in pixel_scales
        )

    if has_tiepoints and has_pixel_scales:
      i0, j0, _, x0, y0, _ = tiepoints[:6]
      sx = pixel_scales[0]
      sy = -pixel_scales[1]
      if not all(math.isfinite(v) for v in (i0, j0, x0, y0, sx, sy)):
        errors.append(
            'IFD 0: ModelTiepointTag / ModelPixelScaleTag contain non-finite '
            'values.'
        )
      else:
        tx = x0 - sx * i0
        ty = y0 - sy * j0
        affine = (sx, 0.0, tx, 0.0, sy, ty)
    elif mt_field is not None:
      if mt_field.payload_omitted:
        pass
      elif mt_field.field_type != TIFF_DOUBLE:
        errors.append(
            f'IFD 0: ModelTransformationTag (34264) must have type DOUBLE '
            f'(12), got {mt_field.field_type}.'
        )
      else:
        mt = _decode_field_doubles(mt_field, byte_order)
        if len(mt) == 16:
          affine = (mt[0], mt[1], mt[3], mt[4], mt[5], mt[7])
        elif len(mt) == 9:
          affine = (mt[0], mt[1], mt[6], mt[4], mt[5], mt[7])
        else:
          errors.append(
              f'IFD 0: ModelTransformationTag (34264) must contain 16 (or 9) '
              f'doubles, got {len(mt)}.'
          )
    elif tp_field is None and ps_field is None:
      errors.append(
          'IFD 0: Missing geotransform. Earth Engine requires either '
          '(ModelTiepointTag 33922 + ModelPixelScaleTag 33550) or '
          'ModelTransformationTag (34264) in the first IFD (unless overridden '
          'in a COG asset registration manifest).'
      )
    elif not (
        (tp_field is not None and tp_field.payload_omitted)
        or (ps_field is not None and ps_field.payload_omitted)
    ) and not any(
        'ModelTiepointTag' in e or 'ModelPixelScaleTag' in e for e in errors
    ):
      errors.append(
          'IFD 0: Incomplete geotransform. Earth Engine requires both '
          'ModelTiepointTag (33922, >= 6 doubles) and ModelPixelScaleTag '
          '(33550, >= 2 finite doubles), or ModelTransformationTag (34264).'
      )

    if affine is not None:
      if not all(math.isfinite(v) for v in affine):
        errors.append(
            f'IFD 0: Derived affine transform {list(affine)} contains '
            'non-finite values.'
        )
        affine = None
      else:
        det = affine[0] * affine[4] - affine[1] * affine[3]
        if det == 0.0 or not math.isfinite(det):
          errors.append(
              f'IFD 0: Derived affine transform {list(affine)} is singular '
              '(non-invertible, determinant=0).'
          )
          affine = None

  # Check geographic latitude bounds for COG asset registration (registration
  # rejects footprints extending > 1 pixel past [-90, 90] or wholly outside).
  if (
      is_geographic_crs
      and affine is not None
      and width is not None
      and length is not None
      and affine[1] == 0.0
      and affine[3] == 0.0
      and affine[4] != 0.0
  ):
    y_scale = affine[4]
    y_trans = affine[5]
    lat_0 = y_trans + 0.5 * y_scale
    lat_1 = y_trans + (length - 0.5) * y_scale
    min_lat, max_lat = min(lat_0, lat_1), max(lat_0, lat_1)
    pixel_lat = abs(y_scale)
    if (
        min_lat < -90.0 - pixel_lat
        or max_lat > 90.0 + pixel_lat
        or max_lat < -90.0
        or min_lat > 90.0
    ):
      warnings.append(
          f'Geographic image latitude range [{min_lat:.6f}, {max_lat:.6f}] '
          'extends outside [-90, 90] by more than 1 pixel; COG asset '
          'registration will reject this image.'
      )

  return crs_summary, raster_type, affine


def _parse_tiff_datetime_epoch_millis(
    value: str, key: str, errors: list[str]
) -> int | None:
  """Parses TIFFTAG_DATETIME into UTC epoch milliseconds."""
  stripped = value.strip()
  match = _TIFF_DATETIME_RE.fullmatch(stripped)
  if not match:
    errors.append(
        f"Metadata key '{key}': Could not parse TIFFTAG_DATETIME {value!r} "
        '(expected "yyyy:MM:dd HH:mm:ss").'
    )
    return None
  year, month, day, hour, minute, second = (int(g) for g in match.groups())
  max_day = _days_in_month(year, month)
  if (
      year < 1
      or max_day == 0
      or not (1 <= day <= max_day)
      or not (0 <= hour <= 23)
      or not (0 <= minute <= 59)
      or not (0 <= second <= 59)
  ):
    errors.append(
        f"Metadata key '{key}': Could not parse TIFFTAG_DATETIME {value!r}."
    )
    return None

  days = _days_from_civil(year, month, day)
  millis = (days * 86_400 + hour * 3600 + minute * 60 + second) * 1000
  if millis < MIN_INT64 or millis > MAX_INT64:
    errors.append(
        f"Metadata key '{key}': TIFFTAG_DATETIME {value!r} overflows epoch "
        'milliseconds.'
    )
    return None
  if int(float(millis)) != millis:
    errors.append(
        f"Metadata key '{key}': Numeric value {millis} cannot be represented "
        'exactly as a 64-bit floating-point number.'
    )
    return None
  return millis


def _validate_user_metadata_keys(
    ifd0: ParsedIfd,
    byte_order: str,
    gdal_root: ET.Element | None,
    metadata_keys: Sequence[str],
    errors: list[str],
) -> Mapping[str, Any]:
  """Validates requested TIFFTAG_* and GDALMetadata user properties."""
  if not metadata_keys:
    return types.MappingProxyType({})

  if len(metadata_keys) > MAX_METADATA_KEYS:
    errors.append(
        f'Too many metadata keys ({len(metadata_keys)}); at most '
        f'{MAX_METADATA_KEYS} are allowed.'
    )

  valid_keys: list[str] = []
  for key in dict.fromkeys(metadata_keys):
    if not _ALLOWED_USER_PROPERTY_RE.fullmatch(key):
      errors.append(
          f'Metadata key {key!r} is invalid (must match [A-Za-z0-9_]{{1,110}}).'
      )
    else:
      valid_keys.append(key)
  valid_key_set = set(valid_keys)

  # Extract top-level default-domain, non-sample GDALMetadata items.
  raw_gdal: dict[str, str] = {}
  if gdal_root is not None and gdal_root.tag == 'GDALMetadata':
    for child in gdal_root:
      if child.tag != 'Item':
        continue
      if 'sample' in child.attrib or child.attrib.get('domain', ''):
        continue
      name = child.attrib.get('name', '')
      if not name or name not in valid_key_set:
        continue
      raw_gdal[name] = _element_text(child)

  extracted: dict[str, Any] = {}
  for key in valid_keys:
    val: Any = None
    found_binary_tag = False
    tag_spec = _USER_METADATA_TIFF_TAGS.get(key)
    if tag_spec is not None:
      tag_num, allowed_types = tag_spec
      field = ifd0.fields.get(tag_num)
      if field is not None and not field.payload_omitted:
        found_binary_tag = True
        if field.field_type not in allowed_types:
          errors.append(
              f"Invalid data type ({field.field_type}) for TIFF tag '{key}'."
          )
          continue
        if field.count == 0:
          continue
        if field.field_type == TIFF_ASCII:
          s_val = _decode_first_ascii_string(field.raw_bytes)
          if key == 'TIFFTAG_DATETIME':
            val = _parse_tiff_datetime_epoch_millis(s_val, key, errors)
          else:
            val = s_val
        elif field.field_type in (
            TIFF_BYTE,
            TIFF_SBYTE,
            TIFF_SHORT,
            TIFF_SSHORT,
            TIFF_LONG,
            TIFF_SLONG,
        ):
          val = _decode_field_ints(field, byte_order)[0]
        elif field.field_type in (
            TIFF_RATIONAL,
            TIFF_SRATIONAL,
            TIFF_FLOAT,
            TIFF_DOUBLE,
        ):
          d_val = _decode_field_doubles(field, byte_order)[0]
          if not math.isfinite(d_val):
            errors.append(
                f"Numeric value for TIFF tag '{key}' must be finite, got "
                f'{d_val}.'
            )
            continue
          val = d_val

    if not found_binary_tag and key in raw_gdal:
      unescaped = _unescape_xml(raw_gdal[key])
      if key == 'TIFFTAG_DATETIME':
        val = _parse_tiff_datetime_epoch_millis(unescaped, key, errors)
      else:
        val = unescaped

    if val is not None:
      if isinstance(val, str):
        max_len = (
            MAX_DESCRIPTION_VALUE_BYTES
            if key == 'description'
            else MAX_PROPERTY_VALUE_BYTES
        )
        encoded_len = len(val.encode('utf-8'))
        if encoded_len > max_len:
          errors.append(
              f"String value for property '{key}' is too long "
              f'({encoded_len} bytes; max {max_len} UTF-8 bytes).'
          )
          continue
      extracted[key] = val

  return types.MappingProxyType(extracted)


def _classify_ifd_mask(
    ifd: ParsedIfd, byte_order: str, errors: list[str], warnings: list[str]
) -> tuple[bool, int | None, int | None]:
  """Classifies an IFD as a 1-bit transparency mask and checks its flags."""
  photometric: int | None = None
  if TAG_PHOTOMETRIC_INTERPRETATION in ifd.fields:
    photometric = _decode_field_single_int(
        ifd.index,
        ifd.fields,
        TAG_PHOTOMETRIC_INTERPRETATION,
        byte_order,
        -1,
        errors,
        'PhotometricInterpretation',
    )
  subfile_type: int | None = None
  if TAG_NEW_SUBFILE_TYPE in ifd.fields:
    subfile_type = _decode_field_single_int(
        ifd.index,
        ifd.fields,
        TAG_NEW_SUBFILE_TYPE,
        byte_order,
        0,
        errors,
        'NewSubfileType',
    )
  is_mask_subfile = subfile_type in (
      NEW_SUBFILE_TYPE_TRANSPARENCY,
      NEW_SUBFILE_TYPE_REDUCED_RESOLUTION_TRANSPARENCY,
  )
  is_mask_photo = photometric == PHOTOMETRIC_TRANSPARENCY_MASK

  if is_mask_photo and is_mask_subfile:
    bps_field = ifd.fields.get(TAG_BITS_PER_SAMPLE)
    sf_field = ifd.fields.get(TAG_SAMPLE_FORMAT)
    bps: _IntFieldSummary | None = _IntFieldSummary(
        count=1, preview=(1,), is_uniform=True
    )
    sf: _IntFieldSummary | None = _IntFieldSummary(
        count=1, preview=(1,), is_uniform=True
    )
    if bps_field is not None:
      try:
        bps = _summarize_int_field(bps_field, byte_order)
      except ValueError:
        bps = None
    if sf_field is not None:
      try:
        sf = _summarize_int_field(sf_field, byte_order)
      except ValueError:
        sf = None
    if (
        bps is not None
        and sf is not None
        and bps.count == 1
        and bps.preview == (1,)
        and sf.count == 1
        and sf.preview == (1,)
    ):
      return True, photometric, subfile_type
    if bps is not None and sf is not None:
      bps_str = _format_int_preview(bps.preview, bps.count)
      sf_str = _format_int_preview(sf.preview, sf.count)
      errors.append(
          f'IFD {ifd.index}: Invalid internal transparency mask. Expected '
          f'BitsPerSample and SampleFormat to be ([1], [1]), got '
          f'({bps_str}, {sf_str}).'
      )
    return True, photometric, subfile_type

  if is_mask_subfile and not is_mask_photo:
    errors.append(
        f'IFD {ifd.index}: NewSubfileType={subfile_type} indicates a '
        'transparency mask, but PhotometricInterpretation is '
        f'{photometric} (expected 4=TransparencyMask). Earth Engine will '
        'misclassify this IFD as a data overview.'
    )
  elif is_mask_photo and not is_mask_subfile:
    warnings.append(
        f'IFD {ifd.index}: PhotometricInterpretation=4 (TransparencyMask) '
        f'without NewSubfileType 4 or 5 (got {subfile_type}); Earth Engine '
        'will treat this IFD as a data overview rather than a mask.'
    )
  return False, photometric, subfile_type


def _validate_overview_ifd(
    ifd: ParsedIfd,
    byte_order: str,
    header_end: int,
    first_width: int | None,
    first_length: int | None,
    ifd0_pixel_type: PixelTypeInfo | None,
    ifd0_samples_per_pixel: int | None,
    file_size_bytes: int | None,
) -> tuple[OverviewValidation, int | None]:
  """Validates a single TIFF IFD against Earth Engine COG constraints.

  Args:
    ifd: Parsed TIFF Image File Directory.
    byte_order: Struct byte-order prefix ('<' or '>').
    header_end: End byte offset of the TIFF/BigTIFF header (8 or 16).
    first_width: ImageWidth of IFD 0, or None when validating IFD 0.
    first_length: ImageLength of IFD 0, or None when validating IFD 0.
    ifd0_pixel_type: Pixel type parsed from IFD 0, or None if invalid.
    ifd0_samples_per_pixel: Band count from IFD 0, or None if invalid.
    file_size_bytes: Total file size in bytes, or None if unknown.

  Returns:
    Tuple `(overview_validation, min_nonzero_tile_offset)`.
  """
  errors: list[str] = list(ifd.tag_order_errors) + list(ifd.field_errors)
  warnings: list[str] = []

  # 1. FillOrder must be 1 (MSB to LSB).
  fill_order = _decode_field_single_int(
      ifd.index,
      ifd.fields,
      TAG_FILL_ORDER,
      byte_order,
      1,
      errors,
      'FillOrder',
  )
  if fill_order != 1:
    errors.append(
        f'IFD {ifd.index}: Invalid FillOrder={fill_order}. Earth Engine '
        'requires FillOrder=1 (MSB to LSB).'
    )

  # 2. Mask classification.
  is_mask, photometric, new_subfile_type = _classify_ifd_mask(
      ifd, byte_order, errors, warnings
  )
  if ifd.index == 0 and is_mask:
    errors.append('IFD 0 cannot be an internal transparency mask.')

  # 3. Dimensions.
  width = _decode_field_required_long(
      ifd.index, ifd.fields, TAG_IMAGE_WIDTH, byte_order, errors, 'ImageWidth'
  )
  length = _decode_field_required_long(
      ifd.index, ifd.fields, TAG_IMAGE_LENGTH, byte_order, errors, 'ImageLength'
  )
  if width is not None and (width <= 0 or width > MAX_INT32):
    errors.append(
        f'IFD {ifd.index}: ImageWidth ({width}) must be between 1 and '
        f'{MAX_INT32}.'
    )
  if length is not None and (length <= 0 or length > MAX_INT32):
    errors.append(
        f'IFD {ifd.index}: ImageLength ({length}) must be between 1 and '
        f'{MAX_INT32}.'
    )

  # 4. Overview power-of-two scale.
  scale: int | None = None
  if width is not None and length is not None and width > 0 and length > 0:
    if first_width is None or first_length is None:
      scale = 1
    else:
      computed = compute_overview_scale(
          first_width, first_length, width, length
      )
      if computed <= 0:
        errors.append(
            f'IFD {ifd.index}: Dimensions ({width}, {length}) are not a '
            f'power-of-two reduction of IFD 0 ({first_width}, {first_length}).'
        )
      else:
        scale = computed

  # 5. Tiling (stripped TIFFs are rejected).
  if TAG_STRIP_OFFSETS in ifd.fields and TAG_TILE_OFFSETS not in ifd.fields:
    errors.append(
        f'IFD {ifd.index}: Uses strip organization (StripOffsets) instead of '
        'internal tiling. Earth Engine requires internally tiled COGs.'
    )

  tile_width = _decode_field_required_long(
      ifd.index, ifd.fields, TAG_TILE_WIDTH, byte_order, errors, 'TileWidth'
  )
  tile_length = _decode_field_required_long(
      ifd.index, ifd.fields, TAG_TILE_LENGTH, byte_order, errors, 'TileLength'
  )
  if tile_width is not None and tile_length is not None:
    if (
        tile_width != tile_length
        or tile_width < MIN_TILE_SIZE
        or tile_width > MAX_TILE_SIZE
        or not _is_power_of_two(tile_width)
    ):
      errors.append(
          f'IFD {ifd.index}: Invalid tile dimensions '
          f'{tile_width}x{tile_length}. Tile width and length must be equal '
          f'and a power of 2 between {MIN_TILE_SIZE} and {MAX_TILE_SIZE}.'
      )

  # 6. Compression.
  comp_code = _decode_field_single_int(
      ifd.index,
      ifd.fields,
      TAG_COMPRESSION,
      byte_order,
      COMPRESSION_NONE,
      errors,
      'Compression',
  )
  comp_name = KNOWN_COMPRESSION_NAMES.get(comp_code, f'UNKNOWN({comp_code})')
  if comp_code not in SUPPORTED_COMPRESSIONS:
    supported_str = (
        'NONE (1), LZW (5), JPEG (7), ZLIB (8), PACKBITS (32773), '
        'DEFLATE (32946), ZSTD (50000)'
    )
    errors.append(
        f'IFD {ifd.index}: Unsupported compression {comp_code} ({comp_name}). '
        f'Supported schemes: {supported_str}.'
    )

  # 7. Predictor.
  pred_code = _decode_field_single_int(
      ifd.index,
      ifd.fields,
      TAG_PREDICTOR,
      byte_order,
      1,
      errors,
      'Predictor',
  )
  pred_name = SUPPORTED_PREDICTORS.get(pred_code, f'UNKNOWN({pred_code})')
  if pred_code not in SUPPORTED_PREDICTORS:
    errors.append(
        f'IFD {ifd.index}: Unsupported Predictor={pred_code}. Supported '
        'predictors are 1 (NONE), 2 (HORIZONTAL_DIFFERENCING), and 3 '
        '(FLOATING_POINT).'
    )

  # 8. SamplesPerPixel and PlanarConfiguration.
  samples_per_pixel = _decode_field_single_int(
      ifd.index,
      ifd.fields,
      TAG_SAMPLES_PER_PIXEL,
      byte_order,
      1,
      errors,
      'SamplesPerPixel',
  )
  planar_config = _decode_field_single_int(
      ifd.index,
      ifd.fields,
      TAG_PLANAR_CONFIGURATION,
      byte_order,
      PLANAR_CONFIGURATION_CHUNKY,
      errors,
      'PlanarConfiguration',
  )
  if planar_config not in (
      PLANAR_CONFIGURATION_CHUNKY,
      PLANAR_CONFIGURATION_PLANAR,
  ):
    errors.append(
        f'IFD {ifd.index}: Invalid PlanarConfiguration={planar_config}. '
        'Must be 1 (chunky/pixel interleaved) or 2 (planar/band interleaved).'
    )
  is_pixel_interleaved = planar_config != PLANAR_CONFIGURATION_PLANAR
  interleaving = 'pixel' if is_pixel_interleaved else 'band'
  tile_band_count = samples_per_pixel if is_pixel_interleaved else 1

  # BitsPerSample / SampleFormat on this IFD.
  bps_field = ifd.fields.get(TAG_BITS_PER_SAMPLE)
  sf_field = ifd.fields.get(TAG_SAMPLE_FORMAT)
  bps_summary = _IntFieldSummary(count=0, preview=(), is_uniform=True)
  sf_summary = _IntFieldSummary(count=0, preview=(), is_uniform=True)
  bps_decode_ok = True
  sf_decode_ok = True
  if bps_field is not None:
    try:
      bps_summary = _summarize_int_field(bps_field, byte_order)
    except ValueError:
      bps_decode_ok = False
  if sf_field is not None:
    try:
      sf_summary = _summarize_int_field(sf_field, byte_order)
    except ValueError:
      sf_decode_ok = False

  # Tile decompressor compatibility checks.
  if is_mask:
    if samples_per_pixel != 1 or tile_band_count != 1:
      errors.append(
          f'IFD {ifd.index}: Internal transparency mask must have '
          f'SamplesPerPixel=1 and 1 band per tile, got '
          f'SamplesPerPixel={samples_per_pixel} '
          f'(tile_band_count={tile_band_count}).'
      )
    if comp_code not in (COMPRESSION_ZLIB, COMPRESSION_DEFLATE):
      errors.append(
          f'IFD {ifd.index}: Internal transparency mask uses compression '
          f'{comp_code} ({comp_name}), but Earth Engine always '
          'inflates mask tiles as Deflate/ZLIB (8 or 32946). Tile reads will '
          'fail.'
      )
    if pred_code != 1:
      warnings.append(
          f'IFD {ifd.index}: Internal transparency mask sets '
          f'Predictor={pred_code}; Earth Engine ignores predictors '
          'on mask tiles.'
      )
  elif ifd0_pixel_type is not None:
    if (
        ifd.index > 0
        and ifd0_samples_per_pixel is not None
        and samples_per_pixel != ifd0_samples_per_pixel
    ):
      errors.append(
          f'IFD {ifd.index}: SamplesPerPixel ({samples_per_pixel}) differs '
          f'from IFD 0 ({ifd0_samples_per_pixel}).'
      )
    if ifd.index > 0 and bps_decode_ok and sf_decode_ok:
      default_sf = _IntFieldSummary(
          count=1, preview=(SAMPLE_FORMAT_UINT,), is_uniform=True
      )
      ov_bps_summary = (
          bps_summary
          if bps_field is not None
          else _IntFieldSummary(count=1, preview=(1,), is_uniform=True)
      )
      ov_sf_summary = sf_summary if sf_field is not None else default_sf
      if (
          ov_bps_summary.count == 0
          or ov_sf_summary.count == 0
          or not ov_bps_summary.is_uniform
          or not ov_sf_summary.is_uniform
      ):
        ov_bps_str = _format_int_preview(
            ov_bps_summary.preview, ov_bps_summary.count
        )
        ov_sf_str = _format_int_preview(
            ov_sf_summary.preview, ov_sf_summary.count
        )
        errors.append(
            f'IFD {ifd.index}: Overview bands must have uniform BitsPerSample '
            f'and SampleFormat. Got BitsPerSample={ov_bps_str}, '
            f'SampleFormat={ov_sf_str}.'
        )
      else:
        ov_bps = ov_bps_summary.preview[0]
        ov_sf = ov_sf_summary.preview[0]
        ov_pt = _parse_pixel_type(ov_bps, ov_sf)
        if ov_pt is None or ov_pt.ee_type != ifd0_pixel_type.ee_type:
          errors.append(
              f'IFD {ifd.index}: Overview sample type (BitsPerSample={ov_bps}, '
              f'SampleFormat={ov_sf}) differs from IFD 0 '
              f'({ifd0_pixel_type.ee_type}). Earth Engine decodes all '
              'overviews with IFD 0\'s pixel type.'
          )
    if pred_code == 3 and not ifd0_pixel_type.is_float:
      errors.append(
          f'IFD {ifd.index}: Predictor=3 (FLOATING_POINT) is incompatible with '
          f'integer pixel type {ifd0_pixel_type.ee_type}; '
          'Earth Engine will fail at tile decode time.'
      )
    elif pred_code == 2 and ifd0_pixel_type.is_float:
      warnings.append(
          f'IFD {ifd.index}: Predictor=2 (HORIZONTAL_DIFFERENCING) on '
          f'{ifd0_pixel_type.ee_type} bands is non-standard (Predictor=3 is '
          'recommended for floating-point data).'
      )
    if pred_code != 1 and comp_code in (
        COMPRESSION_NONE,
        COMPRESSION_PACKBITS,
        COMPRESSION_JPEG,
    ):
      warnings.append(
          f'IFD {ifd.index}: Predictor={pred_code} ({pred_name}) with '
          f'{comp_name} compression is non-standard (and ignored for JPEG).'
      )
    if comp_code == COMPRESSION_JPEG:
      if ifd0_pixel_type.ee_type != 'uint8':
        errors.append(
            f'IFD {ifd.index}: JPEG compression (7) in Earth Engine requires '
            f'uint8 pixels, got {ifd0_pixel_type.ee_type}.'
        )
      if tile_band_count not in (1, 3):
        warnings.append(
            f'IFD {ifd.index}: JPEG compression (7) with {tile_band_count} '
            'band(s) per tile may fail during JPEG decoding (1 or 3 '
            'bands are standard).'
        )
      jt_field = ifd.fields.get(TAG_JPEG_TABLES)
      if (
          jt_field is not None
          and not jt_field.payload_omitted
          and jt_field.field_type == TIFF_UNDEFINED
      ):
        jt_bytes = jt_field.raw_bytes
        if jt_bytes and (
            len(jt_bytes) < 4
            or jt_bytes[:2] != b'\xff\xd8'
            or jt_bytes[-2:] != b'\xff\xd9'
        ):
          warnings.append(
              f'IFD {ifd.index}: JPEGTables (347) does not begin with SOI '
              '(0xFFD8) and end with EOI (0xFFD9).'
          )
    if (
        tile_width is not None
        and 0 < tile_width <= MAX_TILE_SIZE
        and 0 < tile_band_count <= MAX_SAMPLES_PER_PIXEL
    ):
      decompressed_tile_bytes = (
          tile_width * tile_width * tile_band_count * ifd0_pixel_type.nbytes
      )
      if decompressed_tile_bytes > MAX_INT32:
        errors.append(
            f'IFD {ifd.index}: Uncompressed tile size '
            f'({decompressed_tile_bytes:,} bytes) exceeds 2^31 - 1 bytes.'
        )

  # 9. TileOffsets and TileByteCounts validation.
  tile_offsets = _decode_field_required_longs(
      ifd.index,
      ifd.fields,
      TAG_TILE_OFFSETS,
      byte_order,
      errors,
      'TileOffsets',
  )
  tile_byte_counts = _decode_field_required_longs(
      ifd.index,
      ifd.fields,
      TAG_TILE_BYTE_COUNTS,
      byte_order,
      errors,
      'TileByteCounts',
  )

  expected_tile_count: int | None = None
  if (
      width is not None
      and length is not None
      and tile_width is not None
      and tile_length is not None
      and width > 0
      and length > 0
      and tile_width > 0
      and tile_length > 0
      and samples_per_pixel > 0
  ):
    tiles_per_row = (width - 1) // tile_width + 1
    tiles_per_col = (length - 1) // tile_length + 1
    expected_tile_count = (
        tiles_per_row
        * tiles_per_col
        * (1 if is_pixel_interleaved else samples_per_pixel)
    )

  tile_count: int | None = None
  sparse_tile_count = 0
  min_nonzero_tile_offset: int | None = None

  if tile_offsets is not None and tile_byte_counts is not None:
    tile_count = len(tile_offsets)
    if expected_tile_count is not None and (
        len(tile_offsets) != len(tile_byte_counts)
        or len(tile_offsets) != expected_tile_count
    ):
      errors.append(
          f'IFD {ifd.index}: Expected {expected_tile_count} tiles '
          f'({interleaving} interleaved, {samples_per_pixel} band(s), '
          f'{width}x{length}, tile {tile_width}x{tile_length}), but found '
          f'{len(tile_offsets)} TileOffsets and {len(tile_byte_counts)} '
          'TileByteCounts.'
      )
    elif len(tile_offsets) != len(tile_byte_counts):
      errors.append(
          f'IFD {ifd.index}: TileOffsets length ({len(tile_offsets)}) does not '
          f'match TileByteCounts length ({len(tile_byte_counts)}).'
      )

    bad_neg_count = False
    bad_huge_count = False
    bad_huge_offset = False
    bad_zero_offset = False
    bad_header_offset = False
    bad_oob_tile = False
    for t_off, t_cnt in zip(tile_offsets, tile_byte_counts):
      if t_cnt > MAX_INT64 or t_cnt < 0:
        bad_neg_count = True
        continue
      if t_cnt > MAX_INT32:
        bad_huge_count = True
      if t_cnt == 0:
        sparse_tile_count += 1
        continue
      if t_off > MAX_INT64:
        bad_huge_offset = True
      if t_off == 0:
        bad_zero_offset = True
      elif t_off < header_end:
        bad_header_offset = True
      if min_nonzero_tile_offset is None or t_off < min_nonzero_tile_offset:
        min_nonzero_tile_offset = t_off
      t_end = t_off + t_cnt
      if file_size_bytes is not None and t_end > file_size_bytes:
        bad_oob_tile = True

    if bad_neg_count:
      errors.append(
          f'IFD {ifd.index}: Contains a negative or >2^63-1 tile byte count.'
      )
    if bad_huge_count:
      errors.append(
          f'IFD {ifd.index}: Contains a tile larger than 2^31 - 1 bytes '
          '(tile byte counts must fit in a signed 32-bit integer).'
      )
    if bad_huge_offset:
      errors.append(
          f'IFD {ifd.index}: Contains a TileOffset exceeding signed 64-bit '
          'integer limit (2^63 - 1).'
      )
    if bad_zero_offset:
      errors.append(
          f'IFD {ifd.index}: Contains a non-empty tile with TileOffset=0.'
      )
    if bad_header_offset:
      errors.append(
          f'IFD {ifd.index}: Contains a non-empty tile whose TileOffset '
          f'overlaps the {header_end}-byte TIFF header.'
      )
    if bad_oob_tile:
      errors.append(
          f'IFD {ifd.index}: One or more tile byte ranges extend past file '
          f'size ({file_size_bytes:,} bytes).'
      )

  # Advisory checks for photometric interpretation, color maps, SubIFDs, alpha.
  if ifd.index == 0 and not is_mask:
    if TAG_COLOR_MAP in ifd.fields or photometric == PHOTOMETRIC_PALETTE:
      warnings.append(
          'IFD 0 uses a palette/ColorMap (PhotometricInterpretation=3); Earth '
          'Engine reads raw palette indices and does not apply the ColorMap.'
      )
    elif photometric == PHOTOMETRIC_WHITE_IS_ZERO:
      warnings.append(
          'IFD 0 uses PhotometricInterpretation=0 (WhiteIsZero); Earth Engine '
          'reads raw pixel values without inverting them.'
      )
    elif photometric == PHOTOMETRIC_CMYK:
      warnings.append(
          'IFD 0 uses PhotometricInterpretation=5 (CMYK); Earth Engine reads '
          'raw bands without CMYK-to-RGB conversion.'
      )
    elif photometric == PHOTOMETRIC_YCBCR and comp_code != COMPRESSION_JPEG:
      warnings.append(
          'IFD 0 uses PhotometricInterpretation=6 (YCbCr) with non-JPEG '
          f'compression ({comp_name}); Earth Engine reads raw sample values '
          'without YCbCr-to-RGB conversion.'
      )
    extra_field = ifd.fields.get(TAG_EXTRA_SAMPLES)
    if extra_field is not None:
      try:
        extra_summary = _summarize_int_field(extra_field, byte_order)
      except ValueError:
        extra_summary = None
      if extra_summary is not None and extra_summary.count > 0:
        has_alpha = any(v in (1, 2) for v in extra_summary.preview)
        if not has_alpha and not extra_summary.is_uniform:
          fmt_char = _INT_FIELD_FORMATS[extra_field.field_type]
          has_alpha = any(
              v in (1, 2)
              for (v,) in struct.iter_unpack(
                  f'{byte_order}{fmt_char}', extra_field.raw_bytes
              )
          )
        if has_alpha:
          extra_str = _format_int_preview(
              extra_summary.preview, extra_summary.count
          )
          warnings.append(
              f'IFD 0 specifies alpha channel(s) in ExtraSamples (338) '
              f'{extra_str}. Earth Engine reads extra alpha bands as '
              'regular image bands rather than automatic transparency masks; '
              'use GDAL_NODATA or an internal 1-bit TIFF mask for masking.'
          )
  if TAG_SUB_IFDS in ifd.fields:
    warnings.append(
        f'IFD {ifd.index}: Contains SubIFDs (330). Earth Engine ignores '
        'SubIFDs and only reads overviews chained via top-level IFD pointers.'
    )

  return (
      OverviewValidation(
          ifd_index=ifd.index,
          ifd_offset=ifd.offset,
          is_mask=is_mask,
          width=width,
          length=length,
          scale=scale,
          tile_width=tile_width,
          tile_length=tile_length,
          compression_code=comp_code,
          compression=comp_name,
          predictor_code=pred_code,
          predictor=pred_name,
          planar_configuration=planar_config,
          interleaving=interleaving,
          samples_per_pixel=samples_per_pixel,
          tile_band_count=tile_band_count,
          tile_count=tile_count,
          expected_tile_count=expected_tile_count,
          sparse_tile_count=sparse_tile_count,
          bits_per_sample=bps_summary.preview,
          bits_per_sample_count=bps_summary.count,
          sample_format=sf_summary.preview,
          sample_format_count=sf_summary.count,
          fill_order=fill_order,
          new_subfile_type=new_subfile_type,
          photometric_interpretation=photometric,
          valid=not errors,
          errors=tuple(dict.fromkeys(errors)),
          warnings=tuple(dict.fromkeys(warnings)),
      ),
      min_nonzero_tile_offset,
  )


def _check_uri_extension(uri: str, warnings: list[str]) -> None:
  """Warns if the URI extension is not .tif/.tiff (skipped by loadGeoTIFFs)."""
  path_part = uri
  if uri.startswith(('http://', 'https://')):
    path_part = urllib.parse.urlsplit(uri).path
  elif uri.startswith('gs://'):
    without_scheme = uri[len('gs://') :]
    if '/' in without_scheme:
      _, obj_path = without_scheme.split('/', 1)
      if '#' in obj_path:
        base_obj, gen_part = obj_path.split('#', 1)
        if _parse_bounded_nonneg_int(gen_part) is not None:
          obj_path = base_obj
      path_part = obj_path
    else:
      path_part = without_scheme
  _, ext = os.path.splitext(path_part)
  if ext.lower() not in TIFF_EXTENSIONS:
    warnings.append(
        f"File extension {ext or '(none)'!r} is not '.tif' or '.tiff'. "
        'ee.Image.loadGeoTIFF() accepts any filename, but '
        'ee.ImageCollection.loadGeoTIFFs() only loads .tif/.tiff files.'
    )


def _make_error_report(
    uri: str,
    exit_code: int,
    errors: Sequence[str],
    *,
    warnings: Sequence[str] = (),
    file_size_bytes: int | None = None,
    header_size_bytes: int | None = None,
    bucket_locations: tuple[str, ...] = (),
    endianness: str | None = None,
    is_bigtiff: bool | None = None,
    has_gdal_ghost_area: bool = False,
) -> CogValidationReport:
  """Constructs a failed CogValidationReport with partial parsed metadata."""
  return CogValidationReport(
      valid=False,
      exit_code=exit_code,
      uri=uri,
      file_size_bytes=file_size_bytes,
      header_size_bytes=header_size_bytes,
      bucket_locations=bucket_locations,
      endianness=endianness,
      is_bigtiff=is_bigtiff,
      has_gdal_ghost_area=has_gdal_ghost_area,
      crs_summary=None,
      raster_type=None,
      affine_transform=None,
      band_count=None,
      band_names=(),
      band_names_source=None,
      ee_pixel_type=None,
      no_data=None,
      user_metadata=types.MappingProxyType({}),
      data_overviews=(),
      mask_overviews=(),
      errors=tuple(dict.fromkeys(errors)),
      warnings=tuple(dict.fromkeys(warnings)),
  )


def inspect_cog(
    uri: str,
    *,
    project: str | None = None,
    metadata_keys: Sequence[str] = (),
    override_crs: bool = False,
    override_transform: bool = False,
) -> CogValidationReport:
  """Inspects a GeoTIFF/COG and validates it against Earth Engine constraints.

  Args:
    uri: Local path, `gs://` URI (optional `#generation`), or HTTP(S) URL.
    project: Optional Google Cloud project ID for `gs://` requests.
    metadata_keys: Optional GeoTIFF/GDALMetadata keys to validate as Earth
      Engine image properties.
    override_crs: Skip requiring CRS GeoKeys in IFD 0 (for manifest overrides).
    override_transform: Skip requiring geotransform tags in IFD 0 (for manifest
      overrides).

  Returns:
    A `CogValidationReport` detailing exit code, parsed metadata, overviews,
    errors, and warnings.
  """
  stripped = uri.strip()
  if not stripped:
    return _make_error_report(
        uri,
        1,
        [
            f'Invalid URI {uri!r}: expected a local path, gs:// URI, or '
            'HTTP(S) URL.'
        ],
    )

  errors: list[str] = []
  warnings: list[str] = []

  try:
    reader_cm = _BoundedHeaderReader(stripped, project=project)
  except (ValueError, FileNotFoundError, RuntimeError) as err:
    return _make_error_report(stripped, 1, [str(err)])

  with reader_cm as reader:
    bucket_locations = reader.bucket_locations
    if bucket_locations and not _is_valid_gcs_locations(bucket_locations):
      errors.append(
          f'GCS bucket location {list(bucket_locations)} is not supported by '
          'Earth Engine. Bucket must be in US, US-CENTRAL1, or a US '
          'dual-region including US-CENTRAL1 (such as NAM4).'
      )

    _check_uri_extension(stripped, warnings)

    # Step 1: Byte order, TIFF/BigTIFF version, first IFD offset, ghost area.
    endianness: str | None = None
    is_bigtiff: bool | None = None
    has_gdal_ghost_area = False
    try:
      magic2 = reader.read_at(0, 2)
      if magic2 == b'II':
        byte_order = '<'
        endianness = 'little'
      elif magic2 == b'MM':
        byte_order = '>'
        endianness = 'big'
      else:
        errors.append(
            f'Invalid TIFF byte-order indicator {magic2!r}: expected b"II" '
            '(little-endian) or b"MM" (big-endian).'
        )
        return _make_error_report(
            stripped,
            2,
            errors,
            warnings=warnings,
            file_size_bytes=reader.file_size_bytes,
            header_size_bytes=reader.max_stream_position,
            bucket_locations=bucket_locations,
        )

      version = struct.unpack(f'{byte_order}H', reader.read_at(2, 2))[0]
      if version == 42:
        is_bigtiff = False
        header_end = 8
        first_ifd_offset = struct.unpack(
            f'{byte_order}I', reader.read_at(4, 4)
        )[0]
      elif version == 43:
        is_bigtiff = True
        offset_size, reserved = struct.unpack(
            f'{byte_order}HH', reader.read_at(4, 4)
        )
        if offset_size != 8 or reserved != 0:
          errors.append(
              f'Invalid BigTIFF header: offset_size={offset_size} (expected 8),'
              f' reserved={reserved} (expected 0).'
          )
          return _make_error_report(
              stripped,
              2,
              errors,
              warnings=warnings,
              file_size_bytes=reader.file_size_bytes,
              header_size_bytes=reader.max_stream_position,
              bucket_locations=bucket_locations,
              endianness=endianness,
              is_bigtiff=True,
          )
        header_end = 16
        first_ifd_offset = struct.unpack(
            f'{byte_order}Q', reader.read_at(8, 8)
        )[0]
      else:
        errors.append(
            f'Invalid TIFF version {version}: expected 42 (Classic TIFF) or '
            '43 (BigTIFF).'
        )
        return _make_error_report(
            stripped,
            2,
            errors,
            warnings=warnings,
            file_size_bytes=reader.file_size_bytes,
            header_size_bytes=reader.max_stream_position,
            bucket_locations=bucket_locations,
            endianness=endianness,
        )

      # Validate first IFD offset and optional GDAL header ghost area.
      if first_ifd_offset == 0:
        errors.append(
            'TIFF header has first IFD offset 0 (file contains no IFDs).'
        )
        return _make_error_report(
            stripped,
            2,
            errors,
            warnings=warnings,
            file_size_bytes=reader.file_size_bytes,
            header_size_bytes=reader.max_stream_position,
            bucket_locations=bucket_locations,
            endianness=endianness,
            is_bigtiff=is_bigtiff,
        )

      if first_ifd_offset < header_end:
        errors.append(
            f'First IFD offset ({first_ifd_offset}) points inside the '
            f'{header_end}-byte TIFF header.'
        )
        return _make_error_report(
            stripped,
            2,
            errors,
            warnings=warnings,
            file_size_bytes=reader.file_size_bytes,
            header_size_bytes=reader.max_stream_position,
            bucket_locations=bucket_locations,
            endianness=endianness,
            is_bigtiff=is_bigtiff,
        )

      if first_ifd_offset != header_end:
        ghost_bytes = reader.read_at(header_end, GDAL_GHOST_AREA_HEADER_LEN)
        ghost_match = _GDAL_GHOST_AREA_RE.fullmatch(ghost_bytes)
        if ghost_match is None:
          errors.append(
              'The GeoTIFF is invalid or is not cloud optimized: the first '
              f'IFD (offset {first_ifd_offset:,}) does not immediately follow '
              f'the TIFF header (offset {header_end}) and no valid GDAL '
              'header ghost area ("GDAL_STRUCTURAL_METADATA_SIZE=XXXXXX '
              'bytes\\n") is present.'
          )
          return _make_error_report(
              stripped,
              2,
              errors,
              warnings=warnings,
              file_size_bytes=reader.file_size_bytes,
              header_size_bytes=reader.max_stream_position,
              bucket_locations=bucket_locations,
              endianness=endianness,
              is_bigtiff=is_bigtiff,
          )
        has_gdal_ghost_area = True
        if first_ifd_offset < header_end + GDAL_GHOST_AREA_HEADER_LEN:
          errors.append(
              f'First IFD offset ({first_ifd_offset}) overlaps the 43-byte '
              'GDAL header ghost area prefix.'
          )
          return _make_error_report(
              stripped,
              2,
              errors,
              warnings=warnings,
              file_size_bytes=reader.file_size_bytes,
              header_size_bytes=reader.max_stream_position,
              bucket_locations=bucket_locations,
              endianness=endianness,
              is_bigtiff=is_bigtiff,
              has_gdal_ghost_area=True,
          )

      # Step 2: Walk the IFD chain enforcing Earth Engine structural limits.
      parsed_ifds: list[ParsedIfd] = []
      ifd_offset = first_ifd_offset
      min_allowed_offset = header_end
      seen_offsets: set[int] = set()

      while ifd_offset != 0:
        if len(parsed_ifds) >= MAX_IFD_COUNT:
          errors.append(
              f'GeoTIFF exceeds Earth Engine maximum of {MAX_IFD_COUNT} IFDs.'
          )
          break
        if ifd_offset in seen_offsets:
          errors.append(
              f'Circular IFD pointer detected at offset {ifd_offset:,}.'
          )
          break
        seen_offsets.add(ifd_offset)
        if ifd_offset > MAX_INT64:
          errors.append(
              f'IFD {len(parsed_ifds)} offset ({ifd_offset}) exceeds signed '
              '64-bit integer limit.'
          )
          break
        if ifd_offset < min_allowed_offset:
          errors.append(
              f'IFD {len(parsed_ifds)} offset ({ifd_offset:,}) is earlier than '
              f'the end of the previous IFD ({min_allowed_offset:,}). Earth '
              'Engine requires monotonically increasing IFD offsets.'
          )
        parsed_ifd = _parse_ifd(
            reader, len(parsed_ifds), ifd_offset, byte_order, is_bigtiff
        )
        parsed_ifds.append(parsed_ifd)
        min_allowed_offset = max(min_allowed_offset, parsed_ifd.end_offset)
        ifd_offset = parsed_ifd.next_ifd_offset

    except _HeaderLimitExceededError as err:
      errors.append(str(err))
      return _make_error_report(
          stripped,
          2,
          errors,
          warnings=warnings,
          file_size_bytes=reader.file_size_bytes,
          header_size_bytes=reader.max_stream_position,
          bucket_locations=bucket_locations,
          endianness=endianness,
          is_bigtiff=is_bigtiff,
          has_gdal_ghost_area=has_gdal_ghost_area,
      )
    except _UnexpectedEofError as err:
      errors.append(
          f'The metadata of the TIFF could not be read: {err}'
      )
      return _make_error_report(
          stripped,
          2,
          errors,
          warnings=warnings,
          file_size_bytes=reader.file_size_bytes,
          header_size_bytes=reader.max_stream_position,
          bucket_locations=bucket_locations,
          endianness=endianness,
          is_bigtiff=is_bigtiff,
          has_gdal_ghost_area=has_gdal_ghost_area,
      )
    except (FileNotFoundError, RuntimeError) as err:
      return _make_error_report(
          stripped,
          1,
          [str(err)],
          bucket_locations=bucket_locations,
      )

    if not parsed_ifds:
      errors.append('No IFDs were parsed from the GeoTIFF.')
      return _make_error_report(
          stripped,
          2,
          errors,
          warnings=warnings,
          file_size_bytes=reader.file_size_bytes,
          header_size_bytes=reader.max_stream_position,
          bucket_locations=bucket_locations,
          endianness=endianness,
          is_bigtiff=is_bigtiff,
          has_gdal_ghost_area=has_gdal_ghost_area,
      )

    header_size_bytes = reader.max_stream_position
    file_size_bytes = reader.file_size_bytes

    if header_size_bytes > HEADER_READ_CHUNK_BYTES:
      num_reads = math.ceil(header_size_bytes / HEADER_READ_CHUNK_BYTES)
      warnings.append(
          f'GeoTIFF header spans {header_size_bytes:,} bytes '
          f'(> {HEADER_READ_CHUNK_BYTES:,} byte read chunk); Earth Engine '
          f'will need {num_reads} sequential Cloud Storage header reads.'
      )

    # Step 3: Validate IFD 0 metadata (bands, GDALMetadata, NoData, CRS).
    ifd0 = parsed_ifds[0]
    gdal_root = _parse_gdal_metadata_xml(ifd0, errors)
    _check_gdal_scale_offset_warnings(gdal_root, warnings)
    pixel_type, band_count, band_names, band_names_source = (
        _parse_bands_and_pixel_type(
            ifd0, byte_order, gdal_root, errors, warnings
        )
    )
    no_data = _parse_nodata(ifd0, pixel_type, warnings)
    user_metadata = _validate_user_metadata_keys(
        ifd0, byte_order, gdal_root, metadata_keys, errors
    )

    # Step 4: Validate every IFD as a data or mask overview.
    data_overviews: list[OverviewValidation] = []
    mask_overviews: list[OverviewValidation] = []
    first_width: int | None = None
    first_length: int | None = None
    earliest_tile_offset: int | None = None
    total_tiles_all_ifds = 0

    for parsed_ifd in parsed_ifds:
      ov, min_tile_off = _validate_overview_ifd(
          parsed_ifd,
          byte_order,
          header_end,
          first_width,
          first_length,
          pixel_type,
          band_count,
          file_size_bytes,
      )
      if parsed_ifd.index == 0:
        first_width = ov.width
        first_length = ov.length
      if min_tile_off is not None and (
          earliest_tile_offset is None or min_tile_off < earliest_tile_offset
      ):
        earliest_tile_offset = min_tile_off
      if ov.tile_count is not None:
        total_tiles_all_ifds += ov.tile_count
      if ov.is_mask:
        mask_overviews.append(ov)
      else:
        data_overviews.append(ov)
      errors.extend(ov.errors)
      warnings.extend(ov.warnings)

    crs_summary, raster_type, affine = _validate_crs_and_transform(
        ifd0,
        byte_order,
        first_width,
        first_length,
        override_crs=override_crs,
        override_transform=override_transform,
        errors=errors,
        warnings=warnings,
    )

    # Step 5: Cross-overview consistency & pyramid checks.
    if not data_overviews:
      errors.append('GeoTIFF contains no data (non-mask) overviews.')
    else:
      data_scales = [o.scale for o in data_overviews if o.scale is not None]
      if 1 not in data_scales:
        errors.append(
            'GeoTIFF must contain a full-resolution (scale=1) data overview.'
        )
      if len(data_scales) != len(set(data_scales)):
        errors.append(
            f'Duplicate data overview scales found: {sorted(data_scales)}. '
            'Each pyramid level must appear at most once.'
        )

      # Earth Engine chooses pixel vs band interleaving from IFD 0 for all
      # pyramid levels.
      if band_count is not None and band_count > 1:
        interleavings = {o.interleaving for o in data_overviews}
        if len(interleavings) > 1:
          errors.append(
              'Multi-band data overviews mix pixel and band interleaving '
              '(PlanarConfiguration 1 vs 2). Earth Engine chooses pixel vs '
              'band interleaving from IFD 0 for all pyramid levels.'
          )

      # Advisory: missing overviews on large images.
      ov0 = data_overviews[0]
      if (
          len(data_overviews) == 1
          and ov0.width is not None
          and ov0.length is not None
          and ov0.tile_width is not None
          and max(ov0.width, ov0.length) > max(ov0.tile_width, 1024)
      ):
        warnings.append(
            f'Image ({ov0.width}x{ov0.length}) has no reduced-resolution '
            'overviews; zoomed-out reads in Earth Engine will fetch '
            'full-resolution tiles.'
        )

    if mask_overviews:
      mask_scales = [o.scale for o in mask_overviews if o.scale is not None]
      if len(mask_scales) != len(set(mask_scales)):
        errors.append(
            f'Duplicate mask overview scales found: {sorted(mask_scales)}.'
        )
      sorted_data = sorted(
          data_overviews,
          key=lambda o: o.scale if o.scale is not None else MAX_INT32,
      )
      sorted_masks = sorted(
          mask_overviews,
          key=lambda o: o.scale if o.scale is not None else MAX_INT32,
      )
      if len(sorted_data) != len(sorted_masks) or any(
          d.width != m.width or d.length != m.length
          for d, m in zip(sorted_data, sorted_masks)
      ):
        errors.append(
            'The mask overviews do not correspond 1-to-1 (by dimensions) to '
            'the data overviews.'
        )

    if total_tiles_all_ifds > MAX_INT32:
      errors.append(
          f'Total tile count across all IFDs ({total_tiles_all_ifds:,}) '
          f'exceeds signed 32-bit integer limit ({MAX_INT32:,}).'
      )

    # COG layout advisory: IFDs/metadata after tile pixel data.
    if (
        earliest_tile_offset is not None
        and header_size_bytes > earliest_tile_offset
    ):
      warnings.append(
          f'IFDs or tag payloads extend to byte {header_size_bytes:,}, after '
          f'the first tile data at byte {earliest_tile_offset:,}. Although the '
          f'header fits within {MAX_HEADER_SIZE_BYTES:,} bytes, metadata is '
          'not packed before pixel data as in a standard COG.'
      )

    unique_errors = tuple(dict.fromkeys(errors))
    unique_warnings = tuple(dict.fromkeys(warnings))
    is_valid = not unique_errors
    return CogValidationReport(
        valid=is_valid,
        exit_code=0 if is_valid else 2,
        uri=stripped,
        file_size_bytes=file_size_bytes,
        header_size_bytes=header_size_bytes,
        bucket_locations=bucket_locations,
        endianness=endianness,
        is_bigtiff=is_bigtiff,
        has_gdal_ghost_area=has_gdal_ghost_area,
        crs_summary=crs_summary,
        raster_type=raster_type,
        affine_transform=affine,
        band_count=band_count,
        band_names=band_names,
        band_names_source=band_names_source,
        ee_pixel_type=pixel_type.ee_type if pixel_type is not None else None,
        no_data=no_data,
        user_metadata=user_metadata,
        data_overviews=tuple(data_overviews),
        mask_overviews=tuple(mask_overviews),
        errors=unique_errors,
        warnings=unique_warnings,
    )


def _format_text_report(report: CogValidationReport) -> str:
  """Formats a CogValidationReport as human-readable terminal text."""
  status = 'VALID' if report.valid else 'INVALID'
  lines = [
      f'Status: {status}',
      f'URI: {report.uri}',
  ]
  if report.file_size_bytes is not None:
    lines.append(f'File size: {report.file_size_bytes:,} bytes')
  if report.header_size_bytes is not None:
    lines.append(
        f'Header size: {report.header_size_bytes:,} / '
        f'{MAX_HEADER_SIZE_BYTES:,} bytes'
    )
  if report.bucket_locations:
    lines.append(f"GCS bucket locations: {', '.join(report.bucket_locations)}")
  if report.endianness is not None or report.is_bigtiff is not None:
    if report.is_bigtiff is None:
      tiff_kind = 'Unknown TIFF'
    elif report.is_bigtiff:
      tiff_kind = 'BigTIFF'
    else:
      tiff_kind = 'Classic TIFF'
    ghost_note = ' (GDAL ghost area)' if report.has_gdal_ghost_area else ''
    lines.append(f'Format: {tiff_kind}, {report.endianness}-endian{ghost_note}')
  if report.crs_summary is not None:
    rt = f' ({report.raster_type})' if report.raster_type else ''
    lines.append(f'CRS: {report.crs_summary}{rt}')
  if report.affine_transform is not None:
    lines.append(f'Affine transform: {list(report.affine_transform)}')
  if report.band_count is not None:
    if len(report.band_names) > 32:
      names_str = (
          ', '.join(report.band_names[:16])
          + f', ... ({len(report.band_names) - 16} more)'
      )
    else:
      names_str = ', '.join(report.band_names) if report.band_names else ''
    src_note = (
        f' [{report.band_names_source}]' if report.band_names_source else ''
    )
    lines.append(
        f'Bands ({report.band_count}): {names_str}{src_note} | '
        f'pixel_type={report.ee_pixel_type} | nodata={report.no_data!r}'
    )
  if report.user_metadata:
    lines.append(f'User metadata: {dict(report.user_metadata)}')

  all_overviews = sorted(
      (*report.data_overviews, *report.mask_overviews),
      key=lambda o: o.ifd_index,
  )
  for ov in all_overviews:
    ov_status = 'PASS' if ov.valid else 'FAIL'
    kind = 'MASK' if ov.is_mask else 'DATA'
    lines.append('')
    lines.append(
        f'[{ov_status}] IFD {ov.ifd_index} ({kind}) | '
        f'size={ov.width}x{ov.length} scale={ov.scale} '
        f'tile={ov.tile_width}x{ov.tile_length} tiles={ov.tile_count} '
        f'(sparse={ov.sparse_tile_count}) '
        f'compression={ov.compression} predictor={ov.predictor} '
        f'interleave={ov.interleaving}'
    )
    for err in ov.errors:
      lines.append(f'  ERROR: {err}')
    for warn in ov.warnings:
      lines.append(f'  WARNING: {warn}')

  ov_errors: set[str] = set()
  ov_warnings: set[str] = set()
  for ov in all_overviews:
    ov_errors.update(ov.errors)
    ov_warnings.update(ov.warnings)
  top_errors = [err for err in report.errors if err not in ov_errors]
  top_warnings = [warn for warn in report.warnings if warn not in ov_warnings]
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
      'Examples:\n'
      '  uv run validate_cog_for_ee.py gs://BUCKET/image.tif\n'
      '  uv run validate_cog_for_ee.py --json gs://BUCKET/image.tif\n'
      '  python3 validate_cog_for_ee.py --strict /path/to/image.tif\n\n'
      'Exit codes:\n'
      '  0  GeoTIFF passed Earth Engine COG validation.\n'
      '  1  Access, authentication, URI, or network/runtime error.\n'
      '  2  GeoTIFF failed Earth Engine COG validation (or --strict warnings).'
  )
  parser = argparse.ArgumentParser(
      description=(
          'Validate a Cloud Optimized GeoTIFF (COG) against Google Earth '
          'Engine requirements.'
      ),
      epilog=epilog,
      formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
      'uri',
      help=(
          'Local path, gs:// URI (optional #generation), or HTTP(S) URL to a '
          'Cloud Optimized GeoTIFF.'
      ),
  )
  parser.add_argument(
      '--project',
      help='Optional Google Cloud project ID for gs:// requests.',
  )
  parser.add_argument(
      '--metadata-key',
      action='append',
      default=[],
      dest='metadata_keys',
      help=(
          'Optional GeoTIFF tag or GDALMetadata key to validate as an Earth '
          'Engine image property (repeatable, max 50).'
      ),
  )
  parser.add_argument(
      '--override-crs',
      action='store_true',
      help=(
          'Skip requiring CRS GeoKeys in IFD 0 (for COG registration '
          'manifests specifying tilesets[].crs).'
      ),
  )
  parser.add_argument(
      '--override-transform',
      action='store_true',
      help=(
          'Skip requiring geotransform tags in IFD 0 (for COG registration '
          'manifests specifying tilesets[].sources[].affineTransform).'
      ),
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
  """Runs the COG validator CLI and returns the exit code."""
  parser = _build_parser()
  args = parser.parse_args(argv)
  report = inspect_cog(
      args.uri,
      project=args.project,
      metadata_keys=args.metadata_keys,
      override_crs=args.override_crs,
      override_transform=args.override_transform,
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
