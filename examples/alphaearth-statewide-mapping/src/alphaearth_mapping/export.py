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
"""Writes results: metrics.json, CSV tables, and PNG map thumbnails."""

from __future__ import annotations

import csv
import datetime
import json
import math
import pathlib
import urllib.parse
from collections.abc import Iterable, Mapping
from typing import Any

import requests

ATTRIBUTION = (
    "The AlphaEarth Foundations Satellite Embedding dataset is produced by "
    "Google and Google DeepMind. License: CC BY 4.0."
)


def _clean(value: Any) -> Any:
    """Makes a value JSON-safe: NaN and inf become None, tuples become lists."""
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    body.setdefault("attribution", ATTRIBUTION)
    path.write_text(json.dumps(_clean(body), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def write_csv(path: pathlib.Path, rows: Iterable[Mapping[str, Any]]) -> pathlib.Path:
    """Writes rows with the union of keys as the header, in first-seen order."""
    rows = list(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields: list[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _csv_value(row.get(k)) for k in fields})
    return path


def _csv_value(value: Any) -> Any:
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return f"{value:.6g}"
    return value


def read_csv(path: pathlib.Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def https_get(
    url: str,
    *,
    timeout: float = 300,
    headers: Mapping[str, str] | None = None,
    max_redirects: int = 5,
) -> bytes:
    """GETs an https URL, validating https on every redirect hop."""
    current = url
    for _ in range(max_redirects + 1):
        parsed = urllib.parse.urlparse(current)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("only https URLs are allowed")
        resp = requests.get(current, headers=dict(headers or {}), timeout=timeout, allow_redirects=False)
        if resp.is_redirect or resp.is_permanent_redirect:
            loc = resp.headers.get("Location")
            if not loc:
                raise ValueError("redirect response missing Location header")
            current = urllib.parse.urljoin(current, loc)
            continue
        resp.raise_for_status()
        return resp.content
    raise RuntimeError(f"too many redirects fetching {url[:60]}")


def download(url: str, path: pathlib.Path, timeout: int = 300) -> pathlib.Path:
    """Downloads an Earth Engine thumbnail URL to a file."""
    content = https_get(url, timeout=timeout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path
