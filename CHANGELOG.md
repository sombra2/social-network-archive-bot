# Changelog

All notable changes to this project are documented in this file.

## [2026-12-27]

### Fixed
- **Listener download `ETIMEDOUT` (`[Errno 60]`) under OneDrive FileProvider**:
  - Updated [`scripts/ensure_listener.sh`](scripts/ensure_listener.sh) to redirect background `nohup` `stdout`/`stderr` to `/dev/null` instead of `logs/listener_boot.log` inside OneDrive (preventing FileProvider inode eviction into `wharf/delete/` from breaking long-running listener stdio; runtime logs already go to `logs/listener.log` via `WatchedFileHandler`).
  - Passed `"noprogress": True` to `yt-dlp` in [`src/ig_reels_bot/downloader.py`](src/ig_reels_bot/downloader.py) so `MultilinePrinter` does not emit progress lines to `stderr` or clutter `logs/cron.log`.
- **Prevented `yt-dlp` from overwriting `cookies.txt`**:
  - Copied `cookies.txt` into the local temp working directory before passing `"cookiefile"` to `yt-dlp` so `YoutubeDL.close()` (`save_cookies()`) never mutates or strips `sessionid` from the source `cookies.txt` inside cloud-synced storage.
- **Profile redirect fallback in `InstagramFetcher.fetch_reels()`**:
  - Updated [`src/ig_reels_bot/instagram.py`](src/ig_reels_bot/instagram.py) to fall back cleanly to `https://www.instagram.com/<username>/` when `/<username>/reels/` returns a 3xx redirect to the profile root, and to include redirect `Location` targets in unexpected 3xx error messages.

### Tests
- Added unit coverage for temporary cookie-file isolation on anonymous fallback (`tests/test_downloader.py`) and `/<username>/reels/` -> `/<username>/` redirect fallback (`tests/test_instagram_parser.py`).

## [2026-12-26]

### Fixed
- **Challenge/checkpoint wall detection & one-time admin alerts** (`bdfaa24`):
  - Detected Instagram challenge/checkpoint redirects (`update_risky_contactpoint`, `/challenge/`, `/checkpoint`, `__coig_challenge`, `/accounts/suspended`) as `LoginWallError` so the 2-account circuit breaker stops sweeps early.
  - Added persisted `session_alert_sent` state in `StateStore` to send a single Telegram admin DM alert when sweeps hit consecutive login/challenge walls and reset once sweeps recover.
- **Anonymous fallbacks for `/share/` links and `yt-dlp`** (`bdfaa24`):
  - Resolved Instagram `/share/...` URLs with anonymous link-preview headers before trying cookie-backed browser requests.
  - Retried `yt-dlp` anonymously without `cookiefile` when cookie-backed extraction fails with HTML/JSON/login/challenge errors.
- **Telegram polling error backoff** (`bdfaa24`):
  - Added a 5-second backoff sleep in `process_pending_commands` when long-polling (`timeout > 0`) hits transient Telegram API/network errors (e.g. `502 Bad Gateway`).

## [2026-12-22]

### Added
- **Interactive custom captions on pasted links** (`9b5a8c2`):
  - Prompts the owner for an optional custom caption above the Reel metadata (`<your caption>` / `👤 @account` / `🔗 link`), with `/skip` (or `-`), `/cancel`, and 900-char length validation.
- **Share link support & OneDrive-safe listener logging** (`28613a0`):
  - Added `/share/...` URL extraction and redirect/meta resolution, `sessionid` diagnostics, and `WatchedFileHandler` for `logs/listener.log`.

## [2026-12-21]

### Added
- **Owner-only Telegram listener & direct link posting** (`2c6a6ec`):
  - Added `bot.py listen` (`run_listener`) restricted to `TELEGRAM_ADMIN_IDS` with `/add`, `/remove`, `/list`, `/check`, `/help`, `/start`, direct Reel/Post URL downloading, and duplicate prevention when subscribing later.

## [2026-12-20]

### Fixed
- **Local temp transcoding & 49 MB upload cap** (`df5825e`):
  - Ran `yt-dlp` and `ffmpeg` in `tempfile.TemporaryDirectory()` outside OneDrive and added bitrate-based smaller-stream selection plus two-pass H.264 compression to stay within `MAX_VIDEO_MB`.

## [2026-12-17]

### Added
- **Authenticated GraphQL Reels fetcher & circuit breaker** (`e14a32f`):
  - Added `PolarisProfileReelsTabContentQuery` GraphQL fallback with dynamic `doc_id` discovery and a 2-account login-wall circuit breaker.

## [2026-12-05] – [2026-12-08]

### Added
- Initial release (`dafc9cb`..`0745bc8`): SSR Reels parser, `yt-dlp` + `ffmpeg` H.264 pipeline, cron overlap locking, `run_check.sh` wrapper, `launchd` plist template, CI workflow, and untracked runtime `accounts.txt` / `data/state.json`.
