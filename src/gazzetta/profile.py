"""The interest model: what the owner likes, learned from labelled examples.

Positives are the links the owner saved, the items they starred or liked and, with a
lower weight, the posts they wrote. Negatives are a random sample of FreshRSS items they
never saved, plus explicit dislikes. Every positive fades with age (half-life), so the
model follows interests as they change.

The model exposes three signals used by :mod:`gazzetta.ranking.scoring`:

* ``classifier_scores``: probability of "would save it" from a logistic regression;
* ``knn_scores``: weighted similarity to the closest positives (also used to explain picks);
* ``affinity``: how often the owner saves items from each feed, smoothed with a Beta prior.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from numpy.typing import NDArray
from sklearn.linear_model import LogisticRegression

from gazzetta.config import Settings
from gazzetta.embeddings import Embedder
from gazzetta.models import Example, ExampleSource, Feed, Item, Polarity
from gazzetta.sources.appletune import EMPTY_BLOGROLL, Blogroll
from gazzetta.storage import Storage
from gazzetta.text import domain_of, embedding_text

logger = logging.getLogger(__name__)

_MIN_CLASS_SIZE = 5


def source_weight(source: ExampleSource, settings: Settings) -> float:
    """Base weight of an example, before time decay."""
    weights = {
        ExampleSource.LINKSAVED: settings.sources.appletune.weight,
        ExampleSource.HUGO_BLOG: settings.sources.hugo_blog.weight,
        ExampleSource.GHOST_BLOG: settings.sources.ghost_blog.weight,
        ExampleSource.STARRED: settings.sources.starred_weight,
        ExampleSource.LIKE: settings.sources.like_weight,
        ExampleSource.DISLIKE: settings.feedback.dislike_weight,
        ExampleSource.DISLIKE_LABEL: settings.feedback.dislike_weight,
        ExampleSource.IGNORED_PICK: settings.feedback.implicit_negative_weight,
    }
    return weights[source]


def time_decay(age_days: float, half_life_days: float) -> float:
    """Exponential decay: 1 for a fresh signal, 0.5 after one half-life."""
    return float(0.5 ** (max(age_days, 0.0) / half_life_days))


@dataclass(frozen=True, slots=True)
class SourceAffinity:
    """Smoothed save rate of each feed."""

    rates: Mapping[str, float] = field(default_factory=dict)
    saved_counts: Mapping[str, int] = field(default_factory=dict)
    prior: float = 0.0

    def score(self, feed_id: str) -> float:
        """Affinity of a feed (the global prior for feeds never seen)."""
        return self.rates.get(feed_id, self.prior)


def _domain_index(feeds: Mapping[str, Feed]) -> dict[str, set[str]]:
    index: dict[str, set[str]] = {}
    for feed in feeds.values():
        for url in (feed.html_url, feed.url):
            domain = domain_of(url)
            if domain:
                index.setdefault(domain, set()).add(feed.id)
    return index


def compute_source_affinity(
    storage: Storage,
    positives: Sequence[Example],
    *,
    as_of: datetime,
    blogroll: Blogroll,
    prior_strength: float,
    blogroll_bonus: float,
) -> SourceAffinity:
    """Estimate, for each feed, how likely the owner is to save one of its items.

    A saved link is attributed to the feed of the matching FreshRSS item; when FreshRSS no
    longer has it, to the only feed whose site has the same domain. The rate is
    ``(saved + s * prior) / (items + s)``: feeds with little history stay close to the global
    prior instead of jumping to 0 or 1. Blogroll feeds get a fixed bonus.
    """
    feeds = storage.feeds()
    item_counts = storage.count_items_by_feed(before=as_of)
    picked = [p for p in positives if not p.source.is_authored]
    matched = storage.items_by_canonical(p.canonical_url for p in picked)
    domains = _domain_index(feeds)
    saved: Counter[str] = Counter()
    for example in picked:
        item = matched.get(example.canonical_url)
        if item is not None and item.crawled_at < as_of:
            saved[item.feed_id] += 1
            continue
        owners = domains.get(domain_of(example.url), set())
        if len(owners) == 1:
            saved[next(iter(owners))] += 1

    total_items = sum(item_counts.values())
    total_saved = sum(saved.values())
    prior = (total_saved + 1.0) / (total_items + total_saved + 2.0) if total_items else 0.0
    rates: dict[str, float] = {}
    for feed_id in set(feeds) | set(item_counts) | set(saved):
        seen = max(item_counts.get(feed_id, 0), saved.get(feed_id, 0))
        rate = (saved.get(feed_id, 0) + prior_strength * prior) / (seen + prior_strength)
        feed = feeds.get(feed_id)
        if feed is not None and blogroll.contains(feed.url, feed.html_url):
            rate += blogroll_bonus
        rates[feed_id] = rate
    return SourceAffinity(rates=rates, saved_counts=dict(saved), prior=prior)


@dataclass(slots=True)
class InterestModel:
    """Everything needed to score candidates for one moment in time."""

    as_of: datetime
    positives: list[Example]
    positive_vectors: NDArray[np.float32]
    positive_weights: NDArray[np.float64]
    dislike_vectors: NDArray[np.float32]
    classifier: LogisticRegression | None
    affinity: SourceAffinity
    knn_k: int = 5
    negative_count: int = 0

    def knn_scores(
        self, vectors: NDArray[np.float32]
    ) -> tuple[NDArray[np.float64], NDArray[np.intp], NDArray[np.float64]]:
        """Weighted mean similarity to the ``k`` closest positives.

        Returns:
            The kNN score of each row, the index of its closest positive (``-1`` when there are
            no positives) and the similarity to that positive.
        """
        n = len(vectors)
        if n == 0 or len(self.positives) == 0:
            return np.zeros(n), np.full(n, -1, dtype=np.intp), np.zeros(n)
        sims = (vectors @ self.positive_vectors.T).astype(np.float64)
        k = min(self.knn_k, sims.shape[1])
        top = np.argpartition(-sims, k - 1, axis=1)[:, :k]
        top_sims = np.take_along_axis(sims, top, axis=1)
        top_weights = self.positive_weights[top]
        scores = (top_sims * top_weights).sum(axis=1) / np.maximum(top_weights.sum(axis=1), 1e-12)
        nearest = sims.argmax(axis=1)
        return scores, nearest, sims[np.arange(n), nearest]

    def classifier_scores(self, vectors: NDArray[np.float32]) -> NDArray[np.float64]:
        """Probability that the owner would save each row (zeros when the model is not trained)."""
        if self.classifier is None or len(vectors) == 0:
            return np.zeros(len(vectors))
        return self.classifier.predict_proba(vectors)[:, 1].astype(np.float64)

    def dislike_scores(self, vectors: NDArray[np.float32]) -> NDArray[np.float64]:
        """Similarity to the closest explicit dislike (zeros when there are none)."""
        if len(self.dislike_vectors) == 0 or len(vectors) == 0:
            return np.zeros(len(vectors))
        return (vectors @ self.dislike_vectors.T).max(axis=1).astype(np.float64)


def item_text(item: Item, max_chars: int) -> str:
    """Text embedded for a FreshRSS item."""
    return embedding_text(item.title, item.content_text, max_chars)


def _example_texts(
    examples: Sequence[Example],
    matched: Mapping[str, Item],
    *,
    max_chars: int,
    min_item_chars: int,
) -> list[str]:
    """Text of each example, preferring the FreshRSS version of the same article.

    Candidates are embedded from FreshRSS text, so using the same text for a saved article
    keeps positives and candidates comparable.
    """
    texts: list[str] = []
    for example in examples:
        item = matched.get(example.canonical_url)
        if item is not None and len(item.content_text) >= min_item_chars:
            texts.append(embedding_text(item.title or example.title, item.content_text, max_chars))
        else:
            texts.append(embedding_text(example.title, example.text, max_chars))
    return texts


def _strongest_per_url(examples: Iterable[Example], settings: Settings) -> list[Example]:
    """Keep one example per URL and polarity, the one whose source weighs the most."""
    best: dict[tuple[str, Polarity], Example] = {}
    for example in examples:
        key = (example.canonical_url, example.polarity)
        current = best.get(key)
        if current is None or source_weight(example.source, settings) > source_weight(current.source, settings):
            best[key] = example
    return list(best.values())


def sample_negative_items(
    storage: Storage,
    *,
    as_of: datetime,
    exclude: set[str],
    size: int,
    seed: int,
) -> list[Item]:
    """Random FreshRSS items from before ``as_of`` that are not among the labelled URLs."""
    pool = [item_id for item_id, canonical, _ in storage.item_keys_before(as_of) if canonical not in exclude]
    if not pool or size <= 0:
        return []
    rng = np.random.default_rng(seed)
    chosen = rng.choice(len(pool), size=min(size, len(pool)), replace=False)
    items = storage.get_items(pool[int(i)] for i in sorted(chosen))
    return list(items.values())


def build_interest_model(
    storage: Storage,
    embedder: Embedder,
    settings: Settings,
    *,
    as_of: datetime,
    blogroll: Blogroll = EMPTY_BLOGROLL,
    seed: int = 0,
) -> InterestModel:
    """Train the interest model on everything known before ``as_of``.

    Only signals given before ``as_of`` are used, so the same function serves the daily run
    and the leak-free backtest in :mod:`gazzetta.evaluation`.
    """
    ranking = settings.ranking
    max_chars = settings.embedding.max_chars
    examples = _strongest_per_url(storage.examples(before=as_of), settings)
    matched = storage.items_by_canonical(e.canonical_url for e in examples)
    texts = _example_texts(examples, matched, max_chars=max_chars, min_item_chars=ranking.min_text_chars)
    labelled = [(example, text) for example, text in zip(examples, texts, strict=True) if text.strip()]
    positives = [(e, t) for e, t in labelled if e.polarity is Polarity.POSITIVE]
    negatives = [(e, t) for e, t in labelled if e.polarity is Polarity.NEGATIVE]

    def weight(example: Example) -> float:
        age_days = (as_of - example.created_at).total_seconds() / 86400
        return source_weight(example.source, settings) * time_decay(age_days, ranking.half_life_days)

    sampled = sample_negative_items(
        storage,
        as_of=as_of,
        exclude={e.canonical_url for e in examples},
        size=int(ranking.negative_ratio * len(positives)),
        seed=seed,
    )
    sampled_texts = [text for item in sampled if (text := item_text(item, max_chars)).strip()]

    all_texts = [t for _, t in positives] + [t for _, t in negatives] + sampled_texts
    vectors = embedder.embed(all_texts) if all_texts else np.zeros((0, 0), dtype=np.float32)
    n_pos, n_neg = len(positives), len(negatives)
    pos_vectors = vectors[:n_pos]
    neg_vectors = vectors[n_pos : n_pos + n_neg]
    explicit = np.array([e.source.is_explicit_negative for e, _ in negatives], dtype=bool)

    classifier: LogisticRegression | None = None
    n_negative_total = n_neg + len(sampled_texts)
    if n_pos >= _MIN_CLASS_SIZE and n_negative_total >= _MIN_CLASS_SIZE:
        labels = np.concatenate([np.ones(n_pos), np.zeros(n_negative_total)])
        sample_weight = np.concatenate(
            [
                [weight(e) for e, _ in positives],
                [weight(e) for e, _ in negatives],
                np.ones(len(sampled_texts)),
            ]
        )
        classifier = LogisticRegression(class_weight="balanced", max_iter=2000)
        classifier.fit(vectors, labels, sample_weight=sample_weight)
    else:
        logger.warning(
            "Not enough examples to train the classifier (%d positives, %d negatives): using similarity only",
            n_pos,
            n_negative_total,
        )

    affinity = compute_source_affinity(
        storage,
        [e for e, _ in positives],
        as_of=as_of,
        blogroll=blogroll,
        prior_strength=ranking.affinity_prior_strength,
        blogroll_bonus=ranking.blogroll_bonus,
    )
    logger.info(
        "Interest model: %d positives, %d explicit negatives, %d sampled negatives",
        n_pos,
        int(explicit.sum()),
        len(sampled_texts),
    )
    return InterestModel(
        as_of=as_of,
        positives=[e for e, _ in positives],
        positive_vectors=pos_vectors,
        positive_weights=np.array([weight(e) for e, _ in positives], dtype=np.float64),
        dislike_vectors=neg_vectors[explicit],
        classifier=classifier,
        affinity=affinity,
        knn_k=ranking.knn_k,
        negative_count=n_negative_total,
    )
