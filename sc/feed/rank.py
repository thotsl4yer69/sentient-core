"""Ranking for the "top" timeline. Explainable on purpose: every term is a
number the PWA can show.

score = recency x weight x coverage + breaking + affinity

* recency: halves every ``half_life_h`` hours from the newest source item;
* coverage: 1 + 1.2 x ln(distinct sources), so the fifth outlet matters less
  than the second;
* breaking: flat +0.8 while a story is flagged breaking;
* affinity: how close the story is to what this person liked or bookmarked
  (cosine to the mean of their liked stories, above a 0.25 floor, x2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass
class Score:
    total: float
    recency: float
    coverage: float
    affinity: float
    breaking: float


def preference(liked: np.ndarray) -> np.ndarray | None:
    if liked.shape[0] == 0:
        return None
    v = liked.mean(axis=0)
    n = float(np.linalg.norm(v))
    return (v / n).astype(np.float32) if n > 0 else None


def score(*, now: float, newest: float, n_sources: int, weight: float, breaking: bool,
          centroid: np.ndarray | None, pref: np.ndarray | None, half_life_h: float) -> Score:
    age_h = max(0.0, (now - newest) / 3600.0)
    recency = 0.5 ** (age_h / half_life_h)
    coverage = 1.0 + 1.2 * math.log(max(1, n_sources))
    affinity = 0.0
    if pref is not None and centroid is not None:
        affinity = max(0.0, float(np.dot(pref, centroid)) - 0.25) * 2.0
    brk = 0.8 if breaking else 0.0
    return Score(recency * weight * coverage + brk + affinity, recency, coverage, affinity, brk)
