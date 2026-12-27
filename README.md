# Instagram Reels to Telegram Bot

[![CI](https://github.com/sombra2/social-network-archive-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/sombra2/social-network-archive-bot/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Monitors a list of Instagram accounts for new **Reels**, downloads the video with `yt-dlp`, converts non-H.264 streams (such as VP9) to Telegram-ready H.264/AAC MP4 with `ffmpeg`, and uploads them to your Telegram group with the caption:

```text
👤 @accounthandle
🔗 https://www.instagram.com/reel/<shortcode>/
```

---

## Features

- **First-run friendly**: When an account has never been seen before, downloads and posts only its **latest** Reel.
- **Pinned-reel safe**: Orders Reels chronologically by Instagram's numeric media ID (`pk`), so old pinned Reels do not shadow newly published Reels.
- **Dual-mode Instagram fetching**: Extracts Reels from SSR Relay payloads when available anonymously, and seamlessly queries Instagram's authenticated GraphQL endpoint (`PolarisProfileReelsTabContentQuery` with automatic `doc_id` discovery) when `cookies.txt` is provided.
- **Login-wall & rate-limit protection**: Detects `/accounts/login/` redirects immediately and trips an early circuit breaker after 2 consecutive login walls to prevent IP rate-limit escalation.
- **Easy account management & direct link posting**:
  - Edit `accounts.txt` directly,
  - Use the CLI (`python bot.py add @handle`, `remove`, `list`), or
  - Message your bot directly on Telegram (`/add`, `/remove`, `/list`, `/check`) **or paste any Instagram Reel/Post URL** to download and post it immediately to the channel (with Telegram error reporting and duplicate prevention if you later subscribe to that account).
- **Owner-only access**: Interactive Telegram commands and pasted links strictly enforce `TELEGRAM_ADMIN_IDS` so the bot listens only to you.
- **Telegram-ready video**: Probes streams with `ffprobe`, downloads and transcodes inside a local temp directory (avoiding cloud-sync `ETIMEDOUT` muxing stalls on OneDrive/FileProvider), converts VP9/AV1 to H.264/AAC (`+faststart`) for smooth playback on iOS/Android/Desktop, automatically selects smaller streams via `filesize_approx`/bitrate or runs two-pass `ffmpeg` compression to stay under Telegram's `MAX_VIDEO_MB` (`49 MB`) limit, and deletes temporary files after upload.
- **GitHub-ready**: Includes CI (`ruff` + `pytest`), an optional scheduled GitHub Actions workflow, Dependabot config, issue/PR templates, and a `Dockerfile`.

---

## Example Accounts Template

[`accounts.txt.example`](accounts.txt.example) comes pre-filled with sample handles (copy it to `accounts.txt` on a fresh clone; your local `accounts.txt` and `data/state.json` are gitignored so runtime updates never dirty Git):

- `@gormtheold25`
- `@alimcforever`
- `@pissedmagistus`
- `@perfectunion`
- `@senex__official`
- `@lordcatherinethegreat`
- `@lemme_draw_you`
- `@pano.dime`

---

## Quick Start (Local)

### 1. Prerequisites

- **Python 3.11+**
- **ffmpeg / ffprobe** (recommended for merging/transcoding to H.264 MP4):
  ```bash
  # macOS
  brew install ffmpeg
  # Ubuntu / Debian
  sudo apt install ffmpeg
  ```

### 2. Install

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure Telegram Credentials

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the bot token.
2. Add the bot to your target Telegram group (make it admin if the group restricts bot posting).
3. Find the group `chat_id` (usually a negative number like `-1001234567890`). You can send a message in the group and inspect `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates`, or use a bot like `@RawDataBot`.
4. Copy `.env.example` to `.env` and `accounts.txt.example` to `accounts.txt`, then fill in your credentials:

```bash
cp .env.example .env
cp accounts.txt.example accounts.txt
```

```env
TELEGRAM_BOT_TOKEN=123456789:ABC...
TELEGRAM_CHAT_ID=-1001234567890
TELEGRAM_ADMIN_IDS=123456789
```

> **Tip:** To find your numeric `TELEGRAM_ADMIN_IDS`, send `/start` to your bot on Telegram and run `python bot.py whoami`.

Verify your setup:

```bash
python bot.py verify
```

### 4. Run

Run a dry-run first (fetches latest Reels without downloading or sending to Telegram):

```bash
python bot.py check --dry-run
```

Run a real one-shot check (great for `cron` or `launchd`):

```bash
python bot.py check
```

Or run the always-on Telegram owner listener (`listen`) alongside `cron`, or the all-in-one daemon (`run` using `CHECK_SCHEDULE_HOURS` or `CHECK_INTERVAL_MINUTES`):

```bash
python bot.py listen   # 24/7 owner-only Telegram listener (for launchd)
python bot.py run      # Combined scheduled sweeps + Telegram listener
```

---

## Running on Cron or macOS `launchd` (Recommended)

Running `bot.py check` on a schedule is more reliable than keeping a long-lived Python daemon running—each invocation starts fresh, acquires a non-blocking lock (`data/state.lock`) so overlapping runs never collide, processes any queued Telegram `/add`, `/remove`, or `/list` commands sent since the last run, checks all accounts, and exits cleanly.

### Option A: `cron` (macOS / Linux)

Use the included cron-safe wrapper [`scripts/run_check.sh`](scripts/run_check.sh) (which ensures Homebrew `ffmpeg`/`ffprobe` are on `PATH` and logs to `logs/cron.log`):

```bash
crontab -e
```

Add a line to run hourly during daytime hours (recommended to avoid Instagram rate limits; replace `/path/to/ig-reels-telegram-bot` with your repo path):

```cron
0 8-21 * * * /path/to/ig-reels-telegram-bot/scripts/run_check.sh
```

> Pass `--no-commands` if you do not want `check` to drain queued Telegram commands (`scripts/run_check.sh --no-commands`).
>
> **macOS note:** If the repository lives inside a TCC-protected cloud folder such as `~/Library/CloudStorage/OneDrive-Personal/...`, grant **Full Disk Access** to `/usr/sbin/cron` in **System Settings → Privacy & Security → Full Disk Access** so `cron` is permitted to execute scripts there. Downloads and `ffmpeg` transcoding automatically run in the local system temp directory (`/tmp`) so cloud file providers do not lock or time out MP4 `faststart` writes.

### Option B: macOS `launchd` (Survives Mac Sleep/Wake)

1. Copy [`deploy/com.igreels.bot.plist.example`](deploy/com.igreels.bot.plist.example) to `~/Library/LaunchAgents/com.igreels.bot.plist` and replace `/PATH/TO/ig-reels-telegram-bot` with your actual path.
2. Load it:
   ```bash
   launchctl load ~/Library/LaunchAgents/com.igreels.bot.plist
   ```

### Option C: Always-On Telegram Listener + Scheduled `cron` Sweeps

Run scheduled sweeps via `cron` (`0 8,16,20 * * *`) while keeping the bot always listening to your Telegram messages:

1. Set `TELEGRAM_ADMIN_IDS=<your_user_id>` in `.env`.
2. **If the repo is in a `CloudStorage`/OneDrive folder** (where macOS blocks `launchd` from accessing files without granting Full Disk Access to `/bin/bash`), use the cron watchdog [`scripts/ensure_listener.sh`](scripts/ensure_listener.sh) alongside your sweep schedule:
   ```cron
   0 8,16,20 * * * /path/to/ig-reels-telegram-bot/scripts/run_check.sh
   * * * * * /path/to/ig-reels-telegram-bot/scripts/ensure_listener.sh
   ```
   `ensure_listener.sh` checks `data/listener.pid` in milliseconds and starts/restarts `bot.py listen` in the background if it is not running (inheriting `cron`'s Full Disk Access).
3. **If the repo is in a normal local directory** (e.g. `~/Developer/...`), you can alternatively use macOS `launchd` with [`deploy/com.igreels.bot.listener.plist.example`](deploy/com.igreels.bot.listener.plist.example):
   ```bash
   launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.igreels.bot.listener.plist
   ```

`StateStore` uses `fcntl` file locking so the listener and `cron` sweeps safely share `data/state.json` without overwriting each other or re-posting a Reel you already sent via a pasted link.

---

## Managing Accounts & Pasting Links

### Via CLI

```bash
python bot.py add @newaccount
python bot.py add https://www.instagram.com/anotheraccount/reels/
python bot.py remove @oldaccount
python bot.py list
```

### Via Telegram (Owner-Only via `TELEGRAM_ADMIN_IDS`)

Message your bot privately (or in the configured group — only `TELEGRAM_ADMIN_IDS` are accepted):

- `/add @handle1 @handle2` — follow account(s) (processed immediately in `listen`/`run` mode, or at the start of the next `cron` run)
- `/remove @handle` — stop following an account
- `/list` — list all followed accounts and their last posted Reel
- `/check` — trigger an immediate sweep across all followed accounts
- `/help` — show command help
- `/skip` — post the currently pending link without a custom caption (or reply `-`)
- `/cancel` — cancel a pending link prompt
- **Paste any Instagram Reel/Share/Post URL** (e.g. `https://www.instagram.com/reel/.../`, `/share/...`, or `/p/.../`) — resolves `/share/` redirects, asks you for an optional caption, downloads and converts if needed, posts to `TELEGRAM_CHAT_ID` as:
  ```text
  your caption
  👤 @accounthandle
  🔗 https://www.instagram.com/reel/<shortcode>/
  ```
  (or without the first line if you send `/skip` / `-`), reports status or errors in Telegram, and records the Reel ID in `data/state.json` so subscribing to that account afterward will not re-post the same Reel.

---

## Note on Login Walls & Restricted Accounts (`cookies.txt`)

Instagram allows anonymous access to some public profiles temporarily, **but** age-gated/sensitive accounts, datacenter IPs, and IPs polling frequently are routinely redirected to `/accounts/login/` (`is_from_rle`).

If accounts log warnings such as *"redirected to Instagram login wall"* or *"login-walled, age-gated, private, or does not exist"*:

1. Log in to Instagram in your browser (ideally using a dedicated/secondary account) and export Netscape-format cookies (for example with *Get cookies.txt LOCALLY*).
2. Save the file as `cookies.txt` in the project root (gitignored by default) or set `IG_COOKIES_FILE=/path/to/cookies.txt` in `.env`.
3. With `cookies.txt` present, the bot automatically resolves each profile's `profile_id` and fetches Reels via Instagram's GraphQL endpoint (auto-discovering the active `doc_id` from page bundles if Meta rotates it).

---

## Running on GitHub Actions (Optional)

This repository includes [`.github/workflows/check-reels.yml`](.github/workflows/check-reels.yml), which can run on a 30-minute cron schedule and commit `data/state.json` updates back to the repo:

1. Push this project to GitHub.
2. Under **Settings → Secrets and variables → Actions**:
   - Add **Secrets**: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and (strongly recommended for datacenter IPs) `IG_COOKIES_TXT`.
   - Add **Variable**: `ENABLE_REELS_CRON` = `true` (kept off by default so cron runs don't fail before secrets are added).
3. You can also trigger a manual run anytime from the **Actions** tab via **Run workflow**.

> **Tip:** Instagram aggressively rate-limits cloud/datacenter IPs without cookies. For the highest reliability without `cookies.txt`, running locally (`python bot.py run` or via `launchd`/Docker on a home connection) works best.

---

## Running with Docker

```bash
docker build -t ig-reels-telegram-bot .
docker run -d --name ig-reels-bot \
  --restart unless-stopped \
  --env-file .env \
  -v "$(pwd)/accounts.txt:/app/accounts.txt" \
  -v "$(pwd)/data:/app/data" \
  ig-reels-telegram-bot
```

---

## Development

```bash
pip install -r requirements-dev.txt
ruff check src tests bot.py
pytest -v
```

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for recent fixes and release history.

## License

[MIT](LICENSE)
