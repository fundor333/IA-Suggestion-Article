"""Small helpers to keep every timestamp timezone-aware and consistently serialised."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(UTC)


def ensure_aware(value: datetime) -> datetime:
    """Treat naive datetimes as UTC so comparisons never mix naive and aware values."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def to_iso(value: datetime) -> str:
    """Serialise a datetime as an ISO 8601 UTC string that sorts lexicographically."""
    return ensure_aware(value).astimezone(UTC).isoformat(timespec="seconds")


def from_iso(value: str) -> datetime:
    """Parse a string produced by :func:`to_iso` (or any ISO 8601 timestamp)."""
    return ensure_aware(datetime.fromisoformat(value))


def from_timestamp(seconds: float) -> datetime:
    """Convert a Unix timestamp in seconds to an aware UTC datetime."""
    return datetime.fromtimestamp(seconds, UTC)


def get_zone(name: str) -> tzinfo:
    """Return the timezone used to decide where a "day" starts and ends."""
    return ZoneInfo(name)


def day_bounds(day: date, zone: tzinfo) -> tuple[datetime, datetime]:
    """Return the UTC start (inclusive) and end (exclusive) of a local calendar day."""
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = start + timedelta(days=1)
    return start.astimezone(UTC), end.astimezone(UTC)


def local_today(zone: tzinfo, now: datetime | None = None) -> date:
    """Return today's date in the configured timezone."""
    return ensure_aware(now or utcnow()).astimezone(zone).date()


def parse_loose_datetime(value: str | None) -> datetime | None:
    """Parse the date formats found in the blog sources (ISO 8601 or "13 December 2026").

    Returns ``None`` when the value cannot be parsed, so callers can fall back to a default.
    """
    if not value:
        return None
    text = value.strip()
    try:
        return ensure_aware(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        pass
    for fmt in ("%d %B %Y", "%B %d, %Y", "%d %b %Y", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            return ensure_aware(datetime.strptime(text, fmt))  # noqa: DTZ007 - made aware right away
        except ValueError:
            continue
    return None
