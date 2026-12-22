"""The owner's Hugo blog, read through the ``search.json`` index it publishes.

Each entry has ``title``, ``content`` (plain text), ``tags``, ``categories``, ``date`` and
``uri``. Only the sections that describe the owner's interests are kept: weeknotes,
for instance, are lists of links and would only add noise.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from gazzetta.models import Example, ExampleSource, Polarity
from gazzetta.text import canonicalize_url, normalize_whitespace
from gazzetta.timeutils import parse_loose_datetime, utcnow

logger = logging.getLogger(__name__)


def section_of(uri: str) -> str:
    """First path segment of a page URI, e.g. ``/post/2026/foo/`` -> ``post``."""
    parts = urlsplit(uri).path.strip("/").split("/")
    return parts[0] if parts and parts[0] else ""


def parse_search_index(
    rows: list[dict[str, Any]],
    *,
    site_url: str,
    include_sections: list[str],
    min_chars: int,
) -> list[Example]:
    """Convert ``search.json`` rows into positive examples."""
    wanted = set(include_sections)
    examples: list[Example] = []
    for row in rows:
        uri = str(row.get("uri") or "")
        if section_of(uri) not in wanted:
            continue
        content = normalize_whitespace(str(row.get("content") or ""))
        if len(content) < min_chars:
            continue
        tags = [str(tag) for tag in row.get("tags") or [] if tag]
        # Tags are short and topical: putting them first helps the embedding focus on them.
        text = f"{', '.join(tags)}. {content}" if tags else content
        url = urljoin(site_url, uri)
        examples.append(
            Example(
                source=ExampleSource.HUGO_BLOG,
                polarity=Polarity.POSITIVE,
                url=url,
                canonical_url=canonicalize_url(url),
                title=normalize_whitespace(str(row.get("title") or "")),
                text=text,
                created_at=parse_loose_datetime(str(row.get("date") or "")) or utcnow(),
            )
        )
    return examples


def fetch_hugo_posts(
    http: httpx.Client,
    search_json_url: str,
    *,
    include_sections: list[str],
    min_chars: int,
) -> list[Example]:
    """Download ``search.json`` and return the posts as positive examples."""
    response = http.get(search_json_url)
    response.raise_for_status()
    parts = urlsplit(search_json_url)
    site_url = f"{parts.scheme}://{parts.netloc}/"
    examples = parse_search_index(
        response.json(), site_url=site_url, include_sections=include_sections, min_chars=min_chars
    )
    logger.info("hugo blog: %d pages", len(examples))
    return examples
