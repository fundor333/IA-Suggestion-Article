from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from conftest import NOW, build_settings
from gazzetta.cli import EXIT_CONFIG, EXIT_PARTIAL, app
from gazzetta.config import ConfigFileError
from gazzetta.pipeline import FRESHRSS_INCOMPLETE, NO_SOURCE, Gazzetta
from gazzetta.sources.feed_collection import (
    FEED_ID_PREFIX,
    HEADER,
    CollectedFeed,
    FeedCollection,
    discover_feed,
    is_collected_item,
    parse_feed,
    parse_opml,
    render,
)

RECENT = (NOW - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
OLD = (NOW - timedelta(days=30)).strftime("%a, %d %b %Y %H:%M:%S +0000")
FUTURE = (NOW + timedelta(days=3)).strftime("%a, %d %b %Y %H:%M:%S +0000")

RSS = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <title>Small Blog</title>
  <link>https://small.test/</link>
  <item>
    <title>Recent post</title>
    <link>/posts/recent</link>
    <guid>post-1</guid>
    <pubDate>{RECENT}</pubDate>
    <description>&lt;p&gt;Some &lt;b&gt;interesting&lt;/b&gt; text.&lt;/p&gt;</description>
  </item>
  <item><title>Old post</title><link>https://small.test/posts/old</link><pubDate>{OLD}</pubDate></item>
  <item><title>Future post</title><link>https://small.test/posts/future</link><pubDate>{FUTURE}</pubDate></item>
  <item><title>Undated post</title><link>https://small.test/posts/undated</link></item>
  <item><title>No link</title></item>
</channel></rss>
"""

PAGE = """<html><head>
<link rel="alternate" type="application/rss+xml" title="Small Blog feed" href="/feed.xml">
</head><body>Hello</body></html>"""

runner = CliRunner()


def test_missing_file_is_an_empty_collection(tmp_path: Path) -> None:
    collection = FeedCollection.load(tmp_path / "feeds.toml")
    assert collection.feeds == []


def test_render_and_load_round_trip(tmp_path: Path) -> None:
    feeds = [
        CollectedFeed(
            url="https://small.test/feed.xml",
            title='A "quoted" blog — è',
            categories=("Tech", "Blog"),
            added=date(2026, 12, 22),
        ),
        CollectedFeed(url="https://bare.test/rss"),
    ]
    collection = FeedCollection(tmp_path / "feeds.toml", list(feeds))
    collection.save()
    text = collection.path.read_text(encoding="utf-8")
    assert text.startswith(HEADER)
    assert FeedCollection.load(collection.path).feeds == feeds
    assert render([]) == HEADER


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("this = = broken", "feeds.toml"),
        ('url = "https://x.test"', "unknown keys"),
        ('[[feed]]\ntitle = "no url"', "absolute URL"),
        ('[[feed]]\nurl = "https://x.test"\ncolour = "red"', "unknown keys"),
        ('[[feed]]\nurl = "https://x.test"\ncategories = "Tech"', "list of strings"),
        ('[[feed]]\nurl = "https://x.test"\nadded = "yesterday"', "date"),
    ],
)
def test_invalid_files_are_rejected(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "feeds.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigFileError, match=message):
        FeedCollection.load(path)


def test_find_add_remove(tmp_path: Path) -> None:
    collection = FeedCollection(tmp_path / "feeds.toml")
    feed = CollectedFeed(url="https://www.small.test/feed/", title="Small Blog")
    assert collection.add(feed)
    assert not collection.add(CollectedFeed(url="http://small.test/feed"))  # same canonical URL
    assert collection.find("small.test/feed") == feed
    assert collection.find("small blog") == feed
    assert collection.find("https://other.test/feed") is None
    assert collection.remove("SMALL BLOG") == feed
    assert collection.feeds == []
    assert feed.id.startswith(FEED_ID_PREFIX)
    assert feed.id == CollectedFeed(url="https://small.test/feed").id


def test_parse_feed() -> None:
    feed = CollectedFeed(url="https://small.test/feed.xml")
    fetched = parse_feed(RSS.encode(), feed, NOW)
    assert fetched.title == "Small Blog"
    items = {item.title: item for item in fetched.items}
    assert list(items) == ["Recent post", "Old post", "Future post", "Undated post"]  # no link, no item
    recent = items["Recent post"]
    assert recent.url == "https://small.test/posts/recent"  # relative link resolved
    assert recent.content_text == "Some interesting text."
    assert recent.crawled_at == NOW - timedelta(hours=2)
    assert recent.feed_id == feed.id
    assert recent.feed_title == "Small Blog"
    assert is_collected_item(recent.id)
    assert items["Old post"].crawled_at == NOW - timedelta(days=30)  # outside the window
    assert items["Future post"].crawled_at == NOW
    assert items["Undated post"].crawled_at == NOW
    assert parse_feed(RSS.encode(), feed, NOW).items[0].id == recent.id  # stable ids
    with pytest.raises(ValueError, match="not an RSS or Atom feed"):
        parse_feed(PAGE.encode(), feed, NOW)


def test_discover_feed() -> None:
    with respx.mock() as router, httpx.Client() as http:
        router.get("https://small.test/feed.xml").respond(text=RSS, headers={"content-type": "application/rss+xml"})
        router.get("https://small.test/").respond(text=PAGE, headers={"content-type": "text/html"})
        router.get("https://nofeed.test/").respond(text="<html><body>none</body></html>")
        assert discover_feed(http, "https://small.test/feed.xml") == CollectedFeed(
            url="https://small.test/feed.xml", title="Small Blog"
        )
        assert discover_feed(http, "small.test/").url == "https://small.test/feed.xml"
        with pytest.raises(ValueError, match="no RSS or Atom feed"):
            discover_feed(http, "https://nofeed.test/")


# ---------------------------------------------------------------------------- sync
def write_collection(path: Path, *urls: str) -> None:
    FeedCollection(path, [CollectedFeed(url=url) for url in urls]).save()


def test_sync_reads_the_collection(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, sources={"feeds": {"file": str(tmp_path / "feeds.toml")}})
    write_collection(tmp_path / "feeds.toml", "https://small.test/feed.xml", "https://broken.test/feed")
    with respx.mock() as router, Gazzetta(settings, http=httpx.Client()) as gazzetta:
        router.get("https://small.test/feed.xml").respond(text=RSS)
        router.get("https://broken.test/feed").respond(404)
        report = gazzetta.sync(now=NOW)
        assert report.errors == []  # the collection is enough: FreshRSS is not needed
        assert report.counts["collection_feeds"] == 1
        assert report.counts["collection_items"] == 4
        assert report.counts["collection_failed"] == 1
        feed = gazzetta.storage.feeds()[CollectedFeed(url="https://small.test/feed.xml").id]
        assert feed.title == "Small Blog"
        assert feed.html_url == "https://small.test/"  # for feed affinity by domain
        candidates = gazzetta.candidate_items(NOW.date(), NOW + timedelta(minutes=1))  # recommend runs after sync
    assert sorted(item.title for item in candidates) == ["Future post", "Recent post", "Undated post"]


def test_sync_fails_when_no_feed_can_be_read(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, sources={"feeds": {"file": str(tmp_path / "feeds.toml")}})
    write_collection(tmp_path / "feeds.toml", "https://broken.test/feed")
    with respx.mock() as router, Gazzetta(settings, http=httpx.Client()) as gazzetta:
        router.get("https://broken.test/feed").respond(text="not a feed")
        report = gazzetta.sync(now=NOW)
    assert any(error.startswith("feed collection: none of the 1 feeds") for error in report.errors)


def test_disabled_collection_is_ignored(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, sources={"feeds": {"enabled": False, "file": str(tmp_path / "feeds.toml")}})
    write_collection(tmp_path / "feeds.toml", "https://small.test/feed.xml")
    with Gazzetta(settings, http=httpx.Client()) as gazzetta:
        assert gazzetta.feed_collection() is None
        assert "collection_feeds" not in gazzetta.sync(now=NOW).counts


# ---------------------------------------------------------------------------- CLI
def invoke(*args: str):
    return runner.invoke(app, list(args), catch_exceptions=False)


def test_feeds_commands(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    feeds = tmp_path / "feeds.toml"
    base = ("--config", str(config), "feeds")
    assert "No feeds" in invoke(*base, "list").output
    with respx.mock() as router:
        router.get("https://small.test/").respond(text=PAGE, headers={"content-type": "text/html"})
        router.get("https://small.test/feed.xml").respond(text=RSS)
        router.get("https://nofeed.test/").respond(text="<html></html>")
        added = invoke(*base, "add", "https://small.test/", "--category", "Tech", "-c", "Blog")
        assert added.exit_code == 0, added.output
        assert "Added Small Blog (https://small.test/feed.xml)" in added.output
        assert "Already in the collection" in invoke(*base, "add", "https://small.test/feed.xml").output
        failed = invoke(*base, "add", "https://nofeed.test/")
        assert failed.exit_code == EXIT_PARTIAL
        assert "no RSS or Atom feed" in failed.output
    assert invoke(*base, "add", "https://later.test/rss", "--no-check", "--title", "Later").exit_code == 0
    assert invoke(*base, "add", "later.test", "--no-check").exit_code == EXIT_CONFIG

    collection = FeedCollection.load(feeds)
    assert [(f.url, f.title, f.categories) for f in collection.feeds] == [
        ("https://small.test/feed.xml", "Small Blog", ("Tech", "Blog")),
        ("https://later.test/rss", "Later", ()),
    ]
    assert all(f.added is not None for f in collection.feeds)
    listed = invoke(*base, "list").output
    assert "Small Blog" in listed
    assert "Later" in listed

    assert "Removed Later" in invoke(*base, "remove", "later").output
    assert invoke(*base, "remove", "https://missing.test/feed").exit_code == EXIT_PARTIAL
    assert [f.title for f in FeedCollection.load(feeds).feeds] == ["Small Blog"]

    feeds.write_text("broken = = toml", encoding="utf-8")
    assert invoke(*base, "list").exit_code == EXIT_CONFIG


def test_init_writes_an_empty_collection(tmp_path: Path) -> None:
    target = tmp_path / "conf" / "config.toml"
    assert invoke("--config", str(target), "init").exit_code == 0
    feeds = target.with_name("feeds.toml")
    assert feeds.read_text(encoding="utf-8") == HEADER
    assert FeedCollection.load(feeds).feeds == []


# ---------------------------------------------------------------------------- OPML
OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>Subscriptions</title></head>
  <body>
    <outline text="Tech" title="Tech">
      <outline type="rss" text="Small Blog" xmlUrl="https://small.test/feed.xml" htmlUrl="https://small.test/"/>
      <outline text="Python">
        <outline title="Py Weekly" text="ignored" xmlUrl="https://py.test/rss" category="/Newsletters,Weekly"/>
      </outline>
    </outline>
    <outline type="rss" text="Top level" xmlUrl="https://top.test/atom"/>
    <outline type="rss" text="Duplicate" xmlUrl="http://www.small.test/feed.xml/"/>
    <outline text="Not a feed, no children"/>
    <outline type="rss" text="Relative" xmlUrl="/feed"/>
  </body>
</opml>
"""


def test_parse_opml() -> None:
    feeds = parse_opml(OPML.encode())
    assert [(f.url, f.title, f.categories) for f in feeds] == [
        ("https://small.test/feed.xml", "Small Blog", ("Tech",)),
        ("https://py.test/rss", "Py Weekly", ("Tech", "Python", "Newsletters", "Weekly")),
        ("https://top.test/atom", "Top level", ()),
    ]


def test_parse_opml_rejects_other_documents(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a valid OPML"):
        parse_opml(b"<opml><body>")
    with pytest.raises(ValueError, match="root element is <rss>"):
        parse_opml(RSS.encode())
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    hostile = f"""<?xml version="1.0"?>
<!DOCTYPE opml [<!ENTITY leak SYSTEM "file://{secret}">]>
<opml><body><outline text="&leak;" xmlUrl="https://x.test/feed"/></body></opml>"""
    with pytest.raises(ValueError, match="external entity"):  # refused, never resolved
        parse_opml(hostile.encode())


def test_feeds_import(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    opml = tmp_path / "subscriptions.opml"
    opml.write_text(OPML, encoding="utf-8")
    base = ("--config", str(config), "feeds")
    assert invoke(*base, "add", "https://top.test/atom", "--no-check", "-t", "Mine").exit_code == 0

    result = invoke(*base, "import", str(opml), "-c", "Imported")
    assert result.exit_code == 0, result.output
    assert "Imported 2 feeds" in result.output
    assert "1 already there" in result.output
    feeds = FeedCollection.load(tmp_path / "feeds.toml").feeds
    assert [(f.title, f.categories) for f in feeds] == [
        ("Mine", ()),  # already there: left as it was
        ("Small Blog", ("Tech", "Imported")),
        ("Py Weekly", ("Tech", "Python", "Newsletters", "Weekly", "Imported")),
    ]
    assert "Imported 0 feeds" in invoke(*base, "import", str(opml)).output

    assert invoke(*base, "import", str(tmp_path / "missing.opml")).exit_code == EXIT_PARTIAL
    empty = tmp_path / "empty.opml"
    empty.write_text("<opml><body/></opml>", encoding="utf-8")
    assert "No feeds found" in invoke(*base, "import", str(empty)).output


def test_feeds_import_with_check(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    opml = tmp_path / "subscriptions.opml"
    opml.write_text(
        '<opml><body><outline xmlUrl="https://small.test/feed.xml"/>'
        '<outline text="Gone" xmlUrl="https://gone.test/rss"/></body></opml>',
        encoding="utf-8",
    )
    with respx.mock() as router:
        router.get("https://small.test/feed.xml").respond(text=RSS)
        router.get("https://gone.test/rss").respond(410)
        result = invoke("--config", str(config), "feeds", "import", str(opml), "--check")
    assert result.exit_code == EXIT_PARTIAL
    output = " ".join(result.output.split())  # rich wraps long lines
    assert "Imported 1 feeds" in output
    assert "1 unreadable" in output
    assert "gone.test" in output
    feeds = FeedCollection.load(tmp_path / "feeds.toml").feeds
    assert [(f.url, f.title) for f in feeds] == [("https://small.test/feed.xml", "Small Blog")]  # title from the feed


# ---------------------------------------------------------------------------- FreshRSS or the collection
def test_the_collection_can_be_the_only_source(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, sources={"feeds": {"file": str(tmp_path / "feeds.toml")}})
    with Gazzetta(settings, http=httpx.Client()) as gazzetta:
        assert gazzetta.source_problem() == NO_SOURCE
        write_collection(tmp_path / "feeds.toml", "https://small.test/feed.xml")
        assert gazzetta.source_problem() is None
        with respx.mock() as router:
            router.get("https://small.test/feed.xml").respond(text=RSS)
            report = gazzetta.sync(now=NOW)
    assert report.errors == []
    assert report.counts["collection_items"] == 4
    assert "items" not in report.counts  # FreshRSS was not used


def test_freshrss_half_configured_is_an_error(tmp_path: Path) -> None:
    settings = build_settings(
        tmp_path,
        freshrss={"url": "https://rss.test"},
        sources={"feeds": {"file": str(tmp_path / "feeds.toml")}},
    )
    write_collection(tmp_path / "feeds.toml", "https://small.test/feed.xml")
    with Gazzetta(settings, http=httpx.Client()) as gazzetta:
        assert gazzetta.source_problem() == FRESHRSS_INCOMPLETE


def test_cli_sync_and_doctor_with_the_collection_only(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'data_dir = "{tmp_path / "data"}"\n[sources.appletune]\nenabled = false\n'
        "[sources.hugo_blog]\nenabled = false\n[sources.ghost_blog]\nenabled = false\n",
        encoding="utf-8",
    )
    nothing = invoke("--config", str(config), "sync")
    assert nothing.exit_code == EXIT_CONFIG
    assert "No source of articles" in nothing.output
    write_collection(tmp_path / "feeds.toml", "https://small.test/feed.xml")
    with respx.mock() as router:
        router.get("https://small.test/feed.xml").respond(text=RSS)
        result = invoke("--config", str(config), "sync")
    assert result.exit_code == 0, result.output
    assert "collection_items" in result.output
    doctor = invoke("--config", str(config), "doctor", "--skip-model")
    assert doctor.exit_code == 0, doctor.output
