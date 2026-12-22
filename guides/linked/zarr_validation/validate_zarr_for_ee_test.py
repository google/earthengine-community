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
"""Unit tests for validate_zarr_for_ee."""

from __future__ import annotations

import contextlib
import gzip
import http.server
import io
import json
import os
import pathlib
import struct
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import zlib

# Allow sibling module imports across direct python3 runs and hermetic test
# runners without modifying callers' working directories.
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
if _PACKAGE_DIR not in sys.path:
  sys.path.insert(0, _PACKAGE_DIR)

# pylint: disable=g-import-not-at-top
import validate_zarr_for_ee

# pylint: enable=g-import-not-at-top


def _make_array_node(
    shape: list[int],
    chunks: list[int],
    dims: list[str],
    *,
    dtype: str = '<f4',
    compressor: dict[str, object] | None = None,
    fill_value: object = None,
    order: str = 'C',
    filters: object = None,
    dimension_separator: str | None = None,
    extra_zattrs: dict[str, object] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
  zarray: dict[str, object] = {
      'zarr_format': 2,
      'shape': shape,
      'chunks': chunks,
      'dtype': dtype,
      'compressor': compressor,
      'fill_value': fill_value,
      'order': order,
      'filters': filters,
  }
  if dimension_separator is not None:
    zarray['dimension_separator'] = dimension_separator
  zattrs: dict[str, object] = {'_ARRAY_DIMENSIONS': dims}
  if extra_zattrs:
    zattrs.update(extra_zattrs)
  return zarray, zattrs


def _make_valid_store_metadata() -> dict[str, object]:
  data_zarray, data_zattrs = _make_array_node(
      [1, 64, 64],
      [1, 64, 64],
      ['time', 'lat', 'lon'],
      compressor={'id': 'zstd', 'level': 3},
  )
  lat_zarray, lat_zattrs = _make_array_node(
      [64], [64], ['lat'], dtype='<f8', compressor=None
  )
  lon_zarray, lon_zattrs = _make_array_node(
      [64], [64], ['lon'], dtype='<f8', compressor=None
  )
  return {
      'zarr_consolidated_format': 1,
      'metadata': {
          '.zgroup': {'zarr_format': 2},
          'temp/.zarray': data_zarray,
          'temp/.zattrs': data_zattrs,
          'lat/.zarray': lat_zarray,
          'lat/.zattrs': lat_zattrs,
          'lon/.zarray': lon_zarray,
          'lon/.zattrs': lon_zattrs,
      },
  }


def _default_coord_chunks() -> dict[str, bytes]:
  lat_bytes = struct.pack('<64d', *[float(i) for i in range(64)])
  lon_bytes = struct.pack('<64d', *[float(i) for i in range(64)])
  return {'lat': lat_bytes, 'lon': lon_bytes}


def _write_local_store(
    root: pathlib.Path,
    zmetadata: dict[str, object],
    *,
    coord_chunks: dict[str, bytes] | None = None,
) -> pathlib.Path:
  store = root / 'store.zarr'
  store.mkdir(parents=True, exist_ok=True)
  (store / '.zmetadata').write_text(json.dumps(zmetadata), encoding='utf-8')
  if coord_chunks:
    for coord_name, payload in coord_chunks.items():
      coord_dir = store / coord_name
      coord_dir.mkdir(parents=True, exist_ok=True)
      (coord_dir / '0').write_bytes(payload)
  return store


def _make_blosc_memcpy_chunk(
    payload: bytes,
    *,
    cname_code: int = 1,
    typesize: int = 8,
    extra_flags: int = 0,
    nbytes: int | None = None,
    blocksize: int | None = None,
    cbytes: int | None = None,
) -> bytes:
  actual_nbytes = len(payload) if nbytes is None else nbytes
  actual_blocksize = max(1, len(payload)) if blocksize is None else blocksize
  actual_cbytes = (16 + len(payload)) if cbytes is None else cbytes
  flags = (cname_code << 5) | 0x02 | extra_flags
  header = struct.pack(
      '<BBBBIII',
      2,
      1,
      flags,
      typesize,
      actual_nbytes,
      actual_blocksize,
      actual_cbytes,
  )
  return header + payload


def _build_fake_google_modules(
    *,
    auth_error_kind: str | None = None,
    bucket_error_kind: str | None = None,
    blob_error_kind: str | None = None,
    blob_obj: object | None = None,
    blobs_by_name: dict[str, object] | None = None,
    bucket_location: str = 'US',
    bucket_data_locations: list[str] | None = None,
    auth_calls: list[object] | None = None,
    client_calls: list[tuple[object, object]] | None = None,
    bucket_calls: list[str] | None = None,
) -> dict[str, types.ModuleType]:
  """Constructs minimal fake google.auth / google.cloud modules for tests."""

  class FakeGoogleAuthError(Exception):
    pass

  class FakeDefaultCredentialsError(FakeGoogleAuthError):
    pass

  class FakeRefreshError(FakeGoogleAuthError):
    pass

  class FakeGoogleCloudError(Exception):
    pass

  class FakeNotFoundError(FakeGoogleCloudError):
    pass

  class FakeForbiddenError(FakeGoogleCloudError):
    pass

  class FakeUnauthorizedError(FakeGoogleCloudError):
    pass

  class FakeRequestRangeNotSatisfiableError(FakeGoogleCloudError):
    pass

  err_map: dict[str, type[Exception]] = {
      'DefaultCredentialsError': FakeDefaultCredentialsError,
      'RefreshError': FakeRefreshError,
      'NotFound': FakeNotFoundError,
      'Forbidden': FakeForbiddenError,
      'Unauthorized': FakeUnauthorizedError,
      'RequestRangeNotSatisfiable': FakeRequestRangeNotSatisfiableError,
  }

  class FakeBucket:

    def __init__(self) -> None:
      self.location = bucket_location
      self.data_locations = bucket_data_locations

    def get_blob(self, blob_name: str) -> object | None:
      if blob_error_kind is not None:
        raise err_map[blob_error_kind](blob_error_kind)
      if blobs_by_name is not None:
        return blobs_by_name.get(blob_name)
      return blob_obj

  class FakeClient:

    def __init__(self, project: object = None, credentials: object = None):
      if client_calls is not None:
        client_calls.append((project, credentials))

    def get_bucket(self, bucket_name: str) -> FakeBucket:
      if bucket_calls is not None:
        bucket_calls.append(bucket_name)
      if bucket_error_kind is not None:
        raise err_map[bucket_error_kind](bucket_error_kind)
      return FakeBucket()

  def fake_default() -> tuple[object, str]:
    if auth_calls is not None:
      auth_calls.append('default')
    if auth_error_kind is not None:
      raise err_map[auth_error_kind](auth_error_kind)
    return object(), 'default-proj'

  auth_exceptions = types.ModuleType('google.auth.exceptions')
  setattr(auth_exceptions, 'GoogleAuthError', FakeGoogleAuthError)
  setattr(
      auth_exceptions, 'DefaultCredentialsError', FakeDefaultCredentialsError
  )
  setattr(auth_exceptions, 'RefreshError', FakeRefreshError)

  auth_mod = types.ModuleType('google.auth')
  setattr(auth_mod, 'default', fake_default)
  setattr(auth_mod, 'exceptions', auth_exceptions)

  cloud_exceptions = types.ModuleType('google.cloud.exceptions')
  setattr(cloud_exceptions, 'GoogleCloudError', FakeGoogleCloudError)
  setattr(cloud_exceptions, 'NotFound', FakeNotFoundError)
  setattr(cloud_exceptions, 'Forbidden', FakeForbiddenError)
  setattr(cloud_exceptions, 'Unauthorized', FakeUnauthorizedError)
  setattr(
      cloud_exceptions,
      'RequestRangeNotSatisfiable',
      FakeRequestRangeNotSatisfiableError,
  )

  storage_mod = types.ModuleType('google.cloud.storage')
  setattr(storage_mod, 'Client', FakeClient)

  cloud_mod = types.ModuleType('google.cloud')
  setattr(cloud_mod, 'exceptions', cloud_exceptions)
  setattr(cloud_mod, 'storage', storage_mod)

  google_pkg = types.ModuleType('google')
  setattr(google_pkg, 'auth', auth_mod)
  setattr(google_pkg, 'cloud', cloud_mod)

  return {
      'google': google_pkg,
      'google.auth': auth_mod,
      'google.auth.exceptions': auth_exceptions,
      'google.cloud': cloud_mod,
      'google.cloud.exceptions': cloud_exceptions,
      'google.cloud.storage': storage_mod,
  }


class ResolveUrisTest(unittest.TestCase):

  def test_store_root_and_zmetadata(self) -> None:
    root = validate_zarr_for_ee.resolve_zarr_uris('gs://my-bucket/test.zarr/')
    self.assertEqual(root.store_uri, 'gs://my-bucket/test.zarr')
    self.assertEqual(root.zmetadata_uri, 'gs://my-bucket/test.zarr/.zmetadata')
    self.assertIsNone(root.variable)
    self.assertIsNone(root.zarray_uri)

    zmeta = validate_zarr_for_ee.resolve_zarr_uris(
        'gs://my-bucket/test.zarr/.zmetadata', variable='temp'
    )
    self.assertEqual(zmeta.store_uri, 'gs://my-bucket/test.zarr')
    self.assertEqual(zmeta.variable, 'temp')
    self.assertEqual(zmeta.zarray_uri, 'gs://my-bucket/test.zarr/temp/.zarray')

    bare_zmeta = validate_zarr_for_ee.resolve_zarr_uris('.zmetadata')
    self.assertEqual(bare_zmeta.store_uri, '.')
    self.assertEqual(bare_zmeta.zmetadata_uri, '.zmetadata')

  def test_zarray_infers_variable_or_prefers_flag(self) -> None:
    resolved = validate_zarr_for_ee.resolve_zarr_uris(
        'gs://my-bucket/test.zarr/precip/.zarray'
    )
    self.assertEqual(resolved.store_uri, 'gs://my-bucket/test.zarr')
    self.assertEqual(resolved.variable, 'precip')
    self.assertEqual(
        resolved.zarray_uri, 'gs://my-bucket/test.zarr/precip/.zarray'
    )

    explicit = validate_zarr_for_ee.resolve_zarr_uris(
        'gs://my-bucket/test.zarr/precip/.zarray', variable='temp'
    )
    self.assertEqual(explicit.variable, 'temp')
    self.assertEqual(
        explicit.zarray_uri, 'gs://my-bucket/test.zarr/temp/.zarray'
    )

    presigned = validate_zarr_for_ee.resolve_zarr_uris(
        'https://example.com/store.zarr?token=abc#frag', variable='temp'
    )
    self.assertEqual(
        presigned.store_uri, 'https://example.com/store.zarr?token=abc'
    )
    self.assertEqual(
        presigned.zmetadata_uri,
        'https://example.com/store.zarr/.zmetadata?token=abc',
    )
    self.assertEqual(
        presigned.zarray_uri,
        'https://example.com/store.zarr/temp/.zarray?token=abc',
    )

    encoded_var = validate_zarr_for_ee.resolve_zarr_uris(
        'https://example.com/store.zarr/my%20var/.zarray?sig=1'
    )
    self.assertEqual(encoded_var.variable, 'my var')
    self.assertEqual(
        encoded_var.zmetadata_uri,
        'https://example.com/store.zarr/.zmetadata?sig=1',
    )
    self.assertEqual(
        encoded_var.zarray_uri,
        'https://example.com/store.zarr/my%20var/.zarray?sig=1',
    )

    local_var = validate_zarr_for_ee.resolve_zarr_uris(
        '/path/to/store.zarr/precip/.zarray'
    )
    self.assertEqual(local_var.store_uri, '/path/to/store.zarr')
    self.assertEqual(local_var.variable, 'precip')
    self.assertEqual(local_var.zmetadata_uri, '/path/to/store.zarr/.zmetadata')
    self.assertEqual(local_var.zarray_uri, '/path/to/store.zarr/precip/.zarray')

    rel_var = validate_zarr_for_ee.resolve_zarr_uris('./precip/.zarray')
    self.assertEqual(rel_var.store_uri, '.')
    self.assertEqual(rel_var.variable, 'precip')
    self.assertEqual(rel_var.zmetadata_uri, './.zmetadata')
    self.assertEqual(rel_var.zarray_uri, './precip/.zarray')

  def test_malformed_uris_raise_and_exit_code_1(self) -> None:
    for bad_uri in (
        '',
        '   ',
        '/',
        'gs://',
        'http://',
        'https://',
        'gs://.zmetadata',
        'http://.zmetadata',
        'gs:///foo/.zarray',
        'gs://my-bucket/.zarray',
        'https://example.com/.zarray',
        'https://example.com//.zarray',
        'file:///tmp/store.zarr',
        's3://bucket/store.zarr',
        'var/.zarray',
        '/var/.zarray',
        '//var/.zarray',
        '/path/to/store.zarr//.zarray',
        'store.zarr//.zarray',
        '.zarray',
    ):
      with self.subTest(uri=bad_uri):
        with self.assertRaises(ValueError):
          validate_zarr_for_ee.resolve_zarr_uris(bad_uri)

    with self.assertRaises(ValueError):
      validate_zarr_for_ee.resolve_zarr_uris(
          '/path/to/store.zarr//.zarray', variable='temp'
      )

    for runtime_bad_uri in ('gs://', 'file:///tmp/store.zarr'):
      report = validate_zarr_for_ee.inspect_zarr_store(runtime_bad_uri)
      self.assertFalse(report.valid)
      self.assertEqual(report.exit_code, 1)


class ParseDtypeTest(unittest.TestCase):

  def test_supported_dtypes(self) -> None:
    cases = [
        ('|u1', 'uint8', 1, '>B'),
        ('<u2', 'uint16', 2, '<H'),
        ('>u4', 'uint32', 4, '>I'),
        ('|i1', 'int8', 1, '>b'),
        ('<i2', 'int16', 2, '<h'),
        ('>i4', 'int32', 4, '>i'),
        ('<i8', 'int64', 8, '<q'),
        ('<f4', 'float', 4, '<f'),
        ('>f8', 'double', 8, '>d'),
    ]
    for zarr_dtype, ee_type, itemsize, struct_fmt in cases:
      with self.subTest(dtype=zarr_dtype):
        info = validate_zarr_for_ee.parse_zarr_dtype(zarr_dtype)
        self.assertTrue(info.valid)
        self.assertEqual(info.ee_type, ee_type)
        self.assertEqual(info.itemsize, itemsize)
        self.assertEqual(info.struct_format, struct_fmt)

  def test_rejected_dtypes(self) -> None:
    for bad_dtype in ('<u8', '<f2', '|b1', '|i4', '>u2_extra', 123, '!f4'):
      with self.subTest(dtype=bad_dtype):
        info = validate_zarr_for_ee.parse_zarr_dtype(bad_dtype)
        self.assertFalse(info.valid)
        self.assertIsNotNone(info.error)


class HierarchyAndArrayValidationTest(unittest.TestCase):

  def test_valid_hierarchy_and_filters_empty_list_rejected(self) -> None:
    zmeta = _make_valid_store_metadata()
    errors, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    self.assertEqual(errors, [])
    self.assertIn('temp', nodes)

    report = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertTrue(report.valid, report.errors)

    temp_zarray = nodes['temp']['zarray']
    assert isinstance(temp_zarray, dict)
    temp_zarray['filters'] = []
    bad_filters = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertFalse(bad_filters.valid)
    self.assertTrue(
        any('even [] is rejected' in err for err in bad_filters.errors)
    )

  def test_root_zattrs_must_be_object_and_nan_json_rejected(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    metadata['.zattrs'] = ['invalid', 'list']
    errors, _ = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    self.assertTrue(any("Root '.zattrs'" in e for e in errors))

    with tempfile.TemporaryDirectory() as tmpdir:
      store = pathlib.Path(tmpdir) / 'nan.zarr'
      store.mkdir()
      (store / '.zmetadata').write_text(
          '{"zarr_consolidated_format": 1, "metadata": {".zgroup": '
          '{"zarr_format": 2}, "a/.zarray": {"fill_value": NaN}}}',
          encoding='utf-8',
      )
      report = validate_zarr_for_ee.inspect_zarr_store(str(store))
      self.assertFalse(report.valid)
      self.assertEqual(report.exit_code, 2)
      self.assertTrue(
          any('Non-standard JSON constant' in e for e in report.errors)
      )

  def test_nesting_depth_limit_and_group_checks(self) -> None:
    zmeta = _make_valid_store_metadata()
    nested: dict[str, object] = {'leaf': 1}
    for _ in range(9):
      nested = {'inner': nested}
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    temp_zattrs = metadata['temp/.zattrs']
    assert isinstance(temp_zattrs, dict)
    temp_zattrs['_nested'] = nested
    metadata['subgroup/.zgroup'] = {'zarr_format': 2}
    metadata['temp/sub/.zarray'] = metadata['lat/.zarray']
    errors, _ = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    self.assertTrue(any('Nesting limit of 10 exceeded' in e for e in errors))
    self.assertTrue(any('nested group node' in e for e in errors))
    self.assertTrue(any('cannot have child nodes' in e for e in errors))

  def test_traversal_and_malformed_metadata_paths_rejected_without_reads(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    coord_schema = metadata['lat/.zarray']
    temp_zattrs = metadata['temp/.zattrs']
    assert isinstance(temp_zattrs, dict)
    temp_zattrs['_ARRAY_DIMENSIONS'] = ['..', 'lon']
    for bad_key in (
        '../.zarray',
        './.zarray',
        '/.zarray',
        'a//b/.zarray',
        'bad\\dir/.zarray',
        'temp/.zarray\n',
        'lat\x00bad/.zarray',
    ):
      metadata[bad_key] = coord_schema

    errors, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    for bad_key in (
        '../.zarray',
        './.zarray',
        '/.zarray',
        'a//b/.zarray',
        'bad\\dir/.zarray',
        'temp/.zarray\n',
        'lat\x00bad/.zarray',
    ):
      self.assertTrue(any(repr(bad_key) in e for e in errors), repr(bad_key))
    self.assertNotIn('..', nodes)
    self.assertNotIn('.', nodes)
    self.assertNotIn('', nodes)
    self.assertNotIn('lat\x00bad', nodes)

    with tempfile.TemporaryDirectory() as tmpdir:
      root = pathlib.Path(tmpdir)
      # Place a decoy chunk '0' outside the store directory; inspection must
      # never traverse to it via '../0'.
      (root / '0').write_bytes(
          struct.pack('<64d', *[float(i) for i in range(64)])
      )
      store = _write_local_store(root / 'store.zarr', zmeta)
      with mock.patch.object(
          validate_zarr_for_ee,
          '_decode_coordinate_chunk0',
          wraps=validate_zarr_for_ee._decode_coordinate_chunk0,
      ) as decode_spy:
        report = validate_zarr_for_ee.inspect_zarr_store(str(store))
      self.assertFalse(report.valid)
      self.assertEqual(report.exit_code, 2)
      called_coords = [call.args[1] for call in decode_spy.call_args_list]
      self.assertNotIn('..', called_coords)
      self.assertNotIn('.', called_coords)
      self.assertNotIn('', called_coords)
      self.assertNotIn('lat\x00bad', called_coords)

    for bad_coord_name in ('..', 'lat\x00bad'):
      bad_coord = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store',
          bad_coord_name,
          {'dtype': '<f8', 'shape': [64], 'chunks': [64]},
      )
      self.assertFalse(bad_coord.decoded)
      self.assertIsNotNone(bad_coord.error)
      self.assertIn('Invalid coordinate array name', bad_coord.error)

    with self.assertRaisesRegex(RuntimeError, 'Failed to read local file'):
      validate_zarr_for_ee._read_local_bytes('bad\x00path', 10)

  def test_malformed_types_do_not_crash_with_type_error(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    temp_zarray = metadata['temp/.zarray']
    assert isinstance(temp_zarray, dict)
    temp_zarray['dimension_separator'] = ['not', 'a', 'str']
    temp_zarray['shape'] = 128
    temp_zarray['chunks'] = {'bad': 64}
    lat_zarray = metadata['lat/.zarray']
    assert isinstance(lat_zarray, dict)
    lat_zarray['shape'] = [2**40]
    lat_zarray['chunks'] = [64]

    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(pathlib.Path(tmpdir), zmeta)
      report = validate_zarr_for_ee.inspect_zarr_store(
          str(store), decode_coordinates=False
      )
    self.assertFalse(report.valid)
    self.assertEqual(report.exit_code, 2)
    self.assertTrue(any('dimension_separator' in e for e in report.errors))
    self.assertTrue(any('32-bit integers' in e for e in report.errors))

  def test_blosc_variants_and_one_byte_autoshuffle_warning(self) -> None:
    zmeta = _make_valid_store_metadata()
    _, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)

    temp_zarray = nodes['temp']['zarray']
    assert isinstance(temp_zarray, dict)
    temp_zarray['compressor'] = {
        'id': 'blosc',
        'cname': 'blosclz',
        'shuffle': 2,
    }
    res_bad = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertFalse(res_bad.valid)
    self.assertTrue(any('blosclz' in e for e in res_bad.errors))
    self.assertTrue(any('shuffle=2' in e for e in res_bad.errors))

    temp_zarray['dtype'] = '|u1'
    temp_zarray['compressor'] = {
        'id': 'blosc',
        'cname': 'lz4',
        'shuffle': -1,
    }
    res_warn = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertTrue(res_warn.valid, res_warn.errors)
    self.assertTrue(any('shuffle=-1' in w for w in res_warn.warnings))

  def test_zattrs_data_vs_coordinate_and_fill_and_plane_warnings(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    temp_zarray = metadata['temp/.zarray']
    temp_zattrs = metadata['temp/.zattrs']
    lat_zattrs = metadata['lat/.zattrs']
    assert isinstance(temp_zarray, dict)
    assert isinstance(temp_zattrs, dict)
    assert isinstance(lat_zattrs, dict)

    temp_zarray['dtype'] = '<i8'
    temp_zarray['fill_value'] = (2**53) + 1
    temp_zarray['shape'] = [65, 64, 64]
    temp_zattrs[''] = 'empty'
    temp_zattrs['bad.key'] = 'dot'
    temp_zattrs['system:index'] = 42
    temp_zattrs['scale_factor'] = 0.01
    # Dotted attributes on coordinate arrays are allowed by Earth Engine.
    lat_zattrs['units.cf'] = 'degrees_north'

    _, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    coord_res = validate_zarr_for_ee.validate_array_node(
        'lat', nodes['lat'], nodes, is_coordinate=True
    )
    self.assertTrue(coord_res.valid, coord_res.errors)

    res = validate_zarr_for_ee.validate_array_node('temp', nodes['temp'], nodes)
    self.assertFalse(res.valid)
    self.assertTrue(any("Invalid property name ''" in e for e in res.errors))
    self.assertTrue(
        any("Invalid property name 'bad.key'" in e for e in res.errors)
    )
    self.assertTrue(any('system:index' in e for e in res.errors))
    self.assertFalse(any('units.cf' in e for e in res.errors))
    self.assertTrue(any('exceeds 2^53' in w for w in res.warnings))
    self.assertTrue(any('fill_value=' in w for w in res.warnings))
    self.assertTrue(any('scale_factor=0.01' in w for w in res.warnings))
    self.assertTrue(any('chunk planes' in w for w in res.warnings))

  def test_high_rank_budget_large_int_fill_and_dotted_band_name(self) -> None:
    # 500-dim shape exceeding MAX_RANK must exit early without formatting a
    # >4300-digit total_chunks integer, and >=2**1024 int fill_value must not
    # raise OverflowError in math.isfinite().
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    hr_zarray, hr_zattrs = _make_array_node(
        [2_000_000_000] * 500, [1] * 500, ['d'] * 500
    )
    metadata['highrank/.zarray'] = hr_zarray
    metadata['highrank/.zattrs'] = hr_zattrs

    temp_zarray = metadata['temp/.zarray']
    assert isinstance(temp_zarray, dict)
    temp_zarray['dtype'] = '<i8'
    temp_zarray['fill_value'] = 10**400

    # Dotted data array names fail EE band validation, whereas dotted
    # coordinate array names are permitted.
    metadata['temp.v2/.zarray'] = metadata['temp/.zarray']
    metadata['temp.v2/.zattrs'] = {'_ARRAY_DIMENSIONS': ['time', 'lat', 'lon']}
    metadata['lat.1/.zarray'] = metadata['lat/.zarray']
    metadata['lat.1/.zattrs'] = {'_ARRAY_DIMENSIONS': ['lat.1']}
    temp_zattrs = metadata['temp/.zattrs']
    assert isinstance(temp_zattrs, dict)
    temp_zattrs['_ARRAY_DIMENSIONS'] = ['time', 'lat.1', 'lon']

    _, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    res_high = validate_zarr_for_ee.validate_array_node(
        'highrank', nodes['highrank'], nodes
    )
    self.assertFalse(res_high.valid)
    self.assertTrue(
        any('may define at most 10 dimensions' in e for e in res_high.errors)
    )

    res_temp = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertTrue(res_temp.valid, res_temp.errors)
    self.assertTrue(any('exceeds 2^53' in w for w in res_temp.warnings))

    res_dotted = validate_zarr_for_ee.validate_array_node(
        'temp.v2', nodes['temp.v2'], nodes
    )
    self.assertFalse(res_dotted.valid)
    self.assertTrue(
        any("Invalid band name 'temp.v2'" in e for e in res_dotted.errors)
    )

    nodes['temp']['zarray']['fill_value'] = True
    res_bool = validate_zarr_for_ee.validate_array_node(
        'temp', nodes['temp'], nodes
    )
    self.assertFalse(res_bool.valid)
    self.assertTrue(
        any(
            "'fill_value' must be a finite number" in e for e in res_bool.errors
        )
    )

  def test_spatial_chunk_minimums_and_coordinate_shape_checks(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    temp_zarray = metadata['temp/.zarray']
    lat_zarray = metadata['lat/.zarray']
    assert isinstance(temp_zarray, dict)
    assert isinstance(lat_zarray, dict)
    temp_zarray['chunks'] = [1, 32, 64]
    lat_zarray['shape'] = [16]
    lat_zarray['chunks'] = [16]

    _, nodes = validate_zarr_for_ee.validate_hierarchy_and_root(zmeta)
    res = validate_zarr_for_ee.validate_array_node('temp', nodes['temp'], nodes)
    self.assertFalse(res.valid)
    self.assertTrue(any('Spatial chunk dimensions' in e for e in res.errors))
    self.assertTrue(any('has length 16, expected 64' in e for e in res.errors))


class GcsReaderAndLocationTest(unittest.TestCase):

  def test_extract_and_validate_gcs_locations(self) -> None:
    dual_region = types.SimpleNamespace(
        data_locations=['US-CENTRAL1', 'US-EAST1'],
        location='US',
    )
    self.assertEqual(
        validate_zarr_for_ee._extract_gcs_locations(dual_region),
        ('US-CENTRAL1', 'US-EAST1'),
    )
    self.assertTrue(
        validate_zarr_for_ee._is_valid_gcs_locations(
            ('US-CENTRAL1', 'US-EAST1')
        )
    )

    plus_dual = types.SimpleNamespace(data_locations=None, location='nam4')
    self.assertEqual(
        validate_zarr_for_ee._extract_gcs_locations(plus_dual), ('NAM4',)
    )
    self.assertTrue(validate_zarr_for_ee._is_valid_gcs_locations(('NAM4',)))

    eu_bucket = types.SimpleNamespace(data_locations=None, location='EU')
    self.assertFalse(
        validate_zarr_for_ee._is_valid_gcs_locations(
            validate_zarr_for_ee._extract_gcs_locations(eu_bucket)
        )
    )

  def test_inspect_gcs_rejects_unsupported_bucket_location(self) -> None:
    zmeta_bytes = json.dumps(_make_valid_store_metadata()).encode('utf-8')
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(zmeta_bytes, ('EU',)),
    ):
      report = validate_zarr_for_ee.inspect_zarr_store(
          'gs://eu-bucket/store.zarr',
          decode_coordinates=False,
      )
    self.assertFalse(report.valid)
    self.assertEqual(report.exit_code, 2)
    self.assertEqual(report.bucket_locations, ('EU',))
    self.assertTrue(
        any('not supported by Earth Engine' in e for e in report.errors)
    )

  def test_read_gcs_bytes_paths_zero_size_404_and_auth(self) -> None:
    zero_blob = types.SimpleNamespace(size=0)
    mods_zero = _build_fake_google_modules(
        blob_obj=zero_blob, bucket_location='NAM4'
    )
    with mock.patch.dict(sys.modules, mods_zero):
      data, locs = validate_zarr_for_ee._read_gcs_bytes(
          'gs://bkt/store.zarr/.zmetadata', 100
      )
    self.assertEqual(data, b'')
    self.assertEqual(locs, ('NAM4',))

    mods_missing_blob = _build_fake_google_modules(blob_obj=None)
    with mock.patch.dict(sys.modules, mods_missing_blob):
      with self.assertRaises(FileNotFoundError):
        validate_zarr_for_ee._read_gcs_bytes('gs://bkt/missing', 100)

    mods_bad_bkt = _build_fake_google_modules(bucket_error_kind='NotFound')
    with mock.patch.dict(sys.modules, mods_bad_bkt):
      with self.assertRaisesRegex(RuntimeError, 'GCS bucket not found'):
        validate_zarr_for_ee._read_gcs_bytes('gs://no-bkt/obj', 100)

    mods_refresh = _build_fake_google_modules(bucket_error_kind='RefreshError')
    with mock.patch.dict(sys.modules, mods_refresh):
      with self.assertRaisesRegex(RuntimeError, 'expired'):
        validate_zarr_for_ee._read_gcs_bytes('gs://bkt/obj', 100)

    mods_adc = _build_fake_google_modules(
        auth_error_kind='DefaultCredentialsError'
    )
    with mock.patch.dict(sys.modules, mods_adc):
      with self.assertRaisesRegex(RuntimeError, 'ADC'):
        validate_zarr_for_ee._read_gcs_bytes('gs://bkt/obj', 100)

    mods_forbidden = _build_fake_google_modules(bucket_error_kind='Forbidden')
    with mock.patch.dict(sys.modules, mods_forbidden):
      with self.assertRaisesRegex(RuntimeError, 'bucketViewer'):
        validate_zarr_for_ee._read_gcs_bytes('gs://bkt/obj', 100)

    recorded_ranges: list[tuple[int, int]] = []

    def fake_download_as_bytes(*, start: int, end: int) -> bytes:
      recorded_ranges.append((start, end))
      return b'{"ok": true}'

    client_calls: list[tuple[object, object]] = []
    good_blob = types.SimpleNamespace(
        size=2048, download_as_bytes=fake_download_as_bytes
    )
    mods_good = _build_fake_google_modules(
        blob_obj=good_blob,
        bucket_location='US-CENTRAL1',
        client_calls=client_calls,
    )
    with mock.patch.dict(sys.modules, mods_good):
      data, locs = validate_zarr_for_ee._read_gcs_bytes(
          'gs://bkt/store.zarr/.zmetadata', 100
      )
      validate_zarr_for_ee._read_gcs_bytes(
          'gs://bkt/store.zarr/.zmetadata', 100, project='custom-proj'
      )
    self.assertEqual(data, b'{"ok": true}')
    self.assertEqual(locs, ('US-CENTRAL1',))
    self.assertEqual(recorded_ranges, [(0, 99), (0, 99)])
    self.assertEqual(client_calls[0][0], 'default-proj')
    self.assertEqual(client_calls[1][0], 'custom-proj')

  def test_inspect_gcs_store_caches_client_and_bucket_across_reads(
      self,
  ) -> None:
    zmeta_bytes = json.dumps(_make_valid_store_metadata()).encode('utf-8')
    coord_chunks = _default_coord_chunks()

    def make_blob(payload: bytes) -> object:
      return types.SimpleNamespace(
          size=len(payload),
          download_as_bytes=lambda *, start, end: payload[start : end + 1],
      )

    auth_calls: list[object] = []
    client_calls: list[tuple[object, object]] = []
    bucket_calls: list[str] = []
    mods = _build_fake_google_modules(
        blobs_by_name={
            'store.zarr/.zmetadata': make_blob(zmeta_bytes),
            'store.zarr/lat/0': make_blob(coord_chunks['lat']),
            'store.zarr/lon/0': make_blob(coord_chunks['lon']),
        },
        bucket_location='US',
        auth_calls=auth_calls,
        client_calls=client_calls,
        bucket_calls=bucket_calls,
    )
    with mock.patch.dict(sys.modules, mods):
      report = validate_zarr_for_ee.inspect_zarr_store(
          'gs://bkt/store.zarr', project='billing-proj'
      )
    self.assertTrue(report.valid, report.errors)
    self.assertEqual(report.exit_code, 0)
    self.assertEqual(len(auth_calls), 1)
    self.assertEqual(len(client_calls), 1)
    self.assertEqual(client_calls[0][0], 'billing-proj')
    self.assertEqual(bucket_calls, ['bkt'])


class HttpReaderTest(unittest.TestCase):

  def test_http_200_404_and_416_zero_byte(self) -> None:
    zmeta_bytes = json.dumps(_make_valid_store_metadata()).encode('utf-8')
    coord_chunks = _default_coord_chunks()

    encoded_zmeta = _make_valid_store_metadata()
    encoded_meta = encoded_zmeta['metadata']
    assert isinstance(encoded_meta, dict)
    encoded_meta['lat#1/.zarray'] = encoded_meta.pop('lat/.zarray')
    encoded_meta['lat#1/.zattrs'] = encoded_meta.pop('lat/.zattrs')
    encoded_meta['lon?x=1/.zarray'] = encoded_meta.pop('lon/.zarray')
    encoded_meta['lon?x=1/.zattrs'] = encoded_meta.pop('lon/.zattrs')
    encoded_meta['temp dev/.zarray'] = encoded_meta.pop('temp/.zarray')
    encoded_attrs = encoded_meta.pop('temp/.zattrs')
    assert isinstance(encoded_attrs, dict)
    encoded_attrs['_ARRAY_DIMENSIONS'] = ['time', 'lat#1', 'lon?x=1']
    encoded_meta['temp dev/.zattrs'] = encoded_attrs

    routes: dict[str, tuple[int, bytes, dict[str, str]]] = {
        '/store.zarr/.zmetadata': (200, zmeta_bytes, {}),
        '/store.zarr/lat/0': (200, coord_chunks['lat'], {}),
        '/store.zarr/lon/0': (200, coord_chunks['lon'], {}),
        '/presigned.zarr/.zmetadata?token=abc': (
            200,
            json.dumps(encoded_zmeta).encode('utf-8'),
            {},
        ),
        '/presigned.zarr/lat%231/0?token=abc': (200, coord_chunks['lat'], {}),
        '/presigned.zarr/lon%3Fx%3D1/0?token=abc': (
            200,
            coord_chunks['lon'],
            {},
        ),
        '/empty/.zmetadata': (416, b'', {'Content-Range': 'bytes */0'}),
        '/boom/.zmetadata': (500, b'err', {}),
        '/probe_err/zarr.json': (500, b'err', {}),
    }

    class Handler(http.server.BaseHTTPRequestHandler):

      # pylint: disable-next=invalid-name  # BaseHTTPRequestHandler dispatch.
      def do_GET(self) -> None:
        if self.path not in routes:
          self.send_response(404)
          self.end_headers()
          return
        code, body, headers = routes[self.path]
        self.send_response(code)
        for key, val in headers.items():
          self.send_header(key, val)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
          self.wfile.write(body)

      def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      base = f'http://127.0.0.1:{server.server_port}'
      ok_report = validate_zarr_for_ee.inspect_zarr_store(f'{base}/store.zarr')
      self.assertTrue(ok_report.valid, ok_report.errors)
      self.assertEqual(ok_report.exit_code, 0)

      missing_report = validate_zarr_for_ee.inspect_zarr_store(
          f'{base}/missing.zarr'
      )
      self.assertEqual(missing_report.exit_code, 2)

      empty_report = validate_zarr_for_ee.inspect_zarr_store(f'{base}/empty')
      self.assertEqual(empty_report.exit_code, 2)
      self.assertTrue(any('Error parsing' in e for e in empty_report.errors))

      err_report = validate_zarr_for_ee.inspect_zarr_store(f'{base}/boom')
      self.assertEqual(err_report.exit_code, 1)

      probe_err_report = validate_zarr_for_ee.inspect_zarr_store(
          f'{base}/probe_err'
      )
      self.assertEqual(probe_err_report.exit_code, 1)

      presigned_report = validate_zarr_for_ee.inspect_zarr_store(
          f'{base}/presigned.zarr/temp%20dev/.zarray?token=abc#frag'
      )
      self.assertTrue(presigned_report.valid, presigned_report.errors)
      self.assertEqual(presigned_report.exit_code, 0)
      self.assertIsNotNone(
          presigned_report.inspected_arrays['temp dev'].derived_affine_transform
      )
    finally:
      server.shutdown()
      server.server_close()


class StoreInspectionAndCliTest(unittest.TestCase):

  def test_local_store_with_zlib_and_gzip_coords_and_affine(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    lat_zarray = metadata['lat/.zarray']
    lon_zarray = metadata['lon/.zarray']
    assert isinstance(lat_zarray, dict)
    assert isinstance(lon_zarray, dict)
    lat_zarray['compressor'] = {'id': 'zlib', 'level': 1}
    lon_zarray['compressor'] = {'id': 'gzip', 'level': 1}

    lat_vals = [10.0 - 0.5 * i for i in range(64)]
    lon_vals = [-120.0 + 0.25 * i for i in range(64)]
    lat_bytes = zlib.compress(struct.pack('<64d', *lat_vals))
    lon_bytes = gzip.compress(struct.pack('<64d', *lon_vals))

    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(
          pathlib.Path(tmpdir),
          zmeta,
          coord_chunks={'lat': lat_bytes, 'lon': lon_bytes},
      )
      report = validate_zarr_for_ee.inspect_zarr_store(str(store))

    self.assertTrue(report.valid, report.errors)
    self.assertEqual(report.exit_code, 0)
    self.assertEqual(report.available_data_arrays, ('temp',))
    affine = report.inspected_arrays['temp'].derived_affine_transform
    assert affine is not None
    self.assertAlmostEqual(affine[0], 0.25)
    self.assertAlmostEqual(affine[2], -120.0)
    self.assertAlmostEqual(affine[4], -0.5)
    self.assertAlmostEqual(affine[5], 10.0)

  def test_blosc_memcpy_and_oscillating_zero_scale_warning(self) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    lat_zarray = metadata['lat/.zarray']
    assert isinstance(lat_zarray, dict)
    lat_zarray['compressor'] = {
        'id': 'blosc',
        'cname': 'lz4',
        'shuffle': 0,
    }
    lat_vals = [0.0 for _ in range(64)]
    lat_vals[5] = 5.0
    lon_vals = [float(i) for i in range(64)]
    lat_bytes = _make_blosc_memcpy_chunk(struct.pack('<64d', *lat_vals))
    lon_bytes = struct.pack('<64d', *lon_vals)

    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(
          pathlib.Path(tmpdir),
          zmeta,
          coord_chunks={'lat': lat_bytes, 'lon': lon_bytes},
      )
      stdout = io.StringIO()
      with contextlib.redirect_stdout(stdout):
        code_ok = validate_zarr_for_ee.main([str(store), '--json'])
      payload = json.loads(stdout.getvalue())
      self.assertEqual(code_ok, 0, payload)
      self.assertTrue(payload['valid'])
      self.assertTrue(
          any('non-uniformly spaced' in w for w in payload['warnings'])
      )
      self.assertTrue(any('scale=0.0' in w for w in payload['warnings']))

      strict_text_stdout = io.StringIO()
      with contextlib.redirect_stdout(strict_text_stdout):
        code_strict = validate_zarr_for_ee.main([str(store), '--strict'])
      self.assertEqual(code_strict, 2)
      self.assertIn('Status: INVALID', strict_text_stdout.getvalue())
      self.assertIn('--strict', strict_text_stdout.getvalue())

      strict_json_stdout = io.StringIO()
      with contextlib.redirect_stdout(strict_json_stdout):
        code_strict_json = validate_zarr_for_ee.main(
            [str(store), '--strict', '--json']
        )
      strict_payload = json.loads(strict_json_stdout.getvalue())
      self.assertEqual(code_strict_json, 2)
      self.assertFalse(strict_payload['valid'])
      self.assertEqual(strict_payload['exit_code'], 2)
      self.assertTrue(
          any('--strict' in err for err in strict_payload['errors'])
      )
      self.assertTrue(
          any('non-uniformly spaced' in w for w in strict_payload['warnings'])
      )

      help_stdout = io.StringIO()
      with contextlib.redirect_stdout(help_stdout):
        with self.assertRaises(SystemExit) as cm:
          validate_zarr_for_ee.main(['--help'])
      self.assertEqual(cm.exception.code, 0)
      self.assertIn('Examples:', help_stdout.getvalue())
      self.assertIn('Exit codes:', help_stdout.getvalue())

  def test_missing_corrupted_truncated_or_bad_blosc_coord_chunk0_fails(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    with tempfile.TemporaryDirectory() as tmpdir:
      root = pathlib.Path(tmpdir)
      store_missing = _write_local_store(root / 'missing', zmeta)
      rep_missing = validate_zarr_for_ee.inspect_zarr_store(str(store_missing))
      self.assertFalse(rep_missing.valid)
      self.assertEqual(rep_missing.exit_code, 2)
      self.assertTrue(any('not found' in e for e in rep_missing.errors))

      # Same store passes when skipping coordinate chunk decode.
      rep_skip = validate_zarr_for_ee.inspect_zarr_store(
          str(store_missing), decode_coordinates=False
      )
      self.assertTrue(rep_skip.valid, rep_skip.errors)
      self.assertIsNone(
          rep_skip.inspected_arrays['temp'].derived_affine_transform
      )

      # Truncated uncompressed coord/0 fails.
      store_trunc = _write_local_store(
          root / 'trunc',
          zmeta,
          coord_chunks={'lat': b'\x00' * 16, 'lon': b'\x00' * 512},
      )
      rep_trunc = validate_zarr_for_ee.inspect_zarr_store(str(store_trunc))
      self.assertEqual(rep_trunc.exit_code, 2)
      self.assertTrue(any('expected 512 bytes' in e for e in rep_trunc.errors))

      # Bad Blosc header cname/bit-shuffle fails.
      zmeta_blosc = _make_valid_store_metadata()
      m = zmeta_blosc['metadata']
      assert isinstance(m, dict)
      lat_za = m['lat/.zarray']
      assert isinstance(lat_za, dict)
      lat_za['compressor'] = {'id': 'blosc', 'cname': 'lz4', 'shuffle': 0}
      bad_blosc = _make_blosc_memcpy_chunk(
          b'\x00' * 512, cname_code=0, extra_flags=0x04
      )
      store_blosc = _write_local_store(
          root / 'blosc',
          zmeta_blosc,
          coord_chunks={'lat': bad_blosc, 'lon': b'\x00' * 512},
      )
      rep_blosc = validate_zarr_for_ee.inspect_zarr_store(str(store_blosc))
      self.assertEqual(rep_blosc.exit_code, 2)
      self.assertTrue(any('bit-shuffle' in e for e in rep_blosc.errors))

  def test_invalid_coord_zarray_skips_decode_safely_and_variable_flags(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    lat_zarray = metadata['lat/.zarray']
    assert isinstance(lat_zarray, dict)
    lat_zarray['chunks'] = [1]

    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(pathlib.Path(tmpdir), zmeta)
      rep_bad_coord = validate_zarr_for_ee.inspect_zarr_store(str(store))
      self.assertEqual(rep_bad_coord.exit_code, 2)

      stdout = io.StringIO()
      with contextlib.redirect_stdout(stdout):
        code_missing_var = validate_zarr_for_ee.main(
            [str(store), '--variable', 'missing_band']
        )
      self.assertEqual(code_missing_var, 2)
      self.assertIn('INVALID', stdout.getvalue())
      self.assertIn('ERROR:', stdout.getvalue())

  def test_zarr_v3_oversized_empty_and_runtime_error_codes(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      root = pathlib.Path(tmpdir)
      v3_store = root / 'v3.zarr'
      v3_store.mkdir()
      (v3_store / 'zarr.json').write_text(
          '{"zarr_format": 3}', encoding='utf-8'
      )
      report_v3 = validate_zarr_for_ee.inspect_zarr_store(str(v3_store))
      self.assertEqual(report_v3.exit_code, 2)
      self.assertTrue(any('Zarr v3 metadata' in e for e in report_v3.errors))

      big_store = root / 'big.zarr'
      big_store.mkdir()
      (big_store / '.zmetadata').write_bytes(
          b'{' + (b' ' * validate_zarr_for_ee.MAX_ZMETADATA_SIZE_BYTES) + b'}'
      )
      report_big = validate_zarr_for_ee.inspect_zarr_store(str(big_store))
      self.assertEqual(report_big.exit_code, 2)
      self.assertTrue(
          any('exceeds maximum size' in e for e in report_big.errors)
      )

      empty_store = root / 'empty.zarr'
      empty_store.mkdir()
      (empty_store / '.zmetadata').write_text(
          json.dumps({
              'zarr_consolidated_format': 1,
              'metadata': {'.zgroup': {'zarr_format': 2}},
          }),
          encoding='utf-8',
      )
      report_empty = validate_zarr_for_ee.inspect_zarr_store(str(empty_store))
      self.assertEqual(report_empty.exit_code, 2)
      self.assertTrue(
          any('No >=2D data arrays found' in e for e in report_empty.errors)
      )

      deep_store = root / 'deep.zarr'
      deep_store.mkdir()
      deep_value = ('{"a":' * 20_000) + '1' + ('}' * 20_000)
      (deep_store / '.zmetadata').write_text(
          '{"zarr_consolidated_format":1,"metadata":{".zgroup":'
          '{"zarr_format":2},"a/.zattrs":'
          + deep_value
          + '}}',
          encoding='utf-8',
      )
      report_deep = validate_zarr_for_ee.inspect_zarr_store(str(deep_store))
      self.assertEqual(report_deep.exit_code, 2)
      self.assertTrue(
          any('Nesting limit of 10 exceeded' in e for e in report_deep.errors)
      )

      list_store = root / 'list.zarr'
      list_store.mkdir()
      (list_store / '.zmetadata').write_text('[]', encoding='utf-8')
      report_list = validate_zarr_for_ee.inspect_zarr_store(str(list_store))
      self.assertEqual(report_list.exit_code, 2)
      self.assertTrue(
          any('must be a JSON object' in e for e in report_list.errors)
      )

      small_store = root / 'small.zarr'
      small_store.mkdir()
      (small_store / '.zmetadata').write_text('{}', encoding='utf-8')
      with mock.patch.object(
          validate_zarr_for_ee.json,
          'loads',
          autospec=True,
          side_effect=RecursionError('maximum recursion depth exceeded'),
      ):
        report_rec = validate_zarr_for_ee.inspect_zarr_store(str(small_store))
      self.assertEqual(report_rec.exit_code, 2)
      self.assertTrue(
          any(
              'Error parsing' in e and 'Nesting limit of 10 exceeded' in e
              for e in report_rec.errors
          )
      )

    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        side_effect=RuntimeError('ADC missing'),
    ):
      with contextlib.redirect_stdout(io.StringIO()):
        exit_code = validate_zarr_for_ee.main(['gs://bucket/store.zarr'])
    self.assertEqual(exit_code, 1)

  def test_oversized_or_truncated_zlib_and_gzip_coord_chunk0_fails(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    lat_zarray = metadata['lat/.zarray']
    lon_zarray = metadata['lon/.zarray']
    assert isinstance(lat_zarray, dict)
    assert isinstance(lon_zarray, dict)
    lat_zarray['compressor'] = {'id': 'zlib', 'level': 1}
    lon_zarray['compressor'] = {'id': 'gzip', 'level': 1}

    bomb_payload = b'\x00' * 1_000_000
    lat_bomb = zlib.compress(bomb_payload)
    lon_bomb = gzip.compress(bomb_payload)

    valid_chunk = struct.pack('<64d', *[float(i) for i in range(64)])
    lat_trunc = zlib.compress(valid_chunk)[:-5]
    lon_trunc = gzip.compress(valid_chunk)[:-4]

    with tempfile.TemporaryDirectory() as tmpdir:
      root = pathlib.Path(tmpdir)
      store_bomb = _write_local_store(
          root / 'bomb',
          zmeta,
          coord_chunks={'lat': lat_bomb, 'lon': lon_bomb},
      )
      rep_bomb = validate_zarr_for_ee.inspect_zarr_store(str(store_bomb))
      self.assertEqual(rep_bomb.exit_code, 2)
      self.assertTrue(
          any(
              "Coordinate chunk 'lat/0' decompressed output exceeds expected "
              '512 bytes.'
              in e
              for e in rep_bomb.errors
          )
      )
      self.assertTrue(
          any(
              "Coordinate chunk 'lon/0' decompressed output exceeds expected "
              '512 bytes.'
              in e
              for e in rep_bomb.errors
          )
      )

      store_trunc = _write_local_store(
          root / 'trunc',
          zmeta,
          coord_chunks={'lat': lat_trunc, 'lon': lon_trunc},
      )
      rep_trunc = validate_zarr_for_ee.inspect_zarr_store(str(store_trunc))
      self.assertEqual(rep_trunc.exit_code, 2)
      self.assertTrue(
          any(
              "Failed to decompress coordinate chunk 'lat/0'" in e
              for e in rep_trunc.errors
          )
      )
      self.assertTrue(
          any(
              "Failed to decompress coordinate chunk 'lon/0'" in e
              for e in rep_trunc.errors
          )
      )

    # Forged huge expected_bytes (e.g. sys.maxsize or > local decode cap) must
    # not decompress a compressed bomb or raise OverflowError.
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(lat_bomb, ()),
    ):
      huge_res = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store',
          'lat',
          {
              'dtype': '<f8',
              'shape': [10**18],
              'chunks': [10**18],
              'compressor': {'id': 'zlib'},
          },
      )
      self.assertFalse(huge_res.decoded)
      self.assertIsNotNone(huge_res.error)
      self.assertIn('Invalid expected coordinate chunk size', huge_res.error)

      capped_res = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store',
          'lat',
          {
              'dtype': '<f8',
              'shape': [20_000_000],
              'chunks': [20_000_000],
              'compressor': {'id': 'zlib'},
          },
      )
      self.assertFalse(capped_res.decoded)
      self.assertIsNone(capped_res.error)
      self.assertIsNotNone(capped_res.note)
      self.assertIn('local decode limit', capped_res.note)

    trailing_zlib = zlib.compress(valid_chunk) + b'trailing'
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(trailing_zlib, ()),
    ):
      trailing_res = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store',
          'lat',
          {
              'dtype': '<f8',
              'shape': [64],
              'chunks': [64],
              'compressor': {'id': 'zlib'},
          },
      )
      self.assertFalse(trailing_res.decoded)
      self.assertIsNotNone(trailing_res.error)
      self.assertIn('trailing data after zlib stream', trailing_res.error)

  def test_compressed_blosc_offset_table_validation(self) -> None:
    compressor = {'id': 'blosc', 'cname': 'lz4', 'shuffle': 1}
    zarray = {
        'dtype': '<f8',
        'shape': [64],
        'chunks': [64],
        'compressor': compressor,
    }
    flags = 1 << 5  # cname=lz4, non-MEMCPY

    trunc_blosc = struct.pack('<BBBBIII', 2, 1, flags, 8, 512, 256, 18) + b'ab'
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(trunc_blosc, ()),
    ):
      res_trunc = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store', 'lat', zarray
      )
    self.assertFalse(res_trunc.decoded)
    self.assertIsNotNone(res_trunc.error)
    self.assertIn('needs 8 bytes for 2 block offset', res_trunc.error)

    bad_off_blosc = struct.pack(
        '<BBBBIIIii', 2, 1, flags, 8, 512, 256, 24, 20, 999
    )
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(bad_off_blosc, ()),
    ):
      res_off = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store', 'lat', zarray
      )
    self.assertFalse(res_off.decoded)
    self.assertIsNotNone(res_off.error)
    self.assertIn('out-of-bounds Blosc block 1', res_off.error)

    good_off_blosc = struct.pack(
        '<BBBBIIIi', 2, 1, flags, 8, 512, 512, 28, 20
    ) + (b'\x00' * 8)
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(good_off_blosc, ()),
    ):
      res_good = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store', 'lat', zarray
      )
    self.assertFalse(res_good.decoded)
    self.assertIsNone(res_good.error)
    self.assertIsNotNone(res_good.note)
    self.assertIn('skipped local binary decode', res_good.note)

  def test_coordinate_endpoints_intermediate_nan_big_endian_and_1m_u1(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    lat_za = metadata['lat/.zarray']
    lon_za = metadata['lon/.zarray']
    assert isinstance(lat_za, dict)
    assert isinstance(lon_za, dict)
    lat_za['dtype'] = '>f8'
    lon_za['dtype'] = '>f8'

    lat_inter_nan = [10.0 - 0.5 * i for i in range(64)]
    lat_inter_nan[5] = float('nan')
    lon_vals = [-120.0 + 0.25 * i for i in range(64)]
    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(
          pathlib.Path(tmpdir),
          zmeta,
          coord_chunks={
              'lat': struct.pack('>64d', *lat_inter_nan),
              'lon': struct.pack('>64d', *lon_vals),
          },
      )
      rep_inter = validate_zarr_for_ee.inspect_zarr_store(str(store))
    self.assertTrue(rep_inter.valid, rep_inter.errors)
    self.assertEqual(rep_inter.exit_code, 0)
    self.assertTrue(
        any('non-finite intermediate' in w for w in rep_inter.warnings)
    )
    self.assertTrue(
        any('non-uniformly spaced' in w for w in rep_inter.warnings)
    )
    affine = rep_inter.inspected_arrays['temp'].derived_affine_transform
    assert affine is not None
    self.assertAlmostEqual(affine[0], 0.25)
    self.assertAlmostEqual(affine[4], -0.5)

    end_nan_bytes = struct.pack('>64d', *([float('inf')] + lat_inter_nan[1:]))
    with mock.patch.object(
        validate_zarr_for_ee,
        '_read_bytes_from_uri',
        autospec=True,
        return_value=(end_nan_bytes, ()),
    ):
      res_end = validate_zarr_for_ee._decode_coordinate_chunk0(
          'mem://store', 'lat', lat_za
      )
    self.assertFalse(res_end.decoded)
    self.assertIsNotNone(res_end.error)
    self.assertIn('non-finite endpoint', res_end.error)

    u1_1m = validate_zarr_for_ee._scan_coordinate_values(
        'lat',
        b'\x07' * 1_000_000,
        validate_zarr_for_ee.parse_zarr_dtype('|u1'),
        999_999,
    )
    self.assertTrue(u1_1m.decoded)
    self.assertTrue(u1_1m.zero_spacing)
    self.assertFalse(u1_1m.irregular_spacing)

  def test_mismatched_coord_shape_skips_chunk0_decode_and_json_compat(
      self,
  ) -> None:
    zmeta = _make_valid_store_metadata()
    metadata = zmeta['metadata']
    assert isinstance(metadata, dict)
    temp_za = metadata['temp/.zarray']
    assert isinstance(temp_za, dict)
    temp_za['shape'] = [1, 100, 64]

    with tempfile.TemporaryDirectory() as tmpdir:
      store = _write_local_store(
          pathlib.Path(tmpdir), zmeta, coord_chunks=_default_coord_chunks()
      )
      with mock.patch.object(
          validate_zarr_for_ee,
          '_decode_coordinate_chunk0',
          wraps=validate_zarr_for_ee._decode_coordinate_chunk0,
      ) as decode_spy:
        rep = validate_zarr_for_ee.inspect_zarr_store(str(store))
    self.assertFalse(rep.valid)
    self.assertEqual(rep.exit_code, 2)
    self.assertIsNone(rep.inspected_arrays['temp'].derived_affine_transform)
    called = [call.args[1] for call in decode_spy.call_args_list]
    self.assertNotIn('lat', called)
    self.assertIn('lon', called)

    compat = validate_zarr_for_ee._to_json_compatible(
        {'vals': [float('nan'), (validate_zarr_for_ee.DtypeInfo(valid=False),)]}
    )
    serialized = json.dumps(compat, allow_nan=False)
    self.assertIn('"nan"', serialized)


if __name__ == '__main__':
  unittest.main()
