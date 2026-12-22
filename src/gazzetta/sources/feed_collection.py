"""Feeds that gazzetta downloads by itself, besides FreshRSS.

The collection lives in ``feeds.toml``, next to ``config.toml``, and is managed with
``gazzetta feeds add/remove/list/import`` (editing the file by hand is fine too). It can
be the only source of articles, or sit next to FreshRSS. At each sync
gazzetta downloads every feed of the collection and stores its entries as candidate
items, next to the ones coming from FreshRSS.

Collected items and feeds get ids of their own (``gazzetta:item/…``, ``gazzetta:feed/…``),
so they never clash with FreshRSS ids, and channels that talk to FreshRSS can skip them.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import time
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Self
from urllib.parse import urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup
from lxml import etree  # ty: ignore[missing-module-member]  # compiled module, no stubs

from gazzetta.config import ConfigFileError
from gazzetta.delivery.base import write_atomic
from gazzetta.models import Feed, Item
from gazzetta.text import canonicalize_url, domain_of, html_to_text, normalize_whitespace
from gazzetta.timeutils import from_timestamp

FEED_ID_PREFIX = "gazzetta:feed/"
ITEM_ID_PREFIX = "gazzetta:item/"
_FEED_KEYS = {"url", "title", "categories", "added"}
_FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/xml", "text/xml"}

HEADER = """\
# Feeds that gazzetta downloads by itself at every sync, besides FreshRSS.
# Manage them with `gazzetta feeds add URL`, `gazzetta feeds remove URL` and `gazzetta feeds list`,
# or edit this file by hand: one [[feed]] table per feed, only `url` is required.
"""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]


def is_collected_item(item_id: str) -> bool:
    """True for items that come from the feed collection rather than from FreshRSS."""
    return item_id.startswith(ITEM_ID_PREFIX)


@dataclass(frozen=True, slots=True)
class CollectedFeed:
    """One feed of the collection."""

    url: str
    title: str = ""
    categories: tuple[str, ...] = ()
    added: date | None = None

    @property
    def id(self) -> str:
        """Stable stream id, derived from the canonical feed URL."""
        return FEED_ID_PREFIX + _digest(canonicalize_url(self.url))

    @property
    def label(self) -> str:
        """The title, or the domain when the feed has none."""
        return self.title or domain_of(self.url)

    def as_feed(self, title: str = "", site_url: str = "") -> Feed:
        """The feed as gazzetta stores it; ``title`` and ``site_url`` come from the downloaded feed.

        The site URL lets feed affinity credit saved articles of the same domain to this feed.
        """
        return Feed(
            id=self.id,
            title=self.title or title or domain_of(self.url),
            url=self.url,
            html_url=site_url,
            categories=self.categories,
        )


@dataclass(slots=True)
class FeedCollection:
    """The content of ``feeds.toml``."""

    path: Path
    feeds: list[CollectedFeed] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read ``path``; a missing file is an empty collection."""
        if not path.is_file():
            return cls(path)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            msg = f"{path}: {exc}"
            raise ConfigFileError(msg) from exc
        unknown = set(data) - {"feed"}
        if unknown:
            msg = f"{path}: unknown keys {sorted(unknown)}: only [[feed]] tables are allowed"
            raise ConfigFileError(msg)
        return cls(path, [_parse_entry(path, number, entry) for number, entry in enumerate(data.get("feed", []), 1)])

    def find(self, ref: str) -> CollectedFeed | None:
        """The feed whose URL (compared in canonical form) or title (case-insensitive) is ``ref``."""
        ref = ref.strip()
        canonical = canonicalize_url(ref if "://" in ref else f"https://{ref}")
        for feed in self.feeds:
            if canonicalize_url(feed.url) == canonical or (feed.title and feed.title.casefold() == ref.casefold()):
                return feed
        return None

    def add(self, feed: CollectedFeed) -> bool:
        """Append ``feed``; False when its URL is already in the collection."""
        if self.find(feed.url) is not None:
            return False
        self.feeds.append(feed)
        return True

    def add_many(self, feeds: Iterable[CollectedFeed]) -> list[CollectedFeed]:
        """Append the feeds that are not there yet; return the ones added."""
        return [feed for feed in feeds if self.add(feed)]

    def remove(self, ref: str) -> CollectedFeed | None:
        """Remove and return the feed matching ``ref`` (see :meth:`find`)."""
        feed = self.find(ref)
        if feed is not None:
            self.feeds.remove(feed)
        return feed

    def save(self) -> None:
        """Write the collection back, atomically."""
        write_atomic(self.path, render(self.feeds))


def _parse_entry(path: Path, number: int, entry: Any) -> CollectedFeed:
    where = f"{path}: feed #{number}"
    if not isinstance(entry, dict):
        msg = f"{where} must be a [[feed]] table"
        raise ConfigFileError(msg)
    unknown = set(entry) - _FEED_KEYS
    if unknown:
        msg = f"{where}: unknown keys {sorted(unknown)}"
        raise ConfigFileError(msg)
    url = entry.get("url")
    if not isinstance(url, str) or "://" not in url:
        msg = f"{where}: `url` must be an absolute URL"
        raise ConfigFileError(msg)
    categories = entry.get("categories", [])
    if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
        msg = f"{where}: `categories` must be a list of strings"
        raise ConfigFileError(msg)
    added = entry.get("added")
    if added is not None and (not isinstance(added, date) or isinstance(added, datetime)):
        msg = f"{where}: `added` must be a date (YYYY-MM-DD)"
        raise ConfigFileError(msg)
    return CollectedFeed(
        url=url.strip(), title=str(entry.get("title", "")).strip(), categories=tuple(categories), added=added
    )


def _toml_string(value: str) -> str:
    # A JSON string is a valid TOML basic string: same quotes, same escapes.
    return json.dumps(value, ensure_ascii=False)


def render(feeds: Iterable[CollectedFeed]) -> str:
    """The TOML text of a collection, with the explanatory header."""
    blocks = []
    for feed in feeds:
        lines = ["[[feed]]", f"url = {_toml_string(feed.url)}"]
        if feed.title:
            lines.append(f"title = {_toml_string(feed.title)}")
        if feed.categories:
            lines.append(f"categories = [{', '.join(_toml_string(c) for c in feed.categories)}]")
        if feed.added:
            lines.append(f"added = {feed.added.isoformat()}")
        blocks.append("\n".join(lines))
    return HEADER + "".join(f"\n{block}\n" for block in blocks)


# ---------------------------------------------------------------------------------- OPML
def parse_opml(content: bytes) -> list[CollectedFeed]:
    """The feeds of an OPML file, as exported by FreshRSS and most feed readers.

    Every ``outline`` with an ``xmlUrl`` is a feed, titled by its ``title`` or ``text``. The
    outlines around it (the reader's folders) and its ``category`` attribute give its
    categories. A feed listed twice is kept once.

    Raises:
        ValueError: If ``content`` is not an OPML document.
    """
    # No DTD, no entities, no network: an OPML file is data, never instructions to the parser.
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(content, parser)
    except etree.XMLSyntaxError as exc:
        msg = f"not a valid OPML file: {exc}"
        raise ValueError(msg) from exc
    if not isinstance(root.tag, str) or root.tag.lower() != "opml":
        msg = f"not an OPML file: the root element is <{root.tag}>, not <opml>"
        raise ValueError(msg)
    feeds: list[CollectedFeed] = []
    seen: set[str] = set()

    def walk(node: Any, folders: tuple[str, ...]) -> None:
        for outline in node.iterchildren("outline"):
            url = str(outline.get("xmlUrl") or outline.get("xmlurl") or "").strip()
            label = normalize_whitespace(str(outline.get("title") or outline.get("text") or ""))
            if url:
                extra = (c.strip().strip("/") for c in str(outline.get("category") or "").split(","))
                categories = tuple(dict.fromkeys(c for c in (*folders, *extra) if c))
                key = canonicalize_url(url)
                if "://" in url and key not in seen:
                    seen.add(key)
                    feeds.append(CollectedFeed(url=url, title=label, categories=categories))
            walk(outline, folders if url or not label else (*folders, label))

    body = root.find("body")
    walk(body if body is not None else root, ())
    return feeds


# ---------------------------------------------------------------------------------- download
@dataclass(slots=True)
class FetchedFeed:
    """A downloaded feed: its own title, its website and its entries as items."""

    title: str
    items: list[Item]
    site_url: str = ""


def _struct_to_datetime(value: time.struct_time | None) -> datetime | None:
    return from_timestamp(calendar.timegm(value)) if value else None


def _is_feed(parsed: Any) -> bool:
    return bool(parsed.get("version")) and bool(parsed.entries or parsed.feed.get("title"))


def parse_feed(content: bytes, feed: CollectedFeed, now: datetime) -> FetchedFeed:
    """Turn an RSS or Atom document into items of ``feed``.

    An entry counts as crawled when it was published, or now when it has no date or a
    date in the future: the recommendation window then holds only the recent entries,
    not the whole backlog of a feed just added.
    """
    parsed = feedparser.parse(content)
    if not _is_feed(parsed):
        msg = f"{feed.url} is not an RSS or Atom feed"
        raise ValueError(msg)
    title = normalize_whitespace(str(parsed.feed.get("title") or ""))
    feed_title = feed.title or title or domain_of(feed.url)
    items: list[Item] = []
    for entry in parsed.entries:
        link = str(entry.get("link") or "").strip()
        if not link:
            continue
        link = urljoin(feed.url, link)
        body = str(entry["content"][0].get("value") or "") if entry.get("content") else ""
        body = body or str(entry.get("summary") or "")
        published = _struct_to_datetime(entry.get("published_parsed") or entry.get("updated_parsed"))
        crawled = min(published, now) if published else now
        guid = str(entry.get("id") or link)
        items.append(
            Item(
                id=ITEM_ID_PREFIX + _digest(f"{feed.id}|{guid}"),
                feed_id=feed.id,
                feed_title=feed_title,
                url=link,
                canonical_url=canonicalize_url(link),
                title=normalize_whitespace(str(entry.get("title") or "")),
                author=str(entry.get("author") or ""),
                published_at=published or now,
                crawled_at=crawled,
                content_text=html_to_text(body),
            )
        )
    site_url = urljoin(feed.url, str(parsed.feed.get("link") or "")) if parsed.feed.get("link") else ""
    return FetchedFeed(title=title, items=items, site_url=site_url)


def fetch_feed(http: httpx.Client, feed: CollectedFeed, now: datetime) -> FetchedFeed:
    """Download and parse one feed of the collection."""
    response = http.get(feed.url)
    response.raise_for_status()
    return parse_feed(response.content, feed, now)


def discover_feed(http: httpx.Client, url: str) -> CollectedFeed:
    """Find the feed behind ``url``: the URL itself if it is a feed, else the one its page links to.

    Raises:
        ValueError: If neither the URL nor the feeds announced by its page are RSS or Atom.
        httpx.HTTPError: If a download fails.
    """
    url = url.strip() if "://" in url else f"https://{url.strip()}"
    response = http.get(url)
    response.raise_for_status()
    parsed = feedparser.parse(response.content)
    if _is_feed(parsed):
        return CollectedFeed(url=str(response.url), title=normalize_whitespace(str(parsed.feed.get("title") or "")))
    soup = BeautifulSoup(response.content, "lxml")
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        kind = str(link.get("type") or "").split(";")[0].strip().lower()
        if "alternate" not in rel or kind not in _FEED_TYPES:
            continue
        candidate = urljoin(str(response.url), str(link["href"]))
        found = http.get(candidate)
        if found.is_success and _is_feed(parsed := feedparser.parse(found.content)):
            title = normalize_whitespace(str(parsed.feed.get("title") or link.get("title") or ""))
            return CollectedFeed(url=str(found.url), title=title)
    msg = f"no RSS or Atom feed found at {url}"
    raise ValueError(msg)


def with_details(feed: CollectedFeed, *, title: str | None, categories: Iterable[str], added: date) -> CollectedFeed:
    """``feed`` with the title and categories given on the command line, and the date it was added."""
    return replace(
        feed,
        title=title if title is not None else feed.title,
        categories=tuple(c.strip() for c in categories if c.strip()),
        added=added,
    )
