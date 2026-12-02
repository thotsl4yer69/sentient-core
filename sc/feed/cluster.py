"""Online story clustering: each new item joins the closest active story or
starts a new one.

Similarity is MiniLM cosine plus a small bonus for shared salient tokens
(names, versions, numbers) with the story's headline. Measured on paired
headlines: cosine alone overlaps same-story and different-story pairs around
0.45-0.49; cosine + 0.2 x token overlap with a 0.60 threshold separated every
different-story pair tested and kept most same-story pairs together. A missed
merge shows as a duplicate; a wrong merge would hide a story, so the
threshold leans towards precision.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sc.feed.store import ActiveStory
from sc.feed.text import overlap, salient_tokens


@dataclass
class Match:
    index: int | None      # index into the story list, None = new story
    score: float


def best_match(vec: np.ndarray, title: str, stories: list[ActiveStory], *, threshold: float,
               token_weight: float) -> Match:
    if not stories:
        return Match(None, 0.0)
    centroids = np.stack([s.centroid for s in stories])
    cos = centroids @ vec
    # Only rescore the plausible ones with tokens (cheap, but avoids N set ops).
    order = np.argsort(-cos)[:8]
    toks = salient_tokens(title)
    best_i, best = None, -1.0
    for i in order:
        score = float(cos[i]) + token_weight * overlap(toks, salient_tokens(stories[i].head_title))
        if score > best:
            best_i, best = int(i), score
    if best_i is not None and best >= threshold:
        return Match(best_i, best)
    return Match(None, best)


def merge(centroid: np.ndarray, n: int, vec: np.ndarray) -> np.ndarray:
    """Running mean of the members, re-normalised."""
    merged = centroid * n + vec
    norm = float(np.linalg.norm(merged))
    return (merged / norm).astype(np.float32) if norm > 0 else centroid
