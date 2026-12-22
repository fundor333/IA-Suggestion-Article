# How gazzetta works

This page follows a daily run step by step: what gazzetta learns from, how it scores and chooses the articles, and
which setting controls each step. Settings are in [configuration](configuration.md); modules are under `src/gazzetta`.

```
sync ─► candidates ─► model ─► score ─► enrich ─► select ─► explain ─► deliver
```

1. **Sync** copies new FreshRSS items and the entries of your [feed collection](configuration.md#the-feed-collection),
   one or both, and your feedback into the local database (see [`gazzetta sync`](commands.md#gazzetta-sync)).
2. **Candidates** are the items of the last `window_hours` that you may want to read.
3. **The model** is trained from scratch on every signal you gave before now. It takes seconds, because the vectors
   are cached.
4. **Score**: every candidate gets six signals, combined into one score.
5. **Enrich**: the best candidates that only have an excerpt get their full text, and everything is scored again.
6. **Select**: duplicates go, variety and a per-feed cap shape the list, and one slot goes to exploration.
7. **Explain**: every pick says why it was chosen.
8. **Deliver**: each channel receives the day once.

## What gazzetta learns from

| Signal | Polarity | Base weight | Setting | Dated at |
|---|---|---|---|---|
| Link saved to appletune | positive | 1.0 | `sources.appletune.weight` | when you saved it |
| FreshRSS star | positive | 0.8 | `sources.starred_weight` | when gazzetta first saw the star |
| `gazzetta feedback like` | positive | 1.0 | `sources.like_weight` | when you ran the command |
| Your post on the Hugo or Ghost blog | positive | 0.5 | `sources.*_blog.weight` | its publication date |
| The FreshRSS dislike label | negative | 2.0 | `feedback.dislike_weight` | when gazzetta first saw the label |
| `gazzetta feedback dislike` | negative | 2.0 | `feedback.dislike_weight` | when you ran the command |
| A pick you ignored (off by default) | negative | 0.3 | `feedback.implicit_negative_weight` | the pick's day plus `implicit_negative_after_days` |

Each example fades with age:

```
weight = base weight × 0.5 ^ (age in days / half_life_days)
```

With the default half-life of 365 days, a link saved a year ago counts half as much as one saved today. When the same
URL comes from several sources, saved and starred for instance, only the heaviest counts.

**Text.** Examples and candidates become the same kind of text: the title followed by the beginning of the body,
`embedding.max_chars` characters in all. A saved article may also be among the stored items, from FreshRSS or the
feed collection, with at least `min_text_chars` characters. In that case gazzetta uses that text, so that saved articles and candidates are compared on equal
terms.

**Negatives.** The classifier also needs examples of what you do not save. Gazzetta draws `negative_ratio` random
stored items (from FreshRSS or the feed collection) per positive example. The items are older than the training moment and carry none of your labels, and
each weighs 1. It then adds the explicit dislikes and, when enabled, the ignored picks. A few of the random items
would have interested you, and the classifier tolerates that noise. The draw is seeded with the date, so the same day
always gives the same model.

## The signals

The text of each item goes through a multilingual embedding model (`embedding.model`), run locally by fastembed on
ONNX Runtime. The result is a vector, 384 numbers with the default model: articles on the same subject, in Italian or
English, point in similar directions. Vectors are normalised, so the dot product of two vectors is their cosine similarity. Every vector
is computed once and cached in the database.

From the vectors and your examples, each candidate gets six signals, which `gazzetta recommend --scores` shows:

| Signal | What it measures |
|---|---|
| `clf` | The probability that you would save the item. It comes from a logistic regression trained on the positive and negative examples, with balanced classes and the weights above. It needs at least 5 positives and 5 negatives; until then it is 0 for every item, so it has no effect. |
| `knn` | The mean similarity to the `knn_k` closest positive examples, weighted by their weights. The closest one gives the "similar to…" reason. |
| `src` | The feed affinity: how often you save items from this feed (below). |
| `fresh` | `exp(-age / freshness_tau_hours)`, with the age counted from publication: 1 for a new item, 0.37 after 24 hours. |
| `neg` | The penalty for resembling an explicit dislike. With `s` the similarity to the closest dislike and `t` the `dislike_threshold`, it is 0 while `s < t`, then `(s - t) / (1 - t)`, up to 1. |
| `boost` | The sum of the `boost_keywords` values that the title or the text mention. |

### Feed affinity

Every article you saved, starred or liked counts for the feed of the same article among the stored items. If no feed
brought the article, it counts for the feed whose site has the same domain, when exactly one feed does. Your own posts do not
count for any feed. The rate is
then smoothed:

```
rate = (saved + s × p) / (items + s)
```

- `saved` and `items` are counted for the feed before the training moment.
- `s` is `affinity_prior_strength` (20).
- `p` is your average save rate over all feeds.

A new feed with one save out of three items does not jump to 33 %: it stays near your average until it has a few dozen
items. Feeds in your appletune blogroll get `blogroll_bonus` on top.

## The score

The first four signals have different scales, and their spread changes from day to day. Each one is therefore replaced
by its percentile among the day's candidates. The lowest becomes 0 and the highest 1; ties share the average, and a
signal that is equal for everybody becomes 0.5. The penalty and the boosts keep their own scale, so they mean the same
thing every day:

```
score = w_clf × P(clf) + w_knn × P(knn) + w_src × P(src) + w_fresh × P(fresh) − w_neg × neg + w_boost × boost
```

The weights are `[ranking.weights]`. With the defaults (1, 1, 0.5, 0.2, 1, 1), an item with no penalty and no boost
scores between 0 and 2.7. `gazzetta evaluate --tune` suggests the four percentile weights that work best on your own
history.

## Candidates

The candidates are the items that reached FreshRSS (by crawl time) in the `window_hours` before the run, and the
entries of the feed collection published in the same window. An item is
left out when:

- it has no URL, or neither a title nor any text;
- it was picked on another day;
- its URL is already one of your examples: saved, starred, liked, disliked, ignored, or one of your posts;
- you already read it in FreshRSS, unless `include_read = true`;
- its feed is in `exclude_feeds`, given by id (`feed/42`), URL or exact title;
- its feed is gazzetta's own `feed.xml`: this happens when the web channel is on and has a `base_url`;
- its feed belongs to one of the `exclude_categories`, case-insensitive;
- its link is on a domain, or under a URL prefix, listed in `exclude_links`;
- it mentions one of the `mute_keywords`, whole words or phrases, case-insensitive.

## Enrichment

Many feeds carry only an excerpt, and that makes a poor embedding. After the first scoring, gazzetta looks at the best
`enrich_top_k` candidates (50) and downloads the page of those whose text is shorter than `min_text_chars`. trafilatura
extracts the main text, and the longer text replaces the excerpt in the database, where later syncs keep it. Then every
candidate is scored again.

Pages are fetched politely:

- at most six sites at a time;
- one request per second to the same site;
- HTML only, up to 5 MB.

A page that could not be extracted is remembered and not fetched again. Candidates that still have fewer than
`min_text_chars` characters are dropped.

## Selection

1. **Duplicates.** Candidates are sorted by score. A candidate is dropped when an already kept one has the same
   canonical URL, or a cosine similarity of at least `dedup_threshold` (0.93). The same story from two feeds therefore
   appears once, from the better-scored copy. Canonical URLs ignore these differences:
    - `http` against `https`, `www.` and the default port;
    - tracking parameters (`utm_*`, `fbclid`, `ref`…), the order of the other parameters, the fragment and a trailing
      slash.
2. **Variety.** Maximal Marginal Relevance picks one item at a time, taking the one that maximises
   `λ × relevance − (1 − λ) × redundancy`:
    - relevance is the score rescaled to 0–1;
    - redundancy is the highest similarity to an item already picked;
    - λ is `mmr_lambda` (0.7).

   Five articles on the same news do not fill the day, and no feed gets more than `max_per_feed` picks.
3. **Exploration.** `exploration_slots` picks (1) are kept for a good but not top item:
    - it comes from positions 11 to 30 of the deduplicated ranking (`exploration_ranks`);
    - its feed is not already among the picks;
    - it is drawn at random, with the date as seed.

   It shows you something beyond your usual sources, and your reaction teaches the model. When there is no such item,
   the slot goes back to the main selection, and there is always at least one main pick. Exploration picks come last
   and are marked.

## Explanations

Every pick carries its reasons, in every channel, in the `locale` language (Italian by default). In English:

- the closest example: *Similar to “Title”, which you saved on November 2, 2026*. The line says *starred* or *liked*
  for those sources, and *Close to your post “Title”* for your own posts;
- the feed's record: *From Feed name: you already saved 7 articles from this source*;
- *Exploration: something outside your usual reading*, for the exploration pick;
- *Keywords: python, indieweb*, when a boost applied.

## Same day, same picks

- The random draws, for the negatives and for exploration, are seeded with the date: the same data gives the same
  picks.
- The picks of a day are stored. `gazzetta run` reuses them when it runs again that day, so every channel gets the same
  list. `gazzetta recommend` and `gazzetta run --force` choose again.
- Each delivery is recorded per day and channel. A channel that succeeded is not repeated; one that failed is tried
  again at the next run.

## Feedback

Gazzetta has no buttons: it learns from what you already do.

- Save an article to appletune, which also puts it in your weeknotes.
- Star it in FreshRSS, if you use it.
- Tag it with the `feedback.dislike_label` label in FreshRSS.
- Or run `gazzetta feedback like URL` and `gazzetta feedback dislike URL`.

`gazzetta sync` picks all of this up, and the next model includes it. Removing a star or a label removes the example at
the next sync.

With `feedback.implicit_negatives = true`, the picks you neither saved, starred nor liked within
`implicit_negative_after_days` become weak negatives. It is off by default, because not reading an article is not the
same as disliking it.

`gazzetta profile` shows the real precision: the share of the recent picks that you then saved, starred or liked.
