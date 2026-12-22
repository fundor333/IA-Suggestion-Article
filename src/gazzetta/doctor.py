"""Health checks for ``gazzetta doctor``: is every source reachable and every channel ready?"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import httpx
import numpy as np

from gazzetta.config import ConfigurationError
from gazzetta.delivery.base import DeliveryError
from gazzetta.delivery.telegram import TelegramDeliverer
from gazzetta.embeddings import build_embedder
from gazzetta.pipeline import FRESHRSS_INCOMPLETE, Gazzetta
from gazzetta.sources.freshrss import FreshRSSError
from gazzetta.sources.ghost_blog import parse_rss

CHECK_ERRORS = (httpx.HTTPError, FreshRSSError, ConfigurationError, DeliveryError, OSError, ValueError)


class Status(StrEnum):
    """Outcome of a check."""

    OK = "ok"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One line of the doctor report."""

    name: str
    status: Status
    detail: str


def writable_dir(path: Path) -> str:
    """Create ``path`` if needed and prove that files can be written in it."""
    path.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path, prefix=".gazzetta-doctor-")
    os.close(fd)
    Path(name).unlink()
    return str(path)


class Doctor:
    """Run every check against a configured :class:`~gazzetta.pipeline.Gazzetta`."""

    def __init__(self, app: Gazzetta, *, check_model: bool = True, secrets_file: Path | None = None) -> None:
        self.app = app
        self.settings = app.settings
        self.check_model = check_model
        self.secrets_file = secrets_file

    def run(self) -> list[CheckResult]:
        """Run the checks in a fixed order; a failing check never stops the others."""
        checks: list[tuple[str, Callable[[], str | None]]] = [
            ("data folder", lambda: writable_dir(self.settings.data_dir)),
            ("output folder", lambda: writable_dir(self.settings.resolved_output_dir)),
            ("database", self._database),
            ("secrets file", self._secrets),
            ("freshrss", self._freshrss),
            ("appletune", self._appletune),
            ("fundor333.com", self._hugo_blog),
            ("ghost blog", self._ghost_blog),
            ("feed collection", self._feed_collection),
            ("embedding model", self._model),
            ("telegram", self._telegram),
            ("web", self._web),
        ]
        results: list[CheckResult] = []
        for name, check in checks:
            try:
                detail = check()
            except CHECK_ERRORS as exc:
                results.append(CheckResult(name, Status.FAIL, f"{type(exc).__name__}: {exc}"))
                continue
            if detail is None:
                results.append(CheckResult(name, Status.SKIP, "disabled"))
            else:
                results.append(CheckResult(name, Status.OK, detail))
        return results

    def _database(self) -> str:
        storage = self.app.storage
        total, _, newest = storage.item_stats()
        last = newest.isoformat(timespec="minutes") if newest else "never"
        return f"schema v{storage.schema_version}, {total} items, last item {last}"

    def _secrets(self) -> str | None:
        path = self.secrets_file
        if path is None:
            return None
        if not path.is_file():
            return f"{path} not found: secrets come from the environment only"
        if path.stat().st_mode & 0o077:
            msg = f"other users can read {path}: run chmod 600 on it"
            raise PermissionError(msg)
        return f"{path}, readable only by you"

    def _freshrss(self) -> str | None:
        if not self.settings.freshrss.in_use:
            if self.settings.delivery.freshrss_label.enabled:
                msg = "delivery.freshrss_label is enabled, but FreshRSS is not configured"
                raise ConfigurationError(msg)
            problem = self.app.source_problem()
            if problem:
                raise ConfigurationError(problem)
            return None  # the feed collection is the only source
        if not self.settings.freshrss.configured:
            raise ConfigurationError(FRESHRSS_INCOMPLETE)
        feeds = self.app.freshrss().subscriptions()
        return f"logged in, {len(feeds)} subscriptions"

    def _appletune(self) -> str | None:
        config = self.settings.sources.appletune
        if not config.enabled:
            return None
        response = self.app.http.get(f"{config.base_url.rstrip('/')}/api/blogrollrow/", params={"format": "json"})
        response.raise_for_status()
        data = response.json()
        rows = data.get("results", data) if isinstance(data, dict) else data
        return f"reachable, {len(rows)} blogroll entries"

    def _hugo_blog(self) -> str | None:
        config = self.settings.sources.hugo_blog
        if not config.enabled:
            return None
        response = self.app.http.get(config.search_json_url)
        response.raise_for_status()
        return f"{len(response.json())} pages in search.json"

    def _ghost_blog(self) -> str | None:
        config = self.settings.sources.ghost_blog
        if not config.enabled:
            return None
        response = self.app.http.get(f"{config.base_url.rstrip('/')}/rss/")
        response.raise_for_status()
        return f"{len(parse_rss(response.content))} posts in the RSS feed"

    def _feed_collection(self) -> str | None:
        collection = self.app.feed_collection()
        if collection is None:
            return None
        if not collection.path.is_file():
            return f"{collection.path} not found: add feeds with `gazzetta feeds add URL`"
        return f"{len(collection.feeds)} feeds in {collection.path}"

    def _model(self) -> str | None:
        if not self.check_model:
            return None
        config = self.settings.embedding
        embedder = build_embedder(
            config.model, cache_dir=self.settings.models_dir, batch_size=config.batch_size, threads=config.threads
        )
        vector = embedder.embed(["gazzetta health check"])
        if vector.shape[0] != 1 or not np.isfinite(vector).all():
            msg = "the model returned an invalid vector"
            raise ValueError(msg)
        return f"{embedder.model_name} ({vector.shape[1]} dimensions)"

    def _telegram(self) -> str | None:
        config = self.settings.delivery.telegram
        if not config.enabled:
            return None
        if not config.chat_id:
            msg = "delivery.telegram.chat_id is empty"
            raise ConfigurationError(msg)
        return TelegramDeliverer(self.app.http, config).check()

    def _web(self) -> str | None:
        config = self.settings.delivery.web
        if not config.enabled:
            return None
        if not config.base_url:
            return f"files in {self.settings.resolved_output_dir}; set delivery.web.base_url for absolute feed links"
        return f"{config.base_url} -> {self.settings.resolved_output_dir}"
