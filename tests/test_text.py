from datetime import UTC, date, datetime

import pytest

from gazzetta.text import (
    canonicalize_url,
    clean_title,
    domain_of,
    embedding_text,
    html_to_text,
    markdown_to_text,
    title_from_url,
)
from gazzetta.timeutils import day_bounds, get_zone, parse_loose_datetime


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://www.Example.com/Post/", "https://example.com/Post"),
        ("https://example.com/a?utm_source=rss&b=2&a=1#comments", "https://example.com/a?a=1&b=2"),
        ("https://example.com/a?fbclid=x&ref=hn", "https://example.com/a"),
        ("https://medium.com/p/abc?source=rss----123", "https://medium.com/p/abc"),
        ("https://example.com/a?source=newsletter", "https://example.com/a?source=newsletter"),
        ("https://example.com:443//double//slash/", "https://example.com/double/slash"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
        ("https://example.com", "https://example.com/"),
        ("   ", ""),
    ],
)
def test_canonicalize_url(url: str, expected: str) -> None:
    assert canonicalize_url(url) == expected


def test_canonicalize_url_matches_variants_of_the_same_article() -> None:
    variants = [
        "https://www.example.com/2026/12/post/",
        "http://example.com/2026/12/post?utm_medium=feed",
        "https://EXAMPLE.com/2026/12/post#section",
    ]
    assert len({canonicalize_url(v) for v in variants}) == 1


def test_domain_of() -> None:
    assert domain_of("https://www.Fundor333.com/post/x") == "fundor333.com"
    assert domain_of("not a url") == ""


def test_html_to_text_drops_scripts_and_collapses_whitespace() -> None:
    html = "<p>Hello <b>world</b></p><script>alert(1)</script>\n<p>second\tline</p>"
    assert html_to_text(html) == "Hello world second line"
    assert html_to_text("") == ""
    assert html_to_text("just-a-file.txt") == "just-a-file.txt"
    assert html_to_text("<p>Use <b>uv</b>, not <i>pip</i>.</p>") == "Use uv, not pip."


def test_markdown_to_text() -> None:
    markdown = "# Title\n\nSome **bold** and [a link](https://x.y) ![img](a.png)\n\n```\ncode\n```\n- item"
    assert markdown_to_text(markdown) == "Title Some bold and a link img item"


@pytest.mark.parametrize(
    ("title", "url", "expected"),
    [
        ("Just a moment...", "https://example.com/my-best-pen/", "my best pen"),
        ("  Real   title ", "https://example.com/x", "Real title"),
        ("", "https://example.com/notes/hello_world.html", "hello world"),
        ("", "https://example.com/", "example.com"),
    ],
)
def test_clean_title(title: str, url: str, expected: str) -> None:
    assert clean_title(title, url) == expected


def test_title_from_url() -> None:
    assert title_from_url("https://example.com/2026/uv-is-great/") == "uv is great"


def test_embedding_text_avoids_repeating_the_title_and_truncates() -> None:
    assert embedding_text("Hello", "Hello - world", 100) == "Hello. world"
    assert embedding_text("", "body only", 100) == "body only"
    assert embedding_text("Title", "", 100) == "Title"
    assert len(embedding_text("T", "x" * 500, 50)) == 50


def test_parse_loose_datetime_formats() -> None:
    assert parse_loose_datetime("2026-03-24T10:00:00Z") == datetime(2026, 3, 24, 10, tzinfo=UTC)
    assert parse_loose_datetime("13 December 2026") == datetime(2026, 12, 13, tzinfo=UTC)
    assert parse_loose_datetime("Mon, 21 Dec 2026 08:00:00 +0100") == datetime(2026, 12, 21, 7, tzinfo=UTC)
    assert parse_loose_datetime("not a date") is None
    assert parse_loose_datetime(None) is None


def test_day_bounds_follow_the_local_calendar_across_dst() -> None:
    zone = get_zone("Europe/Rome")
    start, end = day_bounds(date(2026, 3, 29), zone)  # clocks go forward: a 23-hour day
    assert (end - start).total_seconds() == 23 * 3600
    assert start == datetime(2026, 3, 28, 23, tzinfo=UTC)
