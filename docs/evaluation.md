# Evaluating and tuning the ranking

`gazzetta evaluate` answers one question: had gazzetta been running in the past weeks, how many of the articles you went
on to save would it have put in front of you? Use it for three things:

- to check that the ranking beats simple rules;
- to tune the weights;
- to choose the embedding model.

## What it needs

- **History.** With FreshRSS, `gazzetta sync --backfill-days 90` copies the last 90 days into gazzetta's database, where
  they stay even after FreshRSS purges them. FreshRSS must still have them: it deletes old articles according to its
  archiving settings. A feed of the collection only carries its latest entries, so its history starts at the first
  sync and grows one day at a time.
- **Saved links in appletune.** They are the right answers. A saved link counts only if the same article also reached
  gazzetta, from FreshRSS or the feed collection; the report says how many did.

## How the backtest works

For every day D of the window (by default, the 56 days up to yesterday):

1. **Training cutoff.** The model learns only from what you had saved, starred, liked, disliked or written before
   Monday 00:00 of D's week. One model serves the whole week, and no day ever sees its own answers.
2. **Pool.** The items that reached gazzetta's sources on D, local time, one per canonical URL, minus those already among your
   examples at the cutoff.
3. **Right answers.** The items of the pool that you saved to appletune after the cutoff and within `--horizon` days
   (14) of D. Days without any are skipped, because they cannot tell one ranking from another.
4. **Judgement.** Every strategy ranks the pool, and its first `--k` items (`daily_count`, 10) are judged.

The backtest measures the ranking, not the whole daily run. It does not replay:

- the read state at the time;
- the excluded feeds and the muted keywords;
- page enrichment and the `min_text_chars` filter.

An item's text is the one stored today, which may already be enriched.

## Strategies

| Strategy | Ranks by |
|---|---|
| `random` | chance, seeded with the date |
| `recency` | newest first |
| `source` | feed affinity alone |
| `knn` | similarity to the saved articles alone |
| `classifier` | the classifier alone |
| `combined` | the full score, with your current weights |
| `gazzetta` | the real selection: score, duplicates, variety, feed cap and exploration slot |

The first three are baselines. If `combined` does not clearly beat `source`, the content of the articles adds little
on your data.

`gazzetta` usually finds a little less than `combined`: variety, the feed cap and the exploration slot trade some
immediate relevance for a better mix. Comparing the two shows what that trade costs.

## Metrics

Each metric looks at the top k of each day and is averaged over the evaluated days.

| Metric | Meaning |
|---|---|
| Recall@k | Share of the day's right answers found in the top k. |
| Precision@k | Share of the top k that are right answers. |
| nDCG@k | Like recall, but an answer at position 1 counts more than one at position 10. |
| Hit rate | Share of days with at least one right answer in the top k. |
| Found | Right answers found, over all right answers, summed over the days. |

Watch recall: gazzetta shows you k articles out of hundreds, so what matters is how many of those you wanted are among
them. Precision is low by construction when you save one or two articles a day.

The first lines of the report give the ceiling. For example:

```
Saved links in the window: 120, found in your feeds: 84 (70%). Only those can be recommended.
```

No ranking can recommend a link that never reached your feeds, such as one found on social media or in a newsletter.

## Tuning the weights

`gazzetta evaluate --tune` tries every combination of these values:

| Weight | Values |
|---|---|
| `clf` | 0, 0.5, 1, 2 |
| `knn` | 0, 0.5, 1, 2 |
| `src` | 0, 0.25, 0.5, 1 |
| `fresh` | 0, 0.2, 0.5 |

It skips the combinations where `clf`, `knn` and `src` are all 0, which leaves 189. It keeps the combination with the
best recall on the first two thirds of the evaluated days, breaking ties with nDCG. Then it scores your current
weights and the tuned ones on the last third, days the tuning never saw. It needs at least six evaluated days, and it
leaves `neg` and `boost` as they are.

Then it prints a block for the config file:

```toml
[ranking.weights]
clf = 1.0
knn = 2.0
src = 0.5
fresh = 0.0
```

Adopt the tuned weights only if they beat your current ones on the test days by more than a hit or two, because with
few days a difference is mostly noise. If you set `neg` or `boost` yourself, keep them in the section. Run the tuning
again every few months: your interests and your feeds change.

## Choosing the embedding model

```sh
gazzetta evaluate --model sentence-transformers/paraphrase-multilingual-mpnet-base-v2
gazzetta evaluate --model intfloat/multilingual-e5-large
```

The first run with a new model downloads it and embeds your whole history, which takes a while on a CPU. The vectors
are cached, so later runs are fast, and the vectors of every model you try stay in the database. Compare the recall of
`combined` between models. If a bigger model wins clearly, set `embedding.model` and tune the weights again with it.
Small models are weakest on short texts, such as feeds that only publish headlines.

## After going live

`gazzetta profile` reports the real precision: how many of the last 30 days' picks you saved, starred or liked. It
underestimates, because you read more than you save.
