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
"""Client-side similarity and nearest-neighbor scoring on embedding vectors.

These functions mirror the Earth Engine image math in ee_pipeline.py so the
sensitivity sweep can score thousands of sampled points without new Earth
Engine requests. AlphaEarth embedding vectors have unit length, so a dot
product with a unit prototype is the cosine similarity.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

Vector = Sequence[float]


def norm(v: Vector) -> float:
    return math.sqrt(sum(x * x for x in v))


def normalize(v: Vector) -> list[float]:
    length = norm(v)
    if length == 0:
        raise ValueError("cannot normalize a zero vector")
    return [x / length for x in v]


def dot(a: Vector, b: Vector) -> float:
    if len(a) != len(b):
        raise ValueError(f"dimension mismatch: {len(a)} vs {len(b)}")
    return sum(x * y for x, y in zip(a, b))


def cosine(a: Vector, b: Vector) -> float:
    return dot(a, b) / (norm(a) * norm(b))


def prototype(vectors: Sequence[Vector]) -> list[float]:
    """Unit-length mean of the example vectors."""
    if not vectors:
        raise ValueError("need at least one example vector")
    dim = len(vectors[0])
    total = [0.0] * dim
    for v in vectors:
        if len(v) != dim:
            raise ValueError("example vectors differ in dimension")
        for i, x in enumerate(v):
            total[i] += x
    return normalize([x / len(vectors) for x in total])


def similarity_scores(vectors: Sequence[Vector], proto: Vector) -> list[float]:
    """Dot product of each vector with the prototype."""
    return [dot(v, proto) for v in vectors]


def knn_predict(
    train_vectors: Sequence[Vector],
    train_labels: Sequence[int],
    query_vectors: Sequence[Vector],
    k: int = 3,
) -> list[int]:
    """Majority vote of the k nearest training vectors (Euclidean distance).

    Ties go to the positive class, which matches Earth Engine smileKNN
    behavior closely enough for a sweep but is not guaranteed identical.
    """
    if len(train_vectors) != len(train_labels):
        raise ValueError("train_vectors and train_labels differ in length")
    if k < 1 or k > len(train_vectors):
        raise ValueError("k must be between 1 and the training size")
    out = []
    for q in query_vectors:
        dists = sorted(
            (sum((a - b) ** 2 for a, b in zip(q, t)), lbl)
            for t, lbl in zip(train_vectors, train_labels)
        )
        votes = sum(lbl for _, lbl in dists[:k])
        out.append(1 if votes * 2 >= k else 0)
    return out
