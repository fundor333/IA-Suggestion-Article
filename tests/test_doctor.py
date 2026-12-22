import json
from pathlib import Path

import pytest
import respx

from conftest import FIXTURES, build_settings
from gazzetta.doctor import Doctor, Status, writable_dir
from gazzetta.insights import interest_clusters, top_feeds
from gazzetta.models import Feed
from gazzetta.pipeline import Gazzetta
from gazzetta.profile import SourceAffinity

TOKEN = "42:doctor-token"


def doctor_settings(tmp_path: Path, **delivery: object):
    return build_settings(
        tmp_path,
        freshrss={"url": "https://rss.test", "username": "me", "api_password": "pw"},
        embedding={"model": "hashing-64"},
        sources={
            "appletune": {"enabled": True, "base_url": "https://appletune.test"},
            "hugo_blog": {"enabled": True, "search_json_url": "https://blog.test/search.json"},
            "ghost_blog": {"enabled": True, "base_url": "https://ghost.test"},
        },
        delivery={
            "web": {"enabled": True, "base_url": "https://reader.test/gazzetta"},
            "telegram": {"enabled": True, "bot_token": TOKEN, "chat_id": "7"},
            **delivery,
        },
    )


@pytest.fixture
def services():
    with respx.mock(assert_all_called=False) as router:
        router.post("https://rss.test/api/greader.php/accounts/ClientLogin").respond(text="Auth=abc\n")
        router.get("https://rss.test/api/greader.php/reader/api/0/subscription/list").respond(
            json=json.loads((FIXTURES / "greader_subscriptions.json").read_text())
        )
        router.get("https://appletune.test/api/blogrollrow/").respond(
            json=json.loads((FIXTURES / "blogroll.json").read_text())
        )
        router.get("https://blog.test/search.json").respond(json=json.loads((FIXTURES / "search.json").read_text()))
        router.get("https://ghost.test/rss/").respond(content=(FIXTURES / "ghost_rss.xml").read_bytes())
        router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").respond(
            json={"ok": True, "result": {"id": 1, "username": "gazzetta_bot"}}
        )
        router.post(f"https://api.telegram.org/bot{TOKEN}/getChat").respond(
            json={"ok": True, "result": {"id": 7, "type": "private", "first_name": "Matteo"}}
        )
        yield router


def test_everything_healthy(tmp_path: Path, services: respx.MockRouter) -> None:
    secrets = tmp_path / "secrets.toml"
    secrets.write_text("", encoding="utf-8")
    secrets.chmod(0o600)
    with Gazzetta(doctor_settings(tmp_path)) as gazzetta:
        results = {r.name: r for r in Doctor(gazzetta, secrets_file=secrets).run()}
    assert {name: r.status for name, r in results.items()} == dict.fromkeys(results, Status.OK)
    assert results["freshrss"].detail == "logged in, 2 subscriptions"
    assert results["appletune"].detail == "reachable, 2 blogroll entries"
    assert results["ghost blog"].detail == "2 posts in the RSS feed"
    assert results["embedding model"].detail == "hashing-64 (64 dimensions)"
    assert results["telegram"].detail == "@gazzetta_bot → private «Matteo»"


def test_problems_are_reported_without_stopping(tmp_path: Path, services: respx.MockRouter) -> None:
    settings = doctor_settings(
        tmp_path, telegram={"enabled": True, "bot_token": TOKEN, "chat_id": ""}, web={"enabled": True}
    )
    services.get("https://ghost.test/rss/").respond(502)
    with Gazzetta(settings) as gazzetta:
        results = {r.name: r for r in Doctor(gazzetta, check_model=False).run()}
    assert results["telegram"].status is Status.FAIL
    assert results["ghost blog"].status is Status.FAIL
    assert results["embedding model"].status is Status.SKIP
    assert results["web"].status is Status.OK
    assert "base_url" in results["web"].detail
    assert results["freshrss"].status is Status.OK


def test_disabled_checks_are_skipped(tmp_path: Path) -> None:
    with Gazzetta(build_settings(tmp_path)) as gazzetta:
        results = {r.name: r.status for r in Doctor(gazzetta, check_model=False).run()}
    assert results["freshrss"] is Status.FAIL  # neither FreshRSS nor a feed collection
    for name in ("appletune", "fundor333.com", "ghost blog", "telegram", "web"):
        assert results[name] is Status.SKIP, name
    assert results["database"] is Status.OK
    assert results["secrets file"] is Status.SKIP  # no file given


def test_freshrss_is_optional_with_a_feed_collection(tmp_path: Path) -> None:
    feeds = tmp_path / "feeds.toml"
    feeds.write_text('[[feed]]\nurl = "https://small.test/feed.xml"\n', encoding="utf-8")
    settings = build_settings(tmp_path, sources={"feeds": {"file": str(feeds)}})
    with Gazzetta(settings) as gazzetta:
        results = {r.name: r for r in Doctor(gazzetta, check_model=False).run()}
    assert results["freshrss"].status is Status.SKIP
    assert results["feed collection"].detail == f"1 feeds in {feeds}"
    labelled = build_settings(
        tmp_path, sources={"feeds": {"file": str(feeds)}}, delivery={"freshrss_label": {"enabled": True}}
    )
    with Gazzetta(labelled) as gazzetta:
        results = {r.name: r for r in Doctor(gazzetta, check_model=False).run()}
    assert results["freshrss"].status is Status.FAIL
    assert "freshrss_label" in results["freshrss"].detail


def test_secrets_file_permissions(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.toml"
    with Gazzetta(build_settings(tmp_path)) as gazzetta:
        missing = {r.name: r for r in Doctor(gazzetta, check_model=False, secrets_file=secrets).run()}
        secrets.write_text("", encoding="utf-8")
        secrets.chmod(0o644)
        readable = {r.name: r for r in Doctor(gazzetta, check_model=False, secrets_file=secrets).run()}
    assert missing["secrets file"].status is Status.OK
    assert "environment" in missing["secrets file"].detail
    assert readable["secrets file"].status is Status.FAIL
    assert "chmod 600" in readable["secrets file"].detail


def test_writable_dir(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b"
    assert writable_dir(target) == str(target)
    assert list(target.iterdir()) == []


def test_interest_clusters_and_top_feeds(make_example, embedder) -> None:
    examples = [make_example(f"python packaging {i}", "uv pip wheels virtualenv packaging") for i in range(4)] + [
        make_example(f"manga review {i}", "manga anime cosplay fumetti lucca") for i in range(3)
    ]
    vectors = embedder.embed([f"{e.title} {e.text}" for e in examples])
    clusters = interest_clusters(examples, vectors, clusters=2)
    assert sorted(c.size for c in clusters) == [3, 4]
    assert any("manga" in c.terms for c in clusters)
    assert interest_clusters([], vectors[:0]) == []

    affinity = SourceAffinity(
        rates={"feed/1": 0.3, "feed/2": 0.1, "feed/3": 0.9}, saved_counts={"feed/1": 3, "feed/2": 1}
    )
    feeds = {"feed/1": Feed(id="feed/1", title="One")}
    ranked = top_feeds(affinity, feeds)
    assert [(f.title, f.saved) for f in ranked] == [("One", 3), ("feed/2", 1)]  # feed/3 never saved
