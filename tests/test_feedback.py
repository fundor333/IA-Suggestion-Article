from datetime import date, timedelta

import httpx
import pytest
import respx

from conftest import FIXTURES, NOW
from gazzetta.feedback import implicit_negatives, pick_precision, record_feedback
from gazzetta.models import ExampleSource, Explanation, Pick, Polarity
from gazzetta.sources.extractor import ArticleExtractor
from gazzetta.storage import Storage
from gazzetta.timeutils import get_zone

ZONE = get_zone("Europe/Rome")


def test_like_and_dislike_replace_each_other(storage: Storage, make_item) -> None:
    item = make_item("Known article", "Text from FreshRSS", url="https://known.example/post")
    storage.upsert_items([item], NOW)
    liked = record_feedback(storage, "http://www.known.example/post/?utm_source=x", Polarity.POSITIVE, now=NOW)
    assert (liked.source, liked.title, liked.text) == (ExampleSource.LIKE, "Known article", "Text from FreshRSS")
    assert liked.url == "https://known.example/post"

    record_feedback(storage, "https://known.example/post", Polarity.NEGATIVE, now=NOW)
    assert storage.count_examples_by_source() == {"dislike": 1}


def test_feedback_on_unknown_url_downloads_the_page(storage: Storage) -> None:
    html = (FIXTURES / "article.html").read_text()
    with httpx.Client() as http, respx.mock() as router:
        router.get("https://new.example/review").respond(text=html, headers={"content-type": "text/html"})
        example = record_feedback(
            storage,
            "https://new.example/review",
            Polarity.POSITIVE,
            now=NOW,
            extractor=ArticleExtractor(http, per_host_interval=0),
        )
    assert example.title == "A careful review of an old manga"
    assert "translation" in example.text


def test_feedback_without_text_uses_the_url(storage: Storage) -> None:
    example = record_feedback(storage, "https://offline.example/the-best-pens/", Polarity.POSITIVE, now=NOW)
    assert example.title == "the best pens"
    assert example.text == ""
    with pytest.raises(ValueError, match="valid URL"):
        record_feedback(storage, "   ", Polarity.POSITIVE, now=NOW)


def store_picks(storage: Storage, items, day: date) -> list[Pick]:
    storage.upsert_items(items, NOW)
    picks = [
        Pick(day=day, rank=i + 1, item=item, score=1.0, explanation=Explanation()) for i, item in enumerate(items)
    ]
    storage.save_picks(day, picks, NOW)
    return picks


def test_implicit_negatives_and_precision(storage: Storage, make_item, make_example) -> None:
    today = date(2026, 12, 21)
    old_day = today - timedelta(days=10)
    saved, starred, ignored = make_item("saved"), make_item("starred", is_starred=True), make_item("ignored")
    store_picks(storage, [saved, starred, ignored], old_day)
    recent = store_picks(storage, [make_item("too recent")], today - timedelta(days=2))
    storage.upsert_examples([make_example("saved", "", url=saved.url)])

    negatives = implicit_negatives(storage, today=today, after_days=7, zone=ZONE)
    assert [(n.title, n.source, n.polarity) for n in negatives] == [
        ("ignored", ExampleSource.IGNORED_PICK, Polarity.NEGATIVE)
    ]
    assert negatives[0].created_at.date() == old_day + timedelta(days=7)

    precision = pick_precision(storage, first_day=today - timedelta(days=30), last_day=today)
    assert (precision.hits, precision.total) == (2, 4)
    assert precision.ratio == 0.5
    assert recent[0].item.title == "too recent"
    assert pick_precision(storage, first_day=today, last_day=today).ratio == 0.0
