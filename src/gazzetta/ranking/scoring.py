"""Score candidates against the interest model.

Each candidate gets several raw signals:

* ``clf``: classifier probability that the owner would save it;
* ``knn``: weighted similarity to the closest positives;
* ``src``: smoothed save rate of its feed;
* ``fresh``: exponential decay with the age of the item;
* ``neg``: how close it is to an explicit dislike (only above a threshold);
* ``boost``: sum of the configured keyword boosts it mentions.

The first four live on different scales, so each is turned into a percentile within
the day's pool before the weighted sum. ``neg`` and ``boost`` keep their own scale: a
penalty or a boost should not depend on what else arrived that day.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from numpy.typing import NDArray

from gazzetta.config import RankingSettings
from gazzetta.models import Example, Item
from gazzetta.profile import InterestModel

PERCENTILE_COMPONENTS = ("clf", "knn", "src", "fresh")


@dataclass(slots=True)
class Candidate:
    """An item with its vector and scores."""

    item: Item
    vector: NDArray[np.float32]
    score: float = 0.0
    components: dict[str, float] = field(default_factory=dict)
    nearest: Example | None = None
    nearest_similarity: float | None = None
    boosts: tuple[str, ...] = ()


def percentile_ranks(values: NDArray[np.floating]) -> NDArray[np.float64]:
    """Map values to ``[0, 1]`` by rank; ties share their average rank, a constant column maps to 0.5."""
    n = len(values)
    if n == 0:
        return np.zeros(0)
    if n == 1:
        return np.array([0.5])
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    average_rank = np.cumsum(counts) - (counts - 1) / 2.0  # 1-based average rank of each distinct value
    return (average_rank[inverse] - 1.0) / (n - 1.0)


def compile_keywords(keywords: Iterable[str]) -> list[tuple[str, re.Pattern[str]]]:
    """Case-insensitive whole-word patterns for keywords and short phrases."""
    return [
        (keyword, re.compile(rf"(?<!\w){re.escape(keyword.strip())}(?!\w)", re.IGNORECASE))
        for keyword in keywords
        if keyword.strip()
    ]


def keyword_hits(text: str, patterns: Sequence[tuple[str, re.Pattern[str]]]) -> list[str]:
    """Keywords mentioned in ``text``."""
    return [keyword for keyword, pattern in patterns if pattern.search(text)]


def freshness(items: Sequence[Item], now: datetime, tau_hours: float) -> NDArray[np.float64]:
    """``exp(-age / tau)`` with the age measured from publication (future dates count as new)."""
    ages = np.array([max((now - item.published_at).total_seconds() / 3600.0, 0.0) for item in items])
    return np.exp(-ages / tau_hours)


def score_items(
    items: Sequence[Item],
    vectors: NDArray[np.float32],
    model: InterestModel,
    settings: RankingSettings,
    *,
    now: datetime,
) -> list[Candidate]:
    """Score every item; the result keeps the input order."""
    if not items:
        return []
    knn, nearest, nearest_sim = model.knn_scores(vectors)
    raw: Mapping[str, NDArray[np.float64]] = {
        "clf": model.classifier_scores(vectors),
        "knn": knn,
        "src": np.array([model.affinity.score(item.feed_id) for item in items], dtype=np.float64),
        "fresh": freshness(items, now, settings.freshness_tau_hours),
    }
    threshold = settings.dislike_threshold
    neg = np.clip((model.dislike_scores(vectors) - threshold) / (1.0 - threshold), 0.0, 1.0)

    patterns = compile_keywords(settings.boost_keywords)
    hits = [keyword_hits(f"{item.title} {item.content_text}", patterns) for item in items]
    boost = np.array([sum(settings.boost_keywords[k] for k in found) for found in hits], dtype=np.float64)

    weights = settings.weights
    total = (
        weights.clf * percentile_ranks(raw["clf"])
        + weights.knn * percentile_ranks(raw["knn"])
        + weights.src * percentile_ranks(raw["src"])
        + weights.fresh * percentile_ranks(raw["fresh"])
        - weights.neg * neg
        + weights.boost * boost
    )

    candidates: list[Candidate] = []
    for index, item in enumerate(items):
        nearest_index = int(nearest[index])
        candidates.append(
            Candidate(
                item=item,
                vector=vectors[index],
                score=float(total[index]),
                components={
                    **{name: float(values[index]) for name, values in raw.items()},
                    "neg": float(neg[index]),
                    "boost": float(boost[index]),
                },
                nearest=model.positives[nearest_index] if nearest_index >= 0 else None,
                nearest_similarity=float(nearest_sim[index]) if nearest_index >= 0 else None,
                boosts=tuple(hits[index]),
            )
        )
    return candidates
