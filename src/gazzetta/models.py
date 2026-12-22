"""Domain objects shared across the package.

They are plain dataclasses: storage, ranking and delivery all speak this vocabulary,
so no module needs to know how another one stores or fetches data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import IntEnum, StrEnum


@dataclass(frozen=True, slots=True)
class Feed:
    """A FreshRSS subscription, or a feed of the collection."""

    id: str
    """Google Reader stream id, e.g. ``feed/42``."""
    title: str
    url: str = ""
    """URL of the XML feed."""
    html_url: str = ""
    """URL of the website the feed belongs to."""
    categories: tuple[str, ...] = ()


@dataclass(slots=True)
class Item:
    """An article coming from FreshRSS or the feed collection: the unit we rank and deliver."""

    id: str
    """Google Reader item id (long form), used to tag the item back in FreshRSS.

    Items of the feed collection use ``gazzetta:item/…`` instead.
    """
    feed_id: str
    url: str
    canonical_url: str
    title: str
    published_at: datetime
    crawled_at: datetime
    content_text: str = ""
    author: str = ""
    feed_title: str = ""
    is_read: bool = False
    is_starred: bool = False
    labels: tuple[str, ...] = ()
    enriched: bool = False
    """True once the full article text replaced the feed excerpt."""
    extractable: bool | None = None
    """Whether the article page could be turned into clean text (``None`` when never tried)."""


class Polarity(IntEnum):
    """Direction of a training signal."""

    POSITIVE = 1
    NEGATIVE = -1


class ExampleSource(StrEnum):
    """Where a labelled example comes from. Each source has its own weight."""

    LINKSAVED = "linksaved"
    HUGO_BLOG = "hugo_blog"
    GHOST_BLOG = "ghost_blog"
    STARRED = "starred"
    LIKE = "like"
    DISLIKE = "dislike"
    DISLIKE_LABEL = "dislike_label"
    IGNORED_PICK = "ignored_pick"

    @property
    def is_authored(self) -> bool:
        """True for the owner's own writing rather than something they picked."""
        return self in {ExampleSource.HUGO_BLOG, ExampleSource.GHOST_BLOG}

    @property
    def is_explicit_negative(self) -> bool:
        """True for negatives the owner expressed on purpose."""
        return self in {ExampleSource.DISLIKE, ExampleSource.DISLIKE_LABEL}


@dataclass(frozen=True, slots=True)
class Example:
    """A labelled piece of text: something the owner liked, wrote or rejected."""

    source: ExampleSource
    polarity: Polarity
    url: str
    canonical_url: str
    title: str
    text: str
    created_at: datetime
    """When the signal was given: save time, publication date, or feedback time."""


@dataclass(frozen=True, slots=True)
class Explanation:
    """Why an item was picked, in a form every delivery channel can render."""

    similar_title: str | None = None
    similar_url: str | None = None
    similar_date: date | None = None
    similar_source: ExampleSource | None = None
    similarity: float | None = None
    feed_saved_count: int = 0
    exploration: bool = False
    boosts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Pick:
    """An item selected for a given day, with its rank and explanation."""

    day: date
    rank: int
    item: Item
    score: float
    explanation: Explanation = field(default_factory=Explanation)

    @property
    def exploration(self) -> bool:
        """True when the pick fills the exploration slot."""
        return self.explanation.exploration
