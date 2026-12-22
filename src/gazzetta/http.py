"""Shared HTTP client configuration."""

from __future__ import annotations

import httpx

from gazzetta import __version__


def make_http_client(*, user_agent: str, timeout: float, verify: bool = True) -> httpx.Client:
    """Create an ``httpx.Client`` with gazzetta's defaults (timeouts, redirects, User-Agent)."""
    agent = user_agent if "/" in user_agent else f"gazzetta/{__version__} {user_agent}".strip()
    return httpx.Client(
        headers={"User-Agent": agent},
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        verify=verify,
    )
