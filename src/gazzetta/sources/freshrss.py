"""Client for the FreshRSS implementation of the Google Reader API.

FreshRSS serves the API at ``<base>/api/greader.php``. Authentication uses the API
password set in the user profile (not the login password): ``accounts/ClientLogin``
returns an ``Auth`` token sent as ``Authorization: GoogleLogin auth=<token>``.
Write calls (``edit-tag``) also need a short-lived ``T`` token from ``reader/api/0/token``.

Reference: https://freshrss.github.io/FreshRSS/en/developers/06_GoogleReader_API.html
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx

from gazzetta.models import Feed, Item
from gazzetta.text import canonicalize_url, html_to_text
from gazzetta.timeutils import from_timestamp

logger = logging.getLogger(__name__)

READING_LIST = "user/-/state/com.google/reading-list"
STARRED = "user/-/state/com.google/starred"
READ = "user/-/state/com.google/read"
LABEL_PREFIX = "user/-/label/"

_EDIT_BATCH = 50

type FormData = Mapping[str, str | list[str]]


class FreshRSSError(RuntimeError):
    """FreshRSS answered with an error."""


class FreshRSSAuthError(FreshRSSError):
    """The credentials were refused (check that API access is enabled and the API password)."""


def label_stream(name: str) -> str:
    """Stream id of a user label (FreshRSS uses labels for categories and article tags)."""
    return f"{LABEL_PREFIX}{name}"


def _first_href(links: Any) -> str:
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict) and link.get("href"):
                return str(link["href"])
    return ""


def _crawl_time(raw: dict[str, Any], fallback: datetime) -> datetime:
    msec = raw.get("crawlTimeMsec")
    if msec:
        return from_timestamp(int(msec) / 1000)
    usec = raw.get("timestampUsec")
    if usec:
        return from_timestamp(int(usec) / 1_000_000)
    return fallback


def parse_item(raw: dict[str, Any]) -> Item:
    """Convert one item of a ``stream/contents`` response into an :class:`~gazzetta.models.Item`."""
    url = _first_href(raw.get("canonical")) or _first_href(raw.get("alternate"))
    published = from_timestamp(int(raw.get("published") or 0))
    content = raw.get("content") or raw.get("summary") or {}
    origin = raw.get("origin") or {}
    categories = [str(c) for c in raw.get("categories") or []]
    labels = tuple(c.split("/label/", 1)[1] for c in categories if c.startswith("user/") and "/label/" in c)
    return Item(
        id=str(raw["id"]),
        feed_id=str(origin.get("streamId") or ""),
        feed_title=html.unescape(str(origin.get("title") or "")),
        url=url,
        canonical_url=canonicalize_url(url),
        title=html.unescape(str(raw.get("title") or "")).strip(),
        author=str(raw.get("author") or ""),
        published_at=published,
        crawled_at=_crawl_time(raw, published),
        content_text=html_to_text(str(content.get("content") or "")),
        is_read=any(c.endswith("/state/com.google/read") for c in categories),
        is_starred=any(c.endswith("/state/com.google/starred") for c in categories),
        labels=labels,
    )


def parse_subscription(raw: dict[str, Any]) -> Feed:
    """Convert one entry of ``subscription/list`` into a :class:`~gazzetta.models.Feed`."""
    categories = tuple(
        str(c.get("label") or str(c.get("id", "")).removeprefix(LABEL_PREFIX))
        for c in raw.get("categories") or []
        if isinstance(c, dict)
    )
    return Feed(
        id=str(raw["id"]),
        title=html.unescape(str(raw.get("title") or "")),
        url=str(raw.get("url") or ""),
        html_url=str(raw.get("htmlUrl") or ""),
        categories=categories,
    )


@dataclass(frozen=True, slots=True)
class FreshRSSCredentials:
    """Everything needed to log in."""

    base_url: str
    username: str
    api_password: str


class FreshRSSClient:
    """Minimal Google Reader API client: read streams, list subscriptions, add and remove labels."""

    def __init__(self, credentials: FreshRSSCredentials, http: httpx.Client, *, page_size: int = 1000) -> None:
        self._credentials = credentials
        self._http = http
        self._api = credentials.base_url.rstrip("/") + "/api/greader.php"
        self._page_size = page_size
        self._auth: str | None = None
        self._token: str | None = None

    # ------------------------------------------------------------------ auth
    def login(self) -> None:
        """Exchange the API password for an ``Auth`` token."""
        response = self._http.post(
            f"{self._api}/accounts/ClientLogin",
            data={"Email": self._credentials.username, "Passwd": self._credentials.api_password},
        )
        if response.status_code in {401, 403}:
            msg = "FreshRSS refused the login: enable API access and check the API password in your profile"
            raise FreshRSSAuthError(msg)
        self._raise_for_status(response)
        for line in response.text.splitlines():
            if line.startswith("Auth="):
                self._auth = line.removeprefix("Auth=").strip()
                break
        if not self._auth:
            msg = "FreshRSS ClientLogin answered without an Auth token"
            raise FreshRSSAuthError(msg)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        data: FormData | Callable[[], FormData] | None = None,
    ) -> httpx.Response:
        """Send an authenticated request, logging in again once if the session expired.

        ``data`` may be a callable so that a retry rebuilds the form, e.g. with a fresh write token.
        """
        if self._auth is None:
            self.login()
        for attempt in range(2):
            body = data if data is None or isinstance(data, Mapping) else data()
            response = self._http.request(
                method,
                f"{self._api}/{path}",
                params=params,
                data=body,
                headers={"Authorization": f"GoogleLogin auth={self._auth}"},
            )
            if response.status_code == 401 and attempt == 0:
                logger.info("FreshRSS session expired, logging in again")
                self._auth = None
                self._token = None
                self.login()
                continue
            self._raise_for_status(response)
            return response
        msg = "FreshRSS keeps refusing the session token"  # pragma: no cover - loop always returns or raises
        raise FreshRSSAuthError(msg)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.is_error:
            msg = f"FreshRSS answered {response.status_code} for {response.request.url.path}"
            raise FreshRSSError(msg)

    # ------------------------------------------------------------------ read
    def subscriptions(self) -> list[Feed]:
        """All subscriptions, with their categories."""
        payload = self._request("GET", "reader/api/0/subscription/list", params={"output": "json"}).json()
        return [parse_subscription(raw) for raw in payload.get("subscriptions", [])]

    def iter_items(
        self,
        stream: str = READING_LIST,
        *,
        newer_than: datetime | None = None,
        exclude_read: bool = False,
        limit: int | None = None,
    ) -> Iterator[Item]:
        """Yield the items of a stream, following continuation tokens page by page.

        Args:
            stream: Stream id, e.g. :data:`READING_LIST`, :data:`STARRED` or :func:`label_stream`.
            newer_than: Only items that reached FreshRSS after this moment (``ot`` parameter).
            exclude_read: Skip items already marked as read (``xt`` parameter).
            limit: Stop after this many items.
        """
        params: dict[str, str | int] = {"output": "json", "n": self._page_size}
        if newer_than is not None:
            params["ot"] = int(newer_than.timestamp())
        if exclude_read:
            params["xt"] = READ
        path = f"reader/api/0/stream/contents/{quote(stream, safe='/-')}"
        yielded = 0
        while True:
            payload = self._request("GET", path, params=params).json()
            items = payload.get("items") or []
            for raw in items:
                try:
                    yield parse_item(raw)
                except (KeyError, TypeError, ValueError):
                    logger.warning("Skipping malformed FreshRSS item %r", raw.get("id"))
                    continue
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
            continuation = payload.get("continuation")
            if not continuation or not items:
                return
            params["c"] = str(continuation)

    # ------------------------------------------------------------------ write
    def write_token(self) -> str:
        """Short-lived token required by write calls."""
        if self._token is None:
            self._token = self._request("GET", "reader/api/0/token").text.strip()
        return self._token

    def edit_tag(self, item_ids: Sequence[str], *, add: str | None = None, remove: str | None = None) -> None:
        """Add and/or remove a tag (label or state) on items, in batches.

        Args:
            item_ids: Google Reader item ids.
            add: Stream id to add, e.g. ``label_stream("Gazzetta")`` or :data:`STARRED`.
            remove: Stream id to remove.
        """
        if not item_ids or not (add or remove):
            return
        for start in range(0, len(item_ids), _EDIT_BATCH):
            batch = list(item_ids[start : start + _EDIT_BATCH])
            response = self._request(
                "POST", "reader/api/0/edit-tag", data=partial(self._edit_form, batch, add, remove)
            )
            if response.text.strip() not in {"OK", ""}:
                msg = f"FreshRSS edit-tag answered {response.text.strip()[:80]!r}"
                raise FreshRSSError(msg)

    def _edit_form(self, batch: list[str], add: str | None, remove: str | None) -> FormData:
        form: dict[str, str | list[str]] = {"i": batch, "T": self.write_token()}
        if add:
            form["a"] = add
        if remove:
            form["r"] = remove
        return form
