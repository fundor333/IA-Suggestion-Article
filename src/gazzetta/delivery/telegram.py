"""Send the picks through a Telegram bot (Bot API ``sendMessage``, HTML parse mode)."""

from __future__ import annotations

from typing import Any

import httpx

from gazzetta.config import TelegramDeliverySettings
from gazzetta.delivery.base import DeliveryError, Digest
from gazzetta.delivery.render import render

# Telegram rejects messages longer than 4096 characters.
MAX_MESSAGE_CHARS = 4096


def pack_messages(header: str, blocks: list[str], limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Group the header and the per-pick blocks into as few messages as possible under ``limit``.

    A single block longer than the limit is cut, which only happens with absurd titles.
    """
    messages: list[str] = []
    current = header.strip()
    for raw in blocks:
        block = raw.strip()
        if len(block) > limit:
            block = block[: limit - 1] + "…"
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            messages.append(current)
        current = block
    if current:
        messages.append(current)
    return messages


class TelegramDeliverer:
    """Post the digest to a chat."""

    name = "telegram"

    def __init__(self, http: httpx.Client, settings: TelegramDeliverySettings) -> None:
        self._http = http
        self._settings = settings

    def _call(self, method: str, payload: dict[str, object] | None = None) -> dict[str, object]:
        token = self._settings.bot_token.get_secret_value()
        if not token:
            msg = "Telegram bot token is not configured (GAZZETTA_DELIVERY__TELEGRAM__BOT_TOKEN)"
            raise DeliveryError(msg)
        url = f"{self._settings.api_url.rstrip('/')}/bot{token}/{method}"
        try:
            response = self._http.post(url, json=payload or {})
        except httpx.HTTPError as exc:
            # The URL contains the token: never let it reach logs or the delivery table.
            msg = f"Telegram {method} request failed ({type(exc).__name__})"
            raise DeliveryError(msg) from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.is_error or not data.get("ok"):
            msg = f"Telegram {method} answered {response.status_code}: {data.get('description', 'no description')}"
            raise DeliveryError(msg)
        return data

    def check(self) -> str:
        """Verify the token and return the bot username (used by ``gazzetta doctor``)."""
        result = self._call("getMe").get("result")
        return f"@{result.get('username', '?')}" if isinstance(result, dict) else "?"

    def build_messages(self, digest: Digest) -> list[str]:
        """Render the digest as one or more HTML messages."""
        common: dict[str, Any] = {"site_title": digest.title, "day": digest.day, "count": len(digest.picks)}
        header = render("telegram.html.j2", locale=digest.locale, show_header=True, picks=[], **common)
        blocks = [
            render("telegram.html.j2", locale=digest.locale, show_header=False, picks=[pick], **common)
            for pick in digest.picks
        ]
        return pack_messages(header, blocks)

    def deliver(self, digest: Digest) -> str:
        """Send the messages."""
        if not self._settings.chat_id:
            msg = "Telegram chat id is not configured (delivery.telegram.chat_id)"
            raise DeliveryError(msg)
        messages = self.build_messages(digest)
        for text in messages:
            self._call(
                "sendMessage",
                {
                    "chat_id": self._settings.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
            )
        return f"{len(messages)} message(s) sent"
