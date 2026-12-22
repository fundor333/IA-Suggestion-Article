from datetime import date, timedelta
from pathlib import Path

import pytest

from conftest import NOW, build_settings, populate_history
from gazzetta.config import Settings, WeightsSettings
from gazzetta.embeddings import CachedEmbedder, HashingEmbedder
from gazzetta.evaluation import STRATEGIES, build_cases, evaluate, ranking_metrics, week_start, weights_from
from gazzetta.storage import Storage
from gazzetta.timeutils import get_zone

ZONE = get_zone("Europe/Rome")
LAST_DAY = date(2026, 12, 20)


def test_ranking_metrics() -> None:
    recall, precision, ndcg, hits = ranking_metrics(["a", "x", "b"], {"a", "b"}, k=3)
    assert (recall, hits) == (1.0, 2)
    assert precision == pytest.approx(2 / 3)
    assert 0 < ndcg < 1
    assert ranking_metrics(["a", "b"], {"a", "b"}, k=2)[2] == pytest.approx(1.0)
    assert ranking_metrics(["x"], set(), k=1) == (0.0, 0.0, 0.0, 0)


def test_week_start_is_monday_midnight_local() -> None:
    start = week_start(date(2026, 12, 20), ZONE)  # a Sunday
    assert start.astimezone(ZONE).date() == date(2026, 12, 14)
    assert start.astimezone(ZONE).hour == 0


def test_cases_never_leak_future_labels(storage: Storage) -> None:
    populate_history(storage)
    cases, saved_in_window, saved_in_freshrss = build_cases(
        storage, first_day=LAST_DAY - timedelta(days=13), last_day=LAST_DAY, zone=ZONE
    )
    assert len(cases) == 14
    assert saved_in_window == saved_in_freshrss > 0  # every synthetic save is a FreshRSS item
    saved_at = {e.canonical_url: e.created_at for e in storage.examples()}
    for case in cases:
        pool_urls = {item.canonical_url for item in case.pool}
        assert all(saved_at.get(url, case.as_of) >= case.as_of for url in pool_urls)  # nothing already known
        for item in case.pool:
            if item.id in case.relevant:
                assert saved_at[item.canonical_url] >= case.as_of


def test_backtest_beats_the_baselines(storage: Storage, settings: Settings) -> None:
    populate_history(storage, days=50)
    embedder = CachedEmbedder(HashingEmbedder(dim=256), storage)
    messages: list[str] = []
    report = evaluate(
        storage,
        embedder,
        settings,
        first_day=LAST_DAY - timedelta(days=20),
        last_day=LAST_DAY,
        zone=ZONE,
        k=5,
        tune=True,
        progress=messages.append,
    )
    metrics = {m.name: m for m in report.metrics}
    assert list(metrics) == list(STRATEGIES)
    assert report.days_evaluated > 10
    assert len(messages) == report.days_evaluated
    for strategy in ("source", "knn", "classifier", "combined"):
        assert metrics[strategy].recall > metrics["random"].recall + 0.1, strategy
    # The full selection gives one of the five slots to exploration: still better than chance.
    assert metrics["gazzetta"].recall > metrics["random"].recall
    assert metrics["gazzetta"].hit_rate > metrics["random"].hit_rate

    tuning = report.tuning
    assert tuning is not None
    assert tuning.train_days + tuning.test_days == report.days_evaluated
    assert set(tuning.weights) == {"clf", "knn", "src", "fresh"}
    tuned = weights_from(tuning, settings.ranking.weights)
    assert isinstance(tuned, WeightsSettings)
    assert tuned.neg == settings.ranking.weights.neg


def test_without_exploration_the_full_selection_matches_the_ranking(storage: Storage, tmp_path: Path) -> None:
    populate_history(storage, days=50)
    settings = build_settings(tmp_path, ranking={"exploration_slots": 0})
    report = evaluate(
        storage,
        HashingEmbedder(dim=256),
        settings,
        first_day=LAST_DAY - timedelta(days=20),
        last_day=LAST_DAY,
        zone=ZONE,
        k=5,
    )
    metrics = {m.name: m for m in report.metrics}
    assert metrics["gazzetta"].recall >= metrics["combined"].recall - 0.05


def test_backtest_without_history(storage: Storage, settings: Settings) -> None:
    report = evaluate(
        storage,
        HashingEmbedder(dim=64),
        settings,
        first_day=NOW.date() - timedelta(days=7),
        last_day=NOW.date(),
        zone=ZONE,
        tune=True,
    )
    assert report.days_evaluated == 0
    assert report.tuning is None
    assert all(m.days == 0 for m in report.metrics)
