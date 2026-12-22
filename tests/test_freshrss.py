import json
from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from conftest import FIXTURES
from gazzetta.sources.freshrss import (
    READING_LIST,
    FreshRSSAuthError,
    FreshRSSClient,
    FreshRSSCredentials,
    FreshRSSError,
    label_stream,
    parse_item,
    parse_subscription,
)

BASE = "https://rss.example.lan"
API = f"{BASE}/api/greader.php"
STREAM = f"{API}/reader/api/0/stream/contents/user/-/state/com.google/reading-list"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def client() -> Iterator[FreshRSSClient]:
    with httpx.Client() as http:
        yield FreshRSSClient(FreshRSSCredentials(BASE, "me", "api-pass"), http, page_size=2)


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{API}/accounts/ClientLogin").respond(200, text="SID=a\nLSID=b\nAuth=token-1\n")
        yield router


def test_parse_item_maps_the_greader_fields() -> None:
    raw = load("greader_page1.json")["items"][0]
    item = parse_item(raw)
    assert item.id == raw["id"]
    assert item.feed_id == "feed/12"
    assert item.feed_title == "Simon & Friends"
    assert item.url == "https://simonwillison.net/2026/Dec/20/uv-tips/"
    assert item.canonical_url == "https://simonwillison.net/2026/Dec/20/uv-tips"
    assert item.title == "Tips for uv & friends"
    assert item.published_at == datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    assert item.crawled_at == datetime(2026, 12, 20, 9, 5, tzinfo=UTC)
    assert "uv" in item.content_text
    assert "<p>" not in item.content_text
    assert item.is_starred
    assert not item.is_read
    assert item.labels == ("Dev",)


def test_parse_subscription() -> None:
    feed = parse_subscription(load("greader_subscriptions.json")["subscriptions"][0])
    assert feed.id == "feed/12"
    assert feed.categories == ("Dev",)
    assert feed.html_url == "https://simonwillison.net/"


def test_login_sends_the_api_password(client: FreshRSSClient, api: respx.MockRouter) -> None:
    client.login()
    request = api.routes[0].calls.last.request
    assert parse_qs(request.content.decode()) == {"Email": ["me"], "Passwd": ["api-pass"]}


def test_login_refused(client: FreshRSSClient) -> None:
    with respx.mock() as router:
        router.post(f"{API}/accounts/ClientLogin").respond(401, text="Unauthorized")
        with pytest.raises(FreshRSSAuthError):
            client.login()


def test_subscriptions(client: FreshRSSClient, api: respx.MockRouter) -> None:
    route = api.get(f"{API}/reader/api/0/subscription/list").respond(json=load("greader_subscriptions.json"))
    feeds = client.subscriptions()
    assert [f.id for f in feeds] == ["feed/12", "feed/40"]
    assert route.calls.last.request.headers["Authorization"] == "GoogleLogin auth=token-1"


def test_iter_items_follows_continuations(client: FreshRSSClient, api: respx.MockRouter) -> None:
    route = api.get(STREAM).mock(
        side_effect=[
            httpx.Response(200, json=load("greader_page1.json")),
            httpx.Response(200, json=load("greader_page2.json")),
        ]
    )
    since = datetime(2026, 12, 19, tzinfo=UTC)
    items = list(client.iter_items(READING_LIST, newer_than=since, exclude_read=True))
    # The malformed item of page 2 (no id) is skipped.
    assert [i.title for i in items] == ["Tips for uv & friends", "Proxmox backups", "Lucca Comics recap"]
    first, second = (call.request.url.params for call in route.calls)
    assert first["ot"] == str(int(since.timestamp()))
    assert first["xt"] == "user/-/state/com.google/read"
    assert first["n"] == "2"
    assert "c" not in first
    assert second["c"] == "page-2"


def test_iter_items_limit(client: FreshRSSClient, api: respx.MockRouter) -> None:
    api.get(STREAM).respond(json=load("greader_page1.json"))
    assert len(list(client.iter_items(limit=1))) == 1


def test_label_streams_are_url_encoded(client: FreshRSSClient, api: respx.MockRouter) -> None:
    route = api.get(f"{API}/reader/api/0/stream/contents/user/-/label/Non%20fa%20per%20me").respond(json={"items": []})
    assert list(client.iter_items(label_stream("Non fa per me"))) == []
    assert route.called


def test_expired_session_logs_in_again(client: FreshRSSClient, api: respx.MockRouter) -> None:
    api.get(f"{API}/reader/api/0/subscription/list").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"subscriptions": []})]
    )
    assert client.subscriptions() == []
    assert api.routes[0].call_count == 2  # initial login + re-login


def test_server_errors_raise(client: FreshRSSClient, api: respx.MockRouter) -> None:
    api.get(f"{API}/reader/api/0/subscription/list").respond(500)
    with pytest.raises(FreshRSSError, match="500"):
        client.subscriptions()


def test_edit_tag_batches_with_write_token(client: FreshRSSClient, api: respx.MockRouter) -> None:
    token = api.get(f"{API}/reader/api/0/token").respond(text="write-token\n")
    edit = api.post(f"{API}/reader/api/0/edit-tag").respond(text="OK")
    ids = [f"tag:google.com,2005:reader/item/{i:016x}" for i in range(60)]
    client.edit_tag(ids, add=label_stream("Gazzetta"))
    assert token.call_count == 1  # the token is reused across batches
    assert edit.call_count == 2  # 50 + 10
    form = parse_qs(edit.calls[0].request.content.decode())
    assert form["T"] == ["write-token"]
    assert form["a"] == ["user/-/label/Gazzetta"]
    assert len(form["i"]) == 50
    assert "r" not in form


def test_edit_tag_rebuilds_the_token_after_a_401(client: FreshRSSClient, api: respx.MockRouter) -> None:
    api.get(f"{API}/reader/api/0/token").mock(
        side_effect=[httpx.Response(200, text="old-token"), httpx.Response(200, text="new-token")]
    )
    edit = api.post(f"{API}/reader/api/0/edit-tag").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, text="OK")]
    )
    client.edit_tag(["id-1"], remove="user/-/label/Gazzetta")
    tokens = [parse_qs(call.request.content.decode())["T"] for call in edit.calls]
    assert tokens == [["old-token"], ["new-token"]]


def test_edit_tag_unexpected_answer(client: FreshRSSClient, api: respx.MockRouter) -> None:
    api.get(f"{API}/reader/api/0/token").respond(text="t")
    api.post(f"{API}/reader/api/0/edit-tag").respond(text="Error: nope")
    with pytest.raises(FreshRSSError):
        client.edit_tag(["id-1"], add="user/-/label/Gazzetta")


def test_edit_tag_without_work_does_nothing(client: FreshRSSClient) -> None:
    client.edit_tag([], add="x")
    client.edit_tag(["id"], add=None, remove=None)
