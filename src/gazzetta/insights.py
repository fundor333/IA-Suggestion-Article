"""Descriptive views of the interest model, shown by ``gazzetta profile``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources

import numpy as np
from numpy.typing import NDArray
from sklearn.cluster import KMeans
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, TfidfVectorizer

from gazzetta.models import Example, Feed
from gazzetta.profile import SourceAffinity

# A compact Italian stop-word list (scikit-learn only ships an English one).
ITALIAN_STOP_WORDS = frozenset(
    resources.files("gazzetta").joinpath("data/stopwords-it.txt").read_text(encoding="utf-8").split()
)
# Leftovers of URLs and markup that would otherwise label clusters.
WEB_NOISE = frozenset({"http", "https", "www", "com", "org", "net", "html", "amp", "nbsp"})
STOP_WORDS = sorted(ENGLISH_STOP_WORDS | ITALIAN_STOP_WORDS | WEB_NOISE)


@dataclass(frozen=True, slots=True)
class InterestCluster:
    """A group of similar positives."""

    size: int
    terms: list[str]
    examples: list[str]


@dataclass(frozen=True, slots=True)
class FeedAffinity:
    """A feed and how much the owner likes it."""

    feed_id: str
    title: str
    rate: float
    saved: int


def interest_clusters(
    examples: Sequence[Example],
    vectors: NDArray[np.float32],
    *,
    clusters: int = 8,
    terms: int = 6,
    seed: int = 0,
) -> list[InterestCluster]:
    """Group the positives with k-means and label each group with its most distinctive words."""
    n = len(examples)
    if n == 0:
        return []
    k = max(1, min(clusters, n))
    labels = KMeans(n_clusters=k, n_init="auto", random_state=seed).fit_predict(vectors)
    documents = [f"{e.title} {e.title} {e.text[:600]}" for e in examples]
    vectorizer = TfidfVectorizer(
        stop_words=STOP_WORDS,
        max_features=20000,
        min_df=1,
        token_pattern=r"(?u)\b[^\W\d_][\w+#-]{2,}\b",  # noqa: S106 - a regex, not a password
        sublinear_tf=True,
    )
    try:
        matrix = vectorizer.fit_transform(documents)
    except ValueError:  # only stop words in every document
        matrix = None
    vocabulary = vectorizer.get_feature_names_out() if matrix is not None else np.array([])
    overall = np.asarray(matrix.mean(axis=0)).ravel() if matrix is not None else np.zeros(0)

    result: list[InterestCluster] = []
    for cluster in range(k):
        members = np.flatnonzero(labels == cluster)
        if len(members) == 0:
            continue
        top_terms: list[str] = []
        if matrix is not None:
            distinct = np.asarray(matrix[members].mean(axis=0)).ravel() - overall
            top_terms = [str(vocabulary[i]) for i in np.argsort(-distinct)[:terms] if distinct[i] > 0]
        titles = [examples[int(i)].title for i in members[:3]]
        result.append(InterestCluster(size=len(members), terms=top_terms, examples=titles))
    return sorted(result, key=lambda c: c.size, reverse=True)


def top_feeds(affinity: SourceAffinity, feeds: Mapping[str, Feed], *, limit: int = 15) -> list[FeedAffinity]:
    """Feeds with the highest affinity that the owner actually saved from."""
    ranked = sorted(
        (feed_id for feed_id, saved in affinity.saved_counts.items() if saved > 0),
        key=affinity.score,
        reverse=True,
    )
    return [
        FeedAffinity(
            feed_id=feed_id,
            title=feeds[feed_id].title if feed_id in feeds else feed_id,
            rate=affinity.score(feed_id),
            saved=affinity.saved_counts[feed_id],
        )
        for feed_id in ranked[:limit]
    ]
