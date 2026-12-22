"""Appletune: the owner's personal server.

* ``/api/linksaved/`` lists every link the owner saved. Those links feed the
  "Suggested Reading" section of the weeknotes, so they are the strongest positive
  signal. Most of them also carry the article text (Markdown) in ``content``.
* ``/api/blogrollrow/`` is the curated blogroll: feeds the owner explicitly vouches for.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from gazzetta.models import Example, ExampleSource, Polarity
from gazzetta.text import canonicalize_url, clean_title, domain_of, markdown_to_text
from gazzetta.timeutils import parse_loose_datetime, utcnow

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Blogroll:
    """Canonical feed URLs and site domains from the blogroll."""

    feed_urls: frozenset[str]
    domains: frozenset[str]

    def contains(self, feed_url: str, html_url: str) -> bool:
        """True when a FreshRSS feed belongs to the blogroll."""
        if feed_url and canonicalize_url(feed_url) in self.feed_urls:
            return True
        return bool(html_url) and domain_of(html_url) in self.domains


EMPTY_BLOGROLL = Blogroll(frozenset(), frozenset())


def _get_all(http: httpx.Client, url: str) -> list[dict[str, Any]]:
    """GET a DRF endpoint, following ``next`` links if the API ever becomes paginated."""
    rows: list[dict[str, Any]] = []
    next_url: str | None = url
    params: dict[str, str] | None = {"format": "json"}
    seen: set[str] = set()
    while next_url and next_url not in seen:  # a repeated "next" link would loop forever
        seen.add(next_url)
        response = http.get(next_url, params=params)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and "results" in payload:
            rows.extend(payload["results"])
            next_url = payload.get("next")
            params = None  # the "next" URL already carries the query string
        else:
            rows.extend(payload)
            next_url = None
    return rows


def parse_saved_link(row: dict[str, Any]) -> Example | None:
    """Turn one ``linksaved`` row into a positive example (``None`` when it has no link)."""
    link = str(row.get("link") or "").strip()
    canonical = canonicalize_url(link)
    if not canonical:
        return None
    created = parse_loose_datetime(row.get("created_at")) or parse_loose_datetime(row.get("updated_at")) or utcnow()
    return Example(
        source=ExampleSource.LINKSAVED,
        polarity=Polarity.POSITIVE,
        url=link,
        canonical_url=canonical,
        title=clean_title(str(row.get("title") or ""), link),
        text=markdown_to_text(str(row.get("content") or "")),
        created_at=created,
    )


def fetch_saved_links(http: httpx.Client, base_url: str) -> list[Example]:
    """Download the saved links as positive examples."""
    rows = _get_all(http, f"{base_url.rstrip('/')}/api/linksaved/")
    examples = [example for row in rows if (example := parse_saved_link(row)) is not None]
    logger.info("appletune: %d saved links", len(examples))
    return examples


def fetch_blogroll(http: httpx.Client, base_url: str) -> Blogroll:
    """Download the blogroll."""
    rows = _get_all(http, f"{base_url.rstrip('/')}/api/blogrollrow/")
    feed_urls = frozenset(canonicalize_url(str(row["feed_url"])) for row in rows if row.get("feed_url"))
    domains = frozenset(domain_of(str(row["url"])) for row in rows if row.get("url"))
    logger.info("appletune: %d blogroll entries", len(rows))
    return Blogroll(feed_urls=feed_urls, domains=domains - {""})
