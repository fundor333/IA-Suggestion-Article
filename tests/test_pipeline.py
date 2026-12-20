import json
import random
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import respx

from conftest import FIXTURES, LIKED_TOPICS, NOW, build_settings, make_example, make_item, populate_history, topic_text
from gazeta.config import Settings
from gazeta.embeddings import HashingEmbedder
from gazeta.models import ExampleSource, Feed, Item, Polarity
from gazeta.pipeline import STATE_LAST_SYNC, STATE_UNEXTRACTABLE, Gazeta, SyncReport
from gazeta.sources.extractor import ArticleExtractor
from gazeta.sources.freshrss import READING_LIST, STARRED, FreshRSSClient
from gazeta.timeutils import from_iso, get_zone, local_today

TODAY = local_today(get_zone("Europe/Rome"), NOW)
ARTICLE = (FIXTURES / "article.html").read_text(encoding="utf-8")


class FakeFreshRSS:
    """In-memory stand-in for :class:`~gazeta.sources.freshrss.FreshRSSClient`."""

    def __init__(
        self,
        feeds: list[Feed],
        items: list[Item],
        starred: list[Item] | None = None,
        disliked: list[Item] | None = None,
    ) -> None:
        self.feeds = feeds
        self.items = items
        self.starred = starred or []
        self.disliked = disliked or []
        self.requests: list[tuple[str, datetime | None]] = []
        self.tags: list[tuple[list[str], str | None, str | None]] = []

    def subscriptions(self) -> list[Feed]:
        return self.feeds

    def iter_items(
        self, stream: str = READING_LIST, *, newer_than: datetime | None = None, **_: Any
    ) -> Iterator[Item]:
        self.requests.append((stream, newer_than))
        if stream == READING_LIST:
            return iter([i for i in self.items if newer_than is None or i.crawled_at > newer_than])
        if stream == STARRED:
            return iter(self.starred)
        return iter(self.disliked)

    def edit_tag(self, item_ids: list[str], *, add: str | None = None, remove: str | None = None) -> None:
        self.tags.append((list(item_ids), add, remove))


def open_app(settings: Settings, http: httpx.Client, fake: FakeFreshRSS | None = None) -> Gazeta:
    return Gazeta(
        settings,
        http=http,
        embedder=HashingEmbedder(dim=256),
        freshrss=cast("FreshRSSClient | None", fake),
        extractor=ArticleExtractor(http, per_host_interval=0),
    )


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def app(settings: Settings, http: httpx.Client) -> Iterator[Gazeta]:
    gazeta = open_app(settings, http)
    yield gazeta
    gazeta.storage.close()


# ---------------------------------------------------------------------------- sync
def test_sync_mirrors_freshrss(settings: Settings, http: httpx.Client) -> None:
    feeds = [Feed(id="feed/1", title="One")]
    items = [
        make_item("new", "text", crawled=NOW - timedelta(hours=1)),
        make_item("old", "text", crawled=NOW - timedelta(days=5)),
    ]
    starred = [make_item("starred", "nice")]
    disliked = [make_item("disliked", "meh")]
    fake = FakeFreshRSS(feeds, items, starred, disliked)
    with open_app(settings, http, fake) as gazeta:
        report = gazeta.sync(now=NOW)
        assert report.errors == []
        assert report.counts["feeds"] == 1
        assert report.counts["items"] == 1  # only the window on the first sync
        assert report.counts["starred"] == 1
        assert report.counts["disliked"] == 1
        stars = gazeta.storage.examples(sources=[ExampleSource.STARRED])
        assert [(e.title, e.polarity, e.created_at) for e in stars] == [("starred", Polarity.POSITIVE, NOW)]
        dislikes = gazeta.storage.examples(sources=[ExampleSource.DISLIKE_LABEL])
        assert dislikes[0].polarity is Polarity.NEGATIVE
        assert from_iso(gazeta.storage.get_state(STATE_LAST_SYNC) or "") == NOW

        later = NOW + timedelta(hours=2)
        gazeta.sync(now=later)
        assert fake.requests[-3][1] == NOW - timedelta(hours=36) + timedelta(hours=2)  # whole window again
        # A star keeps the date gazeta first saw it.
        assert gazeta.storage.examples(sources=[ExampleSource.STARRED])[0].created_at == NOW

        gazeta.sync(backfill_days=30, now=later)
        assert fake.requests[-3][1] == later - timedelta(days=30)
        assert gazeta.storage.item_stats()[0] == 4  # both items, the star and the dislike


def test_sync_isolates_failing_sources(tmp_path: Path, http: httpx.Client) -> None:
    settings = build_settings(tmp_path, sources={"appletune": {"enabled": True, "base_url": "https://appletune.test"}})
    with open_app(settings, http) as gazeta, respx.mock() as router:  # FreshRSS is not configured
        router.get("https://appletune.test/api/linksaved/").respond(500)
        report = gazeta.sync(now=NOW)
    assert [error.split(":")[0] for error in report.errors] == ["freshrss", "appletune"]
    assert report.counts["ignored_picks"] == 0  # the feedback step still ran


def test_sync_appletune_keeps_and_fetches_text(tmp_path: Path, http: httpx.Client) -> None:
    settings = build_settings(
        tmp_path,
        sources={"appletune": {"enabled": True, "base_url": "https://appletune.test"}, "fetch_missing_text": True},
    )
    rows = [
        {
            "title": "Has text",
            "link": "https://a.test/1",
            "content": "Full **text**",
            "created_at": "2026-11-01T10:00:00Z",
        },
        {"title": "Needs fetching", "link": "https://b.test/2", "content": "", "created_at": "2026-11-02T10:00:00Z"},
        {"title": "Broken page", "link": "https://c.test/3", "content": "", "created_at": "2026-11-03T10:00:00Z"},
    ]
    with open_app(settings, http) as gazeta, respx.mock() as router:
        router.get("https://appletune.test/api/linksaved/").respond(json=rows)
        router.get("https://appletune.test/api/blogrollrow/").respond(
            json=[{"url": "https://friend.test/", "feed_url": "https://friend.test/feed", "name": "Friend"}]
        )
        router.get("https://b.test/2").respond(text=ARTICLE, headers={"content-type": "text/html"})
        broken = router.get("https://c.test/3").respond(404)
        report = SyncReport()
        gazeta._sync_appletune(report)
        texts = {e.title: e.text for e in gazeta.storage.examples(sources=[ExampleSource.LINKSAVED])}
        assert texts["Has text"] == "Full text"
        assert "first paragraph" in texts["Needs fetching"]
        assert texts["Broken page"] == ""
        assert json.loads(gazeta.storage.get_state(STATE_UNEXTRACTABLE) or "[]") == ["https://c.test/3"]
        assert gazeta.blogroll().contains("https://friend.test/feed", "")
        assert report.counts["saved_links"] == 3

        # Next sync: the API still has no text, the stored one is kept and the broken page is not retried.
        rows[1]["content"] = ""
        gazeta._sync_appletune(SyncReport())
        texts = {e.title: e.text for e in gazeta.storage.examples(sources=[ExampleSource.LINKSAVED])}
        assert "first paragraph" in texts["Needs fetching"]
        assert broken.call_count == 1


def test_blogs_are_refreshed_weekly(tmp_path: Path, http: httpx.Client) -> None:
    settings = build_settings(
        tmp_path, sources={"hugo_blog": {"enabled": True, "search_json_url": "https://blog.test/search.json"}}
    )
    rows = json.loads((FIXTURES / "search.json").read_text())
    with open_app(settings, http) as gazeta, respx.mock() as router:
        route = router.get("https://blog.test/search.json").respond(json=rows)
        gazeta.sync(now=NOW)
        gazeta.sync(now=NOW + timedelta(days=1))
        assert route.call_count == 1
        gazeta.sync(now=NOW + timedelta(days=1), refresh_blogs=True)
        assert route.call_count == 2
        assert gazeta.storage.count_examples_by_source()["hugo_blog"] >= 1


# ---------------------------------------------------------------------------- recommend
def liked(item: Item) -> bool:
    return any(item.title.startswith(topic) for topic in LIKED_TOPICS)


def test_recommend_prefers_the_owner_interests(app: Gazeta) -> None:
    populate_history(app.storage)
    result = app.recommend(count=5, now=NOW)
    assert result.day == TODAY
    assert len(result.picks) == 5
    assert sum(liked(p.item) for p in result.picks) >= 4
    assert [p.rank for p in result.picks] == [1, 2, 3, 4, 5]
    assert result.picks[-1].exploration
    assert result.picks[0].explanation.similar_title
    assert [p.item.id for p in app.storage.picks_for_day(TODAY)] == [p.item.id for p in result.picks]
    saved = {e.canonical_url for e in app.storage.examples()}
    assert not any(p.item.canonical_url in saved for p in result.picks)

    # Same day, same data: same picks (today's picks are not "already picked").
    again = app.recommend(count=5, now=NOW + timedelta(minutes=5))
    assert [p.item.id for p in again.picks] == [p.item.id for p in result.picks]

    # Tomorrow, yesterday's picks are never proposed again.
    tomorrow = app.recommend(count=5, now=NOW + timedelta(days=1), save=False)
    assert not {p.item.id for p in tomorrow.picks} & {p.item.id for p in result.picks}
    assert app.storage.picks_for_day(tomorrow.day) == []  # save=False


def test_recommend_with_nothing_to_rank(app: Gazeta) -> None:
    result = app.recommend(now=NOW)
    assert result.picks == []
    assert result.pool_size == 0


def test_recommend_enriches_short_excerpts(tmp_path: Path, http: httpx.Client) -> None:
    settings = build_settings(
        tmp_path,
        ranking={"enrich_top_k": 10, "min_text_chars": 200, "exploration_slots": 0},
        delivery={"kobo": {"enabled": True, "queue_file": str(tmp_path / "queue.txt")}},
    )
    rng = random.Random(1)
    with open_app(settings, http) as gazeta, respx.mock() as router:
        gazeta.storage.upsert_examples([make_example(f"manga {i}", topic_text("manga", rng)) for i in range(6)])
        short = [
            make_item("manga short one", "manga anime", url="https://one.test/a", feed_id="feed/1"),
            make_item("manga short two", "manga cosplay", url="https://two.test/b", feed_id="feed/2"),
        ]
        full = make_item("manga full", topic_text("manga", rng), url="https://three.test/c", feed_id="feed/3")
        gazeta.storage.upsert_items([*short, full], NOW)
        router.get("https://one.test/a").respond(text=ARTICLE, headers={"content-type": "text/html"})
        router.get("https://two.test/b").respond(404)
        router.get("https://three.test/c").respond(text=ARTICLE, headers={"content-type": "text/html"})
        result = gazeta.recommend(count=3, now=NOW)
        stored = gazeta.storage.get_items([i.id for i in [*short, full]])
    picked = {p.item.url for p in result.picks}
    assert picked == {"https://one.test/a", "https://three.test/c"}  # the unreadable excerpt is dropped
    assert stored[short[0].id].enriched
    assert stored[short[0].id].extractable is True
    assert stored[short[1].id].extractable is False
    assert stored[full.id].extractable is True  # checked for the Kobo channel


# ---------------------------------------------------------------------------- deliver / run
def test_deliver_and_run(settings: Settings, http: httpx.Client) -> None:
    fake = FakeFreshRSS([], [])
    with open_app(settings, http, fake) as gazeta:
        populate_history(gazeta.storage)
        assert gazeta.deliver(now=NOW).results == []  # nothing picked yet

        first = gazeta.run(skip_sync=True, count=4, now=NOW)
        assert first.recomputed
        assert not first.failed
        assert [r.status for r in first.delivery.results] == ["ok"]
        archive = settings.resolved_output_dir / "archive" / f"{TODAY.isoformat()}.md"
        assert archive.exists()

        second = gazeta.run(count=4, now=NOW + timedelta(hours=1))  # with sync this time
        assert not second.recomputed
        assert [p.item.id for p in second.picks] == [p.item.id for p in first.picks]
        assert [r.status for r in second.delivery.results] == ["skipped"]

        forced = gazeta.run(skip_sync=True, force=True, count=4, now=NOW + timedelta(hours=2))
        assert forced.recomputed
        assert [r.status for r in forced.delivery.results] == ["ok"]


def test_deliverers_follow_the_settings(tmp_path: Path, http: httpx.Client) -> None:
    settings = build_settings(
        tmp_path,
        delivery={
            "markdown": {"enabled": False},
            "web": {"enabled": True},
            "freshrss_label": {"enabled": True},
            "telegram": {"enabled": True, "chat_id": "1"},
            "kobo": {"enabled": True, "queue_file": str(tmp_path / "q.txt")},
        },
    )
    with open_app(settings, http) as gazeta:
        assert [d.name for d in gazeta.deliverers()] == ["web", "freshrss_label", "telegram", "kobo"]


def test_run_reports_failures(tmp_path: Path, http: httpx.Client) -> None:
    with open_app(build_settings(tmp_path), http) as gazeta:
        report = gazeta.run(now=NOW)  # FreshRSS not configured and nothing stored
    assert report.failed
    assert report.picks == []
    assert report.sync is not None
    assert report.sync.errors
