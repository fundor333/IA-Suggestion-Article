from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from conftest import NOW
from gazzetta.models import Example, ExampleSource, Explanation, Feed, Item, Pick
from gazzetta.storage import MIGRATIONS, Storage, explanation_from_json, explanation_to_json


def test_migrations_are_applied_once(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite3"
    with Storage(path) as db:
        assert db.schema_version == len(MIGRATIONS)
    with Storage(path) as db:  # reopening does not fail on existing tables
        assert db.schema_version == len(MIGRATIONS)


def test_feeds_round_trip(storage: Storage) -> None:
    storage.upsert_feeds([Feed(id="feed/1", title="One", url="https://a/feed", categories=("Tech",))], NOW)
    storage.upsert_feeds([Feed(id="feed/1", title="Renamed", url="https://a/feed", categories=("Tech", "Dev"))], NOW)
    assert storage.feeds()["feed/1"] == Feed(
        id="feed/1", title="Renamed", url="https://a/feed", categories=("Tech", "Dev")
    )


def test_items_round_trip_and_enriched_text_is_kept(storage: Storage, make_item: Callable[..., Item]) -> None:
    item = make_item("Title", "short excerpt", labels=("x",), is_starred=True)
    storage.upsert_items([item], NOW)
    storage.set_item_text(item.id, "the full article text", extractable=True)
    item.is_read = True
    storage.upsert_items([item], NOW)  # FreshRSS sends the excerpt again
    stored = storage.get_items([item.id])[item.id]
    assert stored.content_text == "the full article text"
    assert stored.enriched
    assert stored.extractable is True
    assert stored.is_read
    assert stored.is_starred
    assert stored.labels == ("x",)
    assert stored.published_at == item.published_at


def test_items_queries(storage: Storage, make_item: Callable[..., Item]) -> None:
    old = make_item("old", crawled=NOW - timedelta(days=3), feed_id="feed/1")
    new = make_item("new", crawled=NOW - timedelta(hours=1), feed_id="feed/2")
    storage.upsert_items([old, new], NOW)
    assert [i.id for i in storage.items_crawled_between(NOW - timedelta(days=1), NOW)] == [new.id]
    assert storage.items_by_canonical([new.canonical_url, "https://unknown/"]).keys() == {new.canonical_url}
    assert storage.count_items_by_feed(before=NOW - timedelta(days=1)) == {"feed/1": 1}
    assert [key[0] for key in storage.item_keys_before(NOW - timedelta(days=1))] == [old.id]
    total, oldest, newest = storage.item_stats()
    assert (total, oldest, newest) == (2, old.crawled_at, new.crawled_at)
    storage.set_extractable(new.id, extractable=False)
    assert storage.get_items([new.id])[new.id].extractable is False


def test_examples_replace_and_filters(storage: Storage, make_example: Callable[..., Example]) -> None:
    first = make_example("a", "text a", created=NOW - timedelta(days=5))
    second = make_example("b", "text b", created=NOW - timedelta(days=1))
    starred = make_example("c", "text c", source=ExampleSource.STARRED)
    storage.upsert_examples([first, second, starred])
    assert {e.title for e in storage.examples(before=NOW - timedelta(days=2))} == {"a", "c"}
    assert [e.title for e in storage.examples(sources=[ExampleSource.STARRED])] == ["c"]
    assert storage.examples(sources=[]) == []

    storage.replace_examples(ExampleSource.LINKSAVED, [second])
    assert storage.count_examples_by_source() == {"linksaved": 1, "starred": 1}
    assert storage.delete_example(ExampleSource.STARRED, starred.canonical_url)
    assert not storage.delete_example(ExampleSource.STARRED, starred.canonical_url)


def test_vectors_round_trip(storage: Storage) -> None:
    vectors = {"k1": np.array([0.6, 0.8], dtype=np.float32), "k2": np.array([1.0, 0.0], dtype=np.float32)}
    storage.put_vectors("model-x", vectors)
    loaded = storage.get_vectors(["k1", "k2", "missing"])
    assert loaded.keys() == {"k1", "k2"}
    np.testing.assert_allclose(loaded["k1"], vectors["k1"])
    assert storage.count_vectors() == {"model-x": 2}


def test_picks_round_trip(storage: Storage, make_item: Callable[..., Item]) -> None:
    items = [make_item(f"t{i}") for i in range(3)]
    storage.upsert_items(items, NOW)
    day = date(2026, 12, 21)
    explanation = Explanation(
        similar_title="Saved thing",
        similar_url="https://saved/1",
        similar_date=date(2026, 11, 2),
        similar_source=ExampleSource.LINKSAVED,
        similarity=0.71,
        feed_saved_count=3,
        exploration=True,
        boosts=("python",),
    )
    picks = [
        Pick(day=day, rank=i + 1, item=item, score=1.0 - i / 10, explanation=explanation)
        for i, item in enumerate(items)
    ]
    storage.save_picks(day, picks, NOW)
    storage.save_picks(day - timedelta(days=1), picks[:1], NOW)
    loaded = storage.picks_for_day(day)
    assert [p.rank for p in loaded] == [1, 2, 3]
    assert loaded[0].explanation == explanation
    assert loaded[0].item.id == items[0].id
    assert storage.picked_item_ids() == {i.id for i in items}
    assert storage.pick_days() == [day, day - timedelta(days=1)]
    assert storage.pick_days(until=day - timedelta(days=1)) == [day - timedelta(days=1)]
    assert storage.picks_between(day - timedelta(days=1), day)[0].day == day  # newest day first

    storage.save_picks(day, picks[:1], NOW)  # replacing a day drops the old ranks
    assert len(storage.picks_for_day(day)) == 1


def test_explanation_json_is_tolerant() -> None:
    assert explanation_from_json("{}") == Explanation()
    explanation = Explanation(similar_source=ExampleSource.HUGO_BLOG, boosts=("a", "b"))
    assert explanation_from_json(explanation_to_json(explanation)) == explanation


def test_deliveries_and_state(storage: Storage) -> None:
    day = date(2026, 12, 21)
    assert storage.delivery_status(day, "web") is None
    storage.record_delivery(day, "web", "error", "boom", NOW)
    storage.record_delivery(day, "web", "ok", "3 files", NOW)
    assert storage.delivery_status(day, "web") == "ok"
    assert storage.get_state("x") is None
    storage.set_state("x", "1")
    storage.set_state("x", "2")
    assert storage.get_state("x") == "2"


def test_reset_by_day_and_clear(
    storage: Storage, make_item: Callable[..., Item], make_example: Callable[..., Example]
) -> None:
    old = make_item("Old", crawled=NOW - timedelta(days=5))
    kept = make_item("Picked later", crawled=NOW - timedelta(days=5))
    recent = make_item("Recent", crawled=NOW - timedelta(hours=1))
    storage.upsert_items([old, kept, recent], NOW)
    first, second = date(2026, 12, 18), date(2026, 12, 20)
    storage.save_picks(first, [Pick(day=first, rank=1, item=old, score=1.0)], NOW)
    storage.save_picks(second, [Pick(day=second, rank=1, item=kept, score=1.0)], NOW)
    storage.record_delivery(first, "markdown", "ok")
    storage.record_delivery(second, "markdown", "ok")
    like = make_example("Liked", "text", source=ExampleSource.LIKE, created=NOW - timedelta(days=4))
    saved = make_example("Saved", "text", created=NOW - timedelta(days=4))
    storage.upsert_examples([like, saved])

    assert storage.delete_picks(first) == 1
    assert storage.delete_deliveries(first) == 1
    assert storage.pick_days() == [second]
    assert storage.delivery_status(second, "markdown") == "ok"

    assert storage.delete_items(NOW - timedelta(days=1)) == 1  # the item picked on the 20th stays
    assert set(storage.get_items([old.id, kept.id, recent.id])) == {kept.id, recent.id}
    assert storage.delete_examples([ExampleSource.LIKE, ExampleSource.DISLIKE], NOW) == 1
    assert storage.delete_examples([], NOW) == 0
    assert [e.source for e in storage.examples()] == [ExampleSource.LINKSAVED]

    storage.set_state("key", "value")
    removed = storage.clear()
    assert removed["picks"] == 1
    assert removed["items"] == 2
    assert storage.item_stats()[0] == 0
    assert storage.examples() == []
    assert storage.get_state("key") is None
    assert storage.delete_picks() == 0
