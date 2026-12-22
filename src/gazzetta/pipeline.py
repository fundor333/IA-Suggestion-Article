"""The application: sync the sources, recommend the picks, deliver them.

:class:`Gazzetta` wires storage, HTTP, embeddings and the FreshRSS client together. The
CLI is a thin layer over it, and tests drive it with fakes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Self

import httpx

from gazzetta.config import ConfigurationError, Settings
from gazzetta.delivery.base import Deliverer, DeliveryReport, Digest, deliver_all
from gazzetta.delivery.freshrss_label import CLEANUP_WINDOW_DAYS, FreshRSSLabelDeliverer
from gazzetta.delivery.markdown import MarkdownDeliverer
from gazzetta.delivery.telegram import TelegramDeliverer
from gazzetta.delivery.web import WebDeliverer
from gazzetta.embeddings import CachedEmbedder, Embedder, build_embedder
from gazzetta.feedback import implicit_negatives
from gazzetta.http import make_http_client
from gazzetta.models import Example, ExampleSource, Item, Pick, Polarity
from gazzetta.profile import InterestModel, build_interest_model, item_text
from gazzetta.ranking.explain import explain
from gazzetta.ranking.scoring import Candidate, score_items
from gazzetta.ranking.selection import (
    FilterRules,
    LinkRules,
    day_seed,
    filter_items,
    resolve_excluded_feeds,
    select_picks,
)
from gazzetta.sources.appletune import EMPTY_BLOGROLL, Blogroll, fetch_blogroll, fetch_saved_links
from gazzetta.sources.extractor import ArticleExtractor
from gazzetta.sources.feed_collection import FeedCollection, fetch_feed, is_collected_item
from gazzetta.sources.freshrss import (
    READING_LIST,
    STARRED,
    FreshRSSClient,
    FreshRSSCredentials,
    FreshRSSError,
    label_stream,
)
from gazzetta.sources.ghost_blog import fetch_ghost_posts
from gazzetta.sources.hugo_blog import fetch_hugo_posts
from gazzetta.storage import Storage
from gazzetta.timeutils import day_bounds, from_iso, get_zone, local_today, to_iso, utcnow

logger = logging.getLogger(__name__)

STATE_LAST_SYNC = "freshrss.last_sync"
STATE_BLOGROLL = "appletune.blogroll"
STATE_BLOGS_REFRESH = "blogs.last_refresh"
STATE_UNEXTRACTABLE = "linksaved.unextractable"

FRESHRSS_INCOMPLETE = (
    "FreshRSS is not configured: set freshrss.url and freshrss.username, and freshrss.api_password in secrets.toml"
)
NO_SOURCE = (
    "No source of articles: configure FreshRSS (freshrss.url and freshrss.username, and freshrss.api_password in "
    "secrets.toml), or add feeds to the collection with `gazzetta feeds add URL` or `gazzetta feeds import FILE`"
)

_UPSERT_BATCH = 1000
# Errors that a source may raise without stopping the others.
SOURCE_ERRORS = (httpx.HTTPError, FreshRSSError, ConfigurationError, ValueError, KeyError)


@dataclass(slots=True)
class SyncReport:
    """What a sync fetched and what went wrong."""

    counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Recommendation:
    """Result of a recommendation run."""

    day: date
    picks: list[Pick]
    pool_size: int = 0
    candidates: list[Candidate] = field(default_factory=list)


@dataclass(slots=True)
class MissedDay:
    """A day the daily job did not run, picked and delivered afterwards."""

    day: date
    picks: list[Pick]
    delivery: DeliveryReport


@dataclass(slots=True)
class RunReport:
    """Outcome of the daily ``run``: sync, recommend, deliver."""

    day: date
    picks: list[Pick]
    recomputed: bool
    """False when the picks already stored for the day were reused."""
    delivery: DeliveryReport
    sync: SyncReport | None = None
    missed: list[MissedDay] = field(default_factory=list)
    """Days caught up before today, oldest first (only with ``delivery.catch_up_missed_days``)."""

    @property
    def failed(self) -> bool:
        """True when a source or a channel failed, or nothing could be picked today.

        A missed day with nothing to pick is not a failure: there may be no items left for it.
        """
        return (
            bool(self.sync and self.sync.errors)
            or self.delivery.failed
            or any(missed.delivery.failed for missed in self.missed)
            or not self.picks
        )


@dataclass(slots=True)
class ResetReport:
    """What a reset removed and what went wrong."""

    until: date | None
    everything: bool
    counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class Gazzetta:
    """Gazzetta's use cases on top of one database."""

    def __init__(
        self,
        settings: Settings,
        *,
        storage: Storage | None = None,
        http: httpx.Client | None = None,
        embedder: Embedder | None = None,
        freshrss: FreshRSSClient | None = None,
        extractor: ArticleExtractor | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings.db_path)
        self.http = http or make_http_client(user_agent=settings.user_agent, timeout=settings.http_timeout)
        self.zone = get_zone(settings.timezone)
        self._inner_embedder = embedder
        self._embedder: CachedEmbedder | None = None
        self._freshrss = freshrss
        self._extractor = extractor

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        """Release the database and HTTP connections."""
        self.storage.close()
        self.http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ collaborators
    @property
    def embedder(self) -> Embedder:
        """Cached embedder for the configured model."""
        if self._embedder is None:
            inner = self._inner_embedder or build_embedder(
                self.settings.embedding.model,
                cache_dir=self.settings.models_dir,
                batch_size=self.settings.embedding.batch_size,
                threads=self.settings.embedding.threads,
            )
            self._embedder = CachedEmbedder(inner, self.storage)
        return self._embedder

    def freshrss(self) -> FreshRSSClient:
        """FreshRSS client (raises :class:`ConfigurationError` when it is not configured)."""
        if self._freshrss is None:
            config = self.settings.freshrss
            if not config.configured:
                raise ConfigurationError(FRESHRSS_INCOMPLETE)
            http = make_http_client(
                user_agent=self.settings.user_agent, timeout=config.timeout, verify=config.verify_tls
            )
            credentials = FreshRSSCredentials(config.url, config.username, config.api_password.get_secret_value())
            self._freshrss = FreshRSSClient(credentials, http, page_size=config.page_size)
        return self._freshrss

    def extractor(self) -> ArticleExtractor:
        """Shared article extractor."""
        if self._extractor is None:
            self._extractor = ArticleExtractor(self.http)
        return self._extractor

    def blogroll(self) -> Blogroll:
        """Blogroll saved by the last sync."""
        raw = self.storage.get_state(STATE_BLOGROLL)
        if not raw:
            return EMPTY_BLOGROLL
        data = json.loads(raw)
        return Blogroll(feed_urls=frozenset(data.get("feed_urls", [])), domains=frozenset(data.get("domains", [])))

    # ------------------------------------------------------------------ sync
    def sync(
        self, *, backfill_days: int | None = None, refresh_blogs: bool = False, now: datetime | None = None
    ) -> SyncReport:
        """Refresh every source. A failing source is reported and the others still run."""
        now = now or utcnow()
        report = SyncReport()
        steps: list[tuple[str, Callable[[], None]]] = [
            ("freshrss", lambda: self._sync_freshrss(report, backfill_days=backfill_days, now=now)),
            ("feed collection", lambda: self._sync_feed_collection(report, now=now)),
            ("appletune", lambda: self._sync_appletune(report)),
            ("blogs", lambda: self._sync_blogs(report, force=refresh_blogs, now=now)),
            ("feedback", lambda: self._sync_implicit_feedback(report, now=now)),
        ]
        for name, step in steps:
            try:
                step()
            except SOURCE_ERRORS as exc:
                logger.warning("Sync of %s failed: %s", name, exc)
                report.errors.append(f"{name}: {exc}")
        return report

    def source_problem(self) -> str | None:
        """Why gazzetta has nothing to read articles from, or None.

        FreshRSS and the feed collection can each be the main source, or both together, but at
        least one is needed: FreshRSS fully configured, or a collection with at least one feed.
        """
        if self._freshrss is not None:  # a client was handed over
            return None
        if self.settings.freshrss.in_use:
            return None if self.settings.freshrss.configured else FRESHRSS_INCOMPLETE
        collection = self.feed_collection()
        return None if collection is not None and collection.feeds else NO_SOURCE

    def _sync_freshrss(self, report: SyncReport, *, backfill_days: int | None, now: datetime) -> None:
        if not self.settings.freshrss.in_use and self._freshrss is None:
            problem = self.source_problem()
            if problem:
                raise ConfigurationError(problem)
            return  # the feed collection is the only source
        client = self.freshrss()
        feeds = client.subscriptions()
        report.counts["feeds"] = self.storage.upsert_feeds(feeds, now)

        window_start = now - timedelta(hours=self.settings.ranking.window_hours)
        last_sync = self.storage.get_state(STATE_LAST_SYNC)
        if backfill_days:
            newer_than = now - timedelta(days=backfill_days)
        elif last_sync:
            # Fetch the whole window again so read/starred states of recent items stay fresh.
            newer_than = min(from_iso(last_sync) - timedelta(hours=1), window_start)
        else:
            newer_than = window_start
        report.counts["items"] = self._store_stream(client.iter_items(READING_LIST, newer_than=newer_than), now)

        report.counts["starred"] = self._sync_flagged_stream(client, STARRED, ExampleSource.STARRED, now=now)
        dislike_label = self.settings.feedback.dislike_label
        if dislike_label:
            report.counts["disliked"] = self._sync_flagged_stream(
                client, label_stream(dislike_label), ExampleSource.DISLIKE_LABEL, now=now
            )
        self.storage.set_state(STATE_LAST_SYNC, to_iso(now))

    def feed_collection(self) -> FeedCollection | None:
        """The feed collection, or None when it is turned off."""
        config = self.settings.sources.feeds
        if not config.enabled or config.file is None:
            return None
        return FeedCollection.load(config.file)

    def _sync_feed_collection(self, report: SyncReport, *, now: datetime) -> None:
        """Download the feeds of ``feeds.toml``. A broken feed is skipped; all of them broken is an error."""
        collection = self.feed_collection()
        if collection is None or not collection.feeds:
            return
        feeds, items, failed = [], [], []
        for collected in collection.feeds:
            try:
                fetched = fetch_feed(self.http, collected, now)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("Feed %s skipped: %s", collected.url, exc)
                failed.append(collected.url)
                continue
            feeds.append(collected.as_feed(fetched.title, fetched.site_url))
            items.extend(fetched.items)
        if feeds:
            report.counts["collection_feeds"] = self.storage.upsert_feeds(feeds, now)
            report.counts["collection_items"] = self._store_stream(items, now)
        if failed:
            report.counts["collection_failed"] = len(failed)
        if not feeds:
            msg = f"none of the {len(failed)} feeds could be read: {', '.join(failed)}"
            raise ValueError(msg)

    def _store_stream(self, items: Iterable[Item], now: datetime) -> int:
        """Store a (possibly long) stream of items in batches."""
        total = 0
        batch: list[Item] = []
        for item in items:
            batch.append(item)
            if len(batch) >= _UPSERT_BATCH:
                total += self.storage.upsert_items(batch, now)
                batch.clear()
        if batch:
            total += self.storage.upsert_items(batch, now)
        return total

    def _sync_flagged_stream(
        self, client: FreshRSSClient, stream: str, source: ExampleSource, *, now: datetime
    ) -> int:
        """Mirror a FreshRSS stream (stars, dislike label) as examples of ``source``."""
        items = list(client.iter_items(stream))
        self.storage.upsert_items(items, now)
        first_seen = {e.canonical_url: e.created_at for e in self.storage.examples(sources=[source])}
        polarity = Polarity.NEGATIVE if source.is_explicit_negative else Polarity.POSITIVE
        examples = [
            Example(
                source=source,
                polarity=polarity,
                url=item.url,
                canonical_url=item.canonical_url,
                title=item.title,
                text=item.content_text,
                # The API does not say when an item was flagged: remember when gazzetta first saw it.
                created_at=first_seen.get(item.canonical_url, now),
            )
            for item in items
            if item.canonical_url
        ]
        return self.storage.replace_examples(source, examples)

    def _sync_appletune(self, report: SyncReport) -> None:
        config = self.settings.sources.appletune
        if not config.enabled:
            return
        links = fetch_saved_links(self.http, config.base_url)
        previous = {e.canonical_url: e for e in self.storage.examples(sources=[ExampleSource.LINKSAVED])}
        merged: list[Example] = []
        for link in links:
            old = previous.get(link.canonical_url)
            merged.append(replace(link, text=old.text) if not link.text and old is not None and old.text else link)
        if self.settings.sources.fetch_missing_text:
            merged = self._fill_missing_text(merged)
        report.counts["saved_links"] = self.storage.replace_examples(ExampleSource.LINKSAVED, merged)

        blogroll = fetch_blogroll(self.http, config.base_url)
        self.storage.set_state(
            STATE_BLOGROLL,
            json.dumps({"feed_urls": sorted(blogroll.feed_urls), "domains": sorted(blogroll.domains)}),
        )
        report.counts["blogroll"] = len(blogroll.feed_urls)

    def _fill_missing_text(self, examples: list[Example]) -> list[Example]:
        """Download the text of saved links that have none (each URL is tried once)."""
        failed = set(json.loads(self.storage.get_state(STATE_UNEXTRACTABLE) or "[]"))
        missing = [e for e in examples if not e.text and e.canonical_url not in failed]
        if not missing:
            return examples
        logger.info("Fetching the text of %d saved links", len(missing))
        pages = self.extractor().fetch_many([e.url for e in missing])
        filled: dict[str, Example] = {}
        for example in missing:
            page = pages.get(example.url)
            if page is None:
                failed.add(example.canonical_url)
                continue
            filled[example.canonical_url] = replace(example, text=page.text)
        self.storage.set_state(STATE_UNEXTRACTABLE, json.dumps(sorted(failed)))
        return [filled.get(e.canonical_url, e) for e in examples]

    def _sync_blogs(self, report: SyncReport, *, force: bool, now: datetime) -> None:
        sources = self.settings.sources
        last = self.storage.get_state(STATE_BLOGS_REFRESH)
        if not force and last and now - from_iso(last) < timedelta(days=sources.refresh_blogs_days):
            return
        if sources.hugo_blog.enabled:
            posts = fetch_hugo_posts(
                self.http,
                sources.hugo_blog.search_json_url,
                include_sections=sources.hugo_blog.include_sections,
                min_chars=sources.hugo_blog.min_chars,
            )
            report.counts["hugo_posts"] = self.storage.replace_examples(ExampleSource.HUGO_BLOG, posts)
        if sources.ghost_blog.enabled:
            posts = fetch_ghost_posts(self.http, sources.ghost_blog.base_url, self.extractor())
            report.counts["ghost_posts"] = self.storage.replace_examples(ExampleSource.GHOST_BLOG, posts)
        self.storage.set_state(STATE_BLOGS_REFRESH, to_iso(now))

    def _sync_implicit_feedback(self, report: SyncReport, *, now: datetime) -> None:
        config = self.settings.feedback
        negatives: list[Example] = []
        if config.implicit_negatives:
            negatives = implicit_negatives(
                self.storage,
                today=local_today(self.zone, now),
                after_days=config.implicit_negative_after_days,
                zone=self.zone,
            )
        report.counts["ignored_picks"] = self.storage.replace_examples(ExampleSource.IGNORED_PICK, negatives)

    # ------------------------------------------------------------------ recommend
    def build_model(self, as_of: datetime, *, seed: int = 0) -> InterestModel:
        """Train the interest model on everything known before ``as_of``."""
        return build_interest_model(
            self.storage, self.embedder, self.settings, as_of=as_of, blogroll=self.blogroll(), seed=seed
        )

    def candidate_items(self, day: date, end: datetime) -> list[Item]:
        """Items of the recommendation window that may be proposed for ``day``."""
        ranking = self.settings.ranking
        feeds = self.storage.feeds()
        already_picked = self.storage.picked_item_ids() - {pick.item.id for pick in self.storage.picks_for_day(day)}
        own_site = self.settings.delivery.web.base_url if self.settings.delivery.web.enabled else ""
        rules = FilterRules(
            picked_ids=already_picked,
            known_urls={e.canonical_url for e in self.storage.examples()},
            excluded_feed_ids=resolve_excluded_feeds(feeds, ranking.exclude_feeds, own_site),
            excluded_categories=ranking.exclude_categories,
            excluded_links=LinkRules.parse(ranking.exclude_links),
            feeds=feeds,
            mute_keywords=ranking.mute_keywords,
            include_read=ranking.include_read,
        )
        start = end - timedelta(hours=ranking.window_hours)
        return filter_items(self.storage.items_crawled_between(start, end), rules)

    def recommend(
        self,
        *,
        day: date | None = None,
        count: int | None = None,
        now: datetime | None = None,
        save: bool = True,
    ) -> Recommendation:
        """Choose the picks of ``day`` (today by default) and store them unless ``save`` is False."""
        now = now or utcnow()
        today = local_today(self.zone, now)
        day = day or today
        end = now if day == today else min(now, day_bounds(day, self.zone)[1])
        ranking = self.settings.ranking
        count = count or ranking.daily_count

        items = self.candidate_items(day, end)
        if not items:
            logger.warning(
                "No candidate items between %s and %s: run `gazzetta sync` first?",
                end - timedelta(hours=ranking.window_hours),
                end,
            )
            return Recommendation(day=day, picks=[])
        model = self.build_model(end, seed=day_seed(day))
        candidates = self._score(items, model, end)
        candidates = self._enrich(candidates, model, end)
        eligible = [c for c in candidates if len(c.item.content_text) >= ranking.min_text_chars]
        selected = select_picks(eligible, ranking, day=day, count=count)
        picks = [
            Pick(
                day=day,
                rank=rank,
                item=candidate.item,
                score=candidate.score,
                explanation=explain(candidate, model.affinity, exploration=is_exploration),
            )
            for rank, (candidate, is_exploration) in enumerate(selected, start=1)
        ]
        if save:
            self.storage.save_picks(day, picks, now)
        return Recommendation(day=day, picks=picks, pool_size=len(items), candidates=candidates)

    def _score(self, items: list[Item], model: InterestModel, now: datetime) -> list[Candidate]:
        vectors = self.embedder.embed([item_text(item, self.settings.embedding.max_chars) for item in items])
        return score_items(items, vectors, model, self.settings.ranking, now=now)

    def _enrich(self, candidates: list[Candidate], model: InterestModel, now: datetime) -> list[Candidate]:
        """Fetch the full text of top candidates that only have a short excerpt, then score again."""
        ranking = self.settings.ranking
        if ranking.enrich_top_k <= 0:
            return candidates
        top = sorted(candidates, key=lambda c: c.score, reverse=True)[: ranking.enrich_top_k]
        targets = [
            c.item
            for c in top
            if len(c.item.content_text) < ranking.min_text_chars
            and not c.item.enriched
            and c.item.extractable is not False
        ]
        if not targets or not self._extract_into(targets):
            return candidates
        return self._score([c.item for c in candidates], model, now)

    def _extract_into(self, items: list[Item]) -> bool:
        """Download pages, store the longer text and the readability flag. True if any text changed."""
        pages = self.extractor().fetch_many([item.url for item in items])
        changed = False
        for item in items:
            page = pages.get(item.url)
            item.extractable = page is not None
            if page is not None and len(page.text) > len(item.content_text):
                self.storage.set_item_text(item.id, page.text, extractable=True)
                item.content_text = page.text
                item.enriched = True
                changed = True
            else:
                self.storage.set_extractable(item.id, extractable=page is not None)
        return changed

    # ------------------------------------------------------------------ deliver
    def deliverers(self) -> list[Deliverer]:
        """Enabled delivery channels, in delivery order."""
        delivery = self.settings.delivery
        output = self.settings.resolved_output_dir
        channels: list[Deliverer] = []
        if delivery.markdown.enabled:
            channels.append(MarkdownDeliverer(output))
        if delivery.web.enabled:
            channels.append(WebDeliverer(output, self.storage, delivery.web, self.zone))
        if delivery.freshrss_label.enabled:
            channels.append(FreshRSSLabelDeliverer(self.freshrss, self.storage, delivery.freshrss_label))
        if delivery.telegram.enabled:
            channels.append(TelegramDeliverer(self.http, delivery.telegram))
        return channels

    def digest(self, day: date, now: datetime | None = None) -> Digest:
        """The stored picks of ``day`` as a digest."""
        return Digest(
            day=day,
            picks=self.storage.picks_for_day(day),
            locale=self.settings.locale,
            generated_at=now or utcnow(),
            title=self.settings.delivery.web.title,
        )

    def deliver(
        self,
        *,
        day: date | None = None,
        channels: Collection[str] | None = None,
        force: bool = False,
        now: datetime | None = None,
    ) -> DeliveryReport:
        """Deliver the stored picks of ``day`` (today by default) to the enabled channels."""
        now = now or utcnow()
        digest = self.digest(day or local_today(self.zone, now), now)
        if not digest.picks:
            logger.warning("No picks stored for %s: nothing to deliver", digest.day)
            return DeliveryReport(day=digest.day)
        return deliver_all(digest, self.deliverers(), self.storage, only=channels, force=force)

    # ------------------------------------------------------------------ reset
    def reset(
        self, *, until: date | None = None, everything: bool = False, now: datetime | None = None
    ) -> ResetReport:
        """Forget what gazzetta did up to ``until`` included, or since the beginning when ``until`` is None.

        By default only the picks and the delivery log go, so the days can be picked and delivered
        again; the label is removed in FreshRSS from the picks that may still carry it. With
        ``everything`` the database is emptied as on a new install when ``until`` is None; with a
        date, the items crawled up to the end of that day and the likes and dislikes given until
        then go too.
        """
        now = now or utcnow()
        report = ResetReport(until=until, everything=everything)
        self._remove_labels(until, report, now=now)
        if everything and until is None:
            report.counts = self.storage.clear()
            return report
        report.counts["picks"] = self.storage.delete_picks(until)
        report.counts["deliveries"] = self.storage.delete_deliveries(until)
        # Derived from the picks: the next sync computes them again from the ones left.
        report.counts["ignored_picks"] = self.storage.replace_examples(ExampleSource.IGNORED_PICK, [])
        if everything and until is not None:
            end = day_bounds(until, self.zone)[1]
            report.counts["items"] = self.storage.delete_items(end)
            report.counts["feedback"] = self.storage.delete_examples((ExampleSource.LIKE, ExampleSource.DISLIKE), end)
        return report

    def _remove_labels(self, until: date | None, report: ResetReport, *, now: datetime) -> None:
        """Take the FreshRSS label off the picks about to be forgotten, which no later run would clean up."""
        config = self.settings.delivery.freshrss_label
        if not config.enabled:
            return
        last = until or local_today(self.zone, now)
        first = last - timedelta(days=config.retention_days + CLEANUP_WINDOW_DAYS)
        ids = sorted({p.item.id for p in self.storage.picks_between(first, last) if not is_collected_item(p.item.id)})
        if not ids:
            return
        try:
            self.freshrss().edit_tag(ids, remove=label_stream(config.label))
        except SOURCE_ERRORS as exc:
            logger.warning("Could not remove the FreshRSS label from the forgotten picks: %s", exc)
            report.errors.append(f"freshrss label: {exc}")
            return
        report.counts["labels_removed"] = len(ids)

    # ------------------------------------------------------------------ daily run
    def missed_days(self, today: date) -> list[date]:
        """Days without picks between the last day that has some and ``today``, oldest first.

        None when today already has picks or when nothing was ever picked.
        """
        last = self.storage.pick_days(until=today, limit=1)
        if not last or last[0] >= today:
            return []
        return [last[0] + timedelta(days=offset) for offset in range(1, (today - last[0]).days)]

    def run(
        self,
        *,
        skip_sync: bool = False,
        force: bool = False,
        count: int | None = None,
        now: datetime | None = None,
    ) -> RunReport:
        """Sync, recommend and deliver today's picks.

        Picks already stored for today are reused (unless ``force``), so running twice never
        delivers a different selection from the one already sent. With
        ``delivery.catch_up_missed_days``, the days since the last run get their own picks and
        deliveries first, oldest first.
        """
        now = now or utcnow()
        sync_report = None if skip_sync else self.sync(now=now)
        day = local_today(self.zone, now)
        missed = self._catch_up(day, count=count, now=now) if self.settings.delivery.catch_up_missed_days else []
        picks = self.storage.picks_for_day(day)
        recomputed = force or not picks
        if recomputed:
            picks = self.recommend(day=day, count=count, now=now).picks
        delivery = self.deliver(day=day, force=force, now=now) if picks else DeliveryReport(day=day)
        return RunReport(
            day=day, picks=picks, recomputed=recomputed, delivery=delivery, sync=sync_report, missed=missed
        )

    def _catch_up(self, today: date, *, count: int | None, now: datetime) -> list[MissedDay]:
        """Pick and deliver every missed day before ``today``."""
        caught_up: list[MissedDay] = []
        for day in self.missed_days(today):
            picks = self.recommend(day=day, count=count, now=now).picks
            delivery = self.deliver(day=day, now=now) if picks else DeliveryReport(day=day)
            caught_up.append(MissedDay(day=day, picks=picks, delivery=delivery))
        return caught_up
