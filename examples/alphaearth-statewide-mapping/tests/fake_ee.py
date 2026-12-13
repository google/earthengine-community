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
"""A recording fake of the `ee` module for offline graph tests.

Every attribute access and call on the fake returns another MagicMock, so any
Earth Engine expression chains without a server. All calls are recorded in
fake.mock_calls with dotted names such as "Image().addBands().stratifiedSample".

`installed(fake)` swaps the fake into sys.modules["ee"] and imports fresh
copies of the modules that `import ee`, then restores the originals so other
tests keep the real modules.
"""

from __future__ import annotations

import contextlib
import importlib
import sys
import types
from collections.abc import Iterator, Mapping
from typing import Any
from unittest import mock

EE_MODULES = (
    "alphaearth_mapping.ee_protocol",
    "alphaearth_mapping.hero",
    "alphaearth_mapping.protocol_run",
    "alphaearth_mapping.hero_run",
)
_MISSING = object()


class EEException(Exception):
    """Stands in for ee.EEException (asset_exists catches it)."""


def make_fake_ee(existing_assets: Mapping[str, Mapping[str, Any]] | None = None) -> mock.MagicMock:
    """Fake ee module. Only assets in existing_assets exist, with those properties."""
    fake = mock.MagicMock(name="ee")
    fake.EEException = EEException
    existing = dict(existing_assets or {})

    def get_asset(asset_id: str) -> dict[str, Any]:
        if asset_id in existing:
            return {"id": asset_id, "properties": dict(existing[asset_id])}
        raise EEException(f"asset not found: {asset_id}")

    fake.data.getAsset.side_effect = get_asset
    return fake


@contextlib.contextmanager
def installed(fake: mock.MagicMock) -> Iterator[dict[str, types.ModuleType]]:
    """Imports fresh EE_MODULES against the fake. Yields {short_name: module}."""
    pkg = importlib.import_module("alphaearth_mapping")
    saved_modules = {n: sys.modules.get(n, _MISSING) for n in (*EE_MODULES, "ee")}
    saved_attrs = {n: getattr(pkg, n.rsplit(".", 1)[1], _MISSING) for n in EE_MODULES}
    try:
        for name in EE_MODULES:
            sys.modules.pop(name, None)
            short = name.rsplit(".", 1)[1]
            if hasattr(pkg, short):
                delattr(pkg, short)
        sys.modules["ee"] = fake
        yield {n.rsplit(".", 1)[1]: importlib.import_module(n) for n in EE_MODULES}
    finally:
        for name, mod in saved_modules.items():
            if mod is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        for name, attr in saved_attrs.items():
            short = name.rsplit(".", 1)[1]
            if attr is _MISSING:
                if hasattr(pkg, short):
                    delattr(pkg, short)
            else:
                setattr(pkg, short, attr)


def calls_named(fake: mock.MagicMock, suffix: str) -> list[Any]:
    """Recorded calls whose dotted name ends with `suffix`."""
    return [c for c in fake.mock_calls if c[0] == suffix or c[0].endswith("." + suffix)]
