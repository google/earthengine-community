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
"""Offline planning for the sweep: run keys, fingerprints, and example sets.

Nothing here calls Earth Engine. The orchestrator (protocol_run.py) feeds the
returned plans to ee_protocol.py.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np
from shapely import geometry as sgeom
from shapely import prepared

from alphaearth_mapping import examples as ex
from alphaearth_mapping import reference as refmod

SPEC_VERSION = "method.md 1.1"


@dataclasses.dataclass(frozen=True)
class RunKey:
    """One statewide task: seeds are bands inside it."""

    year: int
    method: str  # centroid, knn, rf, rf_s2
    n_pos: int
    round: int  # 1 or 2
    variant: str = "base"  # base, local_duplin
    grid: bool = True  # sweep grid (1 in 9) or full census
    hn: str = "none"  # hard negatives: none (round 1), ref, interp

    def __post_init__(self):
        if (self.round == 1) != (self.hn == "none"):
            raise ValueError("round 1 has hn='none', round 2 has hn in {'ref', 'interp'}")
        if self.hn not in ("none", "ref", "interp"):
            raise ValueError(f"bad hn {self.hn!r}")

    @property
    def name(self) -> str:
        g = "grid" if self.grid else "full"
        r = "r1" if self.round == 1 else f"r2{self.hn}"
        return f"{self.variant}_{self.year}_{self.method}_n{self.n_pos}_{r}_{g}"

    def round1(self) -> "RunKey":
        return dataclasses.replace(self, round=1, hn="none")


def fingerprint(payload: Any) -> str:
    """Short stable hash of any JSON-serializable payload."""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:10]


def experiment_grid(params: dict[str, Any], hero: str | None = None) -> list[RunKey]:
    """Run keys for E1, E2, E3, E7 (method.md Section 6).

    Round 1 has no hard negatives. Round 2 uses reference-picked hard
    negatives (hn_ref) everywhere, and the hero method at N = 20 also runs
    with imagery-checked hard negatives (hn_interp) once the hero method is
    known from E1. Until then E2 uses centroid.
    """
    hero_known = hero is not None
    hero = hero or "centroid"
    years = params["years"]
    grid_n = params["examples"]["n_pos_grid"]
    hero_n = params["examples"]["n_pos_hero"]
    keys: list[RunKey] = []
    for rnd, hn in ((1, "none"), (2, "ref")):
        for method in ("centroid", "knn", "rf"):
            keys.append(RunKey(years["dev"], method, hero_n, rnd, hn=hn))  # E1
        for n in grid_n:
            keys.append(RunKey(years["test"], hero, n, rnd, hn=hn))  # E2
            keys.append(RunKey(years["test"], "rf_s2", n, rnd, hn=hn))  # E3
        for method in ("centroid", "knn", "rf"):
            keys.append(RunKey(years["test"], method, hero_n, rnd, hn=hn))  # E7
    if hero_known:
        keys.append(RunKey(years["test"], hero, hero_n, 2, hn="interp"))  # hero ranking
    seen, out = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


# Negative candidate pool --------------------------------------------------------


def candidate_pool(
    state_geom: sgeom.base.BaseGeometry,
    facilities: Sequence[refmod.Facility],
    n: int,
    seed: int,
    min_dist_m: float,
) -> list[dict[str, Any]]:
    """Uniform random points in the state (EPSG:5070), far from every polygon.

    Returns rows with pid, x, y, lon, lat. NLCD class is added later from
    Earth Engine.
    """
    rng = np.random.default_rng(seed)
    state_p = prepared.prep(state_geom)
    blocked = prepared.prep(sgeom.MultiPolygon() if not facilities else _union_buffer(facilities, min_dist_m))
    minx, miny, maxx, maxy = state_geom.bounds
    rows: list[dict[str, Any]] = []
    while len(rows) < n:
        xs = rng.uniform(minx, maxx, size=4096)
        ys = rng.uniform(miny, maxy, size=4096)
        for x, y in zip(xs, ys):
            p = sgeom.Point(float(x), float(y))
            if state_p.contains(p) and not blocked.contains(p):
                lon, lat = refmod.to_lonlat(p.x, p.y)
                rows.append({"pid": f"pool{len(rows)}", "x": p.x, "y": p.y, "lon": lon, "lat": lat})
                if len(rows) >= n:
                    break
    return rows


def _union_buffer(facilities: Sequence[refmod.Facility], meters: float) -> sgeom.base.BaseGeometry:
    from shapely import ops as sops  # pylint: disable=import-outside-toplevel

    return sops.unary_union([f.geom.buffer(meters) for f in facilities])


def nlcd_stratum(code: int | None, strata: dict[str, Sequence[int]]) -> str | None:
    if code is None:
        return None
    for name, codes in strata.items():
        if int(code) in codes:
            return name
    return None


def pick_random_negatives(
    pool: Sequence[dict[str, Any]],
    n: int,
    seed: int,
    order: Sequence[str] = ex.NEGATIVE_STRATA,
) -> list[dict[str, Any]]:
    """Round-robin allocation over NLCD strata, uniform within each, seeded.

    Pool rows need 'stratum'. The draw uses numpy default_rng(seed) and walks
    the strata in order, so results depend only on (pool, n, seed).
    """
    counts = ex.round_robin(n, order)
    rng = np.random.default_rng(seed)
    out = []
    for name in order:
        members = [r for r in pool if r.get("stratum") == name]
        k = counts[name]
        if k > len(members):
            raise ValueError(f"stratum {name} has {len(members)} pool points, need {k}")
        idx = rng.choice(len(members), size=k, replace=False) if k else []
        for i in idx:
            row = dict(members[int(i)])
            row.update(label=0, role="negative_random", nlcd_class=name)
            out.append(row)
    return out


def pick_hard_negatives(
    candidates: Sequence[dict[str, Any]], n: int, min_spacing_m: float
) -> list[dict[str, Any]]:
    """Greedy spacing over candidates in sample order (method.md Section 4)."""
    xy = [refmod_xy(c) for c in candidates]
    keep = ex.greedy_spacing(xy, min_spacing_m, n)
    out = []
    for i in keep:
        row = dict(candidates[i])
        row.update(label=0, role="negative_hard")
        out.append(row)
    return out


def refmod_xy(row: dict[str, Any]) -> tuple[float, float]:
    if "x" in row and "y" in row:
        return float(row["x"]), float(row["y"])
    x, y = refmod._TO_ALBERS.transform(row["lon"], row["lat"])  # pylint: disable=protected-access
    return float(x), float(y)


def unique_points(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupes by pid, keeping the first row."""
    seen: dict[str, dict[str, Any]] = {}
    for r in rows:
        seen.setdefault(r["pid"], r)
    return list(seen.values())


def hero_seed(f1_by_seed: dict[int, float], rank: int = 5) -> int:
    """The seed ranked `rank`-th by F1, descending (5th of 10 is the lower median).

    Ties break by the lower seed number so the choice is deterministic.
    """
    ordered = sorted(f1_by_seed.items(), key=lambda kv: (-kv[1], kv[0]))
    if len(ordered) < rank:
        raise ValueError(f"need at least {rank} seeds, got {len(ordered)}")
    return ordered[rank - 1][0]


def hero_method(median_f1: dict[str, float], prefer: str = "centroid", margin: float = 0.02) -> str:
    """Highest median F1, but prefer `prefer` if within `margin` of the best."""
    best = max(median_f1, key=lambda m: (median_f1[m], m == prefer))
    if prefer in median_f1 and median_f1[best] - median_f1[prefer] <= margin + 1e-12:
        return prefer
    return best
