"""From scored candidates to the daily picks.

1. :func:`filter_items` drops what should never be proposed (already picked or saved,
   read, muted, from excluded feeds or excluded links).
2. :func:`deduplicate` keeps one copy of the same story (same URL or near-identical text).
3. :func:`mmr_select` balances relevance and variety (Maximal Marginal Relevance) and
   caps the picks per feed.
4. :func:`pick_exploration` fills the exploration slots with good-but-not-top items from
   feeds not picked yet, so the owner's feedback can teach the model something new.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np

from gazzetta.config import RankingSettings
from gazzetta.models import Feed, Item
from gazzetta.ranking.scoring import Candidate, compile_keywords, keyword_hits
from gazzetta.text import canonicalize_url, domain_of


def own_feed_url(site_url: str) -> str:
    """URL of the Atom feed gazzetta publishes when the web channel is served at ``site_url``."""
    return f"{site_url.rstrip('/')}/feed.xml" if site_url else ""


def resolve_excluded_feeds(feeds: Mapping[str, Feed], excluded: Iterable[str], own_site_url: str = "") -> set[str]:
    """Feed ids matching the configured ids, URLs or titles, plus gazzetta's own Atom feed.

    Excluding its own feed avoids a loop when the owner subscribes to it in FreshRSS.
    """
    wanted = {entry.strip() for entry in excluded if entry.strip()}
    wanted_urls = {canonicalize_url(entry) for entry in wanted if "://" in entry}
    if own_site_url:
        wanted_urls.add(canonicalize_url(own_feed_url(own_site_url)))
    return {
        feed.id
        for feed in feeds.values()
        if feed.id in wanted or feed.title in wanted or (feed.url and canonicalize_url(feed.url) in wanted_urls)
    }


@dataclass(frozen=True, slots=True)
class LinkRules:
    """Article links never to propose: whole domains and URL prefixes."""

    domains: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()

    @classmethod
    def parse(cls, entries: Iterable[str]) -> LinkRules:
        """Read ``exclude_links``: an entry with a path is a URL prefix, otherwise a domain.

        ``youtube.com`` excludes the domain and its subdomains; ``example.com/sponsored`` or
        ``https://example.com/sponsored`` excludes that path and everything below it.
        """
        domains: set[str] = set()
        prefixes: list[str] = []
        for raw in entries:
            entry = raw.strip()
            if not entry:
                continue
            url = entry if "://" in entry else f"https://{entry}"
            if "/" in url.split("://", 1)[1].rstrip("/"):
                prefixes.append(canonicalize_url(url))
            elif domain := domain_of(url):
                domains.add(domain)
        return cls(frozenset(domains), tuple(prefixes))

    def __bool__(self) -> bool:
        return bool(self.domains or self.prefixes)

    def matches(self, url: str) -> bool:
        """True when ``url`` is on an excluded domain or under an excluded prefix."""
        domain = domain_of(url)
        if any(domain == d or domain.endswith(f".{d}") for d in self.domains):
            return True
        canonical = canonicalize_url(url)
        return any(
            canonical == prefix or canonical.startswith((f"{prefix}/", f"{prefix}?")) for prefix in self.prefixes
        )


@dataclass(frozen=True, slots=True)
class FilterRules:
    """What makes an item ineligible."""

    picked_ids: Collection[str]
    known_urls: Collection[str]
    """Canonical URLs already saved, starred, liked or disliked."""
    excluded_feed_ids: Collection[str]
    excluded_categories: Collection[str]
    feeds: Mapping[str, Feed]
    mute_keywords: Sequence[str]
    include_read: bool
    excluded_links: LinkRules = LinkRules()


def filter_items(items: Iterable[Item], rules: FilterRules) -> list[Item]:
    """Keep only the items that may be proposed."""
    mute = compile_keywords(rules.mute_keywords)
    excluded_categories = {c.casefold() for c in rules.excluded_categories}
    kept: list[Item] = []
    for item in items:
        if not item.url or not (item.title or item.content_text):
            continue
        if item.id in rules.picked_ids or item.canonical_url in rules.known_urls:
            continue
        if item.is_read and not rules.include_read:
            continue
        if item.feed_id in rules.excluded_feed_ids:
            continue
        if rules.excluded_links and rules.excluded_links.matches(item.url):
            continue
        feed = rules.feeds.get(item.feed_id)
        if feed is not None and excluded_categories & {c.casefold() for c in feed.categories}:
            continue
        if mute and keyword_hits(f"{item.title} {item.content_text}", mute):
            continue
        kept.append(item)
    return kept


def deduplicate(candidates: Sequence[Candidate], threshold: float) -> list[Candidate]:
    """Drop repeated stories, keeping the best-scored copy. The result is sorted by score."""
    ranked = sorted(candidates, key=lambda c: c.score, reverse=True)
    if not ranked:
        return []
    kept: list[Candidate] = []
    seen_urls: set[str] = set()
    # Vectors of the kept candidates, filled row by row (no re-stacking at each step).
    kept_matrix = np.empty((len(ranked), len(ranked[0].vector)), dtype=np.float32)
    for candidate in ranked:
        if candidate.item.canonical_url in seen_urls:
            continue
        if kept and float(np.max(kept_matrix[: len(kept)] @ candidate.vector)) >= threshold:
            continue
        kept_matrix[len(kept)] = candidate.vector
        kept.append(candidate)
        seen_urls.add(candidate.item.canonical_url)
    return kept


def mmr_select(candidates: Sequence[Candidate], count: int, *, lam: float, max_per_feed: int) -> list[Candidate]:
    """Pick ``count`` candidates maximising ``lam * relevance - (1 - lam) * redundancy``.

    Relevance is the score rescaled to ``[0, 1]``; redundancy is the highest similarity to
    an already picked item. No feed contributes more than ``max_per_feed`` picks.
    """
    n = len(candidates)
    if n == 0 or count <= 0:
        return []
    scores = np.array([c.score for c in candidates], dtype=np.float64)
    spread = scores.max() - scores.min()
    relevance = (scores - scores.min()) / spread if spread > 0 else np.ones(n)
    vectors = np.vstack([c.vector for c in candidates])
    feeds = [c.item.feed_id for c in candidates]
    available = np.ones(n, dtype=bool)
    redundancy = np.zeros(n)
    per_feed: Counter[str] = Counter()
    chosen: list[int] = []
    while len(chosen) < count and available.any():
        value = np.where(available, lam * relevance - (1.0 - lam) * redundancy, -np.inf)
        best = int(np.argmax(value))
        chosen.append(best)
        available[best] = False
        per_feed[feeds[best]] += 1
        if per_feed[feeds[best]] >= max_per_feed:
            available &= np.array([feed != feeds[best] for feed in feeds])
        redundancy = np.maximum(redundancy, vectors @ vectors[best])
    return [candidates[i] for i in chosen]


def day_seed(day: date) -> int:
    """Seed derived from the date: the same day always gives the same random choices."""
    return int(day.strftime("%Y%m%d"))


def pick_exploration(
    ranked: Sequence[Candidate],
    chosen: Sequence[Candidate],
    slots: int,
    *,
    ranks: tuple[int, int],
    rng: np.random.Generator,
) -> list[Candidate]:
    """Choose up to ``slots`` candidates ranked within ``ranks``, from feeds not picked yet."""
    if slots <= 0:
        return []
    chosen_ids = {c.item.id for c in chosen}
    used_feeds = {c.item.feed_id for c in chosen}
    low, high = ranks
    pool = [c for c in ranked[low:high] if c.item.id not in chosen_ids and c.item.feed_id not in used_feeds]
    picks: list[Candidate] = []
    while pool and len(picks) < slots:
        candidate = pool.pop(int(rng.integers(len(pool))))
        if candidate.item.feed_id in used_feeds:
            continue
        picks.append(candidate)
        used_feeds.add(candidate.item.feed_id)
    return picks


def select_picks(
    candidates: Sequence[Candidate],
    settings: RankingSettings,
    *,
    day: date,
    count: int,
) -> list[tuple[Candidate, bool]]:
    """Run deduplication, MMR and exploration. Returns ``(candidate, is_exploration)`` pairs in order."""
    ranked = deduplicate(candidates, settings.dedup_threshold)
    slots = min(settings.exploration_slots, max(count - 1, 0))
    main = mmr_select(ranked, count - slots, lam=settings.mmr_lambda, max_per_feed=settings.max_per_feed)
    explore = pick_exploration(
        ranked, main, slots, ranks=settings.exploration_ranks, rng=np.random.default_rng(day_seed(day))
    )
    if len(explore) < slots:
        # Not enough exploration material: give the free slots back to the main selection.
        main = mmr_select(ranked, count - len(explore), lam=settings.mmr_lambda, max_per_feed=settings.max_per_feed)
    return [(c, False) for c in main] + [(c, True) for c in explore]
