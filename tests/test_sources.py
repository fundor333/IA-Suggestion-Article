import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from conftest import FIXTURES
from gazzetta.models import ExampleSource, Polarity
from gazzetta.sources.appletune import EMPTY_BLOGROLL, fetch_blogroll, fetch_saved_links, parse_saved_link
from gazzetta.sources.extractor import ArticleExtractor
from gazzetta.sources.ghost_blog import fetch_ghost_posts, parse_rss, parse_sitemap
from gazzetta.sources.hugo_blog import fetch_hugo_posts, parse_search_index, section_of

APPLETUNE = "https://appletune.example.com"
GHOST = "https://digitaltearoom.com"


def fixture_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


# ---------------------------------------------------------------------------- appletune
def test_parse_saved_link() -> None:
    rows = fixture_json("linksaved.json")
    example = parse_saved_link(rows[0])
    assert example is not None
    assert example.source is ExampleSource.LINKSAVED
    assert example.polarity is Polarity.POSITIVE
    assert example.canonical_url == "https://blog.example.com/homelab-proxmox"
    assert example.text.startswith("Why I moved I run Proxmox on a small NUC with ZFS.")
    assert example.created_at == datetime(2026, 11, 2, 7, 15, 0, 123456, tzinfo=UTC)

    junk = parse_saved_link(rows[1])
    assert junk is not None
    assert junk.title == "the best fountain pens"  # anti-bot title replaced
    assert junk.text == ""
    assert parse_saved_link(rows[2]) is None


def test_fetch_saved_links_and_blogroll(http: httpx.Client) -> None:
    with respx.mock() as router:
        router.get(f"{APPLETUNE}/api/linksaved/", params={"format": "json"}).respond(
            json=fixture_json("linksaved.json")
        )
        router.get(f"{APPLETUNE}/api/blogrollrow/", params={"format": "json"}).respond(
            json=fixture_json("blogroll.json")
        )
        links = fetch_saved_links(http, APPLETUNE)
        blogroll = fetch_blogroll(http, APPLETUNE + "/")
    assert len(links) == 2
    assert blogroll.contains("https://simonwillison.net/atom/everything", "")
    assert blogroll.contains("https://other/feed", "https://example.org/blog")  # matched by site domain
    assert not blogroll.contains("https://other/feed", "https://nope.example/")
    assert not EMPTY_BLOGROLL.contains("https://simonwillison.net/atom/everything/", "")


def test_appletune_pagination_is_followed(http: httpx.Client) -> None:
    rows = fixture_json("linksaved.json")
    with respx.mock() as router:
        # respx matches params with "contains": the more specific route goes first.
        router.get(f"{APPLETUNE}/api/linksaved/", params={"format": "json", "page": "2"}).respond(
            json={"results": rows[1:2], "next": None}
        )
        router.get(f"{APPLETUNE}/api/linksaved/", params={"format": "json"}).respond(
            json={"results": rows[:1], "next": f"{APPLETUNE}/api/linksaved/?format=json&page=2"}
        )
        assert len(fetch_saved_links(http, APPLETUNE)) == 2


def test_appletune_pagination_stops_on_a_loop(http: httpx.Client) -> None:
    rows = fixture_json("linksaved.json")
    with respx.mock() as router:
        router.get(f"{APPLETUNE}/api/linksaved/").respond(
            json={"results": rows[:1], "next": f"{APPLETUNE}/api/linksaved/?format=json&page=2"}
        )
        assert len(fetch_saved_links(http, APPLETUNE)) == 2  # page 1, then page 2 once


def test_appletune_errors_propagate(http: httpx.Client) -> None:
    with respx.mock() as router:
        router.get(f"{APPLETUNE}/api/linksaved/").respond(503)
        with pytest.raises(httpx.HTTPStatusError):
            fetch_saved_links(http, APPLETUNE)


# ---------------------------------------------------------------------------- hugo blog
def test_section_of() -> None:
    assert section_of("https://fundor333.com/post/2026/x/") == "post"
    assert section_of("/photos/lucca/") == "photos"
    assert section_of("https://fundor333.com/") == ""


def test_parse_search_index_keeps_interesting_sections() -> None:
    examples = parse_search_index(
        fixture_json("search.json"),
        site_url="https://fundor333.com/",
        include_sections=["post", "micro", "photos"],
        min_chars=80,
    )
    assert [e.title for e in examples] == ["Moving to uv", "Lucca 2026"]
    uv, lucca = examples
    assert uv.source is ExampleSource.HUGO_BLOG
    assert uv.text.startswith("python, uv. I replaced pip")
    assert uv.created_at == datetime(2026, 12, 13, tzinfo=UTC)
    assert lucca.url == "https://fundor333.com/photos/2026/lucca/"


def test_fetch_hugo_posts(http: httpx.Client) -> None:
    with respx.mock() as router:
        router.get("https://fundor333.com/search.json").respond(json=fixture_json("search.json"))
        posts = fetch_hugo_posts(http, "https://fundor333.com/search.json", include_sections=["post"], min_chars=10)
    assert [p.title for p in posts] == ["Moving to uv"]


# ---------------------------------------------------------------------------- ghost blog
def test_parse_rss() -> None:
    posts = parse_rss((FIXTURES / "ghost_rss.xml").read_bytes())
    assert [p.title for p in posts] == ["Lucca Comics & Games 2026: il resoconto", "Solo sommario"]
    assert posts[0].text == "Quattro giorni di cosplay, manga e code infinite."
    assert posts[0].created_at == datetime(2026, 11, 2, 10, tzinfo=UTC)
    assert posts[1].text == "Un post senza contenuto completo."
    assert all(p.source is ExampleSource.GHOST_BLOG for p in posts)


def test_parse_sitemap() -> None:
    entries = parse_sitemap((FIXTURES / "ghost_sitemap.xml").read_text(encoding="utf-8"))
    assert [url for url, _ in entries] == [
        "https://digitaltearoom.com/lucca-2026/",
        "https://digitaltearoom.com/old-manga-review/",
        "https://digitaltearoom.com/broken/",
    ]
    assert entries[1][1] == datetime(2025, 5, 10, 8, tzinfo=UTC)
    assert entries[2][1] is None


def test_fetch_ghost_posts_downloads_posts_missing_from_rss(http: httpx.Client) -> None:
    extractor = ArticleExtractor(http, per_host_interval=0)
    with respx.mock() as router:
        router.get(f"{GHOST}/rss/").respond(content=(FIXTURES / "ghost_rss.xml").read_bytes())
        router.get(f"{GHOST}/sitemap-posts.xml").respond(text=(FIXTURES / "ghost_sitemap.xml").read_text())
        router.get(f"{GHOST}/old-manga-review/").respond(
            text=(FIXTURES / "article.html").read_text(), headers={"content-type": "text/html; charset=utf-8"}
        )
        router.get(f"{GHOST}/broken/").respond(404)
        posts = fetch_ghost_posts(http, GHOST, extractor)
    by_title = {p.title: p for p in posts}
    assert set(by_title) == {
        "Lucca Comics & Games 2026: il resoconto",
        "Solo sommario",
        "A careful review of an old manga",
    }
    review = by_title["A careful review of an old manga"]
    assert review.created_at == datetime(2025, 5, 10, 8, tzinfo=UTC)
    assert "translation" in review.text


def test_fetch_ghost_posts_without_sitemap(http: httpx.Client) -> None:
    with respx.mock() as router:
        router.get(f"{GHOST}/rss/").respond(content=(FIXTURES / "ghost_rss.xml").read_bytes())
        router.get(f"{GHOST}/sitemap-posts.xml").respond(404)
        posts = fetch_ghost_posts(http, GHOST, ArticleExtractor(http, per_host_interval=0))
    assert len(posts) == 2


# ---------------------------------------------------------------------------- extractor
def test_extractor_fetch_many(http: httpx.Client) -> None:
    extractor = ArticleExtractor(http, per_host_interval=0, workers=2)
    html = (FIXTURES / "article.html").read_text()
    with respx.mock() as router:
        router.get("https://a.example/ok").respond(text=html, headers={"content-type": "text/html"})
        router.get("https://a.example/pdf").respond(content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
        router.get("https://b.example/missing").respond(404)
        router.get("https://b.example/down").mock(side_effect=httpx.ConnectError("refused"))
        router.get("https://c.example/empty").respond(
            text="<html><body></body></html>", headers={"content-type": "text/html"}
        )
        results = extractor.fetch_many(
            [
                "https://a.example/ok",
                "https://a.example/pdf",
                "https://b.example/missing",
                "https://b.example/down",
                "https://c.example/empty",
                "https://a.example/ok",
            ]
        )
    ok = results["https://a.example/ok"]
    assert ok is not None
    assert ok.title == "A careful review of an old manga"
    assert "first paragraph" in ok.text
    assert "Privacy" not in ok.text  # boilerplate removed
    assert results.keys() == {
        "https://a.example/ok",
        "https://a.example/pdf",
        "https://b.example/missing",
        "https://b.example/down",
        "https://c.example/empty",
    }
    assert all(results[url] is None for url in results if url != "https://a.example/ok")
