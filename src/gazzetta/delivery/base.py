"""Common delivery machinery.

A channel implements :class:`Deliverer`. :func:`deliver_all` runs the enabled channels
independently (a failure in one never blocks the others) and records each outcome, so
running gazzetta twice on the same day does not deliver twice.
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from gazzetta.models import Pick
from gazzetta.storage import Storage

logger = logging.getLogger(__name__)


class DeliveryError(RuntimeError):
    """A channel could not deliver."""


@dataclass(frozen=True, slots=True)
class Digest:
    """The picks of one day, ready to render."""

    day: date
    picks: Sequence[Pick]
    locale: str
    generated_at: datetime
    title: str = "Gazzetta"


class Deliverer(Protocol):
    """A delivery channel."""

    name: str

    def deliver(self, digest: Digest) -> str:
        """Deliver the digest and return a short human-readable summary. Raise on failure."""
        ...


@dataclass(frozen=True, slots=True)
class ChannelResult:
    """Outcome of one channel."""

    channel: str
    status: str
    """``ok``, ``error`` or ``skipped`` (already delivered)."""
    detail: str = ""


@dataclass(slots=True)
class DeliveryReport:
    """Outcome of a delivery run."""

    day: date
    results: list[ChannelResult] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        """True when at least one channel failed."""
        return any(result.status == "error" for result in self.results)


def deliver_all(
    digest: Digest,
    deliverers: Sequence[Deliverer],
    storage: Storage,
    *,
    only: Collection[str] | None = None,
    force: bool = False,
) -> DeliveryReport:
    """Run every channel, skipping the ones already delivered for that day unless ``force``."""
    report = DeliveryReport(day=digest.day)
    for deliverer in deliverers:
        if only and deliverer.name not in only:
            continue
        if not force and storage.delivery_status(digest.day, deliverer.name) == "ok":
            report.results.append(ChannelResult(deliverer.name, "skipped", "already delivered"))
            continue
        try:
            detail = deliverer.deliver(digest)
        except Exception as exc:  # one broken channel must not stop the others
            logger.exception("Delivery through %s failed", deliverer.name)
            storage.record_delivery(digest.day, deliverer.name, "error", str(exc))
            report.results.append(ChannelResult(deliverer.name, "error", str(exc)))
            continue
        storage.record_delivery(digest.day, deliverer.name, "ok", detail)
        report.results.append(ChannelResult(deliverer.name, "ok", detail))
    return report


def write_atomic(path: Path, content: str) -> None:
    """Write a text file so readers (e.g. the web server) never see it half written.

    A symlink is followed and its target rewritten, so a file kept elsewhere (e.g. feeds.toml in a dotfiles
    repository) stays linked instead of being replaced by a copy.
    """
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        Path(tmp_name).chmod(0o644)
        Path(tmp_name).replace(path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
