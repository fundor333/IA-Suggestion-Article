# Architecture

## Layers

```
cli.py              Typer commands, Rich output, exit codes
   │
pipeline.py         Gazzetta: the use cases (sync, recommend, deliver, run)
   │
   ├── sources/       FreshRSS, the feed collection, appletune, Hugo and Ghost blogs, page extraction
   ├── profile.py     the interest model
   ├── ranking/       scoring, selection, explanations
   ├── delivery/      channels and their templates
   ├── feedback.py    explicit and implicit feedback, real precision
   ├── evaluation.py  backtest and tuning
   ├── insights.py    interest clusters and top feeds, for `gazzetta profile`
   └── doctor.py      health checks
   │
storage.py  embeddings.py  config.py  models.py  text.py  timeutils.py  http.py  i18n.py
```

The CLI parses options and prints results, nothing else. `pipeline.Gazzetta` wires the storage, the HTTP client, the
embedder and the FreshRSS client together. It takes each of them as an optional constructor argument, which is how the
tests replace them with fakes. The domain objects in `models.py` are plain dataclasses that every layer shares.

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | Settings (pydantic-settings): config file, secrets file, environment, validation. |
| `models.py` | `Feed`, `Item`, `Example`, `Pick`, `Explanation`. |
| `storage.py` | SQLite repository and schema migrations. |
| `embeddings.py` | The `Embedder` protocol, the fastembed and hashing backends, and the vector cache. |
| `text.py` | Canonical URLs, HTML and Markdown to text, the text that gets embedded. |
| `timeutils.py` | UTC timestamps, local days, lenient date parsing. |
| `http.py` | The shared httpx client. |
| `i18n.py` | Italian and English strings of the digests. |
| `sources/freshrss.py` | Google Reader API client. |
| `sources/appletune.py` | Saved links and blogroll. |
| `sources/hugo_blog.py`, `sources/ghost_blog.py` | The owner's posts. |
| `sources/feed_collection.py` | `feeds.toml`: reading and writing it, OPML import, feed discovery, entries turned into items. |
| `sources/extractor.py` | Polite page download and text extraction with trafilatura. |
| `profile.py` | Example weights, sampled negatives, classifier, nearest neighbours, feed affinity. |
| `ranking/scoring.py` | The signals and the score. |
| `ranking/selection.py` | Filters, deduplication, MMR, exploration. |
| `ranking/explain.py` | The reasons of a pick. |
| `delivery/base.py` | The `Deliverer` protocol, `deliver_all` and atomic file writes. |
| `delivery/render.py` | The Jinja2 environment for `templates/`. |
| `delivery/markdown.py`, `web.py`, `freshrss_label.py`, `telegram.py` | The channels. |
| `feedback.py` | Likes and dislikes from the CLI, ignored picks, real precision. |
| `evaluation.py` | Leak-free backtest, baselines, weight tuning. |
| `insights.py` | Interest clusters (k-means and TF-IDF) and top feeds. |
| `doctor.py` | The checks of `gazzetta doctor`. |
| `pipeline.py` | `Gazzetta`, the use cases. |
| `cli.py` | The command line. |

## Storage

Everything lives in one SQLite file, `data_dir/gazzetta.sqlite3`, in WAL mode. The schema is in `storage.MIGRATIONS`.
Each migration runs once, and the database records how far it got in `PRAGMA user_version`. To change the schema,
append a migration; never edit one that has been released.

| Table | Content |
|---|---|
| `feeds` | FreshRSS subscriptions and the feeds of the collection (ids starting with `gazzetta:feed/`): id, title, feed and site URLs, categories. |
| `items` | Every item gazzetta has seen, from FreshRSS or the collection (ids starting with `gazzetta:item/`), kept after FreshRSS purges it. For each: URL and canonical URL, title, text (enriched text included), read and star state, labels, whether the page can be extracted. |
| `examples` | Labelled examples, one per source and canonical URL: polarity, text, date of the signal. |
| `embeddings` | The vector cache, keyed by the SHA-256 of model and text. |
| `picks` | The picks of each day, with score and explanation (JSON). |
| `deliveries` | The outcome of each channel on each day. It is what keeps deliveries from repeating. |
| `state` | Small values: last sync, blogroll, last blog refresh, saved links whose page could not be extracted. |

Times are stored as UTC ISO 8601 strings, and "today" is computed in the configured timezone.

## A daily run

1. **`Gazzetta.sync`**:
    - FreshRSS subscriptions and reading-list items go to `feeds` and `items`, when FreshRSS is configured;
    - the feeds of `feeds.toml` are downloaded, and they and their entries go to `feeds` and `items` too;
    - the starred stream and the dislike label are mirrored into `examples`, so removing a star removes the example;
    - appletune's saved links go to `examples`, and the blogroll to `state`;
    - once a week, your posts go to `examples`;
    - the optional ignored picks go to `examples`.
2. **`Gazzetta.recommend`** runs `candidate_items`, `build_interest_model(as_of=now)`, `score_items`, `_enrich`,
   `select_picks` and `explain`, then `Storage.save_picks`.
3. **`Gazzetta.deliver`** builds a `Digest` from the stored picks, runs `deliver_all` over the enabled channels, and
   records each outcome in `deliveries`.

`build_interest_model` only reads signals given before `as_of`. The backtest calls the same function with past dates,
so it runs the production code with no possible look-ahead.

## External services

| Service | Calls | When |
|---|---|---|
| FreshRSS, at `<url>/api/greader.php` | `accounts/ClientLogin`; `reader/api/0/subscription/list`; `reader/api/0/stream/contents/<stream>` for the reading list, the stars and the labels; `reader/api/0/token` and `reader/api/0/edit-tag` | sync, the FreshRSS label channel |
| appletune | `/api/linksaved/` and `/api/blogrollrow/` (`?format=json`) | sync |
| Hugo blog | `search.json` | sync, weekly |
| Ghost blog | `/rss/`, `/sitemap-posts.xml`, then the posts missing from the feed | sync, weekly |
| Feeds of the collection | each feed URL; for `gazzetta feeds add`, also the page that announces the feed | sync, `gazzetta feeds add` |
| Article sites | the article page | enrichment, saved links without text, `gazzetta feedback` |
| Telegram Bot API | `getMe`, `getChat`, `getChatMember`, `sendMessage` | `doctor`, the Telegram channel |
| Hugging Face | the model files, through fastembed | first use of a model |

Stream requests use `ot` (only items newer than a time), `xt` (exclude a state) and `c` (continuation) to page through
the results.

## Design decisions

- **Local ranking, no LLM.** Nothing about your reading leaves your network, and the daily run costs nothing.
  Embeddings and a linear classifier learn a person's subjects well from a few hundred examples. Every explanation
  comes from the data, none is generated.
- **fastembed on ONNX Runtime, not PyTorch.** A 0.2 GB model and a light install that run on any homelab CPU.
- **SQLite and brute force.** Tens of thousands of 384-number vectors fit in memory, and numpy compares them in
  milliseconds. There is no vector database, no ORM and one file to back up.
- **Percentiles.** The signals have different scales that drift. Ranking them within the day's pool keeps the weights
  meaningful and stable, and lets `evaluate --tune` find them.
- **One function for production and backtest.** `build_interest_model(as_of=…)` makes the backtest leak-free by
  construction.
- **Determinism.** Seeds derived from the date: the same data on the same day gives the same picks, and tests are
  reproducible.
- **Two possible sources, at least one required.** FreshRSS brings read and star state, labels and a long history;
  the feed collection needs nothing but the feeds. `Gazzetta.source_problem()` decides whether gazzetta has something to
  read: FreshRSS is wanted as soon as `freshrss.url` or `freshrss.username` is set, otherwise the collection must have
  at least one feed. `sync`, `run` and `doctor` stop on it with exit code 2. Collected items get ids of their own, so
  the FreshRSS label channel can leave them out.
- **Failures stay local.** A failing source or channel is reported, the others still run, and exit code 1 tells the
  scheduler.
- **Secrets.** They come from `secrets.toml`, kept apart from the config so that the config can be shared or
  versioned, or from the environment. They are kept as `SecretStr`. The HTTP libraries' loggers stay at WARNING
  because the Telegram token is part of the request URL.

## Extending

**A new delivery channel:**

1. add a settings section to `DeliverySettings` in `config.py` and to `data/config.example.toml`;
2. write a class with a `name` and a `deliver(digest) -> str` method that raises on failure (see `delivery/base.py`);
3. register it in `Gazzetta.deliverers()` and in the CLI's `Channel` enum;
4. optionally, add a check to `doctor.py`;
5. add tests to `tests/test_delivery.py`.

**A new source of examples:**

1. add a value to `ExampleSource`, and its weight to `profile.source_weight`;
2. write a fetcher in `sources/` that returns `Example`s;
3. add a step to `Gazzetta.sync` that stores them with `Storage.replace_examples(source, examples)`;
4. if picks should be explained with it, add its strings to `i18n.py`.
