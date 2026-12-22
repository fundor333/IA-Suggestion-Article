"""Static web output: ``index.html``, one page per day and an Atom feed.

The files are meant to be served as they are by any web server (nginx in the homelab).
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path

from markupsafe import Markup

from gazzetta import i18n
from gazzetta.config import WebDeliverySettings
from gazzetta.delivery.base import Digest, write_atomic
from gazzetta.delivery.render import render
from gazzetta.models import Pick
from gazzetta.ranking.selection import own_feed_url
from gazzetta.storage import Storage
from gazzetta.text import domain_of
from gazzetta.timeutils import to_iso

_ARCHIVE_LINKS = 60
# Used as the Atom feed id when no public URL is configured.
FALLBACK_FEED_ID = "urn:uuid:3f0c2a2e-6d5e-4c7b-9a51-6a7a5e7d0b11"


def entry_summary_html(pick: Pick, locale: str) -> Markup:
    """HTML summary of a pick for the Atom feed (the XML template escapes it once more with ``forceescape``)."""
    lines = i18n.explanation_lines(pick.explanation, pick.item.feed_title, locale)
    items = Markup("").join(Markup("<li>{}</li>").format(line) for line in lines)
    excerpt = pick.item.content_text[:400]
    body = Markup("<ul>{}</ul>").format(items)
    if excerpt:
        body += Markup("<p>{}…</p>").format(excerpt)
    return body


def entry_id(pick: Pick, site_url: str) -> str:
    """Stable Atom entry id (tag URI) for a pick."""
    authority = domain_of(site_url) or "gazzetta.invalid"
    digest = hashlib.sha256(pick.item.id.encode("utf-8")).hexdigest()[:20]
    return f"tag:{authority},{pick.day.isoformat()}:{digest}"


class WebDeliverer:
    """Write ``index.html``, ``archive/YYYY-MM-DD.html`` and ``feed.xml``."""

    name = "web"

    def __init__(self, output_dir: Path, storage: Storage, settings: WebDeliverySettings, zone: tzinfo) -> None:
        self._output_dir = output_dir
        self._storage = storage
        self._settings = settings
        self._zone = zone

    def _local_day(self, moment: datetime) -> date:
        return moment.astimezone(self._zone).date()

    def _page(self, day: date, picks: list[Pick], *, root: str, digest: Digest, archive_days: list[date]) -> str:
        generated = digest.generated_at.astimezone(self._zone)
        return render(
            "day.html.j2",
            locale=digest.locale,
            site_title=self._settings.title,
            page_title=i18n.t(
                digest.locale, "digest_title", title=self._settings.title, day=i18n.format_day(day, digest.locale)
            ),
            day=day,
            picks=picks,
            root=root,
            archive_days=archive_days,
            feed_href=f"{root}feed.xml",
            local_day=self._local_day,
            generated_day=generated.date(),
            generated_time=generated.strftime("%H:%M"),
        )

    def deliver(self, digest: Digest) -> str:
        """Render every file and write them atomically."""
        days = self._storage.pick_days(limit=_ARCHIVE_LINKS)
        if digest.day not in days:
            days = sorted({*days, digest.day}, reverse=True)
        latest = days[0]
        picks_by_day = {digest.day: list(digest.picks)}

        def picks_of(day: date) -> list[Pick]:
            if day not in picks_by_day:
                picks_by_day[day] = self._storage.picks_for_day(day)
            return picks_by_day[day]

        written = 0
        day_page = self._page(digest.day, picks_of(digest.day), root="../", digest=digest, archive_days=days)
        write_atomic(self._output_dir / "archive" / f"{digest.day.isoformat()}.html", day_page)
        written += 1
        index = self._page(latest, picks_of(latest), root="", digest=digest, archive_days=days)
        write_atomic(self._output_dir / "index.html", index)
        written += 1

        first = latest - timedelta(days=self._settings.feed_days - 1)
        feed_picks = [pick for day in days if first <= day <= latest for pick in picks_of(day)]
        write_atomic(self._output_dir / "feed.xml", self._feed(feed_picks, digest))
        written += 1
        return f"{written} files in {self._output_dir}"

    def _feed(self, picks: list[Pick], digest: Digest) -> str:
        site_url = self._settings.base_url.rstrip("/")
        entries = [
            {
                "title": pick.item.title or pick.item.url,
                "id": entry_id(pick, site_url),
                "url": pick.item.url,
                "published": to_iso(entry_timestamp(pick, self._zone)),
                "feed": pick.item.feed_title,
                "summary_html": entry_summary_html(pick, digest.locale),
            }
            for pick in picks
        ]
        return render(
            "feed.xml.j2",
            locale=digest.locale,
            site_title=self._settings.title,
            feed_id=f"{site_url}/" if site_url else FALLBACK_FEED_ID,
            updated=to_iso(digest.generated_at),
            site_url=f"{site_url}/" if site_url else "",
            self_url=own_feed_url(site_url),
            entries=entries,
        )


def entry_timestamp(pick: Pick, zone: tzinfo) -> datetime:
    """Stable publication time of a pick in the feed.

    It never changes when the feed is regenerated, is never in the future for a run made
    in the morning, and makes readers that sort by date show rank 1 first.
    """
    start = datetime(pick.day.year, pick.day.month, pick.day.day, 1, 0, tzinfo=zone)
    return start + timedelta(minutes=100 - min(pick.rank, 99))
