import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import feedparser
import httpx
import pytest
import respx
from pydantic import SecretStr

from conftest import NOW
from gazzetta.config import (
    FreshRSSLabelDeliverySettings,
    TelegramDeliverySettings,
    WebDeliverySettings,
)
from gazzetta.delivery.base import ChannelResult, DeliveryError, Digest, deliver_all, write_atomic
from gazzetta.delivery.freshrss_label import FreshRSSLabelDeliverer
from gazzetta.delivery.markdown import MarkdownDeliverer
from gazzetta.delivery.render import markdown_escape, markdown_url
from gazzetta.delivery.telegram import TelegramDeliverer, pack_messages
from gazzetta.delivery.web import FALLBACK_FEED_ID, WebDeliverer, entry_id, entry_timestamp
from gazzetta.models import ExampleSource, Explanation, Item, Pick
from gazzetta.sources.feed_collection import ITEM_ID_PREFIX
from gazzetta.sources.freshrss import FreshRSSClient
from gazzetta.storage import Storage
from gazzetta.timeutils import get_zone

DAY = date(2026, 12, 21)
ZONE = get_zone("Europe/Rome")
TOKEN = "123456:SECRET-token"


def make_picks(make_item: Callable[..., Item], day: date = DAY, count: int = 3) -> list[Pick]:
    picks = []
    for rank in range(1, count + 1):
        item = make_item(
            f"Pick {rank} <script>alert('x')</script> & [brackets]" if rank == 1 else f"Pick {rank}",
            "Body text " * 50,
            feed_title="Simon & Friends",
        )
        explanation = Explanation(
            similar_title="Why I moved to uv",
            similar_url="https://saved.example/uv",
            similar_date=date(2026, 11, 2),
            similar_source=ExampleSource.LINKSAVED,
            similarity=0.8,
            feed_saved_count=rank - 1,
            exploration=rank == count,
            boosts=("python",) if rank == 1 else (),
        )
        picks.append(Pick(day=day, rank=rank, item=item, score=1.0 / rank, explanation=explanation))
    return picks


def make_digest(picks: list[Pick], locale: str = "it", day: date = DAY) -> Digest:
    return Digest(day=day, picks=picks, locale=locale, generated_at=NOW, title="Gazzetta")


def store(storage: Storage, picks: list[Pick]) -> None:
    storage.upsert_items([p.item for p in picks], NOW)
    storage.save_picks(picks[0].day, picks, NOW)


# ---------------------------------------------------------------------------- helpers
def test_markdown_helpers() -> None:
    assert markdown_escape("a [b] *c* <d>") == r"a \[b\] \*c\* \<d\>"
    assert markdown_url("https://x/a (b)") == "https://x/a%20%28b%29"


def test_write_atomic(tmp_path: Path) -> None:
    target = tmp_path / "deep" / "file.txt"
    write_atomic(target, "one")
    write_atomic(target, "two")
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["file.txt"]  # no temporary files left


def test_write_atomic_keeps_symlink(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "feeds.toml"
    real.parent.mkdir()
    real.write_text("one")
    link = tmp_path / "config" / "feeds.toml"
    link.parent.mkdir()
    link.symlink_to(real)
    write_atomic(link, "two")
    assert link.is_symlink()
    assert real.read_text() == "two"


# ---------------------------------------------------------------------------- markdown
def test_markdown_digest(tmp_path: Path, make_item) -> None:
    picks = make_picks(make_item)
    detail = MarkdownDeliverer(tmp_path).deliver(make_digest(picks))
    path = tmp_path / "archive" / "2026-12-21.md"
    assert detail == str(path)
    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Gazzetta del 21 dicembre 2026\n")
    assert r"1. **[Pick 1 \<script\>alert\('x'\)\</script\> & \[brackets\]](" in content
    assert "Simile a «Why I moved to uv», che hai salvato il 2 novembre 2026" in content
    assert "Esplorazione" in content
    assert "Parole chiave: python" in content


def test_markdown_digest_in_english_without_picks(tmp_path: Path) -> None:
    MarkdownDeliverer(tmp_path).deliver(make_digest([], locale="en"))
    content = (tmp_path / "archive" / "2026-12-21.md").read_text(encoding="utf-8")
    assert "Gazzetta for December 21, 2026" in content
    assert "No article made the cut today." in content


# ---------------------------------------------------------------------------- web
def test_web_pages_and_atom_feed(tmp_path: Path, storage: Storage, make_item) -> None:
    yesterday = make_picks(make_item, day=DAY - timedelta(days=1), count=2)
    store(storage, yesterday)
    picks = make_picks(make_item)
    store(storage, picks)
    settings = WebDeliverySettings(enabled=True, base_url="https://reader.example.lan/gazzetta/", feed_days=7)
    detail = WebDeliverer(tmp_path, storage, settings, ZONE).deliver(make_digest(picks))
    assert detail == f"3 files in {tmp_path}"

    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    day_page = (tmp_path / "archive" / "2026-12-21.html").read_text(encoding="utf-8")
    assert "<script>alert" not in index
    assert "&lt;script&gt;" in index
    assert 'href="archive/2026-12-20.html"' in index
    assert 'href="../feed.xml"' in day_page
    assert 'href="../archive/2026-12-20.html"' in day_page
    assert "esplorazione" in index

    feed = feedparser.parse((tmp_path / "feed.xml").read_bytes())
    assert not feed.bozo, feed.get("bozo_exception")
    assert feed.feed.title == "Gazzetta"
    assert len(feed.entries) == 5  # today and yesterday
    first = feed.entries[0]
    assert first.title.startswith("Pick 1 <script>")  # escaped once in XML, plain text for the reader
    assert first.link == picks[0].item.url
    assert "<li>" in first.summary  # the HTML summary survives the XML escaping
    assert first.id.startswith("tag:reader.example.lan,2026-12-21:")
    assert any(link.rel == "self" for link in feed.feed.links)


def test_web_feed_without_base_url(tmp_path: Path, storage: Storage, make_item) -> None:
    picks = make_picks(make_item, count=1)
    store(storage, picks)
    WebDeliverer(tmp_path, storage, WebDeliverySettings(enabled=True), ZONE).deliver(make_digest(picks))
    feed = feedparser.parse((tmp_path / "feed.xml").read_bytes())
    assert not feed.bozo
    assert feed.feed.id == FALLBACK_FEED_ID


def test_entry_ids_and_timestamps_are_stable(make_item) -> None:
    first, second = make_picks(make_item, count=2)
    assert entry_id(first, "https://x.example") == entry_id(first, "https://x.example")
    assert entry_id(first, "").startswith("tag:gazzetta.invalid,2026-12-21:")
    assert entry_timestamp(first, ZONE) > entry_timestamp(second, ZONE)  # rank 1 looks newest
    assert entry_timestamp(first, ZONE).date() == DAY


# ---------------------------------------------------------------------------- telegram
def telegram(http: httpx.Client, **overrides: Any) -> TelegramDeliverer:
    settings = TelegramDeliverySettings(enabled=True, bot_token=SecretStr(TOKEN), chat_id="42", **overrides)
    return TelegramDeliverer(http, settings)


def test_pack_messages() -> None:
    assert pack_messages("H", ["a", "b"], limit=100) == ["H\n\na\n\nb"]
    assert pack_messages("H", ["a" * 60, "b" * 60], limit=100) == ["H\n\n" + "a" * 60, "b" * 60]
    long_block = pack_messages("", ["x" * 150], limit=100)
    assert len(long_block) == 1
    assert len(long_block[0]) == 100
    assert pack_messages("", [], limit=100) == []


def test_telegram_messages_are_escaped_html(make_item) -> None:
    with httpx.Client() as http:
        messages = telegram(http).build_messages(make_digest(make_picks(make_item)))
    text = "\n".join(messages)
    assert "<b>📰 Gazzetta del 21 dicembre 2026</b>" in text
    assert "&lt;script&gt;" in text
    assert "<script>" not in text
    assert all(len(m) <= 4096 for m in messages)


def test_telegram_long_digests_are_split(make_item) -> None:
    picks = make_picks(make_item, count=40)
    for pick in picks:
        pick.item.title = "Very long title " * 12
    with httpx.Client() as http:
        messages = telegram(http).build_messages(make_digest(picks))
    assert len(messages) > 1
    assert all(len(m) <= 4096 for m in messages)


def test_telegram_delivery(make_item) -> None:
    with httpx.Client() as http, respx.mock() as router:
        route = router.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").respond(
            json={"ok": True, "result": {}}
        )
        router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").respond(
            json={"ok": True, "result": {"id": 1, "username": "gazzetta_bot"}}
        )
        router.post(f"https://api.telegram.org/bot{TOKEN}/getChat").respond(
            json={"ok": True, "result": {"id": 42, "type": "private", "first_name": "Matteo"}}
        )
        deliverer = telegram(http)
        assert deliverer.deliver(make_digest(make_picks(make_item))) == "1 message(s) sent"
        assert deliverer.check() == "@gazzetta_bot → private «Matteo»"
    payload = json.loads(route.calls.last.request.content)
    assert payload["chat_id"] == "42"
    assert payload["parse_mode"] == "HTML"
    assert payload["link_preview_options"] == {"is_disabled": True}


def test_telegram_errors_never_contain_the_token(make_item) -> None:
    with httpx.Client() as http, respx.mock() as router:
        router.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").respond(
            400, json={"ok": False, "description": "Bad Request: chat not found"}
        )
        with pytest.raises(DeliveryError) as error:
            telegram(http).deliver(make_digest(make_picks(make_item)))
        assert "chat not found" in str(error.value)
        assert TOKEN not in str(error.value)

        router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").mock(side_effect=httpx.ConnectError(f"boom {TOKEN}"))
        with pytest.raises(DeliveryError) as error:
            telegram(http).check()
        assert TOKEN not in str(error.value)
        assert error.value.__cause__ is None
        assert error.value.__suppress_context__


def channel_check(http: httpx.Client, router: respx.MockRouter, chat_id: str, member: dict[str, Any]) -> str:
    router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").respond(
        json={"ok": True, "result": {"id": 1, "username": "gazzetta_bot"}}
    )
    router.post(f"https://api.telegram.org/bot{TOKEN}/getChat").respond(
        json={"ok": True, "result": {"id": int(chat_id), "type": "channel", "title": "News"}}
    )
    router.post(f"https://api.telegram.org/bot{TOKEN}/getChatMember").respond(json={"ok": True, "result": member})
    settings = TelegramDeliverySettings(bot_token=SecretStr(TOKEN), chat_id=chat_id)
    return TelegramDeliverer(http, settings).check()


def test_telegram_check_channel(make_item) -> None:
    admin = {"status": "administrator", "can_post_messages": True}
    with httpx.Client() as http, respx.mock() as router:
        assert channel_check(http, router, "-1005", admin) == "@gazzetta_bot → channel «News»"
        member = json.loads(router.routes[2].calls.last.request.content)
        assert member == {"chat_id": "-1005", "user_id": 1}


@pytest.mark.parametrize(
    ("member", "problem"),
    [
        ({"status": "administrator", "can_post_messages": False}, "cannot post"),
        ({"status": "member"}, "cannot post"),
        ({"status": "left"}, "not a member"),
        ({"status": "kicked"}, "not a member"),
    ],
)
def test_telegram_check_channel_rights(member: dict[str, Any], problem: str) -> None:
    with httpx.Client() as http, respx.mock() as router, pytest.raises(DeliveryError, match=problem):
        channel_check(http, router, "-1005", member)


def test_telegram_check_suggests_the_channel_prefix() -> None:
    with httpx.Client() as http, respx.mock() as router:
        router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").respond(json={"ok": True, "result": {"id": 1}})
        router.post(f"https://api.telegram.org/bot{TOKEN}/getChat").respond(
            400, json={"ok": False, "description": "Bad Request: chat not found"}
        )
        settings = TelegramDeliverySettings(bot_token=SecretStr(TOKEN), chat_id="-5637720787")
        with pytest.raises(DeliveryError, match="try -1005637720787"):
            TelegramDeliverer(http, settings).check()
        with pytest.raises(DeliveryError, match=r"chat not found$"):
            TelegramDeliverer(http, settings.model_copy(update={"chat_id": "-1005637720787"})).check()


def test_telegram_requires_configuration(make_item) -> None:
    with httpx.Client() as http:
        with pytest.raises(DeliveryError, match="chat id"):
            TelegramDeliverer(http, TelegramDeliverySettings(bot_token=SecretStr(TOKEN))).deliver(
                make_digest(make_picks(make_item))
            )
        with pytest.raises(DeliveryError, match="token"):
            TelegramDeliverer(http, TelegramDeliverySettings(chat_id="1")).check()
    with httpx.Client() as http, respx.mock() as router:
        router.post(f"https://api.telegram.org/bot{TOKEN}/getMe").respond(json={"ok": True, "result": {"id": 1}})
        with pytest.raises(DeliveryError, match="chat id"):
            TelegramDeliverer(http, TelegramDeliverySettings(bot_token=SecretStr(TOKEN))).check()


# ---------------------------------------------------------------------------- freshrss label
class FakeFreshRSS:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None, str | None]] = []

    def edit_tag(self, item_ids, *, add=None, remove=None) -> None:
        self.calls.append((list(item_ids), add, remove))


def test_freshrss_label_adds_and_expires(storage: Storage, make_item) -> None:
    old = make_picks(make_item, day=DAY - timedelta(days=10), count=2)
    recent = make_picks(make_item, day=DAY - timedelta(days=2), count=1)
    store(storage, old)
    store(storage, recent)
    today = make_picks(make_item)
    fake = FakeFreshRSS()
    deliverer = FreshRSSLabelDeliverer(
        lambda: cast("FreshRSSClient", fake),
        storage,
        FreshRSSLabelDeliverySettings(label="Gazzetta", retention_days=7),
    )
    detail = deliverer.deliver(make_digest(today))
    assert fake.calls[0] == ([p.item.id for p in today], "user/-/label/Gazzetta", None)
    assert fake.calls[1] == (sorted(p.item.id for p in old), None, "user/-/label/Gazzetta")
    assert "removed the label from 2" in detail
    assert "feed collection" not in detail


def test_freshrss_label_skips_the_feed_collection(storage: Storage, make_item) -> None:
    picks = make_picks(make_item)
    picks[1].item.id = f"{ITEM_ID_PREFIX}abc"
    fake = FakeFreshRSS()
    deliverer = FreshRSSLabelDeliverer(
        lambda: cast("FreshRSSClient", fake), storage, FreshRSSLabelDeliverySettings(label="Gazzetta")
    )
    detail = deliverer.deliver(make_digest(picks))
    assert fake.calls[0][0] == [picks[0].item.id, picks[2].item.id]
    assert "labelled 2 items" in detail
    assert "1 picks from the feed collection are not in FreshRSS" in detail


# ---------------------------------------------------------------------------- deliver_all
class Recorder:
    def __init__(self, name: str, fail: bool = False) -> None:
        self.name = name
        self.fail = fail
        self.count = 0

    def deliver(self, digest: Digest) -> str:
        self.count += 1
        if self.fail:
            msg = "channel down"
            raise DeliveryError(msg)
        return f"{len(digest.picks)} picks"


def test_deliver_all_isolates_failures_and_is_idempotent(storage: Storage, make_item) -> None:
    good, bad = Recorder("good"), Recorder("bad", fail=True)
    digest = make_digest(make_picks(make_item))
    report = deliver_all(digest, [bad, good], storage)
    assert report.results == [ChannelResult("bad", "error", "channel down"), ChannelResult("good", "ok", "3 picks")]
    assert report.failed

    again = deliver_all(digest, [bad, good], storage)
    assert [r.status for r in again.results] == ["error", "skipped"]  # failed channels are retried
    assert good.count == 1

    forced = deliver_all(digest, [good], storage, force=True)
    assert forced.results == [ChannelResult("good", "ok", "3 picks")]
    only = deliver_all(digest, [bad, good], storage, only={"bad"}, force=True)
    assert [r.channel for r in only.results] == ["bad"]
