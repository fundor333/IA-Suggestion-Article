# Configuration

Gazzetta reads two TOML files, `config.toml` for the settings and `secrets.toml` for the passwords, and the
environment. `gazzetta init` writes a commented copy of [`config.example.toml`][src/gazzetta/data/config.example.toml]
for you to edit, and a private `secrets.toml` next to it. Every key is optional and has a default, so the files
only need what you change.

A third file, `feeds.toml`, holds the [feed collection](#the-feed-collection): feeds that gazzetta downloads by itself.
The `gazzetta feeds` commands fill it for you, also from an OPML file.

**Where the articles come from.** FreshRSS, the feed collection, or both: at least one of them must be set up, or
`sync`, `run` and `doctor` stop with exit code 2 and `No source of articles`. FreshRSS counts as wanted as soon as
`freshrss.url` or `freshrss.username` is set, and then it must be fully configured. To run on the collection alone,
leave both empty and add at least one feed.

## Where settings come from

**The file.** Gazzetta reads the first of:

1. the `--config`/`-c` option (the file must exist);
2. the `GAZZETTA_CONFIG` environment variable;
3. `~/.config/gazzetta/config.toml`.

Without `--config`, a missing file is not an error: the defaults and the environment are used.

**The secrets file** is `secrets.toml` in the same folder as the config file, wherever that is:
`~/.config/gazzetta/secrets.toml` by default. It has the same layout as the config file, and its values win over it
table by table: `[freshrss]` can have `url` in one file and `api_password` in the other. It is optional as well. See
[Secrets](#secrets).

**The environment** wins over both files. The variable name is `GAZZETTA_` followed by the path of the key in upper
case, with `__` between levels. Lists and tables are written as JSON:

```sh
GAZZETTA_RANKING__DAILY_COUNT=12
GAZZETTA_DELIVERY__WEB__ENABLED=true
GAZZETTA_RANKING__WEIGHTS__SRC=0.75
GAZZETTA_RANKING__EXCLUDE_FEEDS='["feed/42", "Hacker News"]'
```

So, from the lowest priority to the highest: the defaults, `config.toml`, `secrets.toml`, the environment.

An unknown key in either file, a file that is not valid TOML or an invalid value stops every command with exit code 2
and a message that names the key or the file, so typos do not go unnoticed.

## Secrets

Secrets never go in `config.toml`. Put them in `secrets.toml`, next to it:

```toml
[freshrss]
api_password = "..."

[delivery.telegram]
bot_token = "..."
```

| Key | Environment variable | Needed for |
|---|---|---|
| `freshrss.api_password` | `GAZZETTA_FRESHRSS__API_PASSWORD` | everything that talks to FreshRSS. It is the API password from *Profile → API management*, not your login password |
| `delivery.telegram.bot_token` | `GAZZETTA_DELIVERY__TELEGRAM__BOT_TOKEN` | the Telegram channel |

The file is protected in three ways:

- `gazzetta init` writes it from [`secrets.example.toml`][src/gazzetta/data/secrets.example.toml] with permissions 600,
  so only you can read it, and never overwrites it, not even with `--force`;
- `gazzetta doctor` fails when other users can read it;
- git and Docker ignore every file named `secrets.toml`, so one next to a config kept in the repository is neither
  committed nor copied into the image.

The environment variables of the table still work, and they win over the file. Three tools can load them from a
file:

- `uv run --env-file=.env`;
- Docker Compose's `env_file`;
- the systemd unit's `EnvironmentFile`.

Gazzetta keeps secrets as secret values and never writes them to the logs.

## Files and folders

| Setting | Default | Holds |
|---|---|---|
| `data_dir` | `~/.local/share/gazzetta` | `gazzetta.sqlite3`, everything gazzetta knows (see [storage](architecture.md#storage)) |
| `embedding.cache_dir` | `<data_dir>/models` | the downloaded embedding models |
| `sources.feeds.file` | `feeds.toml` next to the config file | the [feed collection](#the-feed-collection) |
| `output_dir` | `<data_dir>/output` | `archive/YYYY-MM-DD.md` from the Markdown channel; `index.html`, `archive/YYYY-MM-DD.html` and `feed.xml` from the web channel |

`~` is expanded in every path.

## The feed collection

The feed collection is a list of feeds that gazzetta downloads by itself, in `feeds.toml` next to `config.toml`
(`~/.config/gazzetta/feeds.toml` by default). It has two uses:

- **the only source**, without FreshRSS: import the OPML export of your feed reader and leave `[freshrss]` empty;
- **next to FreshRSS**, for feeds you want ranked but not in your reader.

At every sync gazzetta downloads each feed, and its entries become candidates like the FreshRSS items: same filters, same
score, same channels.

You do not need to edit the file. The [`gazzetta feeds`](commands.md#gazzetta-feeds) commands manage it. When
`feeds.toml` is a symlink, for example into a dotfiles repository, they rewrite the file it points to and keep the
link:

```sh
gazzetta feeds add https://simonwillison.net/          # a site: gazzetta finds the feed its page announces
gazzetta feeds add https://example.com/feed.xml -c Tech # a feed, with a category for exclude_categories
gazzetta feeds import subscriptions.opml               # every feed of an OPML file; folders become categories
gazzetta feeds list
gazzetta feeds remove https://example.com/feed.xml
```

The file is plain TOML, one `[[feed]]` table per feed, and you can edit it by hand too. Only `url` is required:

```toml
[[feed]]
url = "https://simonwillison.net/atom/everything/"
title = "Simon Willison's Weblog"
categories = ["Tech"]
added = 2026-12-22
```

A few things to know:

- An entry counts as arrived when it was published, so a feed you just added brings its recent entries, not its
  whole backlog.
- There is no read state outside FreshRSS: an entry stays a candidate for `window_hours`, unless it is picked.
- The FreshRSS label channel cannot tag these entries, because they are not in FreshRSS. The other channels get them.
  Without FreshRSS, disable that channel.
- Without FreshRSS there are no stars and no dislike label: positive and negative examples come from appletune,
  your blogs and `gazzetta feedback like/dislike URL`. The negative examples of the classifier are sampled from the
  stored items of the collection. `--backfill-days` has no effect, because a feed only carries its latest entries:
  the history grows one sync at a time.
- A feed that cannot be downloaded is skipped and counted in the sync report. The sync step fails only when none of
  them can be read.
- `exclude_feeds` takes their URL or title, `exclude_categories` their `categories`.

## Reference

### Top level

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `"~/.local/share/gazzetta"` | Database and model cache. |
| `output_dir` | `<data_dir>/output` | Markdown archive and web files. |
| `locale` | `"it"` | Language of the digests and of the reasons given for each pick: `"it"` or `"en"`. |
| `timezone` | `"Europe/Rome"` | IANA name. Decides when a day starts and ends. |
| `log_level` | `"INFO"` | `--verbose` and `--quiet` override it. |
| `user_agent` | `"gazzetta (personal feed recommender)"` | Sent with every HTTP request. |
| `http_timeout` | `20.0` | Seconds per request, except requests to FreshRSS. |

### `[freshrss]`

| Key | Default | Meaning |
|---|---|---|
| `url` | `""` | Base URL of FreshRSS, e.g. `https://rss.example.lan`. Gazzetta calls `<url>/api/greader.php`. |
| `username` | `""` | Your FreshRSS user. |
| `api_password` | `""` | Set it in `secrets.toml`, or with `GAZZETTA_FRESHRSS__API_PASSWORD`. |
| `verify_tls` | `true` | `false` accepts a self-signed certificate. |
| `timeout` | `30.0` | Seconds per request. |
| `page_size` | `1000` | Items per API page, from 1 to 10000. |

FreshRSS only answers once the API is on: tick *Allow API access* in *Settings → Authentication*, then set an API
password in *Profile → API management*.

The whole section is optional when the [feed collection](#the-feed-collection) has feeds: leave `url` and `username`
empty and gazzetta does not contact FreshRSS. Set either of them and FreshRSS becomes required, so a missing password is
reported instead of silently ignored.

### `[sources]`

| Key | Default | Meaning |
|---|---|---|
| `starred_weight` | `0.8` | Weight of a FreshRSS star as a positive example. |
| `like_weight` | `1.0` | Weight of `gazzetta feedback like`. |
| `refresh_blogs_days` | `7` | How often the blogs are read again. `gazzetta sync --refresh-blogs` forces it. |
| `fetch_missing_text` | `true` | Download the page of saved links that have no text. Each URL is tried once, and failures are remembered. |

#### `[sources.feeds]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Download the feeds of the [feed collection](#the-feed-collection) at every sync. |
| `file` | `""` | The collection file. Empty means `feeds.toml` next to the config file. |

#### `[sources.appletune]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Read the saved links and the blogroll. |
| `base_url` | `"https://appletune.fundor333.com"` | Server with `/api/linksaved/` and `/api/blogrollrow/`. |
| `weight` | `1.0` | Weight of a saved link. |

#### `[sources.hugo_blog]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Read your Hugo posts. |
| `search_json_url` | `"https://fundor333.com/search.json"` | Hugo search index: one entry per page with `title`, `content`, `date` and `uri`. |
| `include_sections` | `["post", "micro", "now", "photos", "talk"]` | Sections to keep, by the first segment of the page path. Weeknotes are left out because they are lists of links. |
| `min_chars` | `80` | Pages with less text are ignored. |
| `weight` | `0.5` | Weight of a post. |

#### `[sources.ghost_blog]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Read your Ghost posts. |
| `base_url` | `"https://digitaltearoom.com"` | Ghost site. Gazzetta reads `/rss/` and `/sitemap-posts.xml`, and downloads older posts the feed does not carry. |
| `weight` | `0.5` | Weight of a post. |

### `[embedding]`

| Key | Default | Meaning |
|---|---|---|
| `model` | `"sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"` | Embedding model run by fastembed (see below). |
| `cache_dir` | `<data_dir>/models` | Where models are downloaded. |
| `batch_size` | `64` | Texts embedded per batch. |
| `max_chars` | `1500` | Characters of title and text embedded per article, at least 100. |
| `threads` | ONNX Runtime's choice | CPU threads for the model. |

| Model | Size | Notes |
|---|---|---|
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 384 dimensions, 0.22 GB | default |
| `sentence-transformers/paraphrase-multilingual-mpnet-base-v2` | 768 dimensions, 1 GB | |
| `intfloat/multilingual-e5-large` | 1024 dimensions, 2.2 GB | gazzetta adds the `passage: ` prefix the model expects |
| `hashing` | no download | Lexical fallback, much less accurate. `hashing-256` sets the dimension. |

Vectors are cached in the database per model and text, so a new model embeds everything once. Compare models with
`gazzetta evaluate --model NAME` before switching (see [evaluation](evaluation.md#choosing-the-embedding-model)).

### `[ranking]`

What each knob does is explained in [how it works](how-it-works.md).

| Key | Default | Meaning |
|---|---|---|
| `daily_count` | `10` | Picks per day, from 1 to 100. |
| `window_hours` | `36` | Candidates are the items that reached FreshRSS in the last N hours. The overlap with the previous day keeps a late or skipped run from losing items. Items already picked are never proposed again. |
| `include_read` | `false` | Also propose items you already read in FreshRSS. |
| `max_per_feed` | `2` | At most N picks from the same feed. |
| `mmr_lambda` | `0.7` | Relevance against variety: `1.0` is pure relevance, `0.0` pure variety. |
| `exploration_slots` | `1` | Picks kept for exploration. `0` turns exploration off. |
| `exploration_ranks` | `[10, 30]` | Zero-based `[start, end)` slice of the ranking that exploration picks come from: positions 11 to 30. |
| `knn_k` | `5` | How many of the closest positive examples the similarity signal averages. |
| `half_life_days` | `365` | A signal counts half after this many days, a quarter after twice as many. |
| `negative_ratio` | `10` | Random unsaved FreshRSS items used as negative examples, per positive example. |
| `min_text_chars` | `200` | Items with less text, even after fetching the page, are not proposed. |
| `enrich_top_k` | `50` | Fetch the full page of the best N candidates that only have an excerpt. `0` turns it off. |
| `dedup_threshold` | `0.93` | Cosine similarity at which two items count as the same story. |
| `freshness_tau_hours` | `24` | Freshness is `exp(-age / tau)`: 1 at publication, 0.37 after 24 hours. |
| `dislike_threshold` | `0.6` | Below this similarity to a dislike, there is no penalty. |
| `affinity_prior_strength` | `20` | How many items a feed needs before its own save rate outweighs your average one. |
| `blogroll_bonus` | `0.05` | Added to the save rate of the feeds in your blogroll. |
| `exclude_feeds` | `[]` | Feed ids (`feed/42`), feed URLs or exact feed titles never to propose. |
| `exclude_categories` | `[]` | FreshRSS categories never to propose (case-insensitive). |
| `exclude_links` | `[]` | Article links never to propose, whatever the feed. `"youtube.com"` excludes a domain and its subdomains; an entry with a path, such as `"example.com/sponsored"`, excludes that path and everything below it. |
| `mute_keywords` | `[]` | Items that mention any of these words or phrases are never proposed (whole words, case-insensitive). |

#### `[ranking.weights]`

| Key | Default | Weight of |
|---|---|---|
| `clf` | `1.0` | the classifier |
| `knn` | `1.0` | the similarity to the articles you saved |
| `src` | `0.5` | the feed affinity |
| `fresh` | `0.2` | freshness |
| `neg` | `1.0` | the penalty for resembling a dislike |
| `boost` | `1.0` | the keyword boosts |

See [the score](how-it-works.md#the-score). `gazzetta evaluate --tune` suggests `clf`, `knn`, `src` and `fresh` from
your own history.

#### `[ranking.boost_keywords]`

Words or phrases (whole words, case-insensitive) and the score they add. Negative values demote. With the default
weights a score goes from 0 to 2.7, so `0.2` is a nudge and `1.0` almost decides:

```toml
[ranking.boost_keywords]
"python" = 0.2
"home assistant" = 0.3
"crypto" = -0.3
```

### `[delivery]`

| Key | Default | Meaning |
|---|---|---|
| `catch_up_missed_days` | `false` | When `gazzetta run` was skipped for some days, pick and deliver each missed day too, oldest first, before today. See [`gazzetta run`](commands.md#gazzetta-run). |

### `[delivery.markdown]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Write `<output_dir>/archive/YYYY-MM-DD.md`. |

### `[delivery.web]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Write `index.html`, `archive/YYYY-MM-DD.html` and `feed.xml` in `output_dir`. |
| `base_url` | `""` | Public URL where `output_dir` is served. It gives the feed absolute links, and lets gazzetta recognise its own feed if you subscribe to it. |
| `feed_days` | `7` | Days of picks in `feed.xml`. |
| `title` | `"Gazzetta"` | Title of the digest, in every channel. |

### `[delivery.freshrss_label]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Tag the picks in FreshRSS. |
| `label` | `"Gazzetta"` | The label. |
| `retention_days` | `7` | At each delivery, the label is removed from picks older than this. |

### `[delivery.telegram]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Send the digest to a Telegram chat. |
| `bot_token` | `""` | Set it in `secrets.toml`, or with `GAZZETTA_DELIVERY__TELEGRAM__BOT_TOKEN`. |
| `chat_id` | `""` | Your chat with the bot, or a group or channel where it can post: see [Telegram](deployment.md#telegram). Channel and supergroup ids start with `-100`. |
| `api_url` | `"https://api.telegram.org"` | Change it only for a self-hosted Bot API server. |

### `[feedback]`

| Key | Default | Meaning |
|---|---|---|
| `dislike_label` | `"Non fa per me"` | FreshRSS label that marks an item as not for you. `""` turns it off. |
| `dislike_weight` | `2.0` | Weight of a dislike, from the label or from `gazzetta feedback dislike`. |
| `implicit_negatives` | `false` | Treat picks you neither saved, starred nor liked as weak negative examples. |
| `implicit_negative_after_days` | `7` | Days to wait before a pick counts as ignored. |
| `implicit_negative_weight` | `0.3` | Weight of an ignored pick. |

## Without appletune or these blogs

The defaults point at the author's own sites. To use gazzetta for yourself:

- set `sources.appletune.enabled`, `sources.hugo_blog.enabled` and `sources.ghost_blog.enabled` to `false`, or point
  the blog sources at your own Hugo `search.json` or Ghost site;
- star the articles you like in FreshRSS, or use `gazzetta feedback like URL`. Both are positive examples.

The classifier starts once there are at least five positive and five negative examples. Until then gazzetta ranks by
similarity, feed affinity and freshness. `gazzetta evaluate` needs appletune, because it checks the ranking against the
links you saved there.

[src/gazzetta/data/config.example.toml]: https://github.com/fundor333/gazzetta/blob/main/src/gazzetta/data/config.example.toml
[src/gazzetta/data/secrets.example.toml]: https://github.com/fundor333/gazzetta/blob/main/src/gazzetta/data/secrets.example.toml
