"""SQLite persistence.

One file holds everything gazzetta knows: feeds and items copied from FreshRSS (kept
even after FreshRSS purges them, so the history keeps growing), labelled examples,
the embedding cache, the daily picks and the delivery log.

The schema evolves through ``MIGRATIONS``: each entry is applied once and the
database remembers how far it got in ``PRAGMA user_version``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from gazzetta.models import Example, ExampleSource, Explanation, Feed, Item, Pick, Polarity
from gazzetta.timeutils import from_iso, to_iso, utcnow

MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE feeds (
        id          TEXT PRIMARY KEY,
        title       TEXT NOT NULL DEFAULT '',
        url         TEXT NOT NULL DEFAULT '',
        html_url    TEXT NOT NULL DEFAULT '',
        categories  TEXT NOT NULL DEFAULT '[]',
        updated_at  TEXT NOT NULL
    );

    CREATE TABLE items (
        id             TEXT PRIMARY KEY,
        feed_id        TEXT NOT NULL,
        feed_title     TEXT NOT NULL DEFAULT '',
        url            TEXT NOT NULL,
        canonical_url  TEXT NOT NULL,
        title          TEXT NOT NULL DEFAULT '',
        author         TEXT NOT NULL DEFAULT '',
        published_at   TEXT NOT NULL,
        crawled_at     TEXT NOT NULL,
        content_text   TEXT NOT NULL DEFAULT '',
        is_read        INTEGER NOT NULL DEFAULT 0,
        is_starred     INTEGER NOT NULL DEFAULT 0,
        labels         TEXT NOT NULL DEFAULT '[]',
        enriched       INTEGER NOT NULL DEFAULT 0,
        extractable    INTEGER,
        updated_at     TEXT NOT NULL
    );
    CREATE INDEX idx_items_crawled ON items (crawled_at);
    CREATE INDEX idx_items_canonical ON items (canonical_url);
    CREATE INDEX idx_items_feed ON items (feed_id);

    CREATE TABLE examples (
        source         TEXT NOT NULL,
        canonical_url  TEXT NOT NULL,
        polarity       INTEGER NOT NULL,
        url            TEXT NOT NULL,
        title          TEXT NOT NULL DEFAULT '',
        text           TEXT NOT NULL DEFAULT '',
        created_at     TEXT NOT NULL,
        PRIMARY KEY (source, canonical_url)
    );
    CREATE INDEX idx_examples_canonical ON examples (canonical_url);

    CREATE TABLE embeddings (
        key     TEXT PRIMARY KEY,
        model   TEXT NOT NULL,
        dim     INTEGER NOT NULL,
        vector  BLOB NOT NULL
    );

    CREATE TABLE picks (
        day          TEXT NOT NULL,
        rank         INTEGER NOT NULL,
        item_id      TEXT NOT NULL,
        score        REAL NOT NULL,
        explanation  TEXT NOT NULL DEFAULT '{}',
        created_at   TEXT NOT NULL,
        PRIMARY KEY (day, rank)
    );
    CREATE INDEX idx_picks_item ON picks (item_id);

    CREATE TABLE deliveries (
        day           TEXT NOT NULL,
        channel       TEXT NOT NULL,
        status        TEXT NOT NULL,
        detail        TEXT NOT NULL DEFAULT '',
        delivered_at  TEXT NOT NULL,
        PRIMARY KEY (day, channel)
    );

    CREATE TABLE state (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );
    """,
)

_TABLES = ("picks", "deliveries", "items", "feeds", "examples", "embeddings", "state")

# SQLite accepts at least 999 bound parameters per statement on every build.
_MAX_PARAMS = 900


def _chunks[T](values: Sequence[T], size: int = _MAX_PARAMS) -> Iterator[Sequence[T]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def explanation_to_json(explanation: Explanation) -> str:
    """Serialise an explanation for the ``picks`` table."""
    return json.dumps(
        {
            "similar_title": explanation.similar_title,
            "similar_url": explanation.similar_url,
            "similar_date": explanation.similar_date.isoformat() if explanation.similar_date else None,
            "similar_source": explanation.similar_source.value if explanation.similar_source else None,
            "similarity": explanation.similarity,
            "feed_saved_count": explanation.feed_saved_count,
            "exploration": explanation.exploration,
            "boosts": list(explanation.boosts),
        },
        sort_keys=True,
    )


def explanation_from_json(raw: str) -> Explanation:
    """Inverse of :func:`explanation_to_json`, tolerant to missing keys."""
    data: dict[str, Any] = json.loads(raw or "{}")
    similar_date = data.get("similar_date")
    similar_source = data.get("similar_source")
    return Explanation(
        similar_title=data.get("similar_title"),
        similar_url=data.get("similar_url"),
        similar_date=date.fromisoformat(similar_date) if similar_date else None,
        similar_source=ExampleSource(similar_source) if similar_source else None,
        similarity=data.get("similarity"),
        feed_saved_count=int(data.get("feed_saved_count") or 0),
        exploration=bool(data.get("exploration")),
        boosts=tuple(data.get("boosts") or ()),
    )


def _row_to_item(row: sqlite3.Row) -> Item:
    extractable = row["extractable"]
    return Item(
        id=row["id"],
        feed_id=row["feed_id"],
        feed_title=row["feed_title"],
        url=row["url"],
        canonical_url=row["canonical_url"],
        title=row["title"],
        author=row["author"],
        published_at=from_iso(row["published_at"]),
        crawled_at=from_iso(row["crawled_at"]),
        content_text=row["content_text"],
        is_read=bool(row["is_read"]),
        is_starred=bool(row["is_starred"]),
        labels=tuple(json.loads(row["labels"])),
        enriched=bool(row["enriched"]),
        extractable=None if extractable is None else bool(extractable),
    )


def _row_to_example(row: sqlite3.Row) -> Example:
    return Example(
        source=ExampleSource(row["source"]),
        polarity=Polarity(row["polarity"]),
        url=row["url"],
        canonical_url=row["canonical_url"],
        title=row["title"],
        text=row["text"],
        created_at=from_iso(row["created_at"]),
    )


class Storage:
    """Typed access to the gazzetta database."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        in_memory = self.path == ":memory:"
        if not in_memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if not in_memory:
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        """Close the connection."""
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def schema_version(self) -> int:
        """Number of migrations applied."""
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        current = self.schema_version
        for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
            self._conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {int(version)};\nCOMMIT;")

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        """Run several writes atomically."""
        with self._conn:
            yield self._conn

    # ------------------------------------------------------------------ feeds
    def upsert_feeds(self, feeds: Iterable[Feed], now: datetime | None = None) -> int:
        """Insert or update subscriptions. Returns the number of rows written."""
        stamp = to_iso(now or utcnow())
        rows = [(f.id, f.title, f.url, f.html_url, json.dumps(list(f.categories)), stamp) for f in feeds]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO feeds (id, title, url, html_url, categories, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    title = excluded.title, url = excluded.url, html_url = excluded.html_url,
                    categories = excluded.categories, updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def feeds(self) -> dict[str, Feed]:
        """All known subscriptions keyed by stream id."""
        rows = self._conn.execute("SELECT * FROM feeds").fetchall()
        return {
            row["id"]: Feed(
                id=row["id"],
                title=row["title"],
                url=row["url"],
                html_url=row["html_url"],
                categories=tuple(json.loads(row["categories"])),
            )
            for row in rows
        }

    # ------------------------------------------------------------------ items
    def upsert_items(self, items: Iterable[Item], now: datetime | None = None) -> int:
        """Insert or update items, keeping the full text of items that were already enriched."""
        stamp = to_iso(now or utcnow())
        rows = [
            (
                item.id,
                item.feed_id,
                item.feed_title,
                item.url,
                item.canonical_url,
                item.title,
                item.author,
                to_iso(item.published_at),
                to_iso(item.crawled_at),
                item.content_text,
                int(item.is_read),
                int(item.is_starred),
                json.dumps(list(item.labels)),
                stamp,
            )
            for item in items
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO items (
                    id, feed_id, feed_title, url, canonical_url, title, author, published_at,
                    crawled_at, content_text, is_read, is_starred, labels, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    feed_id = excluded.feed_id,
                    feed_title = excluded.feed_title,
                    url = excluded.url,
                    canonical_url = excluded.canonical_url,
                    title = excluded.title,
                    author = excluded.author,
                    published_at = excluded.published_at,
                    content_text = CASE WHEN items.enriched = 1 THEN items.content_text
                                        ELSE excluded.content_text END,
                    is_read = excluded.is_read,
                    is_starred = excluded.is_starred,
                    labels = excluded.labels,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def get_items(self, ids: Iterable[str]) -> dict[str, Item]:
        """Fetch items by id (unknown ids are simply missing from the result)."""
        wanted = list(dict.fromkeys(ids))
        found: dict[str, Item] = {}
        for chunk in _chunks(wanted):
            placeholders = ",".join("?" * len(chunk))
            query = f"SELECT * FROM items WHERE id IN ({placeholders})"  # noqa: S608 - placeholders only
            for row in self._conn.execute(query, chunk):
                found[row["id"]] = _row_to_item(row)
        return found

    def items_crawled_between(self, start: datetime, end: datetime) -> list[Item]:
        """Items that reached FreshRSS in ``[start, end)``, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM items WHERE crawled_at >= ? AND crawled_at < ? ORDER BY crawled_at",
            (to_iso(start), to_iso(end)),
        ).fetchall()
        return [_row_to_item(row) for row in rows]

    def items_by_canonical(self, canonical_urls: Iterable[str]) -> dict[str, Item]:
        """Map canonical URLs to a matching item (the most recently crawled one)."""
        wanted = [url for url in dict.fromkeys(canonical_urls) if url]
        found: dict[str, Item] = {}
        for chunk in _chunks(wanted):
            placeholders = ",".join("?" * len(chunk))
            query = (
                f"SELECT * FROM items WHERE canonical_url IN ({placeholders})"  # noqa: S608 - placeholders only
                " ORDER BY crawled_at"
            )
            for row in self._conn.execute(query, chunk):
                found[row["canonical_url"]] = _row_to_item(row)
        return found

    def item_keys_before(self, before: datetime) -> list[tuple[str, str, str]]:
        """Return ``(id, canonical_url, feed_id)`` for every item crawled before ``before``."""
        rows = self._conn.execute(
            "SELECT id, canonical_url, feed_id FROM items WHERE crawled_at < ? ORDER BY crawled_at",
            (to_iso(before),),
        ).fetchall()
        return [(row["id"], row["canonical_url"], row["feed_id"]) for row in rows]

    def count_items_by_feed(self, before: datetime | None = None) -> dict[str, int]:
        """Number of items per feed, optionally only those crawled before a moment."""
        if before is None:
            rows = self._conn.execute("SELECT feed_id, COUNT(*) AS n FROM items GROUP BY feed_id")
        else:
            rows = self._conn.execute(
                "SELECT feed_id, COUNT(*) AS n FROM items WHERE crawled_at < ? GROUP BY feed_id",
                (to_iso(before),),
            )
        return {row["feed_id"]: int(row["n"]) for row in rows}

    def set_item_text(self, item_id: str, text: str, *, extractable: bool) -> None:
        """Store the full article text fetched from the web page."""
        with self._conn:
            self._conn.execute(
                "UPDATE items SET content_text = ?, enriched = 1, extractable = ? WHERE id = ?",
                (text, int(extractable), item_id),
            )

    def set_extractable(self, item_id: str, *, extractable: bool) -> None:
        """Remember whether the article page could be extracted."""
        with self._conn:
            self._conn.execute("UPDATE items SET extractable = ? WHERE id = ?", (int(extractable), item_id))

    def item_stats(self) -> tuple[int, datetime | None, datetime | None]:
        """Return the item count and the oldest and newest crawl times."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n, MIN(crawled_at) AS lo, MAX(crawled_at) AS hi FROM items"
        ).fetchone()
        return (
            int(row["n"]),
            from_iso(row["lo"]) if row["lo"] else None,
            from_iso(row["hi"]) if row["hi"] else None,
        )

    # ------------------------------------------------------------------ examples
    def upsert_examples(self, examples: Iterable[Example]) -> int:
        """Insert or update labelled examples (one per source and canonical URL)."""
        rows = [
            (e.source.value, e.canonical_url, int(e.polarity), e.url, e.title, e.text, to_iso(e.created_at))
            for e in examples
            if e.canonical_url
        ]
        with self._conn:
            self._executemany_examples(rows)
        return len(rows)

    def replace_examples(self, source: ExampleSource, examples: Iterable[Example]) -> int:
        """Replace every example of ``source`` at once (used for stars and labels, which can be removed)."""
        rows = [
            (e.source.value, e.canonical_url, int(e.polarity), e.url, e.title, e.text, to_iso(e.created_at))
            for e in examples
            if e.canonical_url
        ]
        with self._conn:
            self._conn.execute("DELETE FROM examples WHERE source = ?", (source.value,))
            self._executemany_examples(rows)
        return len(rows)

    def _executemany_examples(self, rows: list[tuple[Any, ...]]) -> None:
        self._conn.executemany(
            """
            INSERT INTO examples (source, canonical_url, polarity, url, title, text, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (source, canonical_url) DO UPDATE SET
                polarity = excluded.polarity, url = excluded.url, title = excluded.title,
                text = excluded.text, created_at = excluded.created_at
            """,
            rows,
        )

    def examples(
        self,
        *,
        before: datetime | None = None,
        sources: Iterable[ExampleSource] | None = None,
    ) -> list[Example]:
        """Labelled examples, optionally limited to some sources and to signals given before a moment."""
        clauses: list[str] = []
        params: list[Any] = []
        if before is not None:
            clauses.append("created_at < ?")
            params.append(to_iso(before))
        if sources is not None:
            wanted = [s.value for s in sources]
            if not wanted:
                return []
            clauses.append(f"source IN ({','.join('?' * len(wanted))})")
            params.extend(wanted)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM examples {where} ORDER BY created_at"  # noqa: S608 - fixed clauses, bound values
        return [_row_to_example(row) for row in self._conn.execute(query, params)]

    def delete_example(self, source: ExampleSource, canonical_url: str) -> bool:
        """Remove one example. Returns True when something was deleted."""
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM examples WHERE source = ? AND canonical_url = ?", (source.value, canonical_url)
            )
        return cursor.rowcount > 0

    def count_examples_by_source(self) -> dict[str, int]:
        """Number of examples per source."""
        rows = self._conn.execute("SELECT source, COUNT(*) AS n FROM examples GROUP BY source")
        return {row["source"]: int(row["n"]) for row in rows}

    # ------------------------------------------------------------------ embeddings
    def get_vectors(self, keys: Sequence[str]) -> dict[str, NDArray[np.float32]]:
        """Cached vectors for the given keys."""
        unique = list(dict.fromkeys(keys))
        found: dict[str, NDArray[np.float32]] = {}
        for chunk in _chunks(unique):
            placeholders = ",".join("?" * len(chunk))
            query = f"SELECT key, dim, vector FROM embeddings WHERE key IN ({placeholders})"  # noqa: S608
            for row in self._conn.execute(query, chunk):
                found[row["key"]] = np.frombuffer(row["vector"], dtype=np.float32).reshape(row["dim"]).copy()
        return found

    def put_vectors(self, model: str, vectors: Mapping[str, NDArray[np.float32]]) -> None:
        """Store vectors in the cache."""
        rows = [
            (key, model, int(vec.shape[0]), np.ascontiguousarray(vec, dtype=np.float32).tobytes())
            for key, vec in vectors.items()
        ]
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO embeddings (key, model, dim, vector) VALUES (?, ?, ?, ?)", rows
            )

    def count_vectors(self) -> dict[str, int]:
        """Number of cached vectors per model."""
        rows = self._conn.execute("SELECT model, COUNT(*) AS n FROM embeddings GROUP BY model")
        return {row["model"]: int(row["n"]) for row in rows}

    # ------------------------------------------------------------------ picks
    def save_picks(self, day: date, picks: Sequence[Pick], now: datetime | None = None) -> None:
        """Replace the picks of ``day``."""
        stamp = to_iso(now or utcnow())
        rows = [
            (day.isoformat(), pick.rank, pick.item.id, float(pick.score), explanation_to_json(pick.explanation), stamp)
            for pick in picks
        ]
        with self._conn:
            self._conn.execute("DELETE FROM picks WHERE day = ?", (day.isoformat(),))
            self._conn.executemany(
                "INSERT INTO picks (day, rank, item_id, score, explanation, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

    def picks_for_day(self, day: date) -> list[Pick]:
        """Picks of one day, by rank. Picks whose item disappeared are skipped."""
        return self.picks_between(day, day)

    def picks_between(self, first: date, last: date) -> list[Pick]:
        """Picks from ``first`` to ``last`` included, newest day first then by rank."""
        rows = self._conn.execute(
            "SELECT * FROM picks WHERE day >= ? AND day <= ? ORDER BY day DESC, rank",
            (first.isoformat(), last.isoformat()),
        ).fetchall()
        items = self.get_items(row["item_id"] for row in rows)
        picks: list[Pick] = []
        for row in rows:
            item = items.get(row["item_id"])
            if item is None:
                continue
            picks.append(
                Pick(
                    day=date.fromisoformat(row["day"]),
                    rank=int(row["rank"]),
                    item=item,
                    score=float(row["score"]),
                    explanation=explanation_from_json(row["explanation"]),
                )
            )
        return picks

    def picked_item_ids(self) -> set[str]:
        """Every item ever picked."""
        return {row["item_id"] for row in self._conn.execute("SELECT DISTINCT item_id FROM picks")}

    def pick_days(self, *, until: date | None = None, limit: int | None = None) -> list[date]:
        """Days that have picks, newest first."""
        query = "SELECT DISTINCT day FROM picks"
        params: list[Any] = []
        if until is not None:
            query += " WHERE day <= ?"
            params.append(until.isoformat())
        query += " ORDER BY day DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        return [date.fromisoformat(row["day"]) for row in self._conn.execute(query, params)]

    # ------------------------------------------------------------------ deliveries
    def delivery_status(self, day: date, channel: str) -> str | None:
        """Last delivery status of a channel for a day (``ok``/``error``), or ``None``."""
        row = self._conn.execute(
            "SELECT status FROM deliveries WHERE day = ? AND channel = ?", (day.isoformat(), channel)
        ).fetchone()
        return row["status"] if row else None

    def record_delivery(
        self, day: date, channel: str, status: str, detail: str = "", now: datetime | None = None
    ) -> None:
        """Log the outcome of a delivery."""
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO deliveries (day, channel, status, detail, delivered_at) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (day, channel) DO UPDATE SET
                    status = excluded.status, detail = excluded.detail, delivered_at = excluded.delivered_at
                """,
                (day.isoformat(), channel, status, detail, to_iso(now or utcnow())),
            )

    # ------------------------------------------------------------------ reset
    def delete_picks(self, until: date | None = None) -> int:
        """Forget the picks of every day up to ``until`` included (every day when ``None``)."""
        return self._delete_by_day("picks", until)

    def delete_deliveries(self, until: date | None = None) -> int:
        """Forget the delivery log of every day up to ``until`` included (every day when ``None``)."""
        return self._delete_by_day("deliveries", until)

    def _delete_by_day(self, table: str, until: date | None) -> int:
        where, params = ("WHERE day <= ?", (until.isoformat(),)) if until is not None else ("", ())
        with self._conn:
            cursor = self._conn.execute(f"DELETE FROM {table} {where}", params)  # noqa: S608 - fixed names
        return cursor.rowcount

    def delete_items(self, crawled_before: datetime) -> int:
        """Forget the items crawled before ``crawled_before``, except those still referenced by a pick."""
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM items WHERE crawled_at < ? AND id NOT IN (SELECT item_id FROM picks)",
                (to_iso(crawled_before),),
            )
        return cursor.rowcount

    def delete_examples(self, sources: Iterable[ExampleSource], before: datetime) -> int:
        """Forget the examples of ``sources`` given before ``before``."""
        wanted = [source.value for source in sources]
        if not wanted:
            return 0
        placeholders = ",".join("?" * len(wanted))
        with self._conn:
            cursor = self._conn.execute(
                f"DELETE FROM examples WHERE created_at < ? AND source IN ({placeholders})",  # noqa: S608
                (to_iso(before), *wanted),
            )
        return cursor.rowcount

    def clear(self) -> dict[str, int]:
        """Empty every table, as on a new install. Returns the rows removed per table."""
        removed: dict[str, int] = {}
        with self._conn:
            for table in _TABLES:
                removed[table] = self._conn.execute(f"DELETE FROM {table}").rowcount  # noqa: S608 - fixed names
        self._conn.execute("VACUUM")
        return removed

    # ------------------------------------------------------------------ state
    def get_state(self, key: str) -> str | None:
        """Read a value from the key-value state table."""
        row = self._conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        """Write a value to the key-value state table."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
