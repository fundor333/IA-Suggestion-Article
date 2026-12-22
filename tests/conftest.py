"""Shared fixtures: isolated settings, a temporary database, a fast embedder and data factories.

Nothing here touches the network or downloads a model: HTTP is mocked with respx and the
embeddings come from the lexical :class:`~gazzetta.embeddings.HashingEmbedder`.
"""

from __future__ import annotations

import itertools
import os
import random
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gazzetta.config import Settings, load_settings
from gazzetta.embeddings import HashingEmbedder
from gazzetta.models import Example, ExampleSource, Feed, Item, Polarity
from gazzetta.storage import Storage
from gazzetta.text import canonicalize_url

FIXTURES = Path(__file__).parent / "fixtures"
# 05:30 in Rome, the time of the daily run.
NOW = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)

# Vocabularies of synthetic topics: the owner likes the first three.
_TOPIC_WORDS: dict[str, str] = {
    "python": "python django packaging pytest typing asyncio virtualenv ruff wheel interpreter",
    "homelab": "homelab proxmox docker server backup raspberry zfs selfhosted nginx container",
    "manga": "manga anime cosplay fumetti fiera lucca otaku shonen illustrazioni tankobon",
    "sports": "football league match goal player transfer coach stadium season referee",
    "finance": "stocks market investor earnings bank inflation bonds trading dividend portfolio",
    "celebrity": "celebrity gossip actor premiere carpet award fashion paparazzi starlet tabloid",
}
TOPICS: dict[str, list[str]] = {topic: words.split() for topic, words in _TOPIC_WORDS.items()}
LIKED_TOPICS = ("python", "homelab", "manga")
_FILLER = ["the", "a", "of", "and", "to", "in", "with", "for", "on", "this", "that", "today", "new", "about"]


def topic_text(topic: str, rng: random.Random, words: int = 80) -> str:
    """Pseudo-article: mostly words of ``topic`` plus filler."""
    vocabulary = TOPICS[topic]
    return " ".join(rng.choice(vocabulary) if rng.random() < 0.7 else rng.choice(_FILLER) for _ in range(words))


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Ignore the developer's own config file and GAZZETTA_* variables."""
    for key in list(os.environ):
        if key.startswith("GAZZETTA_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GAZZETTA_CONFIG", str(tmp_path / "missing-config.toml"))


def build_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Offline settings: hashing embeddings, no blogs or appletune, no page downloads."""
    base: dict[str, Any] = {
        "data_dir": str(tmp_path / "data"),
        "embedding": {"model": "hashing-256"},
        "sources": {
            "appletune": {"enabled": False},
            "hugo_blog": {"enabled": False},
            "ghost_blog": {"enabled": False},
            "fetch_missing_text": False,
        },
        "ranking": {"enrich_top_k": 0, "min_text_chars": 50, "window_hours": 36},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return load_settings(None, **base)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    with Storage(tmp_path / "test.sqlite3") as db:
        yield db


@pytest.fixture
def embedder() -> HashingEmbedder:
    return HashingEmbedder(dim=256)


_ids = itertools.count(1)


def make_item(
    title: str = "",
    text: str = "",
    *,
    feed_id: str = "feed/1",
    url: str | None = None,
    crawled: datetime = NOW - timedelta(hours=2),
    published: datetime | None = None,
    **fields: Any,
) -> Item:
    """An :class:`Item` with sensible defaults."""
    number = next(_ids)
    url = url or f"https://{feed_id.replace('/', '')}.example.org/posts/{number}"
    return Item(
        id=f"tag:google.com,2005:reader/item/{number:016x}",
        feed_id=feed_id,
        url=url,
        canonical_url=canonicalize_url(url),
        title=title or f"Article {number}",
        published_at=published or crawled,
        crawled_at=crawled,
        content_text=text,
        feed_title=fields.pop("feed_title", f"Feed {feed_id}"),
        **fields,
    )


def make_example(
    title: str,
    text: str,
    *,
    source: ExampleSource = ExampleSource.LINKSAVED,
    url: str | None = None,
    created: datetime = NOW - timedelta(days=10),
    polarity: Polarity | None = None,
) -> Example:
    """An :class:`Example`; the polarity follows the source unless given."""
    url = url or f"https://saved.example.net/{next(_ids)}"
    if polarity is None:
        negative = source.is_explicit_negative or source is ExampleSource.IGNORED_PICK
        polarity = Polarity.NEGATIVE if negative else Polarity.POSITIVE
    return Example(
        source=source,
        polarity=polarity,
        url=url,
        canonical_url=canonicalize_url(url),
        title=title,
        text=text,
        created_at=created,
    )


@pytest.fixture(name="make_item")
def make_item_fixture() -> Callable[..., Item]:
    return make_item


@pytest.fixture(name="make_example")
def make_example_fixture() -> Callable[..., Example]:
    return make_example


def populate_history(
    storage: Storage,
    *,
    now: datetime = NOW,
    days: int = 40,
    per_day: int = 30,
    seed: int = 7,
    save_rate: float = 0.25,
) -> list[Item]:
    """Fill the database with a synthetic history with a known signal.

    Six feeds publish every day, one topic each. The owner saves (to appletune) a share of
    the items about the liked topics, a few days after they arrive, and nothing else.
    """
    rng = random.Random(seed)
    feeds = [
        Feed(id=f"feed/{index}", title=f"{topic.title()} Weekly", url=f"https://{topic}.example.org/feed.xml")
        for index, topic in enumerate(TOPICS, start=1)
    ]
    storage.upsert_feeds(feeds, now)
    topic_of_feed = {feed.id: topic for feed, topic in zip(feeds, TOPICS, strict=True)}
    items: list[Item] = []
    saved: list[Example] = []
    for day in range(days, -1, -1):
        for _ in range(per_day):
            feed_id = rng.choice(list(topic_of_feed))
            topic = topic_of_feed[feed_id]
            crawled = now - timedelta(days=day, hours=rng.uniform(0, 20))
            item = make_item(
                f"{topic} {rng.choice(TOPICS[topic])} {rng.choice(TOPICS[topic])}",
                topic_text(topic, rng),
                feed_id=feed_id,
                crawled=crawled,
                feed_title=f"{topic.title()} Weekly",
            )
            items.append(item)
            if topic in LIKED_TOPICS and rng.random() < save_rate:
                saved_at = crawled + timedelta(days=rng.uniform(0.2, 3))
                if saved_at < now:
                    saved.append(make_example(item.title, item.content_text, url=item.url, created=saved_at))
    storage.upsert_items(items, now)
    storage.upsert_examples(saved)
    return items
