# Gazzetta

Gazzetta reads everything that reaches your [FreshRSS](https://freshrss.org/), or a list of feeds of your own, or both,
and picks, every morning, the handful of articles you are most likely to want to read. It learns what you like from what you already did:

- the links you saved for your weeknotes;
- the posts you wrote;
- the items you starred.

Then it delivers the selection where you read: a FreshRSS label, a static web page with an Atom feed, or Telegram.

!!! note "Everything runs locally"

    The ranking uses a small multilingual embedding model on the CPU and classic machine learning. No LLM API, no
    cloud service, and nothing about your reading leaves your network.

The name comes from the *gazeta*, the Venetian coin that bought the first news sheets, hence "gazzetta".

## A day with gazzetta

```
05:30  gazzetta run
  1. sync     FreshRSS (new items, subscriptions, stars, dislike label),
              your feed collection (feeds.toml),
              appletune (saved links, blogroll), your blogs (weekly)
  2. embed    title + start of the text → multilingual embedding (fastembed/ONNX),
              cached in SQLite
  3. model    positives (saved, starred, liked, your posts) vs. random unsaved
              items → logistic regression, nearest saved articles, how often you
              save from each feed
  4. score    unread items of the last 36 hours, each signal turned into a
              percentile and weighted
  5. enrich   the best candidates with only an excerpt get their full page
              (trafilatura) and are scored again
  6. select   duplicates removed → MMR for variety → at most 2 per feed
              → 1 "exploration" slot
  7. explain  "similar to <the article you saved>"
              "you already saved 7 articles from this source"
  8. deliver  markdown · web (HTML + Atom) · FreshRSS label · Telegram,
              once per day and channel
```

Every step, with the formulas and the setting behind it, is in [How it works](how-it-works.md).

## Quick start

You need:

- Python 3.12+ and [uv](https://docs.astral.sh/uv/);
- a source of articles, at least one of:
    - FreshRSS with API access enabled: *Settings → Authentication → Allow API access*, then set an *API password*
      in *Profile*;
    - your own list of feeds, the [feed collection](configuration.md#the-feed-collection);
- about 0.5 GB of disk for the model and the database, and no GPU.

Install the command and write the config file:

```sh
git clone https://github.com/fundor333/gazzetta.git && cd gazzetta
uv tool install .   # puts the `gazzetta` command in ~/.local/bin
gazzetta init         # writes config.toml, secrets.toml and feeds.toml in ~/.config/gazzetta/
```

Then give gazzetta a source of articles, or both:

- **FreshRSS**: set `freshrss.url` and `freshrss.username` in `config.toml`, and the API password in `secrets.toml`,
  which only you can read;
- **your own feeds**: `gazzetta feeds import subscriptions.opml` (the export of any feed reader) or
  `gazzetta feeds add URL`, and leave FreshRSS unset.

Then:

```sh
gazzetta doctor                    # check login, sources, model and channels
gazzetta sync --backfill-days 90   # FreshRSS history, to learn from and to evaluate
gazzetta evaluate --tune           # how good is the ranking on your past weeks?
gazzetta recommend --dry-run       # today's picks and their reasons, not stored
```

When the picks look right, schedule `gazzetta run` every morning: [Deployment](deployment.md) shows how with systemd,
cron or Docker.

## Guides

<div class="grid cards" markdown>

-   **[Configuration](configuration.md)**

    ---

    Every setting, environment variables, secrets.

-   **[Commands](commands.md)**

    ---

    Every command and option, exit codes.

-   **[How it works](how-it-works.md)**

    ---

    Signals, score, selection, explanations, feedback.

-   **[Evaluation](evaluation.md)**

    ---

    The backtest, its metrics, tuning the weights, choosing the model.

-   **[Deployment](deployment.md)**

    ---

    Install, scheduling, channel setup, backups, troubleshooting.

-   **[Architecture](architecture.md)**

    ---

    Modules, storage, external services, design decisions.

-   **[Development](development.md)**

    ---

    Setup, tests, conventions, releases, this documentation.

</div>

## Privacy

All data stays in one SQLite file, by default `~/.local/share/gazzetta/gazzetta.sqlite3`. Gazzetta only talks to:

- your FreshRSS and appletune;
- the feeds of your collection;
- your two blogs;
- the pages of the articles it reads;
- Hugging Face, once, to download the embedding model;
- Telegram, if you enable it.

The Telegram token is never written to logs.
