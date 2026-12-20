"""Download article pages and extract their main text with trafilatura.

Used to enrich candidates whose feed only carries a short excerpt, to fetch saved
links without stored text, and to check that an article can be read on the Kobo.
Requests are polite: one host at a time, with a pause between hits on the same host.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx
import trafilatura

from gazeta.text import domain_of, normalize_whitespace

logger = logging.getLogger(__name__)

_MAX_BYTES = 5_000_000
_HTML_TYPES = ("text/html", "application/xhtml+xml")


@dataclass(frozen=True, slots=True)
class Extracted:
    """Readable content of a web page."""

    url: str
    title: str
    text: str


class ArticleExtractor:
    """Fetch pages in parallel across hosts and sequentially within a host."""

    def __init__(self, http: httpx.Client, *, per_host_interval: float = 1.0, workers: int = 6) -> None:
        self._http = http
        self._interval = per_host_interval
        self._workers = workers
        self._lock = threading.Lock()
        self._last_hit: dict[str, float] = {}

    def _wait_for(self, host: str) -> None:
        with self._lock:
            ready_at = self._last_hit.get(host, 0.0) + self._interval
            self._last_hit[host] = max(time.monotonic(), ready_at)
        delay = ready_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def fetch(self, url: str) -> Extracted | None:
        """Download ``url`` and extract its main text. Returns ``None`` when that fails."""
        self._wait_for(domain_of(url))
        try:
            response = self._http.get(url)
        except httpx.HTTPError as exc:
            logger.debug("Fetching %s failed: %s", url, exc)
            return None
        content_type = response.headers.get("content-type", "")
        if response.is_error or not content_type.startswith(_HTML_TYPES) or len(response.content) > _MAX_BYTES:
            logger.debug("Skipping %s (status %s, type %r)", url, response.status_code, content_type)
            return None
        page = response.text
        try:
            text = trafilatura.extract(
                page, url=url, include_comments=False, include_tables=False, favor_precision=True
            )
            metadata = trafilatura.extract_metadata(page) if text else None
        except Exception:  # one malformed page must never abort a run (logged with its traceback)
            logger.debug("Extracting %s failed", url, exc_info=True)
            return None
        if not text:
            return None
        title = normalize_whitespace(metadata.title) if metadata is not None and metadata.title else ""
        return Extracted(url=str(response.url), title=title, text=normalize_whitespace(text))

    def fetch_many(self, urls: Sequence[str]) -> dict[str, Extracted | None]:
        """Fetch several URLs; the result maps every requested URL to its extraction (or ``None``)."""
        by_host: dict[str, list[str]] = defaultdict(list)
        for url in dict.fromkeys(urls):
            by_host[domain_of(url)].append(url)
        results: dict[str, Extracted | None] = {}

        def run(host_urls: list[str]) -> None:
            for url in host_urls:
                results[url] = self.fetch(url)

        with ThreadPoolExecutor(max_workers=max(1, self._workers)) as pool:
            for future in [pool.submit(run, host_urls) for host_urls in by_host.values()]:
                future.result()
        return results
