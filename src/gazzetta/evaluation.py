"""Leak-free backtest of the ranking on the owner's own history.

For every day ``D`` of the evaluation window:

* the model is trained only on signals given before the start of ``D``'s week (so no
  day sees its own answers, and one model serves the whole week);
* the pool is every item that reached FreshRSS on ``D`` and was not already labelled;
* the relevant items are those the owner saved to appletune after the training cutoff and
  within ``horizon_days`` of ``D``.

Each strategy ranks the pool and is judged on its top ``k``: recall, precision, nDCG and
hit rate (at least one relevant item in the top ``k``), averaged over the days that have
at least one relevant item. Simple baselines (random, recency, feed affinity alone) show
how much the learned signals add. ``tune`` searches the weights on the first two thirds
of the days and reports the result on the last third, to avoid fooling ourselves.
"""

from __future__ import annotations

import itertools
import logging
import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo

import numpy as np
from numpy.typing import NDArray

from gazzetta.config import Settings, WeightsSettings
from gazzetta.embeddings import Embedder
from gazzetta.models import ExampleSource, Item
from gazzetta.profile import InterestModel, build_interest_model, item_text
from gazzetta.ranking.scoring import Candidate, percentile_ranks, score_items
from gazzetta.ranking.selection import day_seed, select_picks
from gazzetta.sources.appletune import EMPTY_BLOGROLL, Blogroll
from gazzetta.storage import Storage
from gazzetta.timeutils import day_bounds

logger = logging.getLogger(__name__)

STRATEGIES = ("random", "recency", "source", "knn", "classifier", "combined", "gazzetta")
TUNED_COMPONENTS = ("clf", "knn", "src", "fresh")
TUNING_GRID: dict[str, tuple[float, ...]] = {
    "clf": (0.0, 0.5, 1.0, 2.0),
    "knn": (0.0, 0.5, 1.0, 2.0),
    "src": (0.0, 0.25, 0.5, 1.0),
    "fresh": (0.0, 0.2, 0.5),
}
_MIN_TUNING_DAYS = 6


@dataclass(frozen=True, slots=True)
class DayCase:
    """One day of the backtest."""

    day: date
    as_of: datetime
    end: datetime
    pool: list[Item]
    relevant: frozenset[str]


@dataclass(slots=True)
class Metrics:
    """Averaged ranking quality of one strategy."""

    name: str
    days: int = 0
    recall: float = 0.0
    precision: float = 0.0
    ndcg: float = 0.0
    hit_rate: float = 0.0
    hits: int = 0
    relevant: int = 0

    @property
    def micro_recall(self) -> float:
        """Relevant items found over all relevant items (days with many saves weigh more)."""
        return self.hits / self.relevant if self.relevant else 0.0


@dataclass(slots=True)
class TuningResult:
    """Best weights on the training days, compared with the defaults on the test days."""

    weights: dict[str, float]
    train_days: int
    test_days: int
    default_test: Metrics
    tuned_test: Metrics


@dataclass(slots=True)
class EvaluationReport:
    """Everything ``gazzetta evaluate`` prints."""

    first_day: date
    last_day: date
    k: int
    model: str
    days_total: int = 0
    days_evaluated: int = 0
    saved_in_window: int = 0
    saved_in_freshrss: int = 0
    metrics: list[Metrics] = field(default_factory=list)
    tuning: TuningResult | None = None


def ranking_metrics(ranked: Sequence[str], relevant: Collection[str], k: int) -> tuple[float, float, float, int]:
    """Recall, precision and nDCG at ``k``, plus the number of relevant items found."""
    top = list(ranked[:k])
    found = [index for index, item_id in enumerate(top) if item_id in relevant]
    hits = len(found)
    dcg = sum(1.0 / math.log2(index + 2) for index in found)
    ideal = sum(1.0 / math.log2(index + 2) for index in range(min(k, len(relevant))))
    recall = hits / len(relevant) if relevant else 0.0
    return recall, hits / k if k else 0.0, dcg / ideal if ideal else 0.0, hits


def _aggregate(name: str, rows: list[tuple[float, float, float, int, int]]) -> Metrics:
    metrics = Metrics(name=name, days=len(rows))
    if not rows:
        return metrics
    metrics.recall = float(np.mean([r[0] for r in rows]))
    metrics.precision = float(np.mean([r[1] for r in rows]))
    metrics.ndcg = float(np.mean([r[2] for r in rows]))
    metrics.hit_rate = float(np.mean([1.0 if r[3] else 0.0 for r in rows]))
    metrics.hits = sum(r[3] for r in rows)
    metrics.relevant = sum(r[4] for r in rows)
    return metrics


def week_start(day: date, zone: tzinfo) -> datetime:
    """Monday 00:00 (local) of ``day``'s week, in UTC."""
    monday = day - timedelta(days=day.weekday())
    return datetime.combine(monday, time.min, tzinfo=zone).astimezone(UTC)


def build_cases(
    storage: Storage,
    *,
    first_day: date,
    last_day: date,
    zone: tzinfo,
    horizon_days: int = 14,
) -> tuple[list[DayCase], int, int]:
    """Build the daily cases.

    Returns:
        The cases, the number of links saved during the window and how many of those
        exist among the stored items at all (the ceiling of what any ranking can find).
    """
    saved_at: dict[str, datetime] = {}
    for example in storage.examples(sources=[ExampleSource.LINKSAVED]):
        current = saved_at.get(example.canonical_url)
        saved_at[example.canonical_url] = min(current, example.created_at) if current else example.created_at
    labelled = storage.examples()

    cases: list[DayCase] = []
    day = first_day
    while day <= last_day:
        start, end = day_bounds(day, zone)
        as_of = week_start(day, zone)
        known = {e.canonical_url for e in labelled if e.created_at < as_of}
        pool: list[Item] = []
        seen: set[str] = set()
        for item in storage.items_crawled_between(start, end):
            if not item.url or item.canonical_url in known or item.canonical_url in seen:
                continue
            seen.add(item.canonical_url)
            pool.append(item)
        horizon = end + timedelta(days=horizon_days)
        relevant = frozenset(
            item.id
            for item in pool
            if as_of <= saved_at.get(item.canonical_url, datetime.max.replace(tzinfo=UTC)) <= horizon
        )
        cases.append(DayCase(day=day, as_of=as_of, end=end, pool=pool, relevant=relevant))
        day += timedelta(days=1)

    window_start, _ = day_bounds(first_day, zone)
    _, window_end = day_bounds(last_day, zone)
    in_window = [url for url, moment in saved_at.items() if window_start <= moment < window_end]
    matched = storage.items_by_canonical(in_window)
    return cases, len(in_window), len(matched)


def _rank(strategy: str, case: DayCase, candidates: list[Candidate], settings: Settings, k: int) -> list[str]:
    n = len(candidates)
    if strategy == "gazzetta":
        selected = select_picks(candidates, settings.ranking, day=case.day, count=k)
        return [candidate.item.id for candidate, _ in selected]
    if strategy == "random":
        order = np.random.default_rng(day_seed(case.day)).permutation(n)
    else:
        values: NDArray[np.float64]
        if strategy == "recency":
            values = np.array([c.item.published_at.timestamp() for c in candidates])
        elif strategy == "combined":
            values = np.array([c.score for c in candidates])
        else:
            component = {"source": "src", "knn": "knn", "classifier": "clf"}[strategy]
            values = np.array([c.components[component] for c in candidates])
        order = np.argsort(-values, kind="stable")
    return [candidates[int(i)].item.id for i in order[:k]]


def _weighted_scores(prepared: dict[str, NDArray[np.float64]], weights: dict[str, float]) -> NDArray[np.float64]:
    total = prepared["extra"].copy()
    for name in TUNED_COMPONENTS:
        total += weights[name] * prepared[name]
    return total


def _prepare(candidates: list[Candidate], settings: Settings) -> dict[str, NDArray[np.float64]]:
    """Percentiles of the tunable components and the fixed part of the score."""
    weights = settings.ranking.weights
    prepared = {
        name: percentile_ranks(np.array([c.components[name] for c in candidates])) for name in TUNED_COMPONENTS
    }
    prepared["extra"] = np.array(
        [-weights.neg * c.components["neg"] + weights.boost * c.components["boost"] for c in candidates]
    )
    return prepared


def _evaluate_weights(
    cases: list[tuple[DayCase, list[Candidate], dict[str, NDArray[np.float64]]]],
    weights: dict[str, float],
    k: int,
    name: str,
) -> Metrics:
    rows = []
    for case, candidates, prepared in cases:
        order = np.argsort(-_weighted_scores(prepared, weights), kind="stable")[:k]
        ranked = [candidates[int(i)].item.id for i in order]
        recall, precision, ndcg, hits = ranking_metrics(ranked, case.relevant, k)
        rows.append((recall, precision, ndcg, hits, len(case.relevant)))
    return _aggregate(name, rows)


def tune_weights(
    scored: list[tuple[DayCase, list[Candidate]]],
    settings: Settings,
    k: int,
) -> TuningResult | None:
    """Grid-search the component weights on the first two thirds of the days."""
    if len(scored) < _MIN_TUNING_DAYS:
        return None
    prepared = [(case, candidates, _prepare(candidates, settings)) for case, candidates in scored]
    split = max(1, (len(prepared) * 2) // 3)
    train, test = prepared[:split], prepared[split:]
    best: tuple[float, float, dict[str, float]] | None = None
    for values in itertools.product(*(TUNING_GRID[name] for name in TUNED_COMPONENTS)):
        weights = dict(zip(TUNED_COMPONENTS, values, strict=True))
        if not any(weights[name] for name in ("clf", "knn", "src")):
            continue
        metrics = _evaluate_weights(train, weights, k, "train")
        key = (metrics.recall, metrics.ndcg)
        if best is None or key > best[:2]:
            best = (*key, weights)
    if best is None:  # pragma: no cover - the grid always has valid combinations
        return None
    defaults = settings.ranking.weights
    default_weights = {name: float(getattr(defaults, name)) for name in TUNED_COMPONENTS}
    return TuningResult(
        weights=best[2],
        train_days=len(train),
        test_days=len(test),
        default_test=_evaluate_weights(test, default_weights, k, "default weights"),
        tuned_test=_evaluate_weights(test, best[2], k, "tuned weights"),
    )


def evaluate(
    storage: Storage,
    embedder: Embedder,
    settings: Settings,
    *,
    first_day: date,
    last_day: date,
    zone: tzinfo,
    k: int | None = None,
    horizon_days: int = 14,
    tune: bool = False,
    blogroll: Blogroll = EMPTY_BLOGROLL,
    progress: Callable[[str], None] | None = None,
) -> EvaluationReport:
    """Run the backtest and return the report."""
    k = k or settings.ranking.daily_count
    report = EvaluationReport(first_day=first_day, last_day=last_day, k=k, model=embedder.model_name)
    cases, report.saved_in_window, report.saved_in_freshrss = build_cases(
        storage, first_day=first_day, last_day=last_day, zone=zone, horizon_days=horizon_days
    )
    report.days_total = len(cases)
    models: dict[datetime, InterestModel] = {}
    scored: list[tuple[DayCase, list[Candidate]]] = []
    for case in cases:
        if not case.relevant:
            continue
        if progress is not None:
            progress(f"{case.day.isoformat()}: {len(case.pool)} items, {len(case.relevant)} relevant")
        model = models.get(case.as_of)
        if model is None:
            model = build_interest_model(
                storage, embedder, settings, as_of=case.as_of, blogroll=blogroll, seed=day_seed(case.day)
            )
            models[case.as_of] = model
        vectors = embedder.embed([item_text(item, settings.embedding.max_chars) for item in case.pool])
        scored.append((case, score_items(case.pool, vectors, model, settings.ranking, now=case.end)))
    report.days_evaluated = len(scored)

    for strategy in STRATEGIES:
        rows = []
        for case, candidates in scored:
            ranked = _rank(strategy, case, candidates, settings, k)
            recall, precision, ndcg, hits = ranking_metrics(ranked, case.relevant, k)
            rows.append((recall, precision, ndcg, hits, len(case.relevant)))
        report.metrics.append(_aggregate(strategy, rows))

    if tune:
        report.tuning = tune_weights(scored, settings, k)
    return report


def weights_from(result: TuningResult, base: WeightsSettings) -> WeightsSettings:
    """Copy of ``base`` with the tuned weights applied."""
    return base.model_copy(update=result.weights)
