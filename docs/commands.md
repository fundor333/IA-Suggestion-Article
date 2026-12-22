# Commands

```
gazzetta [--config PATH] [--verbose | --quiet] COMMAND [OPTIONS]
```

| Global option | Meaning |
|---|---|
| `-c`, `--config PATH` | Config file. Default: `$GAZZETTA_CONFIG`, then `~/.config/gazzetta/config.toml`. |
| `-v`, `--verbose` | Debug logging. |
| `-q`, `--quiet` | Only warnings and errors. |
| `--version` | Print the version and exit. |

Results go to standard output, logs and errors to standard error. Every command has `--help`. Dates are written
`YYYY-MM-DD`, and "today" is the date in the configured `timezone`. From a checkout, use `uv run gazzetta …` or the
`make` targets.

**Exit codes**, for schedulers and monitoring:

| Code | Meaning |
|---|---|
| `0` | Everything went fine. |
| `1` | Something partially failed: a source or a channel, nothing to pick or to deliver, a failed `doctor` check. |
| `2` | Configuration error: an invalid config or feeds file or value, FreshRSS half configured, or no source of articles at all (neither FreshRSS nor a feed collection). |

## `gazzetta init`

```
gazzetta init [--force]
```

It does four things:

- writes the commented config template to the config path, unless a file is already there (`--force` overwrites it);
- writes the secrets template to `secrets.toml` in the same folder, readable only by you (permissions 600), unless a
  file is already there. `--force` never overwrites it;
- creates `data_dir` and `output_dir`;
- writes an empty feed collection, `feeds.toml`, unless a file is already there;
- prints the next steps.

## `gazzetta doctor`

```
gazzetta doctor [--skip-model]
```

Checks everything and prints `ok`, `fail` or `skip` (feature disabled) for each check. It exits with 1 when a check
fails.

| Check | What it does |
|---|---|
| data folder, output folder | creates them if needed and writes a test file |
| database | opens it, applying migrations; shows the schema version, the number of items and the newest one |
| secrets file | `secrets.toml` next to the config: fails when other users can read it, and is fine when it is missing |
| freshrss | logs in and counts the subscriptions. `skip` when FreshRSS is not set up and the feed collection has feeds; fails when neither source is set up, or when the FreshRSS label channel is on without FreshRSS |
| appletune | reads the blogroll |
| fundor333.com | reads `search.json` |
| ghost blog | reads the RSS feed |
| feed collection | reads `feeds.toml` and counts its feeds; fine when the file is missing |
| embedding model | loads the model, downloading it the first time, and embeds a sentence. `--skip-model` skips this. |
| telegram | calls `getMe` with the token and `getChat` with `chat_id`; in a group or channel, also `getChatMember`, to check that the bot is a member and, in a channel, an administrator allowed to post. Fails when `chat_id` is empty, when the chat is not found (suggesting the `-100` prefix of channel ids when it is missing), or when the bot cannot post |
| web | shows where the files go and the public URL |

## `gazzetta sync`

```
gazzetta sync [--backfill-days N] [--refresh-blogs]
```

Copies new data into the local database in five independent steps. A step that fails is reported and the others
still run.

1. **FreshRSS**: subscriptions, items, stars and the dislike label. Skipped when FreshRSS is not set up and the feed
   collection has feeds.
    - The first sync fetches the last `window_hours`.
    - Later syncs fetch everything since the previous one (with an hour of margin), and the whole `window_hours` again
      so that read and star states stay current.
    - `--backfill-days N` fetches the last N days instead. That history gives the model its negative examples and the
      feed statistics, and it is what `evaluate` replays.
2. **Feed collection**: every feed of `feeds.toml` (see [`gazzetta feeds`](#gazzetta-feeds)). A feed that cannot be read
   is skipped and counted; the step fails only when none can be read.
3. **appletune**: the saved links and the blogroll. Saved links without text get their page downloaded
   (`sources.fetch_missing_text`).
4. **Blogs**: your posts, every `sources.refresh_blogs_days` days, or now with `--refresh-blogs`.
5. **Feedback**: the optional ignored-pick negatives (`feedback.implicit_negatives`).

Items stay in gazzetta's database after FreshRSS purges them. The command prints how many feeds, items, stars, dislikes,
saved links, blogroll entries, posts, collected feeds and entries, and ignored picks it stored. It exits with 1 when a
step failed. It exits with 2, before syncing, when there is no source of articles (neither FreshRSS nor a feed
collection with feeds), or when FreshRSS is only half configured.

## `gazzetta recommend`

```
gazzetta recommend [--date YYYY-MM-DD] [--count N] [--dry-run] [--scores]
```

Chooses the picks of the day, today by default, and stores them in place of any picks already stored for that day.
It prints them with their score and their reasons.

| Option | Meaning |
|---|---|
| `-d`, `--date` | A past day uses the items that had arrived by its end and the feedback given before it. |
| `-n`, `--count` | How many picks. Default: `ranking.daily_count`. |
| `--dry-run` | Show the picks without storing them. Downloaded pages and computed vectors are still cached. |
| `--scores` | Also show each pick's signals: `clf`, `knn`, `src`, `fresh`, `neg`, `boost` (see [the signals](how-it-works.md#the-signals)). |

Picks of other days are never proposed again. The command exits with 1 when nothing could be picked, which usually
means `gazzetta sync` has not run.

If you choose again a day that was already delivered, `deliver` skips the channels that already succeeded: use
`gazzetta deliver --force` to send the new picks.

## `gazzetta deliver`

```
gazzetta deliver [--date YYYY-MM-DD] [--channel NAME]... [--force]
```

Sends the stored picks of the day to the enabled channels: `markdown`, `web`, `freshrss_label` and `telegram`.
Each channel delivers a day once: a channel that already succeeded shows as `skipped`. A channel that fails does not
stop the others.

| Option | Meaning |
|---|---|
| `-d`, `--date` | The day to deliver. Default: today. |
| `-C`, `--channel` | Only this channel; repeat the option for more. A channel disabled in the config is reported and ignored. |
| `--force` | Deliver again to channels that already succeeded. |

It exits with 1 when:

- no picks are stored for the day;
- no requested channel is enabled;
- a channel failed.

## `gazzetta run`

```
gazzetta run [--skip-sync] [--count N] [--force]
```

The daily job runs three steps:

1. `sync`;
2. `recommend` for today, unless today's picks are already stored;
3. `deliver`.

Running it again on the same day sends nothing new: the picks are reused, the channels that succeeded are skipped, and
a channel that failed is tried again.

With [`delivery.catch_up_missed_days`](configuration.md#delivery) set to `true`, a run that comes after some days
without one first picks and delivers each missed day, oldest first, then today. The missed days are the ones between
the last day that has picks and today: none when today already has picks, or when nothing was ever picked. Each
missed day gets its own articles, from the items that arrived in the `window_hours` before that day ended, so the
sync must have their items: FreshRSS keeps them, and the sync fetches everything since the previous one. A missed day
with nothing to pick is reported and skipped, and it is not a failure. Every channel receives each missed day: on
Telegram that is one message per day.

| Option | Meaning |
|---|---|
| `--skip-sync` | Use the data already stored. |
| `-n`, `--count` | How many picks, when picking. |
| `--force` | Pick again and deliver again to every channel. |

It exits with 1 when a sync step or a channel failed, or when nothing could be picked. It exits with 2 when there is
no source of articles, or FreshRSS is half configured, unless you pass `--skip-sync`.

## `gazzetta reset`

```
gazzetta reset [--until D] [--all] [--yes]
```

Makes gazzetta forget what it did, so that the next `run` picks and delivers those days again. It asks for
confirmation first; `--yes` skips the question.

| Command | What is forgotten |
|---|---|
| `gazzetta reset` | the picks and the delivery log of every day |
| `gazzetta reset --until D` | the picks and the delivery log of every day up to `D` included |
| `gazzetta reset --all` | everything in the database, as on a new install: items, feeds, likes and dislikes, embedding cache and sync state |
| `gazzetta reset --all --until D` | the picks and deliveries up to `D`, the items crawled up to the end of `D` (except those picked on a later day) and the likes and dislikes given until then |

Without `--all` the history of items and your feedback stay, so the model is unchanged. With `--all` the items that
FreshRSS has already purged are gone for good: back up the database first (see
[Upgrades, backups and disk](deployment.md#upgrades-backups-and-disk)), and run `gazzetta sync --backfill-days 90` afterwards to fill it again. The saved links,
blog posts, stars and the dislike label are copies of other sources: the next sync brings them back, so remove them
at the source.

When the FreshRSS label channel is on, the label is removed from the forgotten picks that may still carry it, since
no later delivery would clean them up. If FreshRSS cannot be reached, the reset still happens, and it exits with 1.

Files already written are left alone: the Markdown archive and the day pages of forgotten days stay in `output_dir`
until you delete them, and the next web delivery rewrites `index.html` and `feed.xml` without them.

## `gazzetta feedback`

```
gazzetta feedback like URL
gazzetta feedback dislike URL
```

Records an explicit like (weight `sources.like_weight`) or dislike (weight `feedback.dislike_weight`). The text comes
from FreshRSS when gazzetta has the article, otherwise from the page. Liking a URL removes an earlier dislike of it, and
the other way round. It exits with 1 for an invalid URL.

You can give the same feedback without the terminal: save the article to appletune, star it in FreshRSS, or tag it
with the dislike label.

## `gazzetta feeds`

```
gazzetta feeds add URL [--title TITLE] [--category NAME]... [--no-check]
gazzetta feeds import FILE [--category NAME]... [--check]
gazzetta feeds remove URL_OR_TITLE
gazzetta feeds list
```

Manages the [feed collection](configuration.md#the-feed-collection), `feeds.toml` next to the config file: feeds that
gazzetta downloads by itself at every sync, as the only source or next to FreshRSS.

- `add` downloads the URL. If it is an RSS or Atom feed, it is added with its title. If it is a web page, gazzetta adds
  the feed the page announces (`<link rel="alternate">`). The URL may omit `https://`.
- `import` adds every feed of an OPML file, the export format of FreshRSS and most feed readers. The folders a feed
  sits in, and its `category` attribute, become its categories; its `title` (or `text`) becomes its title. Feeds
  already in the collection are skipped, so importing again is safe.
- `remove` takes the feed URL, in any form that points to the same address, or its exact title, case-insensitive.
  Items already stored stay in the database.
- `list` shows title, URL, categories and the day each feed was added.

| Option of `add` | Meaning |
|---|---|
| `-t`, `--title` | Title to show instead of the feed's own. |
| `-c`, `--category` | A category, as matched by `exclude_categories`. Repeat it for more. |
| `--no-check` | Add the URL as it is, without downloading it. It must then be an absolute feed URL. |

| Option of `import` | Meaning |
|---|---|
| `-c`, `--category` | A category added to every imported feed. Repeat it for more. |
| `--check` | Download every feed first and leave out the ones that cannot be read; a missing title is taken from the feed. Slower, one request per feed. |

`add` exits with 1 when the URL cannot be downloaded or has no feed; adding a feed that is already there is not an
error. `import` exits with 1 when the file cannot be read, is not OPML or has no feeds, and with `--check` when some
feeds were left out. `remove` exits with 1 when no feed matches. A `feeds.toml` that is not valid exits with 2.

## `gazzetta evaluate`

```
gazzetta evaluate [--days 56] [--until YYYY-MM-DD] [--k N] [--horizon 14] [--tune] [--model NAME]
```

Replays the ranking on your history. See [evaluation](evaluation.md).

| Option | Default | Meaning |
|---|---|---|
| `--days` | `56` | Length of the window, at least 7 days. |
| `--until` | yesterday | Last day of the window. |
| `--k` | `ranking.daily_count` | Picks per day that are judged. |
| `--horizon` | `14` | Days within which a save still counts for an item. |
| `--tune` | off | Search the best weights and print a `[ranking.weights]` block. |
| `--model` | `embedding.model` | Embedding model to try instead of the configured one. |

It exits with 1 when no day of the window has an item you later saved.

## `gazzetta profile`

```
gazzetta profile [--clusters 8] [--days 30]
```

What gazzetta has learned:

- how many FreshRSS items it holds, and from which dates;
- the labelled examples, by source;
- up to 15 feeds you saved from, ordered by affinity;
- your interests in `--clusters` groups (k-means on the positive examples), each with its keywords and a few example
  titles;
- the real precision of the picks of the last `--days` days: how many you then saved, starred or liked.
