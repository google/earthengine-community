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
"""Unit tests for validate_cog_for_ee."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import math
import os
import pathlib
import struct
import sys
import tempfile
import threading
import tracemalloc
import types
from typing import Any
import unittest
from unittest import mock

# Allow sibling module imports across direct python3 runs and hermetic test
# runners without modifying callers' working directories.
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
if _PACKAGE_DIR not in sys.path:
  sys.path.insert(0, _PACKAGE_DIR)

# pylint: disable=g-import-not-at-top
import validate_cog_for_ee as vc

# pylint: enable=g-import-not-at-top


def _pack_tag_payload(
    field_type: int, values: tuple[int | float | str, ...] | bytes, bo: str
) -> tuple[int, bytes]:
  """Encodes TIFF tag values into `(count, raw_bytes)`."""
  if field_type == vc.TIFF_ASCII:
    if isinstance(values, bytes):
      raw = values
    else:
      raw = b''.join(str(v).encode('utf-8') + b'\x00' for v in values)
    return len(raw), raw
  if field_type == vc.TIFF_UNDEFINED:
    assert isinstance(values, bytes)
    return len(values), values
  assert not isinstance(values, bytes)
  if field_type == vc.TIFF_RATIONAL:
    raw = b''.join(struct.pack(f'{bo}II', int(n), int(d)) for n, d in values)
    return len(values), raw
  if field_type == vc.TIFF_SRATIONAL:
    raw = b''.join(struct.pack(f'{bo}ii', int(n), int(d)) for n, d in values)
    return len(values), raw
  fmt_map = {
      vc.TIFF_BYTE: 'B',
      vc.TIFF_SBYTE: 'b',
      vc.TIFF_SHORT: 'H',
      vc.TIFF_SSHORT: 'h',
      vc.TIFF_LONG: 'I',
      vc.TIFF_SLONG: 'i',
      vc.TIFF_FLOAT: 'f',
      vc.TIFF_DOUBLE: 'd',
      vc.TIFF_LONG8: 'Q',
      vc.TIFF_SLONG8: 'q',
  }
  fmt = fmt_map[field_type]
  return len(values), struct.pack(f'{bo}{len(values)}{fmt}', *values)


def _default_geokeys(
    *,
    model_type: int = vc.MODEL_TYPE_PROJECTED,
    crs_code: int = 32610,
    raster_type: int = vc.RASTER_PIXEL_IS_AREA,
    extra_keys: list[tuple[int, int, int, int]] | None = None,
) -> tuple[int, ...]:
  """Builds a GeoKeyDirectoryTag (34735) SHORT array."""
  entries: list[tuple[int, int, int, int]] = [
      (vc.GEOKEY_GT_MODEL_TYPE, 0, 1, model_type),
      (vc.GEOKEY_GT_RASTER_TYPE, 0, 1, raster_type),
  ]
  if model_type == vc.MODEL_TYPE_PROJECTED:
    entries.append((vc.GEOKEY_PROJECTED_CS_TYPE, 0, 1, crs_code))
  elif model_type == vc.MODEL_TYPE_GEOGRAPHIC:
    entries.append((vc.GEOKEY_GEOGRAPHIC_TYPE, 0, 1, crs_code))
  if extra_keys:
    entries.extend(extra_keys)
  header = [1, 1, 0, len(entries)]
  flat: list[int] = list(header)
  for entry in entries:
    flat.extend(entry)
  return tuple(flat)


def _make_ifd_tags(
    *,
    width: int = 256,
    height: int = 256,
    tile_width: int = 256,
    tile_height: int = 256,
    bits_per_sample: tuple[int, ...] = (8,),
    sample_format: tuple[int, ...] | None = (1,),
    samples_per_pixel: int = 1,
    compression: int = vc.COMPRESSION_DEFLATE,
    predictor: int = 1,
    planar_configuration: int = 1,
    fill_order: int | None = None,
    photometric: int = vc.PHOTOMETRIC_BLACK_IS_ZERO,
    new_subfile_type: int | None = None,
    tile_count: int | None = None,
    tile_byte_count: int = 16,
    sparse: bool = False,
    include_geo: bool = True,
    geokeys: tuple[int, ...] | None = None,
    pixel_scale: tuple[float, ...] | None = (10.0, 10.0, 0.0),
    tiepoints: tuple[float, ...] | None = (
        0.0,
        0.0,
        0.0,
        500000.0,
        4500000.0,
        0.0,
    ),
    model_transform: tuple[float, ...] | None = None,
    gdal_metadata: str | None = None,
    gdal_nodata: str | None = None,
    extra_tags: list[tuple[int, int, Any]] | None = None,
    tile_offsets_type: int = vc.TIFF_LONG,
    tile_byte_counts_type: int = vc.TIFF_LONG,
    omit_tags: set[int] | None = None,
) -> list[tuple[int, int, Any]]:
  """Constructs a sorted list of (tag, field_type, values) for one IFD."""
  omit = omit_tags or set()
  if tile_count is None:
    tiles_x = (width - 1) // tile_width + 1
    tiles_y = (height - 1) // tile_height + 1
    planes = 1 if planar_configuration != 2 else samples_per_pixel
    tile_count = tiles_x * tiles_y * planes
  tags: list[tuple[int, int, Any]] = []
  if new_subfile_type is not None:
    tags.append((vc.TAG_NEW_SUBFILE_TYPE, vc.TIFF_LONG, (new_subfile_type,)))
  tags.append((vc.TAG_IMAGE_WIDTH, vc.TIFF_LONG, (width,)))
  tags.append((vc.TAG_IMAGE_LENGTH, vc.TIFF_LONG, (height,)))
  tags.append((vc.TAG_BITS_PER_SAMPLE, vc.TIFF_SHORT, bits_per_sample))
  tags.append((vc.TAG_COMPRESSION, vc.TIFF_SHORT, (compression,)))
  tags.append(
      (vc.TAG_PHOTOMETRIC_INTERPRETATION, vc.TIFF_SHORT, (photometric,))
  )
  if fill_order is not None:
    tags.append((vc.TAG_FILL_ORDER, vc.TIFF_SHORT, (fill_order,)))
  tags.append((vc.TAG_SAMPLES_PER_PIXEL, vc.TIFF_SHORT, (samples_per_pixel,)))
  tags.append(
      (vc.TAG_PLANAR_CONFIGURATION, vc.TIFF_SHORT, (planar_configuration,))
  )
  if predictor != 1:
    tags.append((vc.TAG_PREDICTOR, vc.TIFF_SHORT, (predictor,)))
  tags.append((vc.TAG_TILE_WIDTH, vc.TIFF_SHORT, (tile_width,)))
  tags.append((vc.TAG_TILE_LENGTH, vc.TIFF_SHORT, (tile_height,)))
  # TileOffsets / TileByteCounts placeholders get patched to point to tile data.
  tags.append((
      vc.TAG_TILE_OFFSETS,
      tile_offsets_type,
      tuple(0 for _ in range(tile_count)),
  ))
  tags.append((
      vc.TAG_TILE_BYTE_COUNTS,
      tile_byte_counts_type,
      tuple(0 if sparse else tile_byte_count for _ in range(tile_count)),
  ))
  if sample_format is not None:
    tags.append((vc.TAG_SAMPLE_FORMAT, vc.TIFF_SHORT, sample_format))
  if include_geo:
    if model_transform is not None:
      tags.append(
          (vc.TAG_MODEL_TRANSFORMATION, vc.TIFF_DOUBLE, model_transform)
      )
    else:
      if pixel_scale is not None:
        tags.append((vc.TAG_MODEL_PIXEL_SCALE, vc.TIFF_DOUBLE, pixel_scale))
      if tiepoints is not None:
        tags.append((vc.TAG_MODEL_TIEPOINT, vc.TIFF_DOUBLE, tiepoints))
    gk = geokeys if geokeys is not None else _default_geokeys()
    if gk:
      tags.append((vc.TAG_GEO_KEY_DIRECTORY, vc.TIFF_SHORT, gk))
  if gdal_metadata is not None:
    tags.append((vc.TAG_GDAL_METADATA, vc.TIFF_ASCII, (gdal_metadata,)))
  if gdal_nodata is not None:
    tags.append((vc.TAG_GDAL_NODATA, vc.TIFF_ASCII, (gdal_nodata,)))
  tags = [t for t in tags if t[0] not in omit]
  if extra_tags:
    tags.extend(extra_tags)
  tags.sort(key=lambda item: item[0])
  return tags


def _build_tiff_bytes(
    ifd_tag_lists: list[list[tuple[int, int, Any]]],
    *,
    big_endian: bool = False,
    bigtiff: bool = False,
    ghost_area: bytes | None = None,
    keep_tag_order: bool = False,
    place_data_before_ifds: bool = False,
    extra_trailing_bytes: int = 0,
    patch_tile_offsets: bool = True,
) -> bytes:
  """Assembles a synthetic Classic TIFF or BigTIFF byte buffer."""
  bo = '>' if big_endian else '<'
  magic = b'MM' if big_endian else b'II'
  entry_size = 20 if bigtiff else 12
  inline_limit = 8 if bigtiff else 4
  count_size = 8 if bigtiff else 2
  ptr_size = 8 if bigtiff else 4
  header_end = 16 if bigtiff else 8

  # Prepare encoded payloads per IFD.
  encoded_ifds: list[list[tuple[int, int, int, bytes]]] = []
  for raw_tags in ifd_tag_lists:
    tags = list(raw_tags)
    if not keep_tag_order:
      tags.sort(key=lambda t: t[0])
    encoded: list[tuple[int, int, int, bytes]] = []
    for tag, ftype, vals in tags:
      cnt, payload = _pack_tag_payload(ftype, vals, bo)
      encoded.append((tag, ftype, cnt, payload))
    encoded_ifds.append(encoded)

  # Compute layout: header [+ ghost] [+ optional leading data] + IFDs + tag
  # payloads + tile data.
  buf = bytearray()
  buf.extend(magic)
  if bigtiff:
    buf.extend(struct.pack(f'{bo}HHH', 43, 8, 0))
    first_ifd_ptr_pos = len(buf)
    buf.extend(b'\x00' * 8)
  else:
    buf.extend(struct.pack(f'{bo}H', 42))
    first_ifd_ptr_pos = len(buf)
    buf.extend(b'\x00' * 4)

  if ghost_area is not None:
    buf.extend(ghost_area)

  # Pre-calculate total tile bytes needed so we can allocate contiguous tiles.
  tile_byte_counts_per_ifd: list[tuple[int, ...]] = []
  for encoded in encoded_ifds:
    counts: tuple[int, ...] = ()
    for tag, ftype, cnt, payload in encoded:
      if tag == vc.TAG_TILE_BYTE_COUNTS:
        fmt = {
            vc.TIFF_SHORT: 'H',
            vc.TIFF_LONG: 'I',
            vc.TIFF_LONG8: 'Q',
        }.get(ftype, 'I')
        counts = struct.unpack(f'{bo}{cnt}{fmt}', payload)
        break
    tile_byte_counts_per_ifd.append(counts)

  total_tile_bytes = sum(sum(c) for c in tile_byte_counts_per_ifd)

  tile_data_start = 0
  if place_data_before_ifds:
    tile_data_start = len(buf)
    buf.extend(b'\xaa' * max(total_tile_bytes, 64))

  first_ifd_offset = len(buf) if encoded_ifds else 0
  struct.pack_into(
      f'{bo}{"Q" if bigtiff else "I"}', buf, first_ifd_ptr_pos, first_ifd_offset
  )

  # First pass: compute exact offsets of all IFDs and out-of-line tag payloads.
  ifd_offsets: list[int] = []
  payload_offsets: list[list[int]] = []
  cursor = len(buf)
  for encoded in encoded_ifds:
    ifd_offsets.append(cursor)
    cursor += count_size + len(encoded) * entry_size + ptr_size
    ifd_pay_offs: list[int] = []
    for _, _, _, payload in encoded:
      if len(payload) > inline_limit:
        ifd_pay_offs.append(cursor)
        cursor += len(payload)
      else:
        ifd_pay_offs.append(-1)
    payload_offsets.append(ifd_pay_offs)

  if not place_data_before_ifds:
    tile_data_start = cursor

  # Patch TileOffsets payloads to point at real tile data unless disabled.
  tile_cursor = tile_data_start
  if patch_tile_offsets:
    for ifd_idx, encoded in enumerate(encoded_ifds):
      counts = tile_byte_counts_per_ifd[ifd_idx]
      for idx, (tag, ftype, cnt, _) in enumerate(encoded):
        if tag == vc.TAG_TILE_OFFSETS and len(counts) == cnt:
          offs = []
          for byte_cnt in counts:
            if byte_cnt == 0:
              offs.append(0)
            else:
              offs.append(tile_cursor)
              tile_cursor += byte_cnt
          fmt = {
              vc.TIFF_SHORT: 'H',
              vc.TIFF_LONG: 'I',
              vc.TIFF_LONG8: 'Q',
          }.get(ftype, 'I')
          packed = struct.pack(f'{bo}{cnt}{fmt}', *offs)
          encoded[idx] = (tag, ftype, cnt, packed)

  # Second pass: serialize IFDs and out-of-line payloads.
  for ifd_idx, encoded in enumerate(encoded_ifds):
    assert len(buf) == ifd_offsets[ifd_idx]
    buf.extend(
        struct.pack(f'{bo}{"Q" if bigtiff else "H"}', len(encoded))
    )
    for entry_idx, (tag, ftype, cnt, payload) in enumerate(encoded):
      if bigtiff:
        buf.extend(struct.pack(f'{bo}HHQ', tag, ftype, cnt))
      else:
        buf.extend(struct.pack(f'{bo}HHI', tag, ftype, cnt))
      if len(payload) <= inline_limit:
        buf.extend(payload + b'\x00' * (inline_limit - len(payload)))
      else:
        off = payload_offsets[ifd_idx][entry_idx]
        buf.extend(struct.pack(f'{bo}{"Q" if bigtiff else "I"}', off))
    next_off = (
        ifd_offsets[ifd_idx + 1] if ifd_idx + 1 < len(ifd_offsets) else 0
    )
    buf.extend(struct.pack(f'{bo}{"Q" if bigtiff else "I"}', next_off))
    for entry_idx, (_, _, _, payload) in enumerate(encoded):
      if len(payload) > inline_limit:
        assert len(buf) == payload_offsets[ifd_idx][entry_idx]
        buf.extend(payload)

  if not place_data_before_ifds:
    buf.extend(b'\xaa' * total_tile_bytes)
  if extra_trailing_bytes > 0:
    buf.extend(b'\x00' * extra_trailing_bytes)

  # Ensure header_end sanity.
  assert len(buf) >= header_end
  return bytes(buf)


def _write_temp_tif(
    root: pathlib.Path, data: bytes, name: str = 'sample.tif'
) -> pathlib.Path:
  path = root / name
  path.write_bytes(data)
  return path


class _RangeRequestHandler(http.server.BaseHTTPRequestHandler):
  """Minimal HTTP server supporting Range requests for offline tests."""

  blobs: dict[str, bytes] = {}
  support_range: bool = True

  def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
    del format, args

  def do_GET(self) -> None:  # pylint: disable=invalid-name
    data = self.blobs.get(self.path)
    if data is None:
      self.send_response(404)
      self.end_headers()
      return
    range_header = self.headers.get('Range')
    if (
        self.support_range
        and range_header
        and range_header.startswith('bytes=')
    ):
      start_s, end_s = range_header[len('bytes=') :].split('-', 1)
      start = int(start_s)
      end = min(int(end_s), len(data) - 1) if end_s else len(data) - 1
      if start >= len(data):
        self.send_response(416)
        self.send_header('Content-Range', f'bytes */{len(data)}')
        self.end_headers()
        return
      chunk = data[start : end + 1]
      self.send_response(206)
      self.send_header('Content-Range', f'bytes {start}-{end}/{len(data)}')
      self.send_header('Content-Length', str(len(chunk)))
      self.end_headers()
      self.wfile.write(chunk)
      return
    self.send_response(200)
    self.send_header('Content-Length', str(len(data)))
    self.end_headers()
    self.wfile.write(data)


class ValidateCogForEeTest(unittest.TestCase):

  def setUp(self) -> None:
    super().setUp()
    self._tmpdir = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmpdir.cleanup)
    self.tmp = pathlib.Path(self._tmpdir.name)

  def _inspect_bytes(
      self, data: bytes, name: str = 'test.tif', **kwargs: Any
  ) -> vc.CogValidationReport:
    path = _write_temp_tif(self.tmp, data, name=name)
    return vc.inspect_cog(str(path), **kwargs)

  def test_valid_classic_little_endian_cog_with_overviews_and_mask(
      self,
  ) -> None:
    gdal_xml = (
        '<GDALMetadata>'
        '<Item name="DESCRIPTION" sample="0">Red</Item>'
        '<Item name="DESCRIPTION" sample="1">Green</Item>'
        '<Item name="DESCRIPTION" sample="2">Blue</Item>'
        '</GDALMetadata>'
    )
    ifd0 = _make_ifd_tags(
        width=512,
        height=512,
        tile_width=256,
        tile_height=256,
        bits_per_sample=(8, 8, 8),
        sample_format=(1, 1, 1),
        samples_per_pixel=3,
        compression=vc.COMPRESSION_ZSTD,
        predictor=2,
        photometric=vc.PHOTOMETRIC_RGB,
        gdal_metadata=gdal_xml,
        gdal_nodata='0',
    )
    ifd1 = _make_ifd_tags(
        width=256,
        height=256,
        tile_width=256,
        tile_height=256,
        bits_per_sample=(8, 8, 8),
        sample_format=(1, 1, 1),
        samples_per_pixel=3,
        compression=vc.COMPRESSION_ZSTD,
        predictor=2,
        photometric=vc.PHOTOMETRIC_RGB,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_REDUCED_RESOLUTION,
        include_geo=False,
    )
    mask0 = _make_ifd_tags(
        width=512,
        height=512,
        tile_width=256,
        tile_height=256,
        bits_per_sample=(1,),
        sample_format=(1,),
        samples_per_pixel=1,
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
    )
    mask1 = _make_ifd_tags(
        width=256,
        height=256,
        tile_width=256,
        tile_height=256,
        bits_per_sample=(1,),
        sample_format=(1,),
        samples_per_pixel=1,
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_REDUCED_RESOLUTION_TRANSPARENCY,
        include_geo=False,
    )
    data = _build_tiff_bytes([ifd0, ifd1, mask0, mask1])
    report = self._inspect_bytes(data)
    self.assertTrue(report.valid, report.errors)
    self.assertEqual(report.exit_code, 0)
    self.assertEqual(report.warnings, ())
    self.assertEqual(report.endianness, 'little')
    self.assertFalse(report.is_bigtiff)
    self.assertEqual(report.crs_summary, 'EPSG:32610')
    self.assertEqual(report.raster_type, 'PixelIsArea')
    self.assertEqual(
        report.affine_transform, (10.0, 0.0, 500000.0, 0.0, -10.0, 4500000.0)
    )
    self.assertEqual(report.band_names, ('Red', 'Green', 'Blue'))
    self.assertEqual(report.band_names_source, 'GDALMetadata')
    self.assertEqual(report.ee_pixel_type, 'uint8')
    self.assertEqual(report.no_data, 0)
    self.assertEqual(len(report.data_overviews), 2)
    self.assertEqual(len(report.mask_overviews), 2)

  def test_valid_bigtiff_big_endian_with_gdal_ghost_area(self) -> None:
    ghost = (
        b'GDAL_STRUCTURAL_METADATA_SIZE=000080 bytes\n'
        b'LAYOUT=IFDS_BEFORE_DATA\n'
        b'BLOCK_ORDER=ROW_MAJOR\n'
        b' ' * 10
    )
    ifd0 = _make_ifd_tags(
        width=128,
        height=128,
        tile_width=128,
        tile_height=128,
        bits_per_sample=(32,),
        sample_format=(3,),
        compression=vc.COMPRESSION_DEFLATE,
        predictor=3,
        tile_offsets_type=vc.TIFF_LONG8,
        tile_byte_counts_type=vc.TIFF_LONG8,
        gdal_nodata='NaN',
    )
    data = _build_tiff_bytes(
        [ifd0], big_endian=True, bigtiff=True, ghost_area=ghost
    )
    report = self._inspect_bytes(data)
    self.assertTrue(report.valid, report.errors)
    self.assertEqual(report.endianness, 'big')
    self.assertTrue(report.is_bigtiff)
    self.assertTrue(report.has_gdal_ghost_area)
    self.assertEqual(report.ee_pixel_type, 'float')
    self.assertTrue(math.isnan(report.no_data))

  def test_rejects_malformed_header_and_ghost_area(self) -> None:
    self.assertEqual(
        self._inspect_bytes(b'IJ\x2a\x00\x08\x00\x00\x00').exit_code, 2
    )
    self.assertEqual(
        self._inspect_bytes(b'II\x2c\x00\x08\x00\x00\x00').exit_code, 2
    )
    # Invalid BigTIFF offset size (4 instead of 8).
    bad_bigtiff = b'II' + struct.pack('<HHHQ', 43, 4, 0, 16)
    report = self._inspect_bytes(bad_bigtiff)
    self.assertEqual(report.exit_code, 2)
    self.assertIn('BigTIFF', report.errors[0])

    # Non-COG layout: data before first IFD without GDAL ghost area.
    ifd0 = _make_ifd_tags()
    non_cog = _build_tiff_bytes([ifd0], place_data_before_ifds=True)
    report = self._inspect_bytes(non_cog)
    self.assertEqual(report.exit_code, 2)
    self.assertTrue(any('ghost area' in e for e in report.errors))

  def test_rejects_header_exceeding_10mb_limit(self) -> None:
    # Build a small TIFF with a valid ghost area but first IFD offset past 10MB.
    ghost = b'GDAL_STRUCTURAL_METADATA_SIZE=000043 bytes\n'
    raw = bytearray(
        b'II' + struct.pack('<HI', 42, vc.MAX_HEADER_SIZE_BYTES + 100)
    )
    raw.extend(ghost)
    report = self._inspect_bytes(bytes(raw))
    self.assertEqual(report.exit_code, 2)
    self.assertTrue(any('10,000,000' in e for e in report.errors))

  def test_rejects_multiband_missing_sample_format(self) -> None:
    # Multi-band TIFF omitting SampleFormat fails Earth Engine validation.
    ifd0 = _make_ifd_tags(
        bits_per_sample=(8, 8, 8),
        sample_format=None,
        samples_per_pixel=3,
        photometric=vc.PHOTOMETRIC_RGB,
    )
    report = self._inspect_bytes(_build_tiff_bytes([ifd0]))
    self.assertFalse(report.valid)
    self.assertTrue(
        any('SampleFormat (339) is omitted' in e for e in report.errors)
    )

  def test_rejects_unsupported_pixel_types(self) -> None:
    for bps, sf in ((64, 1), (16, 3), (12, 1), (8, 4)):
      ifd0 = _make_ifd_tags(bits_per_sample=(bps,), sample_format=(sf,))
      report = self._inspect_bytes(_build_tiff_bytes([ifd0]))
      self.assertFalse(report.valid, f'Expected ({bps}, {sf}) to fail')
      self.assertTrue(
          any('Unsupported BitsPerSample' in e for e in report.errors)
      )

  def test_all_nine_supported_pixel_types(self) -> None:
    cases = [
        (8, 1, 'uint8'),
        (8, 2, 'int8'),
        (16, 1, 'uint16'),
        (16, 2, 'int16'),
        (32, 1, 'uint32'),
        (32, 2, 'int32'),
        (32, 3, 'float'),
        (64, 2, 'int64'),
        (64, 3, 'double'),
    ]
    for bps, sf, expected_ee in cases:
      ifd0 = _make_ifd_tags(bits_per_sample=(bps,), sample_format=(sf,))
      report = self._inspect_bytes(_build_tiff_bytes([ifd0]))
      self.assertTrue(report.valid, f'{expected_ee}: {report.errors}')
      self.assertEqual(report.ee_pixel_type, expected_ee)

  def test_compression_validation(self) -> None:
    # Unsupported WEBP.
    webp = _build_tiff_bytes([_make_ifd_tags(compression=vc.COMPRESSION_WEBP)])
    report = self._inspect_bytes(webp)
    self.assertFalse(report.valid)
    self.assertTrue(any('WEBP' in e for e in report.errors))

    # JPEG requires uint8.
    jpeg_u16 = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(16,),
            sample_format=(1,),
            compression=vc.COMPRESSION_JPEG,
        )
    ])
    report = self._inspect_bytes(jpeg_u16)
    self.assertFalse(report.valid)
    self.assertTrue(any('requires uint8' in e for e in report.errors))

  def test_predictor_checks(self) -> None:
    # Predictor 4 is rejected.
    bad_pred = _build_tiff_bytes([_make_ifd_tags(predictor=4)])
    self.assertFalse(self._inspect_bytes(bad_pred).valid)

    # Predictor 3 on integer band fails at tile decode time.
    pred3_int = _build_tiff_bytes([
        _make_ifd_tags(bits_per_sample=(16,), sample_format=(2,), predictor=3)
    ])
    report = self._inspect_bytes(pred3_int)
    self.assertFalse(report.valid)
    self.assertTrue(
        any(
            'Predictor=3 (FLOATING_POINT) is incompatible' in e
            for e in report.errors
        )
    )

    # Predictor 3 on uint8 JPEG is ignored by Earth Engine (warning, not error).
    pred3_jpeg = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(8,),
            sample_format=(1,),
            compression=vc.COMPRESSION_JPEG,
            predictor=3,
        )
    ])
    rep_jpeg = self._inspect_bytes(pred3_jpeg)
    self.assertTrue(rep_jpeg.valid, rep_jpeg.errors)
    self.assertTrue(any('ignored for JPEG' in w for w in rep_jpeg.warnings))

  def test_tiling_fill_order_and_stripped_rejection(self) -> None:
    # Stripped TIFF (omit tile tags, add StripOffsets).
    stripped = _build_tiff_bytes(
        [
            _make_ifd_tags(
                omit_tags={
                    vc.TAG_TILE_WIDTH,
                    vc.TAG_TILE_LENGTH,
                    vc.TAG_TILE_OFFSETS,
                    vc.TAG_TILE_BYTE_COUNTS,
                },
                extra_tags=[
                    (vc.TAG_STRIP_OFFSETS, vc.TIFF_LONG, (512,)),
                    (vc.TAG_ROWS_PER_STRIP, vc.TIFF_LONG, (256,)),
                    (vc.TAG_STRIP_BYTE_COUNTS, vc.TIFF_LONG, (16,)),
                ],
            )
        ],
        patch_tile_offsets=False,
    )
    report = self._inspect_bytes(stripped)
    self.assertFalse(report.valid)
    self.assertTrue(any('StripOffsets' in e for e in report.errors))

    # Non-square or non-power-of-two or out-of-range tiles.
    for tw, th in ((256, 128), (192, 192), (8, 8), (4096, 4096)):
      bad = _build_tiff_bytes([_make_ifd_tags(tile_width=tw, tile_height=th)])
      report = self._inspect_bytes(bad)
      self.assertFalse(report.valid, f'Expected {tw}x{th} to fail')

    # FillOrder=2 is rejected.
    bad_fo = _build_tiff_bytes([_make_ifd_tags(fill_order=2)])
    report = self._inspect_bytes(bad_fo)
    self.assertFalse(report.valid)
    self.assertTrue(any('FillOrder=2' in e for e in report.errors))

  def test_overview_scale_and_mask_rules(self) -> None:
    # Power-of-two overview scale cases including non-exact rounding.
    self.assertEqual(vc.compute_overview_scale(1900, 2200, 30, 35), 64)
    self.assertEqual(vc.compute_overview_scale(115855, 85917, 226, 167), 512)
    self.assertEqual(vc.compute_overview_scale(955, 955, 477, 477), 2)
    self.assertEqual(vc.compute_overview_scale(955, 955, 478, 478), 2)
    self.assertEqual(vc.compute_overview_scale(955, 955, 95, 95), 0)
    self.assertEqual(vc.compute_overview_scale(4608, 4096, 2, 1), 4096)
    self.assertEqual(vc.compute_overview_scale(10752, 13312, 2, 2), 8192)
    self.assertEqual(vc.compute_overview_scale(32, 2, 1, 1), 32)

    # Non-power-of-two overview rejected.
    ifd0 = _make_ifd_tags(
        width=300, height=300, tile_width=256, tile_height=256
    )
    ifd1 = _make_ifd_tags(
        width=100,
        height=100,
        tile_width=256,
        tile_height=256,
        include_geo=False,
    )
    report = self._inspect_bytes(_build_tiff_bytes([ifd0, ifd1]))
    self.assertFalse(report.valid)
    self.assertTrue(any('power-of-two' in e for e in report.errors))

    # Non-Deflate mask fails Earth Engine decoding.
    mask_lzw = _make_ifd_tags(
        width=256,
        height=256,
        bits_per_sample=(1,),
        sample_format=(1,),
        compression=vc.COMPRESSION_LZW,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
    )
    report = self._inspect_bytes(
        _build_tiff_bytes([_make_ifd_tags(), mask_lzw])
    )
    self.assertFalse(report.valid)
    self.assertTrue(any('Deflate/ZLIB' in e for e in report.errors))

    # Missing mask overview breaks 1-to-1 mask correspondence.
    ifd0_512 = _make_ifd_tags(width=512, height=512)
    ifd1_256 = _make_ifd_tags(width=256, height=256, include_geo=False)
    mask0_only = _make_ifd_tags(
        width=512,
        height=512,
        bits_per_sample=(1,),
        sample_format=(1,),
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
    )
    report = self._inspect_bytes(
        _build_tiff_bytes([ifd0_512, ifd1_256, mask0_only])
    )
    self.assertFalse(report.valid)
    self.assertTrue(any('1-to-1' in e for e in report.errors))

  def test_mixed_interleaving_across_overviews_rejected(self) -> None:
    ifd0 = _make_ifd_tags(
        width=512,
        height=512,
        bits_per_sample=(8, 8, 8),
        sample_format=(1, 1, 1),
        samples_per_pixel=3,
        planar_configuration=1,
    )
    ifd1 = _make_ifd_tags(
        width=256,
        height=256,
        bits_per_sample=(8, 8, 8),
        sample_format=(1, 1, 1),
        samples_per_pixel=3,
        planar_configuration=2,
        include_geo=False,
    )
    report = self._inspect_bytes(_build_tiff_bytes([ifd0, ifd1]))
    self.assertFalse(report.valid)
    self.assertTrue(
        any('mix pixel and band interleaving' in e for e in report.errors)
    )

  def test_strict_ifd_structural_rules(self) -> None:
    # Unsorted tags rejected.
    tags = _make_ifd_tags()
    tags[0], tags[1] = tags[1], tags[0]
    unsorted = _build_tiff_bytes([tags], keep_tag_order=True)
    report = self._inspect_bytes(unsorted)
    self.assertFalse(report.valid)
    self.assertTrue(any('strictly ascending order' in e for e in report.errors))

    # SHORT TileOffsets rejected.
    short_offs = _build_tiff_bytes(
        [_make_ifd_tags(tile_offsets_type=vc.TIFF_SHORT)]
    )
    report = self._inspect_bytes(short_offs)
    self.assertFalse(report.valid)
    self.assertTrue(any('TileOffsets (324)' in e for e in report.errors))

    # > 63 IFDs rejected (64 IFDs fails).
    ifds = [_make_ifd_tags(width=64, height=64, tile_width=64, tile_height=64)]
    for _ in range(vc.MAX_IFD_COUNT):
      ifds.append(
          _make_ifd_tags(
              width=64,
              height=64,
              tile_width=64,
              tile_height=64,
              include_geo=False,
          )
      )
    report = self._inspect_bytes(_build_tiff_bytes(ifds))
    self.assertFalse(report.valid)
    self.assertTrue(any('maximum of 63 IFDs' in e for e in report.errors))

  def test_crs_transform_and_override_flags(self) -> None:
    no_geo = _build_tiff_bytes([_make_ifd_tags(include_geo=False)])
    self.assertFalse(self._inspect_bytes(no_geo).valid)
    self.assertTrue(
        self._inspect_bytes(
            no_geo, override_crs=True, override_transform=True
        ).valid
    )

    # ModelTransformationTag (16 doubles) works when pixel scale/tiepoint are
    # absent.
    mt = (
        10.0, 0.0, 0.0, 500000.0,
        0.0, -10.0, 0.0, 4500000.0,
        0.0, 0.0, 0.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    )
    mt_tif = _build_tiff_bytes([_make_ifd_tags(model_transform=mt)])
    report = self._inspect_bytes(mt_tif)
    self.assertTrue(report.valid, report.errors)
    self.assertEqual(
        report.affine_transform, (10.0, 0.0, 500000.0, 0.0, -10.0, 4500000.0)
    )

    # Singular affine transform rejected.
    singular = _build_tiff_bytes(
        [_make_ifd_tags(pixel_scale=(0.0, 10.0, 0.0))]
    )
    report = self._inspect_bytes(singular)
    self.assertFalse(report.valid)
    self.assertTrue(any('singular' in e for e in report.errors))

    # Geocentric model type rejected.
    geocentric = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=_default_geokeys(model_type=vc.MODEL_TYPE_GEOCENTRIC)
        )
    ])
    report = self._inspect_bytes(geocentric)
    self.assertFalse(report.valid)
    self.assertTrue(any('Geocentric' in e for e in report.errors))

    # Geographic CRS exceeding [-90, 90] emits warning.
    oob_lat = _build_tiff_bytes([
        _make_ifd_tags(
            width=128,
            height=200,
            tile_width=128,
            tile_height=128,
            geokeys=_default_geokeys(
                model_type=vc.MODEL_TYPE_GEOGRAPHIC, crs_code=4326
            ),
            pixel_scale=(1.0, 1.0, 0.0),
            tiepoints=(0.0, 0.0, 0.0, -180.0, 95.0, 0.0),
        )
    ])
    report = self._inspect_bytes(oob_lat)
    self.assertTrue(report.valid, report.errors)
    self.assertTrue(any('[-90, 90]' in w for w in report.warnings))

  def test_nodata_and_gdal_metadata(self) -> None:
    # Decimal nodata string on int16 emits warning and parses as None.
    bad_nd = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(16,), sample_format=(2,), gdal_nodata='-9999.0'
        )
    ])
    report = self._inspect_bytes(bad_nd)
    self.assertTrue(report.valid)
    self.assertIsNone(report.no_data)
    self.assertTrue(any('GDAL_NODATA' in w for w in report.warnings))

    # Invalid GDALMetadata XML fails metadata parsing and marks IFD 0 invalid.
    bad_xml = _build_tiff_bytes([_make_ifd_tags(gdal_metadata='<GDALMetadata')])
    report = self._inspect_bytes(bad_xml)
    self.assertFalse(report.valid)
    self.assertTrue(any('GDALMetadata' in e for e in report.errors))
    self.assertFalse(report.data_overviews[0].valid)
    self.assertTrue(
        any('GDALMetadata' in e for e in report.data_overviews[0].errors)
    )

    # SCALE/OFFSET in GDALMetadata emits advisory warning.
    xml = (
        '<GDALMetadata>'
        '<Item name="SCALE" sample="0">0.0001</Item>'
        '</GDALMetadata>'
    )
    meta_tif = _build_tiff_bytes([_make_ifd_tags(gdal_metadata=xml)])
    report = self._inspect_bytes(meta_tif)
    self.assertTrue(report.valid, report.errors)
    self.assertTrue(any('SCALE/OFFSET' in w for w in report.warnings))

  def test_sparse_tiles_and_alpha_extra_samples(self) -> None:
    # Sparse tiles pass; ExtraSamples=[0] has no warning, [2] warns.
    rgbn = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(8, 8, 8, 8),
            sample_format=(1, 1, 1, 1),
            samples_per_pixel=4,
            photometric=vc.PHOTOMETRIC_RGB,
            sparse=True,
            extra_tags=[(vc.TAG_EXTRA_SAMPLES, vc.TIFF_SHORT, (0,))],
        )
    ])
    report = self._inspect_bytes(rgbn)
    self.assertTrue(report.valid, report.errors)
    self.assertEqual(report.warnings, ())
    self.assertEqual(report.data_overviews[0].sparse_tile_count, 1)

    rgba = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(8, 8, 8, 8),
            sample_format=(1, 1, 1, 1),
            samples_per_pixel=4,
            photometric=vc.PHOTOMETRIC_RGB,
            extra_tags=[(vc.TAG_EXTRA_SAMPLES, vc.TIFF_SHORT, (2,))],
        )
    ])
    report = self._inspect_bytes(rgba)
    self.assertTrue(report.valid)
    self.assertTrue(any('ExtraSamples' in w for w in report.warnings))

  def test_http_range_read(self) -> None:
    cog_bytes = _build_tiff_bytes([_make_ifd_tags()])

    class _LocalRangeHandler(_RangeRequestHandler):
      blobs = {'/cog.tif': cog_bytes}
      support_range = True

    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), _LocalRangeHandler
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      report = vc.inspect_cog(f'http://127.0.0.1:{port}/cog.tif')
      self.assertTrue(report.valid, report.errors)
      self.assertEqual(report.file_size_bytes, len(cog_bytes))
      self.assertIn(
          'Local and HTTP(S) runs validate file structure only',
          vc._format_text_report(report),
      )

      upper_report = vc.inspect_cog(f'HTTP://127.0.0.1:{port}/cog.tif')
      self.assertTrue(upper_report.valid, upper_report.errors)

      missing = vc.inspect_cog(f'http://127.0.0.1:{port}/missing.tif')
      self.assertEqual(missing.exit_code, 1)
    finally:
      server.shutdown()
      server.server_close()

  def test_gcs_location_and_generation_support(self) -> None:
    cog_bytes = _build_tiff_bytes([_make_ifd_tags()])

    def _run_mocked_gcs(
        uri: str,
        location: str,
        data_locations: list[str] | None = None,
        *,
        project: str | None = None,
        calls: list[tuple[str, Any]] | None = None,
    ) -> vc.CogValidationReport:
      fake_auth = types.ModuleType('google.auth')
      fake_auth_exc = types.ModuleType('google.auth.exceptions')
      fake_cloud = types.ModuleType('google.cloud')
      fake_cloud_exc = types.ModuleType('google.cloud.exceptions')
      fake_storage = types.ModuleType('google.cloud.storage')

      class _GoogleAuthError(Exception):
        pass

      class _DefaultCredentialsError(_GoogleAuthError):
        pass

      class _RefreshError(_GoogleAuthError):
        pass

      class _GoogleCloudError(Exception):
        pass

      class _NotFoundError(_GoogleCloudError):
        pass

      class _ForbiddenError(_GoogleCloudError):
        pass

      class _UnauthorizedError(_GoogleCloudError):
        pass

      class _RangeNotSatisfiableError(_GoogleCloudError):
        pass

      fake_auth_exc.GoogleAuthError = _GoogleAuthError
      fake_auth_exc.DefaultCredentialsError = _DefaultCredentialsError
      fake_auth_exc.RefreshError = _RefreshError
      fake_auth.default = lambda: (object(), 'test-project')
      fake_auth.exceptions = fake_auth_exc

      fake_cloud_exc.GoogleCloudError = _GoogleCloudError
      fake_cloud_exc.NotFound = _NotFoundError
      fake_cloud_exc.Forbidden = _ForbiddenError
      fake_cloud_exc.Unauthorized = _UnauthorizedError
      fake_cloud_exc.RequestRangeNotSatisfiable = _RangeNotSatisfiableError
      fake_cloud.exceptions = fake_cloud_exc

      class _FakeBlob:
        size = len(cog_bytes)

        def download_as_bytes(
            self, start: int = 0, end: int | None = None
        ) -> bytes:
          return cog_bytes[start : (end + 1 if end is not None else None)]

      class _FakeBucket:

        def __init__(self) -> None:
          self.location = location
          self.data_locations = data_locations

        def get_blob(self, name: str, generation: int | None = None) -> Any:
          del name, generation
          return _FakeBlob()

        def reload(self) -> None:
          if calls is not None:
            calls.append(('reload', None))

      class _FakeClient:

        def __init__(self, **_: Any) -> None:
          pass

        def get_bucket(self, name: str) -> Any:
          if calls is not None:
            calls.append(('get_bucket', name))
          return _FakeBucket()

        def bucket(self, name: str, user_project: str | None = None) -> Any:
          if calls is not None:
            calls.append(('bucket', (name, user_project)))
          return _FakeBucket()

      fake_storage.Client = _FakeClient
      fake_cloud.storage = fake_storage
      fake_google = types.ModuleType('google')
      fake_google.auth = fake_auth
      fake_google.cloud = fake_cloud

      with mock.patch.dict(
          sys.modules,
          {
              'google': fake_google,
              'google.auth': fake_auth,
              'google.auth.exceptions': fake_auth_exc,
              'google.cloud': fake_cloud,
              'google.cloud.exceptions': fake_cloud_exc,
              'google.cloud.storage': fake_storage,
          },
      ):
        return vc.inspect_cog(uri, project=project)

    # Valid US multi-region with trailing generation suffix.
    ok = _run_mocked_gcs('gs://my-bucket/dir/img.tif#12345', 'US')
    self.assertTrue(ok.valid, ok.errors)
    self.assertEqual(ok.warnings, ())
    self.assertEqual(ok.bucket_locations, ('US',))

    # Valid custom dual-region containing US-CENTRAL1.
    dual = _run_mocked_gcs(
        'gs://my-bucket/img.tif', 'US', ['US-EAST1', 'US-CENTRAL1']
    )
    self.assertTrue(dual.valid, dual.errors)

    # Custom dual-region without US-CENTRAL1 (even when bucket location=US)
    # is rejected.
    dual_no_central = _run_mocked_gcs(
        'gs://my-bucket/img.tif', 'US', ['US-EAST1', 'US-WEST1']
    )
    self.assertFalse(dual_no_central.valid)
    self.assertEqual(dual_no_central.exit_code, 2)

    # Invalid GCS bucket/generation URIs fail with exit code 1.
    for bad_gcs in (
        'gs://my-bucket#1/img.tif',
        'gs://my-bucket/dir#1/img.tif',
        'gs://my-bucket/dir#1/img.tif#12345',
        'gs://my-bucket/#12345',
        'gs://my-bucket/img.tif#²',
        'gs://my-bucket/img.tif#99999999999999999999',
    ):
      bad_rep = vc.inspect_cog(bad_gcs)
      self.assertEqual(bad_rep.exit_code, 1, bad_gcs)

    # Unsupported EU bucket rejected.
    eu = _run_mocked_gcs('gs://my-bucket/img.tif', 'EUROPE-WEST1')
    self.assertFalse(eu.valid)
    self.assertEqual(eu.exit_code, 2)
    self.assertTrue(any('EUROPE-WEST1' in e for e in eu.errors))

    # Passing --project uses user_project + reload for Requester Pays buckets.
    rp_calls: list[tuple[str, Any]] = []
    rp = _run_mocked_gcs(
        'gs://my-bucket/img.tif',
        'US',
        project='my-billing-project',
        calls=rp_calls,
    )
    self.assertTrue(rp.valid, rp.errors)
    self.assertEqual(
        rp_calls,
        [('bucket', ('my-bucket', 'my-billing-project')), ('reload', None)],
    )

  def test_mask_wrong_tag_type_and_multiband_planar_rejected(self) -> None:
    # Mask IFD with non-integer BitsPerSample does not crash.
    mask_ascii = _make_ifd_tags(
        width=256,
        height=256,
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
        omit_tags={vc.TAG_BITS_PER_SAMPLE},
        extra_tags=[(vc.TAG_BITS_PER_SAMPLE, vc.TIFF_ASCII, ('x',))],
    )
    report = self._inspect_bytes(
        _build_tiff_bytes([_make_ifd_tags(), mask_ascii])
    )
    self.assertEqual(report.exit_code, 2)
    self.assertTrue(any('BitsPerSample' in e for e in report.errors))

    # Mask IFD with SamplesPerPixel=2 and PlanarConfiguration=2 rejected.
    mask_2band = _make_ifd_tags(
        width=256,
        height=256,
        bits_per_sample=(1,),
        sample_format=(1,),
        samples_per_pixel=2,
        planar_configuration=2,
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
    )
    report_2band = self._inspect_bytes(
        _build_tiff_bytes([_make_ifd_tags(), mask_2band])
    )
    self.assertEqual(report_2band.exit_code, 2)
    self.assertTrue(
        any('SamplesPerPixel=1' in e for e in report_2band.errors)
    )

  def test_dos_and_digit_limit_hardening(self) -> None:
    # 5,000-digit GDAL_NODATA on int16 warns instead of crashing.
    huge_nd = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(16,),
            sample_format=(2,),
            gdal_nodata='9' * 5000,
        )
    ])
    nd_rep = self._inspect_bytes(huge_nd)
    self.assertTrue(nd_rep.valid)
    self.assertIsNone(nd_rep.no_data)
    self.assertTrue(any('GDAL_NODATA' in w for w in nd_rep.warnings))

    # 5,000-digit sample attribute in GDALMetadata falls back cleanly.
    huge_sample = _build_tiff_bytes([
        _make_ifd_tags(
            gdal_metadata=(
                '<GDALMetadata><Item name="DESCRIPTION" '
                f'sample="{"9" * 5000}">R</Item></GDALMetadata>'
            )
        )
    ])
    sample_rep = self._inspect_bytes(huge_sample)
    self.assertTrue(sample_rep.valid)
    self.assertEqual(sample_rep.band_names, ('B0',))

    # Huge SamplesPerPixel with LONG type is rejected without OOM.
    spp_bomb = _build_tiff_bytes([
        _make_ifd_tags(
            omit_tags={vc.TAG_SAMPLES_PER_PIXEL},
            extra_tags=[(
                vc.TAG_SAMPLES_PER_PIXEL,
                vc.TIFF_LONG,
                (2_000_000_000,),
            )],
        )
    ])
    spp_rep = self._inspect_bytes(spp_bomb)
    self.assertEqual(spp_rep.exit_code, 2)
    self.assertEqual(spp_rep.band_names, ())
    self.assertTrue(any('SamplesPerPixel' in e for e in spp_rep.errors))

  def test_strict_geotiff_and_crs_transform_edge_cases(self) -> None:
    # ModelPixelScale / ModelTiepoint / ModelTransformation must be DOUBLE.
    wrong_scale = _build_tiff_bytes([
        _make_ifd_tags(
            pixel_scale=None,
            tiepoints=None,
            extra_tags=[
                (vc.TAG_MODEL_PIXEL_SCALE, vc.TIFF_LONG, (10, 10, 0)),
                (
                    vc.TAG_MODEL_TIEPOINT,
                    vc.TIFF_LONG,
                    (0, 0, 0, 500000, 4500000, 0),
                ),
            ],
        )
    ])
    rep_ws = self._inspect_bytes(wrong_scale)
    self.assertFalse(rep_ws.valid)
    self.assertTrue(any('DOUBLE (12)' in e for e in rep_ws.errors))

    wrong_mt = _build_tiff_bytes([
        _make_ifd_tags(
            pixel_scale=None,
            tiepoints=None,
            extra_tags=[
                (vc.TAG_MODEL_TRANSFORMATION, vc.TIFF_FLOAT, (1.0,) * 16)
            ],
        )
    ])
    rep_wmt = self._inspect_bytes(wrong_mt)
    self.assertFalse(rep_wmt.valid)
    self.assertTrue(any('ModelTransformationTag' in e for e in rep_wmt.errors))

    # GeoDoubleParamsTag / GeoAsciiParamsTag wrong types rejected.
    gk_with_params = _default_geokeys(
        extra_keys=[(vc.GEOKEY_PCS_CITATION, vc.TAG_GEO_ASCII_PARAMS, 5, 0)]
    )
    bad_ascii_params = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=gk_with_params,
            extra_tags=[
                (vc.TAG_GEO_ASCII_PARAMS, vc.TIFF_BYTE, tuple(b'test\x00'))
            ],
        )
    ])
    self.assertFalse(self._inspect_bytes(bad_ascii_params).valid)

    # GTRasterTypeGeoKey=99 is ignored when override_transform=True.
    bad_rt = _build_tiff_bytes([
        _make_ifd_tags(geokeys=_default_geokeys(raster_type=99))
    ])
    self.assertFalse(self._inspect_bytes(bad_rt).valid)
    rep_ot = self._inspect_bytes(bad_rt, override_transform=True)
    self.assertTrue(rep_ot.valid, rep_ot.errors)
    self.assertIsNone(rep_ot.raster_type)

    # Geographic CRS with ESRI PE String fallback succeeds with warning.
    wkt = b'ESRI PE String = GEOGCS["GCS_WGS_1984"]|\x00'
    geog_pe_gk = _default_geokeys(
        model_type=vc.MODEL_TYPE_GEOGRAPHIC,
        crs_code=vc.GEOKEY_USER_DEFINED,
        extra_keys=[(
            vc.GEOKEY_PCS_CITATION,
            vc.TAG_GEO_ASCII_PARAMS,
            len(wkt) - 1,
            0,
        )],
    )
    geog_pe_tif = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=geog_pe_gk,
            extra_tags=[(vc.TAG_GEO_ASCII_PARAMS, vc.TIFF_ASCII, wkt)],
        )
    ])
    rep_pe = self._inspect_bytes(geog_pe_tif)
    self.assertTrue(rep_pe.valid, rep_pe.errors)
    self.assertIn('ESRI PE WKT', rep_pe.crs_summary or '')
    self.assertTrue(rep_pe.warnings)

    # Single-pixel / large-pixel geographic image completely above +90 warns.
    oob_small = _build_tiff_bytes([
        _make_ifd_tags(
            width=1,
            height=1,
            tile_width=16,
            tile_height=16,
            geokeys=_default_geokeys(
                model_type=vc.MODEL_TYPE_GEOGRAPHIC, crs_code=4326
            ),
            pixel_scale=(1.0, 20.0, 0.0),
            tiepoints=(0.0, 0.0, 0.0, 0.0, 105.0, 0.0),
        )
    ])
    rep_oob = self._inspect_bytes(oob_small)
    self.assertTrue(rep_oob.valid, rep_oob.errors)
    self.assertTrue(any('[-90, 90]' in w for w in rep_oob.warnings))

  def test_xml_and_nodata_edge_cases(self) -> None:
    # All-NUL GDALMetadata fails XML parsing.
    nul_xml = _build_tiff_bytes([
        _make_ifd_tags(
            extra_tags=[(vc.TAG_GDAL_METADATA, vc.TIFF_ASCII, b'\x00\x00')]
        )
    ])
    self.assertFalse(self._inspect_bytes(nul_xml).valid)

    # Root <Item> does not match itself; sample="+0" falls back to B0.
    root_item = _build_tiff_bytes([
        _make_ifd_tags(
            gdal_metadata='<Item name="DESCRIPTION" sample="0">Red</Item>'
        )
    ])
    self.assertEqual(self._inspect_bytes(root_item).band_names, ('B0',))

    plus_zero = _build_tiff_bytes([
        _make_ifd_tags(
            gdal_metadata=(
                '<GDALMetadata><Item name="DESCRIPTION" '
                'sample="+0">Red</Item></GDALMetadata>'
            )
        )
    ])
    pz_rep = self._inspect_bytes(plus_zero)
    self.assertEqual(pz_rep.band_names, ('B0',))
    self.assertTrue(pz_rep.warnings)

    # Underscore float nodata emits warning and parses as None.
    und_nd = _build_tiff_bytes([
        _make_ifd_tags(
            bits_per_sample=(32,), sample_format=(3,), gdal_nodata='1_000'
        )
    ])
    und_rep = self._inspect_bytes(und_nd)
    self.assertTrue(und_rep.valid)
    self.assertIsNone(und_rep.no_data)
    self.assertTrue(any('GDAL_NODATA' in w for w in und_rep.warnings))

  def test_overview_sample_type_jpeg_tables_and_offsets(self) -> None:
    # Overview omitting SampleFormat on float32 image is rejected.
    ifd0_f32 = _make_ifd_tags(
        width=512, height=512, bits_per_sample=(32,), sample_format=(3,)
    )
    ifd1_no_sf = _make_ifd_tags(
        width=256,
        height=256,
        bits_per_sample=(32,),
        sample_format=None,
        include_geo=False,
    )
    rep_ov = self._inspect_bytes(_build_tiff_bytes([ifd0_f32, ifd1_no_sf]))
    self.assertFalse(rep_ov.valid)
    self.assertTrue(any('Overview sample type' in e for e in rep_ov.errors))

    # JPEGTables shorter than 4 bytes warns.
    short_jt = _build_tiff_bytes([
        _make_ifd_tags(
            compression=vc.COMPRESSION_JPEG,
            extra_tags=[(vc.TAG_JPEG_TABLES, vc.TIFF_UNDEFINED, b'\xff\xd8')],
        )
    ])
    rep_jt = self._inspect_bytes(short_jt)
    self.assertTrue(rep_jt.valid, rep_jt.errors)
    self.assertTrue(any('JPEGTables' in w for w in rep_jt.warnings))

    # TileOffset overlapping TIFF header rejected.
    hdr_tile = _build_tiff_bytes(
        [
            _make_ifd_tags(
                omit_tags={vc.TAG_TILE_OFFSETS},
                extra_tags=[(vc.TAG_TILE_OFFSETS, vc.TIFF_LONG, (4,))],
            )
        ],
        patch_tile_offsets=False,
    )
    rep_ht = self._inspect_bytes(hdr_tile)
    self.assertFalse(rep_ht.valid)
    self.assertTrue(any('overlaps' in e for e in rep_ht.errors))

    # first_ifd_offset < header_end rejected cleanly.
    bad_first = b'II' + struct.pack('<HI', 42, 4)
    rep_bf = self._inspect_bytes(bad_first)
    self.assertEqual(rep_bf.exit_code, 2)
    self.assertTrue(any('inside the 8-byte' in e for e in rep_bf.errors))

    # first_ifd_offset overlapping ghost area stops without parsing IFDs.
    ghost = b'GDAL_STRUCTURAL_METADATA_SIZE=000043 bytes\n'
    overlap_ghost = b'II' + struct.pack('<HI', 42, 16) + ghost
    rep_og = self._inspect_bytes(overlap_ghost)
    self.assertEqual(rep_og.exit_code, 2)
    self.assertTrue(any('overlaps the 43-byte' in e for e in rep_og.errors))
    self.assertEqual(rep_og.data_overviews, ())

    # Invalid TIFF version 44 formats as Unknown TIFF.
    bad_ver = self._inspect_bytes(b'II\x2c\x00\x08\x00\x00\x00')
    self.assertIn('Unknown TIFF', vc._format_text_report(bad_ver))

    # Wrong-type StripOffsets / RowsPerStrip rejected.
    bad_strip = _build_tiff_bytes([
        _make_ifd_tags(
            extra_tags=[
                (vc.TAG_STRIP_OFFSETS, vc.TIFF_DOUBLE, (1.0,)),
                (vc.TAG_ROWS_PER_STRIP, vc.TIFF_ASCII, ('10',)),
            ]
        )
    ])
    rep_bs = self._inspect_bytes(bad_strip)
    self.assertFalse(rep_bs.valid)
    self.assertTrue(any('StripOffsets' in e for e in rep_bs.errors))
    self.assertTrue(any('RowsPerStrip' in e for e in rep_bs.errors))

    # Non-monotonic IFDs keep high-water mark for subsequent IFDs.
    ghost_hdr = b'GDAL_STRUCTURAL_METADATA_SIZE=000043 bytes\n'
    buf = bytearray(b'II' + struct.pack('<HI', 42, 500) + ghost_hdr)
    buf.extend(b'\x00' * (200 - len(buf)))
    # IFD 1 at 200: 0 tags, next_ifd = 210 (length 6 bytes -> ends at 206).
    buf[200:206] = struct.pack('<HI', 0, 210)
    # IFD 2 at 210: 0 tags, next_ifd = 0 (ends at 216 < 506!).
    buf[210:216] = struct.pack('<HI', 0, 0)
    buf.extend(b'\x00' * (500 - len(buf)))
    # IFD 0 at 500: 0 tags, next_ifd = 200 (ends at 506).
    buf[500:506] = struct.pack('<HI', 0, 200)
    rep_mono = self._inspect_bytes(bytes(buf))
    self.assertFalse(rep_mono.valid)
    mono_errs = [e for e in rep_mono.errors if 'monotonically' in e]
    self.assertEqual(len(mono_errs), 2, rep_mono.errors)

  def test_http_hardening_edge_cases(self) -> None:
    cog_bytes = _build_tiff_bytes([_make_ifd_tags()])
    huge_off_bytes = _build_tiff_bytes(
        [
            _make_ifd_tags(
                omit_tags={vc.TAG_TILE_OFFSETS, vc.TAG_TILE_BYTE_COUNTS},
                extra_tags=[
                    (vc.TAG_TILE_OFFSETS, vc.TIFF_LONG8, (vc.MAX_INT64 + 10,)),
                    (vc.TAG_TILE_BYTE_COUNTS, vc.TIFF_LONG8, (16,)),
                ],
            )
        ],
        bigtiff=True,
        patch_tile_offsets=False,
    )

    class _EdgeHttpHandler(http.server.BaseHTTPRequestHandler):

      def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
        del format, args

      def do_GET(self) -> None:  # pylint: disable=invalid-name
        if self.path == '/capped.tif':
          # Cap each 206 response at 64 bytes with total '*' to test looping.
          rng = self.headers.get('Range', 'bytes=0-63')[len('bytes=') :]
          s_str, _ = rng.split('-', 1)
          start = int(s_str)
          if start >= len(cog_bytes):
            self.send_response(416)
            self.send_header('Content-Range', f'bytes */{len(cog_bytes)}')
            self.end_headers()
            return
          end = min(start + 63, len(cog_bytes) - 1)
          chunk = cog_bytes[start : end + 1]
          self.send_response(206)
          self.send_header('Content-Range', f'bytes {start}-{end}/*')
          self.send_header('Content-Length', str(len(chunk)))
          self.end_headers()
          self.wfile.write(chunk)
        elif self.path == '/bad_cr_start.tif':
          self.send_response(206)
          self.send_header('Content-Range', f'bytes 5-10/{len(cog_bytes)}')
          self.send_header('Content-Length', '6')
          self.end_headers()
          self.wfile.write(cog_bytes[5:11])
        elif self.path == '/missing_cr.tif':
          self.send_response(206)
          self.send_header('Content-Length', '8')
          self.end_headers()
          self.wfile.write(cog_bytes[:8])
        elif self.path == '/no_range_valid.tif':
          self.send_response(200)
          self.send_header('Content-Length', str(len(cog_bytes)))
          self.end_headers()
          self.wfile.write(cog_bytes)
        elif self.path == '/no_range_no_cl.tif':
          self.send_response(200)
          self.end_headers()
          self.wfile.write(huge_off_bytes)
        elif self.path == '/redirect_ftp.tif':
          self.send_response(302)
          self.send_header('Location', 'ftp://example.com/a.tif')
          self.end_headers()
        elif self.path == '/trickle.tif':
          rng = self.headers.get('Range', 'bytes=0-0')[len('bytes=') :]
          s_str, _ = rng.split('-', 1)
          start = int(s_str)
          if start >= len(cog_bytes):
            self.send_response(416)
            self.send_header('Content-Range', f'bytes */{len(cog_bytes)}')
            self.end_headers()
            return
          self.send_response(206)
          self.send_header(
              'Content-Range', f'bytes {start}-{start}/{len(cog_bytes)}'
          )
          self.send_header('Content-Length', '1')
          self.end_headers()
          self.wfile.write(cog_bytes[start : start + 1])
        else:
          self.send_response(404)
          self.end_headers()

    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), _EdgeHttpHandler
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      capped = vc.inspect_cog(f'http://127.0.0.1:{port}/capped.tif')
      self.assertTrue(capped.valid, capped.errors)

      no_range_ok = vc.inspect_cog(
          f'http://127.0.0.1:{port}/no_range_valid.tif'
      )
      self.assertTrue(no_range_ok.valid, no_range_ok.errors)
      self.assertEqual(no_range_ok.file_size_bytes, len(cog_bytes))

      bad_cr = vc.inspect_cog(f'http://127.0.0.1:{port}/bad_cr_start.tif')
      self.assertEqual(bad_cr.exit_code, 1)

      missing_cr = vc.inspect_cog(f'http://127.0.0.1:{port}/missing_cr.tif')
      self.assertEqual(missing_cr.exit_code, 1)

      # Unknown file size (200 without Content-Length) still rejects >2^63-1
      # TileOffset.
      huge_off = vc.inspect_cog(f'http://127.0.0.1:{port}/no_range_no_cl.tif')
      self.assertEqual(huge_off.exit_code, 2)
      self.assertTrue(
          any('exceeding signed 64-bit' in e for e in huge_off.errors)
      )

      ftp_redir = vc.inspect_cog(f'http://127.0.0.1:{port}/redirect_ftp.tif')
      self.assertEqual(ftp_redir.exit_code, 1)

      trickle = vc.inspect_cog(f'http://127.0.0.1:{port}/trickle.tif')
      self.assertEqual(trickle.exit_code, 1)
      self.assertTrue(any('maximum' in e for e in trickle.errors))
    finally:
      server.shutdown()
      server.server_close()

  def test_cli_json_and_strict_mode(self) -> None:
    # Non-.tif extension passes with no warnings even under --strict, and
    # plain-text output notes that local runs validate structure only.
    clean_img = _write_temp_tif(
        self.tmp, _build_tiff_bytes([_make_ifd_tags()]), name='sample.img'
    )
    out_clean = io.StringIO()
    with contextlib.redirect_stdout(out_clean):
      rc_clean = vc.main(['--strict', str(clean_img)])
    self.assertEqual(rc_clean, 0)
    self.assertIn(
        'Local and HTTP(S) runs validate file structure only',
        out_clean.getvalue(),
    )

    # Decimal GDAL_NODATA on int16 emits a warning: passes normally, fails
    # with --strict.
    warn_tif = _write_temp_tif(
        self.tmp,
        _build_tiff_bytes([
            _make_ifd_tags(
                bits_per_sample=(16,),
                sample_format=(2,),
                gdal_nodata='-9999.0',
            )
        ]),
        name='warn.tif',
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      rc = vc.main(['--json', str(warn_tif)])
    self.assertEqual(rc, 0)
    payload = json.loads(out.getvalue())
    self.assertTrue(payload['valid'])
    self.assertTrue(payload['warnings'])

    out_strict = io.StringIO()
    with contextlib.redirect_stdout(out_strict):
      rc_strict = vc.main(['--strict', str(warn_tif)])
    self.assertEqual(rc_strict, 2)
    self.assertIn('Status: INVALID', out_strict.getvalue())

  def test_overlapping_tag_memory_amplification_and_oversized_tags(
      self,
  ) -> None:
    # 2,000 overlapping unknown tags pointing at offset 0 with count 500,000
    # (~1 GB if copied eagerly) must stay bounded in memory.
    num_unknown_tags = 2000
    overlap_len = 500_000
    amp_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    amp_buf.extend(struct.pack('<H', num_unknown_tags))
    for i in range(num_unknown_tags):
      amp_buf.extend(
          struct.pack('<HHII', 50000 + i, vc.TIFF_BYTE, overlap_len, 0)
      )
    amp_buf.extend(struct.pack('<I', 0))
    amp_buf.extend(b'\x00' * (overlap_len - len(amp_buf)))

    amp_path = _write_temp_tif(self.tmp, bytes(amp_buf), name='amp.tif')
    tracemalloc.start()
    try:
      amp_rep = vc.inspect_cog(str(amp_path))
      _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()
    self.assertEqual(amp_rep.exit_code, 2)
    self.assertEqual(amp_rep.header_size_bytes, overlap_len)
    self.assertLess(peak_bytes, 20_000_000)

    # Unknown tag payload exceeding 10 MB header budget fails cleanly.
    over_budget = bytearray(b'II' + struct.pack('<HI', 42, 8))
    over_budget.extend(struct.pack('<H', 1))
    over_budget.extend(
        struct.pack(
            '<HHII', 60000, vc.TIFF_BYTE, vc.MAX_HEADER_SIZE_BYTES + 1, 0
        )
    )
    over_budget.extend(struct.pack('<I', 0))
    over_rep = self._inspect_bytes(bytes(over_budget))
    self.assertEqual(over_rep.exit_code, 2)
    self.assertTrue(any('10,000,000' in e for e in over_rep.errors))

    # Unknown tag payload extending past EOF fails cleanly.
    past_eof = bytearray(b'II' + struct.pack('<HI', 42, 8))
    past_eof.extend(struct.pack('<H', 1))
    past_eof.extend(struct.pack('<HHII', 60000, vc.TIFF_BYTE, 5000, 0))
    past_eof.extend(struct.pack('<I', 0))
    eof_rep = self._inspect_bytes(bytes(past_eof))
    self.assertEqual(eof_rep.exit_code, 2)
    self.assertTrue(any('Unexpected end of file' in e for e in eof_rep.errors))

    # Oversized _EE_INSPECTED_TAGS report count errors without decoding or
    # reporting bogus missing-tag errors.
    oversized_count = vc.MAX_FIELD_COUNT + 1
    min_file_size = oversized_count * 4
    oversized_entries = [
        (vc.TAG_IMAGE_WIDTH, vc.TIFF_LONG, 1, 256),
        (vc.TAG_IMAGE_LENGTH, vc.TIFF_LONG, 1, 256),
        (vc.TAG_BITS_PER_SAMPLE, vc.TIFF_SHORT, oversized_count, 0),
        (vc.TAG_TILE_WIDTH, vc.TIFF_SHORT, 1, 256),
        (vc.TAG_TILE_LENGTH, vc.TIFF_SHORT, 1, 256),
        (vc.TAG_TILE_OFFSETS, vc.TIFF_LONG, oversized_count, 0),
        (vc.TAG_JPEG_TABLES, vc.TIFF_UNDEFINED, oversized_count, 0),
        (vc.TAG_GDAL_METADATA, vc.TIFF_ASCII, oversized_count, 0),
    ]
    oversized_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    oversized_buf.extend(struct.pack('<H', len(oversized_entries)))
    for tag, ftype, cnt, val in oversized_entries:
      oversized_buf.extend(struct.pack('<HHII', tag, ftype, cnt, val))
    oversized_buf.extend(struct.pack('<I', 0))
    oversized_buf.extend(b'\x00' * (min_file_size - len(oversized_buf)))

    oversized_rep = self._inspect_bytes(bytes(oversized_buf))
    self.assertEqual(oversized_rep.exit_code, 2)
    for tag_id in (
        vc.TAG_BITS_PER_SAMPLE,
        vc.TAG_TILE_OFFSETS,
        vc.TAG_JPEG_TABLES,
        vc.TAG_GDAL_METADATA,
    ):
      self.assertTrue(
          any(
              f'Tag {tag_id} ' in e and '1,000,000' in e
              for e in oversized_rep.errors
          ),
          oversized_rep.errors,
      )
    self.assertFalse(
        any(
            "Required TIFF tag 'TileOffsets'" in e
            for e in oversized_rep.errors
        )
    )

  def test_overlapping_bits_per_sample_and_sample_format_bounded(self) -> None:
    # 63 IFDs sharing a 1M-entry BitsPerSample/SampleFormat payload (values >
    # 256, outside CPython's small-int cache) must stay bounded in memory and
    # JSON output.
    entry_count = vc.MAX_FIELD_COUNT
    num_ifds = vc.MAX_IFD_COUNT
    ifd_size = 2 + 2 * 12 + 4
    payload_offset = 8 + num_ifds * ifd_size
    buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    for i in range(num_ifds):
      next_off = 8 + (i + 1) * ifd_size if i + 1 < num_ifds else 0
      buf.extend(struct.pack('<H', 2))
      buf.extend(
          struct.pack(
              '<HHII',
              vc.TAG_BITS_PER_SAMPLE,
              vc.TIFF_SHORT,
              entry_count,
              payload_offset,
          )
      )
      buf.extend(
          struct.pack(
              '<HHII',
              vc.TAG_SAMPLE_FORMAT,
              vc.TIFF_SHORT,
              entry_count,
              payload_offset,
          )
      )
      buf.extend(struct.pack('<I', next_off))
    assert len(buf) == payload_offset
    buf.extend(struct.pack('<H', 500) * entry_count)

    path = _write_temp_tif(self.tmp, bytes(buf), name='bps_overlap.tif')
    tracemalloc.start()
    try:
      report = vc.inspect_cog(str(path))
      _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()

    self.assertEqual(report.exit_code, 2)
    self.assertEqual(len(report.data_overviews), num_ifds)
    for ov in report.data_overviews:
      self.assertEqual(len(ov.bits_per_sample), vc._MAX_REPORTED_TAG_VALUES)
      self.assertEqual(ov.bits_per_sample_count, entry_count)
      self.assertEqual(len(ov.sample_format), vc._MAX_REPORTED_TAG_VALUES)
      self.assertEqual(ov.sample_format_count, entry_count)
      self.assertTrue(all(v == 500 for v in ov.bits_per_sample))
    self.assertLess(peak_bytes, 25_000_000)

    serialized = json.dumps(vc._to_json_compatible(report))
    self.assertLess(len(serialized), 200_000)

    # Late non-uniformity past preview window and truncated messages across all
    # four tag-array formatting sites.
    ifd0_nonuniform = _make_ifd_tags(
        bits_per_sample=(8,) * 99 + (16,),
        sample_format=(1,) * 100,
    )
    rep_nonuniform = self._inspect_bytes(_build_tiff_bytes([ifd0_nonuniform]))
    self.assertFalse(rep_nonuniform.valid)
    nonuniform_errs = [
        e for e in rep_nonuniform.errors if 'All bands must have the same' in e
    ]
    self.assertEqual(len(nonuniform_errs), 1)
    self.assertIn('... (100 total)', nonuniform_errs[0])
    self.assertLess(len(nonuniform_errs[0]), 500)

    # Mask IFD with oversized BitsPerSample/SampleFormat.
    mask_many = _make_ifd_tags(
        width=256,
        height=256,
        compression=vc.COMPRESSION_ZLIB,
        photometric=vc.PHOTOMETRIC_TRANSPARENCY_MASK,
        new_subfile_type=vc.NEW_SUBFILE_TYPE_TRANSPARENCY,
        include_geo=False,
        bits_per_sample=(1,) * 40,
        sample_format=(1,) * 40,
    )
    rep_mask = self._inspect_bytes(
        _build_tiff_bytes([_make_ifd_tags(), mask_many])
    )
    mask_errs = [
        e for e in rep_mask.errors if 'Invalid internal transparency mask' in e
    ]
    self.assertEqual(len(mask_errs), 1)
    self.assertIn('... (40 total)', mask_errs[0])

    # Overview IFD with late non-uniform BitsPerSample.
    ov_nonuniform = _make_ifd_tags(
        width=128,
        height=128,
        tile_width=128,
        tile_height=128,
        include_geo=False,
        bits_per_sample=(8,) * 50 + (16,),
        sample_format=(1,) * 51,
    )
    rep_ov = self._inspect_bytes(
        _build_tiff_bytes([_make_ifd_tags(), ov_nonuniform])
    )
    ov_errs = [e for e in rep_ov.errors if 'uniform BitsPerSample' in e]
    self.assertEqual(len(ov_errs), 1)
    self.assertIn('... (51 total)', ov_errs[0])

    # ExtraSamples with alpha code after the preview window still warns and
    # truncates the formatted array.
    ifd0_extra = _make_ifd_tags(
        extra_tags=[(vc.TAG_EXTRA_SAMPLES, vc.TIFF_SHORT, (0,) * 60 + (2,))]
    )
    rep_extra = self._inspect_bytes(_build_tiff_bytes([ifd0_extra]))
    extra_warns = [w for w in rep_extra.warnings if 'ExtraSamples (338)' in w]
    self.assertEqual(len(extra_warns), 1)
    self.assertIn('... (61 total)', extra_warns[0])

  def test_parse_ifd_caps_tag_order_and_field_errors(self) -> None:
    cap = vc._MAX_ERRORS_PER_IFD

    # Exact cap emits no omission summary.
    exact_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    exact_buf.extend(struct.pack('<H', cap))
    for i in range(cap):
      exact_buf.extend(struct.pack('<HHII', 50000 + i, 99, 1, 0))
    exact_buf.extend(struct.pack('<I', 0))
    exact_rep = self._inspect_bytes(bytes(exact_buf))
    self.assertFalse(any('omitted' in e for e in exact_rep.errors))

    # Exceeding the cap truncates both tag_order_errors and field_errors and
    # appends one summary entry each (descending unique tags avoid
    # deduplication in OverviewValidation).
    total_entries = cap + 37
    many_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    many_buf.extend(struct.pack('<H', total_entries))
    for i in range(total_entries):
      many_buf.extend(struct.pack('<HHII', 50000 - i, 99, 1, 0))
    many_buf.extend(struct.pack('<I', 0))
    many_rep = self._inspect_bytes(bytes(many_buf))
    ov = many_rep.data_overviews[0]
    order_errs = [e for e in ov.errors if 'strictly ascending order' in e]
    unsupported_errs = [
        e for e in ov.errors if 'unsupported TIFF data type' in e
    ]
    self.assertEqual(len(order_errs), cap)
    self.assertEqual(len(unsupported_errs), cap)
    self.assertIn(
        f'IFD 0: ... {total_entries - 1 - cap} additional tag order error(s) '
        'omitted.',
        ov.errors,
    )
    self.assertIn(
        f'IFD 0: ... {total_entries - cap} additional field error(s) omitted.',
        ov.errors,
    )

    # is_oversized still takes effect even when field_errors is already full.
    oversized_count = vc.MAX_FIELD_COUNT + 1
    ov_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    ov_buf.extend(struct.pack('<H', cap + 1))
    for i in range(cap):
      ov_buf.extend(struct.pack('<HHII', 1 + i, 99, 1, 0))
    ov_buf.extend(
        struct.pack(
            '<HHII', vc.TAG_TILE_OFFSETS, vc.TIFF_LONG, oversized_count, 0
        )
    )
    ov_buf.extend(struct.pack('<I', 0))
    ov_buf.extend(b'\x00' * (oversized_count * 4 - len(ov_buf)))
    ov_rep = self._inspect_bytes(bytes(ov_buf))
    self.assertIn(
        'IFD 0: ... 1 additional field error(s) omitted.', ov_rep.errors
    )
    self.assertFalse(
        any("Required TIFF tag 'TileOffsets'" in e for e in ov_rep.errors)
    )

    # 63 IFDs each containing 1,000 unsupported-type entries stay bounded in
    # total error count and memory.
    num_ifds = vc.MAX_IFD_COUNT
    shared_entries = 1000
    chain_buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    per_ifd_bytes = 2 + shared_entries * 12 + 4
    shared_block = b''.join(
        struct.pack('<HHII', 50000 + j, 99, 1, 0) for j in range(shared_entries)
    )
    for i in range(num_ifds):
      next_off = 8 + (i + 1) * per_ifd_bytes if i + 1 < num_ifds else 0
      chain_buf.extend(struct.pack('<H', shared_entries))
      chain_buf.extend(shared_block)
      chain_buf.extend(struct.pack('<I', next_off))
    chain_path = _write_temp_tif(
        self.tmp, bytes(chain_buf), name='many_err.tif'
    )
    tracemalloc.start()
    try:
      chain_rep = vc.inspect_cog(str(chain_path))
      _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()
    self.assertEqual(chain_rep.exit_code, 2)
    self.assertLess(peak_bytes, 20_000_000)
    self.assertLess(len(chain_rep.errors), num_ifds * (cap + 20))

  def test_decode_first_ascii_string_and_memory_bound(self) -> None:
    self.assertEqual(vc._decode_first_ascii_string(b''), '')
    self.assertEqual(vc._decode_first_ascii_string(b'\x00\x00\x00'), '')
    self.assertEqual(
        vc._decode_first_ascii_string(b'\x00\x00hello\x00world\x00'), 'hello'
    )
    self.assertEqual(vc._decode_first_ascii_string(b'plain'), 'plain')
    self.assertEqual(vc._decode_first_ascii_string(b'caf\xc3\xa9\x00'), 'café')
    self.assertEqual(vc._decode_first_ascii_string(b'\xff\x00tail'), '\ufffd')

    # Millions of NUL-delimited substrings must not allocate per-substring strs.
    payload = b'aa\x00' * 1_000_000
    tracemalloc.start()
    try:
      decoded = vc._decode_first_ascii_string(payload)
      _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()
    self.assertEqual(decoded, 'aa')
    self.assertLess(peak_bytes, 15_000_000)

  def test_overlapping_tile_arrays_cached(self) -> None:
    # 63 IFDs sharing a single 50k-entry TileOffsets/TileByteCounts pair must
    # scan the payload pair only once via tile_scan_cache.
    entry_count = 50_000
    num_ifds = vc.MAX_IFD_COUNT
    ifd_size = 2 + 2 * 12 + 4
    payload_offset = 8 + num_ifds * ifd_size
    buf = bytearray(b'II' + struct.pack('<HI', 42, 8))
    for i in range(num_ifds):
      next_off = 8 + (i + 1) * ifd_size if i + 1 < num_ifds else 0
      buf.extend(struct.pack('<H', 2))
      buf.extend(
          struct.pack(
              '<HHII',
              vc.TAG_TILE_OFFSETS,
              vc.TIFF_LONG,
              entry_count,
              payload_offset,
          )
      )
      buf.extend(
          struct.pack(
              '<HHII',
              vc.TAG_TILE_BYTE_COUNTS,
              vc.TIFF_LONG,
              entry_count,
              payload_offset,
          )
      )
      buf.extend(struct.pack('<I', next_off))
    assert len(buf) == payload_offset
    buf.extend(struct.pack('<I', 0) * entry_count)

    path = _write_temp_tif(self.tmp, bytes(buf), name='tile_overlap.tif')
    with vc._BoundedHeaderReader(str(path)) as reader:
      parsed_ifds = []
      off = 8
      while off != 0:
        p = vc._parse_ifd(reader, len(parsed_ifds), off, '<', False)
        parsed_ifds.append(p)
        off = p.next_ifd_offset
      cache: dict[
          tuple[int, int, int, int, int, int], vc._TileArrayScanResult
      ] = {}
      for p in parsed_ifds:
        ov, _ = vc._validate_overview_ifd(
            p, '<', 8, None, None, None, None, len(buf), tile_scan_cache=cache
        )
        self.assertEqual(ov.tile_count, entry_count)
        self.assertEqual(ov.sparse_tile_count, entry_count)
      self.assertEqual(len(cache), 1)

  def test_geokey_nul_delimited_and_lazy_citation_errors(self) -> None:
    # Second NUL-delimited citation in GeoAsciiParamsTag passes cleanly.
    raw_ascii = b'UTM zone 10N|\x00Second citation|\x00'
    gk = _default_geokeys(
        extra_keys=[(1026, vc.TAG_GEO_ASCII_PARAMS, 16, 14)]
    )
    tif = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=gk,
            extra_tags=[(vc.TAG_GEO_ASCII_PARAMS, vc.TIFF_ASCII, raw_ascii)],
        )
    ])
    rep = self._inspect_bytes(tif)
    self.assertTrue(rep.valid, rep.errors)
    self.assertEqual(rep.warnings, ())

    # Out-of-bounds unread GTCitationGeoKey (1026) warns instead of failing.
    bad_cite_gk = _default_geokeys(
        extra_keys=[(1026, vc.TAG_GEO_ASCII_PARAMS, 10, 50)]
    )
    bad_cite_tif = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=bad_cite_gk,
            extra_tags=[
                (vc.TAG_GEO_ASCII_PARAMS, vc.TIFF_ASCII, b'short|\x00')
            ],
        )
    ])
    bad_cite_rep = self._inspect_bytes(bad_cite_tif)
    self.assertTrue(bad_cite_rep.valid, bad_cite_rep.errors)
    self.assertTrue(any('GeoKey 1026' in w for w in bad_cite_rep.warnings))

    # User-defined CRS with out-of-bounds PCSCitationGeoKey (3073) still fails.
    bad_pcs_gk = _default_geokeys(
        crs_code=vc.GEOKEY_USER_DEFINED,
        extra_keys=[(vc.GEOKEY_PCS_CITATION, vc.TAG_GEO_ASCII_PARAMS, 20, 50)],
    )
    bad_pcs_tif = _build_tiff_bytes([
        _make_ifd_tags(
            geokeys=bad_pcs_gk,
            extra_tags=[
                (vc.TAG_GEO_ASCII_PARAMS, vc.TIFF_ASCII, b'short|\x00')
            ],
        )
    ])
    bad_pcs_rep = self._inspect_bytes(bad_pcs_tif)
    self.assertFalse(bad_pcs_rep.valid)
    self.assertTrue(any('GeoKey 3073' in e for e in bad_pcs_rep.errors))

  def test_ifd0_errors_attached_and_samples_per_pixel_zero(self) -> None:
    # Missing CRS attaches to data_overviews[0] and formats as [FAIL] IFD 0.
    no_geo = _build_tiff_bytes([_make_ifd_tags(include_geo=False)])
    rep = self._inspect_bytes(no_geo)
    self.assertFalse(rep.valid)
    self.assertFalse(rep.data_overviews[0].valid)
    self.assertTrue(
        any('GeoKeyDirectoryTag' in e for e in rep.data_overviews[0].errors)
    )
    self.assertIn('[FAIL] IFD 0 (DATA)', vc._format_text_report(rep))

    # SamplesPerPixel=0 fails inside _validate_overview_ifd even when
    # ifd0_pixel_type is None.
    spp0 = _build_tiff_bytes([_make_ifd_tags(samples_per_pixel=0)])
    spp0_rep = self._inspect_bytes(spp0)
    self.assertFalse(spp0_rep.valid)
    self.assertFalse(spp0_rep.data_overviews[0].valid)
    self.assertTrue(
        any('SamplesPerPixel' in e for e in spp0_rep.data_overviews[0].errors)
    )

  def test_subifds_pointer_checked(self) -> None:
    # SubIFDs[0] pointing past 10 MB header budget fails.
    sub_oob = _build_tiff_bytes([
        _make_ifd_tags(
            extra_tags=[
                (vc.TAG_SUB_IFDS, vc.TIFF_LONG, (vc.MAX_HEADER_SIZE_BYTES + 8,))
            ]
        )
    ])
    oob_rep = self._inspect_bytes(sub_oob)
    self.assertFalse(oob_rep.valid)
    self.assertTrue(any('SubIFDs (330)' in e for e in oob_rep.errors))

    # SubIFDs[0] pointing past EOF fails.
    sub_eof = _build_tiff_bytes([
        _make_ifd_tags(extra_tags=[(vc.TAG_SUB_IFDS, vc.TIFF_LONG, (99_999,))])
    ])
    eof_rep = self._inspect_bytes(sub_eof)
    self.assertFalse(eof_rep.valid)
    self.assertTrue(any('SubIFDs (330)' in e for e in eof_rep.errors))

    # Valid in-budget SubIFDs[0] passes with advisory warning.
    sub_ok = _build_tiff_bytes([
        _make_ifd_tags(extra_tags=[(vc.TAG_SUB_IFDS, vc.TIFF_LONG, (8,))])
    ])
    ok_rep = self._inspect_bytes(sub_ok)
    self.assertTrue(ok_rep.valid, ok_rep.errors)
    self.assertTrue(any('SubIFDs (330)' in w for w in ok_rep.warnings))

  def test_tag_count_over_limit_short_circuits_downstream_errors(self) -> None:
    # Classic TIFF tag count is uint16 (max 65,535), so use BigTIFF.
    big_buf = b'MM' + struct.pack('>HHHQ', 43, 8, 0, 16)
    big_buf += struct.pack('>Q', vc.MAX_TAG_COUNT + 1)
    rep = self._inspect_bytes(big_buf)
    self.assertFalse(rep.valid)
    self.assertEqual(len(rep.errors), 1, rep.errors)
    self.assertIn(f'limit of {vc.MAX_TAG_COUNT}', rep.errors[0])


if __name__ == '__main__':
  unittest.main()
