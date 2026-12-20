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
from gazeta.config import (
    FreshRSSLabelDeliverySettings,
    KoboDeliverySettings,
    TelegramDeliverySettings,
    WebDeliverySettings,
)
from gazeta.delivery.base import ChannelResult, DeliveryError, Digest, deliver_all, write_atomic
from gazeta.delivery.freshrss_label import FreshRSSLabelDeliverer
from gazeta.delivery.kobo import KoboQueueDeliverer
from gazeta.delivery.markdown import MarkdownDeliverer
from gazeta.delivery.render import markdown_escape, markdown_url
from gazeta.delivery.telegram import TelegramDeliverer, pack_messages
from gazeta.delivery.web import FALLBACK_FEED_ID, WebDeliverer, entry_id, entry_timestamp
from gazeta.models import ExampleSource, Explanation, Item, Pick
from gazeta.sources.freshrss import FreshRSSClient
from gazeta.storage import Storage
from gazeta.timeutils import get_zone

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
            extractable=rank != 2,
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
    return Digest(day=day, picks=picks, locale=locale, generated_at=NOW, title="Gazeta")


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


# ---------------------------------------------------------------------------- markdown
def test_markdown_digest(tmp_path: Path, make_item) -> None:
    picks = make_picks(make_item)
    detail = MarkdownDeliverer(tmp_path).deliver(make_digest(picks))
    path = tmp_path / "archive" / "2026-12-21.md"
    assert detail == str(path)
    content = path.read_text(encoding="utf-8")
    assert content.startswith("# Gazeta del 21 dicembre 2026\n")
    assert r"1. **[Pick 1 \<script\>alert\('x'\)\</script\> & \[brackets\]](" in content
    assert "Simile a «Why I moved to uv», che hai salvato il 2 novembre 2026" in content
    assert "Esplorazione" in content
    assert "Parole chiave: python" in content


def test_markdown_digest_in_english_without_picks(tmp_path: Path) -> None:
    MarkdownDeliverer(tmp_path).deliver(make_digest([], locale="en"))
    content = (tmp_path / "archive" / "2026-12-21.md").read_text(encoding="utf-8")
    assert "Gazeta for December 21, 2026" in content
    assert "No article made the cut today." in content


# ---------------------------------------------------------------------------- web
def test_web_pages_and_atom_feed(tmp_path: Path, storage: Storage, make_item) -> None:
    yesterday = make_picks(make_item, day=DAY - timedelta(days=1), count=2)
    store(storage, yesterday)
    picks = make_picks(make_item)
    store(storage, picks)
    settings = WebDeliverySettings(enabled=True, base_url="https://reader.example.lan/gazeta/", feed_days=7)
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
    assert feed.feed.title == "Gazeta"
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
    assert entry_id(first, "").startswith("tag:gazeta.invalid,2026-12-21:")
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
    assert "<b>📰 Gazeta del 21 dicembre 2026</b>" in text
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
            json={"ok": True, "result": {"username": "gazeta_bot"}}
        )
        deliverer = telegram(http)
        assert deliverer.deliver(make_digest(make_picks(make_item))) == "1 message(s) sent"
        assert deliverer.check() == "@gazeta_bot"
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


def test_telegram_requires_configuration(make_item) -> None:
    with httpx.Client() as http:
        with pytest.raises(DeliveryError, match="chat id"):
            TelegramDeliverer(http, TelegramDeliverySettings(bot_token=SecretStr(TOKEN))).deliver(
                make_digest(make_picks(make_item))
            )
        with pytest.raises(DeliveryError, match="token"):
            TelegramDeliverer(http, TelegramDeliverySettings(chat_id="1")).check()


# ---------------------------------------------------------------------------- kobo
def test_kobo_queue_append_is_idempotent(tmp_path: Path, make_item) -> None:
    queue = tmp_path / "kobo-articles" / "queue.txt"
    queue.parent.mkdir()
    queue.write_text("# manual\nhttps://manual.example/1", encoding="utf-8")  # no trailing newline
    deliverer = KoboQueueDeliverer(KoboDeliverySettings(enabled=True, queue_file=queue, max_items=10))
    picks = make_picks(make_item)
    assert deliverer.deliver(make_digest(picks)) == f"2 URLs appended to {queue}"
    assert deliverer.deliver(make_digest(picks)) == f"2026-12-21 already in {queue}"
    lines = queue.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "# manual",
        "https://manual.example/1",
        "# gazeta 2026-12-21",
        picks[0].item.url,
        picks[2].item.url,  # the second pick is not extractable
    ]


def test_kobo_limits(tmp_path: Path, make_item) -> None:
    queue = tmp_path / "queue.txt"
    picks = make_picks(make_item, count=5)
    loose = KoboQueueDeliverer(KoboDeliverySettings(queue_file=queue, max_items=2, require_extractable=False))
    assert loose.urls_for(make_digest(picks)) == [picks[0].item.url, picks[1].item.url]
    for pick in picks:
        pick.item.extractable = None
    strict = KoboQueueDeliverer(KoboDeliverySettings(queue_file=queue))
    assert strict.deliver(make_digest(picks)) == "no readable article to queue"
    assert not queue.exists()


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
        lambda: cast("FreshRSSClient", fake), storage, FreshRSSLabelDeliverySettings(label="Gazeta", retention_days=7)
    )
    detail = deliverer.deliver(make_digest(today))
    assert fake.calls[0] == ([p.item.id for p in today], "user/-/label/Gazeta", None)
    assert fake.calls[1] == (sorted(p.item.id for p in old), None, "user/-/label/Gazeta")
    assert "removed the label from 2" in detail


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
