"""Feed kobo-morning-paper.

kobo-morning-paper reads ``queue.txt`` (one article URL per line, ``#`` lines are comments),
turns the articles into an EPUB and syncs it to the Kobo. Gazeta replaces its
"curation" step: it appends the day's picks under a ``# gazeta YYYY-MM-DD`` header.
"""

from __future__ import annotations

import fcntl  # POSIX only: gazeta runs on Linux (homelab, Docker) and macOS
import os
from collections.abc import Generator
from contextlib import contextmanager
from typing import IO

from gazeta.config import KoboDeliverySettings
from gazeta.delivery.base import Digest


@contextmanager
def _locked(handle: IO[str]) -> Generator[None]:
    """Hold an exclusive lock so gazeta and kobo-morning-paper never write the queue at once."""
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def queue_header(digest: Digest) -> str:
    """Comment line that marks the picks of a day in the queue."""
    return f"# gazeta {digest.day.isoformat()}"


class KoboQueueDeliverer:
    """Append the picks to kobo-morning-paper's ``queue.txt``."""

    name = "kobo"

    def __init__(self, settings: KoboDeliverySettings) -> None:
        self._settings = settings

    def urls_for(self, digest: Digest) -> list[str]:
        """URLs to queue: readable articles only (when required), at most ``max_items``."""
        picks = digest.picks
        if self._settings.require_extractable:
            picks = [pick for pick in picks if pick.item.extractable is True]
        return [pick.item.url for pick in picks][: self._settings.max_items]

    def deliver(self, digest: Digest) -> str:
        """Append the URLs unless that day is already in the queue."""
        path = self._settings.queue_file
        urls = self.urls_for(digest)
        if not urls:
            return "no readable article to queue"
        header = queue_header(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8") as handle, _locked(handle):
            handle.seek(0)
            existing = handle.read()
            if header in existing.splitlines():
                return f"{digest.day.isoformat()} already in {path}"
            prefix = "\n" if existing and not existing.endswith("\n") else ""
            handle.write(prefix + "\n".join([header, *urls]) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return f"{len(urls)} URLs appended to {path}"
