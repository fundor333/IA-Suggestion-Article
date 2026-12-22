"""Tag the daily picks with a label inside FreshRSS.

The owner opens the label in FreshRSS (or any app that syncs with it) to read the picks.
The label is removed from older picks after ``retention_days`` so the view stays short.
Picks from the feed collection are not in FreshRSS, so they are left out.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from gazzetta.config import FreshRSSLabelDeliverySettings
from gazzetta.delivery.base import Digest
from gazzetta.sources.feed_collection import is_collected_item
from gazzetta.sources.freshrss import FreshRSSClient, label_stream
from gazzetta.storage import Storage

# How far back to look for old picks that may still carry the label.
_CLEANUP_WINDOW_DAYS = 60


class FreshRSSLabelDeliverer:
    """Add the label to today's picks and remove it from expired ones."""

    name = "freshrss_label"

    def __init__(
        self,
        client_factory: Callable[[], FreshRSSClient],
        storage: Storage,
        settings: FreshRSSLabelDeliverySettings,
    ) -> None:
        self._client_factory = client_factory
        self._storage = storage
        self._settings = settings

    def deliver(self, digest: Digest) -> str:
        """Tag the picks and clean up the expired ones."""
        client = self._client_factory()
        label = label_stream(self._settings.label)
        current = [pick.item.id for pick in digest.picks if not is_collected_item(pick.item.id)]
        outside = len(digest.picks) - len(current)
        client.edit_tag(current, add=label)

        cutoff = digest.day - timedelta(days=self._settings.retention_days)
        expired = {
            pick.item.id
            for pick in self._storage.picks_between(cutoff - timedelta(days=_CLEANUP_WINDOW_DAYS), cutoff)
            if not is_collected_item(pick.item.id)
        } - set(current)
        client.edit_tag(sorted(expired), remove=label)
        summary = f"labelled {len(current)} items as {self._settings.label!r}, removed the label from {len(expired)}"
        return f"{summary} ({outside} picks from the feed collection are not in FreshRSS)" if outside else summary
