"""Feedback: explicit likes and dislikes, implicit negatives, and how good the picks turned out.

Most feedback needs no extra interface. Saving a link to appletune, starring an item in
FreshRSS or tagging it with the dislike label are all picked up by ``gazzetta sync``. The
helpers here cover the command line and the optional "ignored pick" negatives.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from gazzetta.models import Example, ExampleSource, Polarity
from gazzetta.sources.extractor import ArticleExtractor
from gazzetta.storage import Storage
from gazzetta.text import canonicalize_url, title_from_url

POSITIVE_FEEDBACK_SOURCES = (ExampleSource.LINKSAVED, ExampleSource.STARRED, ExampleSource.LIKE)
_IMPLICIT_LOOKBACK_DAYS = 120


def record_feedback(
    storage: Storage,
    url: str,
    polarity: Polarity,
    *,
    now: datetime,
    extractor: ArticleExtractor | None = None,
) -> Example:
    """Store a like or dislike for ``url`` and drop the opposite one if present.

    The text comes from FreshRSS when the article is known, otherwise from the web page.
    """
    canonical = canonicalize_url(url)
    if not canonical:
        msg = f"Not a valid URL: {url!r}"
        raise ValueError(msg)
    item = storage.items_by_canonical([canonical]).get(canonical)
    title, text = (item.title, item.content_text) if item is not None else ("", "")
    if item is None and extractor is not None:
        page = extractor.fetch(url)
        if page is not None:
            title, text = page.title, page.text
    source = ExampleSource.LIKE if polarity is Polarity.POSITIVE else ExampleSource.DISLIKE
    opposite = ExampleSource.DISLIKE if polarity is Polarity.POSITIVE else ExampleSource.LIKE
    example = Example(
        source=source,
        polarity=polarity,
        url=item.url if item is not None else url,
        canonical_url=canonical,
        title=title or title_from_url(url),
        text=text,
        created_at=now,
    )
    storage.upsert_examples([example])
    storage.delete_example(opposite, canonical)
    return example


def implicit_negatives(storage: Storage, *, today: date, after_days: int, zone: tzinfo) -> list[Example]:
    """Picks older than ``after_days`` that were never saved, starred or liked."""
    last_day = today - timedelta(days=after_days)
    picks = storage.picks_between(last_day - timedelta(days=_IMPLICIT_LOOKBACK_DAYS), last_day)
    liked = {e.canonical_url for e in storage.examples(sources=POSITIVE_FEEDBACK_SOURCES)}
    negatives: list[Example] = []
    for pick in picks:
        if pick.item.canonical_url in liked or pick.item.is_starred:
            continue
        negatives.append(
            Example(
                source=ExampleSource.IGNORED_PICK,
                polarity=Polarity.NEGATIVE,
                url=pick.item.url,
                canonical_url=pick.item.canonical_url,
                title=pick.item.title,
                text=pick.item.content_text,
                created_at=datetime.combine(pick.day + timedelta(days=after_days), time.min, tzinfo=zone),
            )
        )
    return negatives


@dataclass(frozen=True, slots=True)
class PickPrecision:
    """How many recent picks the owner later saved, starred or liked."""

    hits: int
    total: int

    @property
    def ratio(self) -> float:
        """Share of picks that turned out to be good (0 when there were no picks)."""
        return self.hits / self.total if self.total else 0.0


def pick_precision(storage: Storage, *, first_day: date, last_day: date) -> PickPrecision:
    """Real-world precision of the picks between two days."""
    picks = storage.picks_between(first_day, last_day)
    liked = {e.canonical_url for e in storage.examples(sources=POSITIVE_FEEDBACK_SOURCES)}
    hits = sum(1 for pick in picks if pick.item.canonical_url in liked or pick.item.is_starred)
    return PickPrecision(hits=hits, total=len(picks))
