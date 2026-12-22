"""The owner's Ghost blog.

The RSS feed (``/rss/``) carries the full text of the latest posts; the posts sitemap
(``/sitemap-posts.xml``) lists all of them, so older posts are downloaded once through
the extractor.
"""

from __future__ import annotations

import calendar
import logging
import re
import time
from datetime import datetime

import feedparser
import httpx

from gazzetta.models import Example, ExampleSource, Polarity
from gazzetta.sources.extractor import ArticleExtractor
from gazzetta.text import canonicalize_url, html_to_text, normalize_whitespace
from gazzetta.timeutils import from_timestamp, parse_loose_datetime, utcnow

logger = logging.getLogger(__name__)

# A sitemap is a flat list of <url><loc/><lastmod/></url> blocks. A regular expression
# reads it without exposing an XML parser to entity tricks.
_URL_BLOCK = re.compile(r"<url>(.*?)</url>", re.DOTALL | re.IGNORECASE)
_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.DOTALL | re.IGNORECASE)
_LASTMOD = re.compile(r"<lastmod>\s*(.*?)\s*</lastmod>", re.DOTALL | re.IGNORECASE)


def parse_sitemap(xml: str) -> list[tuple[str, datetime | None]]:
    """Return ``(url, lastmod)`` pairs from a sitemap ``urlset``."""
    entries: list[tuple[str, datetime | None]] = []
    for block in _URL_BLOCK.findall(xml):
        loc = _LOC.search(block)
        if not loc:
            continue
        lastmod = _LASTMOD.search(block)
        entries.append((loc.group(1).strip(), parse_loose_datetime(lastmod.group(1)) if lastmod else None))
    return entries


def parse_rss(content: bytes) -> list[Example]:
    """Convert the Ghost RSS feed into positive examples."""
    parsed = feedparser.parse(content)
    examples: list[Example] = []
    for entry in parsed.entries:
        link = str(entry.get("link") or "")
        if not link:
            continue
        body = ""
        if entry.get("content"):
            body = str(entry["content"][0].get("value") or "")
        body = body or str(entry.get("summary") or "")
        published = entry.get("published_parsed") or entry.get("updated_parsed")
        created = from_timestamp(_struct_to_seconds(published)) if published else utcnow()
        examples.append(
            Example(
                source=ExampleSource.GHOST_BLOG,
                polarity=Polarity.POSITIVE,
                url=link,
                canonical_url=canonicalize_url(link),
                title=normalize_whitespace(str(entry.get("title") or "")),
                text=html_to_text(body),
                created_at=created,
            )
        )
    return examples


def _struct_to_seconds(value: time.struct_time) -> float:
    """Convert feedparser's UTC ``struct_time`` to Unix seconds."""
    return float(calendar.timegm(value))


def fetch_ghost_posts(http: httpx.Client, base_url: str, extractor: ArticleExtractor | None = None) -> list[Example]:
    """Collect the blog posts as positive examples (RSS first, then the sitemap for older posts)."""
    base = base_url.rstrip("/")
    response = http.get(f"{base}/rss/")
    response.raise_for_status()
    by_url = {example.canonical_url: example for example in parse_rss(response.content)}

    if extractor is not None:
        sitemap = http.get(f"{base}/sitemap-posts.xml")
        if sitemap.is_success:
            missing = [
                (url, lastmod) for url, lastmod in parse_sitemap(sitemap.text) if canonicalize_url(url) not in by_url
            ]
            pages = extractor.fetch_many([url for url, _ in missing])
            for url, lastmod in missing:
                page = pages.get(url)
                if page is None:
                    continue
                by_url[canonicalize_url(url)] = Example(
                    source=ExampleSource.GHOST_BLOG,
                    polarity=Polarity.POSITIVE,
                    url=url,
                    canonical_url=canonicalize_url(url),
                    title=page.title,
                    text=page.text,
                    created_at=lastmod or utcnow(),
                )
        else:
            logger.warning("ghost blog: no posts sitemap (%s)", sitemap.status_code)
    logger.info("ghost blog: %d posts", len(by_url))
    return list(by_url.values())
