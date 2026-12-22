import random
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest

from conftest import NOW, TOPICS, build_settings, topic_text
from gazzetta.config import RankingSettings, Settings
from gazzetta.embeddings import CachedEmbedder, HashingEmbedder, build_embedder, cache_key, l2_normalize
from gazzetta.models import Example, ExampleSource, Feed, Item
from gazzetta.profile import (
    SourceAffinity,
    build_interest_model,
    compute_source_affinity,
    source_weight,
    time_decay,
)
from gazzetta.ranking.explain import explain
from gazzetta.ranking.scoring import (
    Candidate,
    compile_keywords,
    freshness,
    keyword_hits,
    percentile_ranks,
    score_items,
)
from gazzetta.ranking.selection import (
    FilterRules,
    LinkRules,
    day_seed,
    deduplicate,
    filter_items,
    mmr_select,
    own_feed_url,
    pick_exploration,
    resolve_excluded_feeds,
    select_picks,
)
from gazzetta.sources.appletune import Blogroll
from gazzetta.storage import Storage


# ---------------------------------------------------------------------------- embeddings
def test_l2_normalize_keeps_zero_rows() -> None:
    result = l2_normalize(np.array([[3.0, 4.0], [0.0, 0.0]]))
    np.testing.assert_allclose(result, [[0.6, 0.8], [0.0, 0.0]])
    assert result.dtype == np.float32


def test_hashing_embedder_is_deterministic_and_lexical(embedder: HashingEmbedder) -> None:
    vectors = embedder.embed(["python packaging with uv", "Python packaging with UV", "football match tonight"])
    assert vectors.shape == (3, 256)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1.0, rtol=1e-5)
    assert vectors[0] @ vectors[1] == pytest.approx(1.0)
    assert vectors[0] @ vectors[2] < 0.5


def test_cached_embedder_computes_each_text_once(storage: Storage) -> None:
    class CountingEmbedder(HashingEmbedder):
        calls: list[list[str]]

        def embed(self, texts):  # type: ignore[override]
            self.calls.append(list(texts))
            return super().embed(texts)

    inner = CountingEmbedder(dim=64)
    inner.calls = []
    cached = CachedEmbedder(inner, storage)
    first = cached.embed(["a b", "c d"])
    second = cached.embed(["c d", "e f", "a b"])
    assert inner.calls == [["a b", "c d"], ["e f"]]
    np.testing.assert_allclose(second[0], first[1])
    np.testing.assert_allclose(second[2], first[0])
    assert cached.embed([]).shape[0] == 0
    assert storage.count_vectors() == {"hashing-64": 3}
    assert cache_key("m1", "x") != cache_key("m2", "x")


def test_build_embedder_hashing_variants(tmp_path: Path) -> None:
    assert build_embedder("hashing", cache_dir=tmp_path, batch_size=8, threads=None).model_name == "hashing-512"
    assert build_embedder("hashing-128", cache_dir=tmp_path, batch_size=8, threads=None).model_name == "hashing-128"
    fast = build_embedder("intfloat/multilingual-e5-large", cache_dir=tmp_path, batch_size=8, threads=None)
    assert fast.model_name == "intfloat/multilingual-e5-large"  # loaded lazily: nothing downloaded here


# ---------------------------------------------------------------------------- profile
def test_time_decay() -> None:
    assert time_decay(0, 365) == 1.0
    assert time_decay(365, 365) == pytest.approx(0.5)
    assert time_decay(-5, 365) == 1.0  # future timestamps count as fresh


def test_source_weight_follows_settings(settings: Settings) -> None:
    assert source_weight(ExampleSource.LINKSAVED, settings) == 1.0
    assert source_weight(ExampleSource.HUGO_BLOG, settings) == 0.5
    assert source_weight(ExampleSource.DISLIKE_LABEL, settings) == 2.0


def test_source_affinity_uses_matches_and_domains(storage: Storage, make_item, make_example) -> None:
    storage.upsert_feeds(
        [
            Feed(id="feed/1", title="Loved", url="https://loved.example/feed", html_url="https://loved.example/"),
            Feed(
                id="feed/2", title="Ignored", url="https://ignored.example/feed", html_url="https://ignored.example/"
            ),
            Feed(id="feed/3", title="Blogroll", url="https://friend.example/feed", html_url="https://friend.example/"),
        ],
        NOW,
    )
    loved = [make_item(feed_id="feed/1", crawled=NOW - timedelta(days=5)) for _ in range(10)]
    ignored = [make_item(feed_id="feed/2", crawled=NOW - timedelta(days=5)) for _ in range(10)]
    storage.upsert_items(loved + ignored, NOW)
    positives = [make_example(i.title, "", url=i.url) for i in loved[:4]]
    # Not in FreshRSS any more, but the domain belongs to a single feed.
    positives.append(make_example("old", "", url="https://loved.example/very-old-post"))
    # Authored posts never count as saves.
    positives.append(make_example("mine", "", url=loved[5].url, source=ExampleSource.HUGO_BLOG))
    affinity = compute_source_affinity(
        storage,
        positives,
        as_of=NOW,
        blogroll=Blogroll(frozenset({"https://friend.example/feed"}), frozenset()),
        prior_strength=5,
        blogroll_bonus=0.05,
    )
    assert affinity.saved_counts == {"feed/1": 5}
    assert affinity.score("feed/1") > affinity.score("feed/2")
    assert affinity.score("feed/3") == pytest.approx(affinity.prior + 0.05)
    assert affinity.score("feed/unknown") == affinity.prior


def _liked_world(storage: Storage, make_item, make_example, rng: random.Random) -> None:
    """Saved links about python/homelab, plenty of unsaved items about everything."""
    storage.upsert_examples(
        [make_example(f"python {i}", topic_text("python", rng)) for i in range(8)]
        + [make_example(f"homelab {i}", topic_text("homelab", rng)) for i in range(8)]
        + [make_example("sports hate", topic_text("sports", rng), source=ExampleSource.DISLIKE_LABEL)]
    )
    history = [
        make_item(f"{topic} item", topic_text(topic, rng), feed_id=f"feed/{topic}", crawled=NOW - timedelta(days=20))
        for topic in TOPICS
        for _ in range(30)
    ]
    storage.upsert_items(history, NOW)


def test_interest_model_learns_the_liked_topics(
    storage: Storage, embedder: HashingEmbedder, settings: Settings, make_item, make_example
) -> None:
    rng = random.Random(3)
    _liked_world(storage, make_item, make_example, rng)
    model = build_interest_model(storage, embedder, settings, as_of=NOW, seed=1)
    assert model.classifier is not None
    assert len(model.positives) == 16
    assert len(model.dislike_vectors) == 1
    texts = [
        topic_text("python", rng),
        topic_text("homelab", rng),
        topic_text("finance", rng),
        topic_text("sports", rng),
    ]
    vectors = embedder.embed(texts)
    clf = model.classifier_scores(vectors)
    knn, nearest, similarity = model.knn_scores(vectors)
    assert min(clf[:2]) > max(clf[2:])
    assert min(knn[:2]) > max(knn[2:])
    assert model.positives[int(nearest[0])].title.startswith("python")
    assert similarity[0] > similarity[2]
    dislike = model.dislike_scores(vectors)
    assert dislike[3] == max(dislike)


def test_interest_model_respects_as_of(
    storage: Storage, embedder: HashingEmbedder, settings: Settings, make_example
) -> None:
    storage.upsert_examples([make_example("future", "python uv", created=NOW + timedelta(days=1))])
    model = build_interest_model(storage, embedder, settings, as_of=NOW)
    assert model.positives == []
    assert model.classifier is None  # too few examples: similarity only
    assert model.knn_scores(embedder.embed(["x"]))[1][0] == -1


# ---------------------------------------------------------------------------- scoring
def test_percentile_ranks() -> None:
    np.testing.assert_allclose(percentile_ranks(np.array([10.0, 30.0, 20.0])), [0.0, 1.0, 0.5])
    np.testing.assert_allclose(percentile_ranks(np.array([1.0, 1.0, 2.0])), [0.25, 0.25, 1.0])
    np.testing.assert_allclose(percentile_ranks(np.array([5.0, 5.0])), [0.5, 0.5])
    np.testing.assert_allclose(percentile_ranks(np.array([7.0])), [0.5])
    assert percentile_ranks(np.array([])).shape == (0,)


def test_keywords_are_whole_words() -> None:
    patterns = compile_keywords(["uv", "home lab", "  "])
    assert keyword_hits("Switching to UV today", patterns) == ["uv"]
    assert keyword_hits("ultraviolet light", patterns) == []
    assert keyword_hits("My home lab tour", patterns) == ["home lab"]


def test_freshness_decays_with_age(make_item) -> None:
    items = [
        make_item(published=NOW),
        make_item(published=NOW - timedelta(hours=24)),
        make_item(published=NOW + timedelta(hours=3)),
    ]
    values = freshness(items, NOW, tau_hours=24)
    assert values[0] == pytest.approx(1.0)
    assert values[1] == pytest.approx(np.exp(-1))
    assert values[2] == pytest.approx(1.0)


def test_score_items_combines_components(
    storage: Storage, embedder: HashingEmbedder, tmp_path: Path, make_item, make_example
) -> None:
    rng = random.Random(5)
    _liked_world(storage, make_item, make_example, rng)
    settings = build_settings(tmp_path, ranking={"boost_keywords": {"tabloid": 5.0}, "dislike_threshold": 0.3})
    model = build_interest_model(storage, embedder, settings, as_of=NOW)
    items = [
        make_item("python", topic_text("python", rng), feed_id="feed/python"),
        make_item("finance", topic_text("finance", rng), feed_id="feed/finance"),
        make_item("sports", topic_text("sports", rng), feed_id="feed/sports"),
        make_item("boosted", "a tabloid story " + topic_text("celebrity", rng), feed_id="feed/celebrity"),
    ]
    candidates = score_items(items, embedder.embed([i.content_text for i in items]), model, settings.ranking, now=NOW)
    by_title = {c.item.title: c for c in candidates}
    assert [c.item.title for c in candidates] == ["python", "finance", "sports", "boosted"]
    assert by_title["python"].score > by_title["finance"].score
    assert by_title["sports"].components["neg"] > 0
    assert by_title["boosted"].boosts == ("tabloid",)
    assert by_title["boosted"].score == max(c.score for c in candidates)
    assert by_title["python"].nearest is not None
    assert set(by_title["python"].components) == {"clf", "knn", "src", "fresh", "neg", "boost"}
    assert score_items([], np.zeros((0, 256), dtype=np.float32), model, settings.ranking, now=NOW) == []


# ---------------------------------------------------------------------------- selection
def candidate(item: Item, vector: list[float], score: float, **kwargs) -> Candidate:
    return Candidate(item=item, vector=l2_normalize(np.array([vector]))[0], score=score, **kwargs)


def test_own_feed_and_excluded_feeds() -> None:
    feeds = {
        "feed/1": Feed(id="feed/1", title="Noisy", url="https://noisy.example/rss"),
        "feed/2": Feed(id="feed/2", title="Gazzetta", url="https://reader.example.lan/gazzetta/feed.xml"),
        "feed/3": Feed(id="feed/3", title="Other", url="https://other.example/rss"),
        "feed/4": Feed(id="feed/4", title="By URL", url="http://www.byurl.example/rss/"),
    }
    assert own_feed_url("https://reader.example.lan/gazzetta/") == "https://reader.example.lan/gazzetta/feed.xml"
    assert own_feed_url("") == ""
    excluded = resolve_excluded_feeds(
        feeds, ["Noisy", "feed/3", "https://byurl.example/rss"], own_site_url="https://reader.example.lan/gazzetta"
    )
    assert excluded == {"feed/1", "feed/2", "feed/3", "feed/4"}


def test_filter_items(make_item) -> None:
    feeds = {"feed/cat": Feed(id="feed/cat", title="Cat", categories=("Sport",))}
    keep = make_item("keep", "fine text")
    picked = make_item("picked", "x")
    known = make_item("known", "x")
    read = make_item("read", "x", is_read=True)
    excluded = make_item("excluded", "x", feed_id="feed/bad")
    category = make_item("category", "x", feed_id="feed/cat")
    muted = make_item("Crypto news", "x")
    link = make_item("link", "x", url="https://m.youtube.com/watch?v=1")
    empty = make_item("", "", url="https://e.example/1")
    empty.title = ""
    rules = FilterRules(
        picked_ids={picked.id},
        known_urls={known.canonical_url},
        excluded_feed_ids={"feed/bad"},
        excluded_categories=["sport"],
        feeds=feeds,
        mute_keywords=["crypto"],
        include_read=False,
        excluded_links=LinkRules.parse(["youtube.com"]),
    )
    items = [keep, picked, known, read, excluded, category, muted, link, empty]
    assert [i.title for i in filter_items(items, rules)] == ["keep"]
    assert "read" in [i.title for i in filter_items(items, replace(rules, include_read=True))]


def test_link_rules() -> None:
    rules = LinkRules.parse(["www.YouTube.com", " ", "example.com/sponsored/", "http://news.test/ads?x=1"])
    assert rules.domains == {"youtube.com"}
    assert rules.prefixes == ("https://example.com/sponsored", "https://news.test/ads?x=1")
    assert rules.matches("https://youtube.com/watch?v=1")
    assert rules.matches("https://music.youtube.com/x")
    assert not rules.matches("https://notyoutube.com/x")
    assert rules.matches("http://www.example.com/sponsored/")
    assert rules.matches("https://example.com/sponsored/post-1?utm_source=rss")
    assert not rules.matches("https://example.com/sponsored-by-nobody")
    assert not rules.matches("https://example.com/")
    assert rules.matches("https://news.test/ads?x=1")
    assert not LinkRules.parse([])
    assert LinkRules.parse(["https://example.com/"]).domains == {"example.com"}


def test_deduplicate_keeps_the_best_copy(make_item) -> None:
    a = make_item("a", url="https://x.example/story")
    same_url = make_item("a again", url="http://www.x.example/story/?utm_source=rss")
    near = make_item("near duplicate")
    other = make_item("other")
    result = deduplicate(
        [
            candidate(same_url, [1, 0, 0], 0.5),
            candidate(a, [1, 0, 0], 0.9),
            candidate(near, [0.99, 0.05, 0], 0.7),
            candidate(other, [0, 1, 0], 0.1),
        ],
        threshold=0.93,
    )
    assert [c.item.title for c in result] == ["a", "other"]
    assert deduplicate([], 0.9) == []


def test_mmr_balances_relevance_variety_and_feed_cap(make_item) -> None:
    same = [candidate(make_item(f"same {i}", feed_id="feed/a"), [1, 0.01 * i, 0], 1.0 - i * 0.01) for i in range(3)]
    different = candidate(make_item("different", feed_id="feed/b"), [0, 1, 0], 0.8)
    picked = mmr_select([*same, different], 3, lam=0.7, max_per_feed=2)
    titles = [c.item.title for c in picked]
    assert titles[0] == "same 0"
    assert "different" in titles  # variety beats a near copy of the first pick
    assert sum(1 for c in picked if c.item.feed_id == "feed/a") <= 2
    assert mmr_select([], 3, lam=0.7, max_per_feed=2) == []


def test_exploration_is_deterministic_per_day(make_item) -> None:
    ranked = [candidate(make_item(f"c{i}", feed_id=f"feed/{i}"), [1, i, 0], 1.0 - i / 100) for i in range(40)]
    chosen = ranked[:5]
    first = pick_exploration(
        ranked, chosen, 1, ranks=(10, 30), rng=np.random.default_rng(day_seed(date(2026, 12, 21)))
    )
    again = pick_exploration(
        ranked, chosen, 1, ranks=(10, 30), rng=np.random.default_rng(day_seed(date(2026, 12, 21)))
    )
    assert first == again
    assert first[0] in ranked[10:30]
    assert pick_exploration(ranked, chosen, 0, ranks=(10, 30), rng=np.random.default_rng(1)) == []
    assert day_seed(date(2026, 12, 21)) == 20261221


def test_select_picks(make_item) -> None:
    settings = RankingSettings(max_per_feed=2, exploration_slots=1, exploration_ranks=(3, 10))
    rng = np.random.default_rng(0)
    pool = [
        candidate(make_item(f"c{i}", feed_id=f"feed/{i % 6}"), list(rng.normal(size=8)), 1.0 - i / 50)
        for i in range(20)
    ]
    picks = select_picks(pool, settings, day=date(2026, 12, 21), count=5)
    assert len(picks) == 5
    assert [flag for _, flag in picks].count(True) == 1
    assert picks[-1][1] is True  # the exploration pick comes last
    assert len({c.item.id for c, _ in picks}) == 5
    again = select_picks(pool, settings, day=date(2026, 12, 21), count=5)
    assert [c.item.id for c, _ in again] == [c.item.id for c, _ in picks]


def test_select_picks_without_exploration_material(make_item) -> None:
    settings = RankingSettings(exploration_slots=1, exploration_ranks=(10, 30))
    one_hot = np.eye(4).tolist()
    pool = [candidate(make_item(f"c{i}", feed_id=f"feed/{i}"), one_hot[i], 1.0 - i / 10) for i in range(4)]
    picks = select_picks(pool, settings, day=date(2026, 12, 21), count=4)
    assert len(picks) == 4  # the unused exploration slot goes back to the main selection
    assert not any(flag for _, flag in picks)


def test_explain(make_item, make_example) -> None:
    saved = make_example("Saved article", "", created=NOW - timedelta(days=3))
    item = make_item("pick", feed_id="feed/9")
    c = candidate(item, [1, 0], 1.0, nearest=saved, nearest_similarity=0.73456, boosts=("python",))

    affinity = SourceAffinity(saved_counts={"feed/9": 4})
    explanation = explain(c, affinity, exploration=False)
    assert explanation.similar_title == "Saved article"
    assert explanation.similar_date == saved.created_at.date()
    assert explanation.similarity == 0.735
    assert explanation.feed_saved_count == 4
    assert explanation.boosts == ("python",)
    assert explain(candidate(item, [1, 0], 1.0), affinity, exploration=True).similar_title is None  # type: ignore[arg-type]


def test_candidate_factory_returns_unit_vectors(make_item: Callable[..., Item]) -> None:
    c = candidate(make_item(), [3, 4], 0.0)
    assert np.linalg.norm(c.vector) == pytest.approx(1.0)


def test_example_type_annotations_are_respected(make_example: Callable[..., Example]) -> None:
    assert make_example("x", "y", source=ExampleSource.DISLIKE).polarity.name == "NEGATIVE"
