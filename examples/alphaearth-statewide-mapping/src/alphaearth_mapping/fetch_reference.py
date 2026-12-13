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
"""Downloads USPVDB, checks its hash, and writes one state's subset.

    python -m alphaearth_mapping.fetch_reference --params configs/nc_solar_params.json \
        --out data/uspvdb_nc.geojson

USPVDB (US Large-Scale Solar Photovoltaic Database) is a USGS data release,
https://doi.org/10.5066/P9IA3TUS. Its metadata lists no use constraints.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import pathlib
import sys
import zipfile
from collections.abc import Sequence

from alphaearth_mapping import export

STATE_ABBR = {"37": "NC"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_geojson(zip_bytes: bytes, expected_name: str) -> bytes:
    """Returns the bytes of the named .geojson member (matched by file name)."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for name in zf.namelist():
            if pathlib.PurePosixPath(name).name == expected_name:
                return zf.read(name)
        raise FileNotFoundError(f"{expected_name} not in archive: {zf.namelist()}")


def subset(geojson_bytes: bytes, state_abbr: str) -> dict:
    data = json.loads(geojson_bytes)
    feats = [f for f in data["features"] if f["properties"].get("p_state") == state_abbr]
    return {"type": "FeatureCollection", "name": data.get("name", "uspvdb"), "features": feats}


def fetch(url: str, timeout: int = 120) -> bytes:
    return export.https_get(
        url,
        timeout=timeout,
        headers={"User-Agent": "alphaearth-statewide-mapping/0.1 (+python requests)"},
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--params", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    params = json.loads(pathlib.Path(args.params).read_text())
    ref = params["reference"]
    raw = extract_geojson(fetch(ref["source_url"]), ref["file"])
    digest = sha256(raw)
    if digest != ref["file_sha256"]:
        raise SystemExit(f"sha256 mismatch: got {digest}, expected {ref['file_sha256']}. USPVDB may have a new release.")
    sub = subset(raw, STATE_ABBR[params["state"]["statefp"]])
    if len(sub["features"]) != ref["nc_facilities"]:
        raise SystemExit(f"expected {ref['nc_facilities']} facilities, got {len(sub['features'])}")
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(sub))
    print(f"wrote {out} with {len(sub['features'])} facilities")
    return 0


if __name__ == "__main__":
    sys.exit(main())
