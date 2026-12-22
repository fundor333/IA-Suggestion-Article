# Gazzetta

Gazzetta reads everything that reaches your [FreshRSS](https://freshrss.org/), or a list of feeds of your own, or
both, and picks, every morning, the handful of articles you are most likely to want to read. It learns what you like from what you already did:
the links you saved for your weeknotes, the posts you wrote, the items you starred. Then it delivers the
selection where you read: a FreshRSS label, a static web page with an Atom feed, or Telegram.

Everything runs locally: the ranking uses a small multilingual embedding model on the CPU and classic machine
learning. No LLM API, no cloud service, and nothing about your reading leaves your network.

The name comes from the *gazeta*, the Venetian coin that bought the first news sheets, hence "gazzetta".

## How it works

```
05:30  gazzetta run
  1. sync      FreshRSS (new items, subscriptions, stars, dislike label), your feed collection (feeds.toml),
               appletune (saved links, blogroll), your blogs (weekly)
  2. embed     title + beginning of the text → multilingual embedding (fastembed/ONNX), cached in SQLite
  3. model     positives (saved, starred, liked, your posts) vs. random unsaved items → logistic regression,
               nearest saved articles, how often you save from each feed
  4. score     unread items of the last 36 hours, each signal turned into a percentile and weighted
  5. enrich    the best candidates with only an excerpt get their full page (trafilatura) and are scored again
  6. select    duplicates removed → MMR for variety → at most 2 per feed → 1 "exploration" slot
  7. explain   "similar to <the article you saved>" · "you already saved 7 articles from this source"
  8. deliver   markdown · web (HTML + Atom) · FreshRSS label · Telegram (once per day and channel)
```

**What counts as interest.**

| Signal | Source | Weight |
|---|---|---|
| Links you saved (the "Suggested Reading" of your weeknotes) | appletune `/api/linksaved/` | 1.0 |
| Items you starred | FreshRSS | 0.8 |
| `gazzetta feedback like URL` | command line | 1.0 |
| Your own posts | fundor333.com `search.json`, digitaltearoom.com RSS | 0.5 |
| Items tagged with the dislike label, `gazzetta feedback dislike URL` | FreshRSS, command line | negative |

Every signal fades with age: with the default half-life of one year, a link saved twelve months ago counts half.

**The score.** Each candidate gets:
- `clf`, the probability from the classifier;
- `knn`, its similarity to the closest things you saved;
- `src`, the smoothed save rate of its feed, plus a bonus for blogroll feeds;
- `fresh`, how recent it is.

Each of these becomes a percentile within the day's pool, then they are summed with weights. Explicit dislikes
subtract, and optional keywords add or subtract. `gazzetta evaluate --tune` finds the weights that work best on
your own history. The full story, with the formulas and the setting behind each step, is in
[docs/how-it-works.md](docs/how-it-works.md).

## Documentation

The documentation is published at **<https://fundor333.com/gazzetta/>**. The same guides are in
[`docs/`](docs/):

| Guide | What is in it |
|---|---|
| [Configuration](docs/configuration.md) | every setting, environment variables, secrets |
| [Commands](docs/commands.md) | every command and option, exit codes |
| [How it works](docs/how-it-works.md) | signals, score, selection, explanations, feedback |
| [Evaluation](docs/evaluation.md) | the backtest, its metrics, tuning the weights, choosing the model |
| [Deployment](docs/deployment.md) | install, scheduling, channel setup, backups, troubleshooting |
| [Architecture](docs/architecture.md) | modules, storage, external services, design decisions |
| [Development](docs/development.md) | setup, tests, conventions, releases |

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- A source of articles, at least one of:
  - FreshRSS with API access enabled: *Settings → Authentication → Allow API access*, then set an *API password*
    in *Profile*;
  - your own list of feeds, the feed collection (`gazzetta feeds add URL` or `gazzetta feeds import subscriptions.opml`)
- About 0.5 GB of disk for the model and the database; no GPU

## Install

```sh
git clone <this repository> gazzetta && cd gazzetta
uv tool install .   # puts the `gazzetta` command in ~/.local/bin
gazzetta init         # writes config.toml and secrets.toml in ~/.config/gazzetta/, creates the data folders
```

To work on the code instead, use `make install`, then `uv run gazzetta ...`.

## Configure

`gazzetta init` writes a commented config file and, next to it, a `secrets.toml` that only you can read, and an empty
`feeds.toml`. Then give gazzetta a source of articles:

- **FreshRSS**: set `freshrss.url` and `freshrss.username` in the config, and the API password in `secrets.toml`;
- **your own feeds**: `gazzetta feeds import subscriptions.opml` or `gazzetta feeds add URL` fill `feeds.toml`, and
  FreshRSS can stay unset;
- **both**: the feeds of the collection compete with the FreshRSS items.

Then enable the channels you want under `[delivery.*]`. Every setting is described in [docs/configuration.md](docs/configuration.md).

Secrets never go in the config file. Put them in `secrets.toml`, which has the same layout:

```toml
[freshrss]
api_password = "..."   # the FreshRSS API password

[delivery.telegram]
bot_token = "..."      # only if you use Telegram
```

Environment variables win over both files: `GAZZETTA_` plus the path in upper case with `__` between levels, e.g.
`GAZZETTA_FRESHRSS__API_PASSWORD` or `GAZZETTA_RANKING__DAILY_COUNT=12` (see [`.env.example`](.env.example)). The
config file is looked up in this order:
1. `--config`;
2. `$GAZZETTA_CONFIG`;
3. `~/.config/gazzetta/config.toml`.

`secrets.toml` is read from the same folder.

## First run

```sh
gazzetta doctor                     # FreshRSS login or feed collection, appletune, blogs, model, channels
gazzetta sync --backfill-days 90    # FreshRSS history: needed to learn and to evaluate
gazzetta evaluate --tune            # how good is the ranking on your past weeks?
gazzetta recommend --dry-run        # today's picks with their reasons, without storing them
gazzetta profile                    # favourite feeds, interest clusters, real precision
```

`gazzetta evaluate` replays the last eight weeks without peeking into the future:
- the model for each week is trained only on what you had saved before that week starts;
- every day, the items that arrived that day are ranked;
- the right answers are the articles you saved in the following 14 days.

It reports recall, precision and nDCG at 10 for gazzetta and for simple baselines (random, newest first, feed
only, similarity only, classifier only), plus how many of your saved links were in FreshRSS at all, which is
the ceiling of what any ranking can find. `--tune` searches the weights on the first two thirds of the window
and checks them on the last third. It prints a `[ranking.weights]` block to paste into the config.
`--model <name>` runs the same backtest with another embedding model. How to read the results:
[docs/evaluation.md](docs/evaluation.md).

## Daily run

`gazzetta run` syncs, recommends and delivers. It can run any number of times a day: the picks are chosen
once, and each channel receives them once. `--force` picks and delivers again. With
`delivery.catch_up_missed_days = true`, a run after some days off also picks and delivers each missed day.

- **systemd (user timer)**: [`deploy/gazzetta.service`](deploy/gazzetta.service) and
  [`deploy/gazzetta.timer`](deploy/gazzetta.timer); instructions inside.
- **cron**: [`deploy/crontab.example`](deploy/crontab.example).
- **Docker**: `docker compose run --rm gazzetta run`, see [`compose.yaml`](compose.yaml).

Step by step, with backups and troubleshooting: [docs/deployment.md](docs/deployment.md).

Exit codes: `0` everything went fine, `1` something partially failed (a source, a channel, no picks), `2`
configuration error.

## Delivery channels

| Channel | Setting | What you get |
|---|---|---|
| Markdown | `delivery.markdown` (on) | `output_dir/archive/YYYY-MM-DD.md` |
| Web | `delivery.web` | `index.html`, `archive/YYYY-MM-DD.html` and `feed.xml` (Atom, last 7 days) in `output_dir` |
| FreshRSS label | `delivery.freshrss_label` | the picks tagged "Gazzetta" in FreshRSS; the tag goes away after 7 days |
| Telegram | `delivery.telegram` | one message with titles, links and reasons |

How to set up each channel (nginx for the web page, the Telegram bot) is in
[docs/deployment.md](docs/deployment.md#channels). You can subscribe to `feed.xml` from FreshRSS itself:
gazzetta recognises its own feed and never ranks it.

## Your own feeds, with or without FreshRSS

The feed collection, `feeds.toml` next to `config.toml`, lists feeds that gazzetta downloads by itself at every sync.
It can be the only source of articles, or add feeds you don't want in FreshRSS. You don't need to edit it:

```sh
gazzetta feeds import subscriptions.opml   # the export of any feed reader, folders become categories
gazzetta feeds add https://example.com/    # a feed, or a site whose feed gazzetta finds
gazzetta feeds list
gazzetta feeds remove https://example.com/feed.xml
```

Without FreshRSS there are no stars, no read state and no FreshRSS label channel: feedback comes from appletune and
`gazzetta feedback`. Details: [docs/configuration.md](docs/configuration.md#the-feed-collection).

## Feedback

You don't need a new habit:
- save the articles you like to appletune, as you do for the weeknotes;
- star them in FreshRSS;
- tag the ones that are not for you with the `Non fa per me` label (`feedback.dislike_label`).

`gazzetta sync` picks all of this up. From the terminal, `gazzetta feedback like URL` and `gazzetta feedback dislike URL`
do the same. With `feedback.implicit_negatives = true`, picks you neither saved nor starred within a week become
weak negative examples.

## Commands

| Command | What it does |
|---|---|
| `gazzetta init` | write the config and secrets files and create the folders |
| `gazzetta doctor [--skip-model]` | check configuration, sources, model and channels |
| `gazzetta sync [--backfill-days N] [--refresh-blogs]` | fetch new items and refresh every source |
| `gazzetta recommend [--date D] [--count N] [--dry-run] [--scores]` | choose (and store) the day's picks |
| `gazzetta deliver [--date D] [--channel C] [--force]` | send the stored picks to the channels |
| `gazzetta run [--skip-sync] [--force] [--count N]` | the daily job |
| `gazzetta reset [--until D] [--all] [--yes]` | forget the picks and deliveries, or with `--all` everything stored |
| `gazzetta feedback like/dislike URL` | explicit feedback |
| `gazzetta feeds add/remove/list/import` | manage the feed collection, `feeds.toml`; import an OPML file |
| `gazzetta evaluate [--days N] [--until D] [--k N] [--horizon N] [--model M] [--tune]` | leak-free backtest on your history |
| `gazzetta profile [--clusters N] [--days N]` | what gazzetta learned about you |

Every option, and what each command prints: [docs/commands.md](docs/commands.md).

## Privacy

All data stays in one SQLite file: by default `~/.local/share/gazzetta/gazzetta.sqlite3`. Gazzetta only talks to:
- your FreshRSS and appletune;
- the feeds of your collection;
- your two blogs;
- the pages of the articles it reads;
- Hugging Face, once, to download the embedding model;
- Telegram, if you enable it.

The Telegram token is never written to logs.

## Development

```sh
make install     # dependencies and git hooks
make check       # ruff, ty and the tests (no network, no model download)
make help        # every target
```

The workflow (tests, conventions, releases) is in [docs/development.md](docs/development.md), and how the code
is organised in [docs/architecture.md](docs/architecture.md).
