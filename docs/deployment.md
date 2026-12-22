# Deployment and operations

Gazzetta is a command that runs once a day and exits. It needs:

- network access to its sources of articles: your FreshRSS, the feeds of the
  [feed collection](configuration.md#the-feed-collection), or both;
- about 0.5 GB of disk;
- no GPU.

It runs on Linux and macOS.

## Install

**With uv**, outside Docker:

```sh
git clone <repository> ~/src/gazzetta
uv tool install ~/src/gazzetta    # puts the gazzetta command in ~/.local/bin
gazzetta init                     # writes config.toml and secrets.toml in ~/.config/gazzetta/
```

To update: `git -C ~/src/gazzetta pull && uv tool install --reinstall ~/src/gazzetta`.

**With Docker.** The image runs as an unprivileged user (uid 1000), and [`compose.yaml`][compose.yaml] mounts:

| Path in the container | Content |
|---|---|
| `/config/config.toml` | your config, read-only (`GAZZETTA_CONFIG` points to it) |
| `/config/secrets.toml` | optional: your secrets, read-only, if you uncomment its line |
| `/data` | database and models, in the `gazzetta-data` volume (`GAZZETTA_DATA_DIR`) |
| `/output` | Markdown and web files, from `./output` (`GAZZETTA_OUTPUT_DIR`) |

```sh
cp src/gazzetta/data/config.example.toml config.toml    # then edit it
cp .env.example .env                                  # then fill in the secrets (or use secrets.toml)
docker compose build
docker compose run --rm gazzetta doctor
```

Three things to know with Docker:

- The environment variables of the image win over `data_dir` and `output_dir` in the config.
- Folders you mount from the host, such as `./output`, must be writable by uid 1000.
- `/config` is read-only, so the [feed collection](configuration.md#the-feed-collection) cannot sit next to the
  config. Set `sources.feeds.file = "/data/feeds.toml"`, then manage it with
  `docker compose run --rm gazzetta feeds add URL`.

## Secrets

`gazzetta init` creates `~/.config/gazzetta/secrets.toml`, readable only by you. Write the FreshRSS API password in it
(if you use FreshRSS) and, if you use Telegram, the bot token:

```toml
# ~/.config/gazzetta/secrets.toml
[freshrss]
api_password = "..."

[delivery.telegram]
bot_token = "..."
```

Gazzetta reads it by itself, so systemd, cron and a manual run need nothing else. If you write the file by hand, run
`chmod 600 ~/.config/gazzetta/secrets.toml`: `gazzetta doctor` fails when other users can read it.

**Environment variables** work as well, and win over the file. The systemd unit loads them from
`~/.config/gazzetta/gazzetta.env` when that file exists, and [`deploy/crontab.example`][deploy/crontab.example] shows how
to load it from cron. Keep it `chmod 600` too:

```sh
# ~/.config/gazzetta/gazzetta.env
GAZZETTA_FRESHRSS__API_PASSWORD=...
GAZZETTA_DELIVERY__TELEGRAM__BOT_TOKEN=...
```

**With Docker Compose**, put the same lines in `.env`, next to `compose.yaml`. To use a secrets file instead:

1. create `secrets.toml` next to `config.toml`, before starting the container: when the source of a mount is
   missing, Docker creates a folder in its place;
2. make it readable by the container's user, uid 1000. With `chmod 600`, the file must belong to uid 1000;
3. uncomment its line in `compose.yaml`. The container reads `/config/secrets.toml`, next to `GAZZETTA_CONFIG`.

## Schedule the daily run

Run it before you start reading. The examples run at 05:30.

**systemd user timer** (Linux), with [`deploy/gazzetta.service`][deploy/gazzetta.service] and
[`deploy/gazzetta.timer`][deploy/gazzetta.timer]:

```sh
mkdir -p ~/.config/systemd/user
cp deploy/gazzetta.service deploy/gazzetta.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gazzetta.timer
loginctl enable-linger "$USER"           # run even when you are not logged in
systemctl --user start gazzetta.service    # try it now
journalctl --user -u gazzetta.service      # read the logs
```

With `Persistent=true`, a morning missed because the machine was off runs at the next boot.

**cron.** [`deploy/crontab.example`][deploy/crontab.example] has three variants: the `uv tool` install, a checkout,
and Docker Compose. The logs go to `~/.local/state/gazzetta.log`, and that folder must exist.

**Docker Compose** alone:

```
30 5 * * *  cd /opt/gazzetta && docker compose run --rm gazzetta -q run
```

A failure exits with 1 (partial) or 2 (configuration), and systemd marks the unit as failed. The
[commands](commands.md) page lists the exit codes.

## Channels

### Web page and Atom feed

Enable `[delivery.web]`, serve `output_dir` with your web server, and set `base_url` to its public URL. With nginx:

```nginx
location /gazzetta/ {
    alias /home/you/.local/share/gazzetta/output/;
}
```

The URL in `base_url` would then be `https://your.host/gazzetta/`. The output has three parts:

- `index.html` shows the latest picks and links to the last 60 days with picks;
- `archive/` keeps one page per day;
- `feed.xml` holds the last `feed_days` days.

Files are replaced atomically, so the server never serves half a page.

You can subscribe to `feed.xml` in FreshRSS: gazzetta recognises its own feed at `<base_url>/feed.xml` and never ranks
it. If you subscribe through another address, add it to `ranking.exclude_feeds`.

### FreshRSS label

Enable `[delivery.freshrss_label]`: the picks get the `Gazzetta` label in FreshRSS, and in every app that syncs with it.
At each delivery, the label goes away from picks older than `retention_days`. The channel uses the same API password as
the sync.

### Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and put its token in `GAZZETTA_DELIVERY__TELEGRAM__BOT_TOKEN`.
2. Send any message to the bot. To post in a channel instead, add the bot to it as an administrator allowed to post
   messages.
3. Open `https://api.telegram.org/bot<token>/getUpdates` and copy the chat id into `delivery.telegram.chat_id`:
   `message.chat.id` for a private chat, `my_chat_member.chat.id` or `channel_post.chat.id` for a channel. Copy it
   whole: channel and supergroup ids start with `-100`.
4. `gazzetta doctor` checks the token, finds the chat and, in a group or channel, checks that the bot can post there.
   `gazzetta deliver --channel telegram` sends today's picks.

The digest is split into as few messages as Telegram's 4096-character limit allows, with link previews off.

## Upgrades, backups and disk

- **Upgrades.** A new version migrates the database schema the first time it opens it.
- **Backups.** Everything that matters is in `data_dir/gazzetta.sqlite3`. Back it up with
  `sqlite3 gazzetta.sqlite3 ".backup gazzetta-backup.sqlite3"`, or copy it while gazzetta is not running. The `models/`
  folder can be downloaded again.
- **Disk.** The database grows with the items of your sources, because items are never deleted, and with the vectors of
  every model you try. `gazzetta reset --all --until D` drops the items older than a date (see
  [`gazzetta reset`](commands.md#gazzetta-reset)).
- **Moving.** Copy the database and the config folder (`config.toml`, `secrets.toml`, `feeds.toml`) to the new host.

## Troubleshooting

Start with `gazzetta doctor`, then rerun the failing command with `-v` for debug logs.

| Symptom | What to check |
|---|---|
| `FreshRSS refused the login` | API access is enabled in FreshRSS. `freshrss.api_password` in `secrets.toml` (or `GAZZETTA_FRESHRSS__API_PASSWORD`) is the API password, not the login one. `freshrss.username` is right. |
| `FreshRSS is not configured` (exit 2) | You set `freshrss.url` or `freshrss.username`, so gazzetta wants FreshRSS: `freshrss.url`, `freshrss.username` and the password must all be set where gazzetta runs. Cron and systemd do not read your shell profile. To run on the feed collection alone, leave both empty. |
| `No source of articles` (exit 2) | Neither FreshRSS nor the feed collection is set up. Configure FreshRSS, or add feeds with `gazzetta feeds add URL` or `gazzetta feeds import FILE`. Check that `feeds.toml` is the file gazzetta reads: `gazzetta feeds list` prints its path. |
| `feed collection: none of the N feeds could be read` | Every feed of `feeds.toml` failed to download or is not RSS/Atom. Run `gazzetta -v sync` to see each error. |
| `freshrss` fails in doctor with `delivery.freshrss_label is enabled` | The FreshRSS label channel needs FreshRSS. Disable it when you run on the feed collection alone. |
| TLS errors with a self-signed certificate | Set `freshrss.verify_tls = false`. |
| `No candidate items … run gazzetta sync first?` | The sync ran and fetched items. Check `window_hours` and `timezone`. |
| `No picks` | Everything was filtered out: items already read (`include_read`), excluded feeds, or text shorter than `min_text_chars`. |
| `Not enough examples to train the classifier` | Fewer than 5 positive or 5 negative examples. Sync appletune and the stars, and some FreshRSS history. |
| `telegram` fails with `chat not found` | The bot cannot see that chat. Write to the bot first, or add it to the group or channel. A channel or supergroup id starts with `-100`: the error suggests the full id when the prefix is missing. |
| `telegram` fails with `cannot post` or `not a member` | Add the bot to the group, or make it a channel administrator allowed to post messages. |
| `embedding model` fails | The first run downloads the model from Hugging Face. Later runs work offline. |

[compose.yaml]: https://github.com/fundor333/gazzetta/blob/main/compose.yaml
[deploy/gazzetta.service]: https://github.com/fundor333/gazzetta/blob/main/deploy/gazzetta.service
[deploy/gazzetta.timer]: https://github.com/fundor333/gazzetta/blob/main/deploy/gazzetta.timer
[deploy/crontab.example]: https://github.com/fundor333/gazzetta/blob/main/deploy/crontab.example
