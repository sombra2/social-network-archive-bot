"""Core check cycle, daemon loop, and Telegram admin command handler."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import random
import signal
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .accounts import add_account, load_accounts, normalize_handle, remove_account
from .config import Settings
from .downloader import ReelDownloadError, download_reel
from .instagram import (
    AccountAccessError,
    InstagramFetcher,
    InstagramFetchError,
    LoginWallError,
)
from .models import ReelInfo
from .state import StateStore
from .telegram_client import TelegramAPIError, TelegramClient

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CheckSummary:
    """Summary of one account-checking cycle."""

    checked: int = 0
    posted: list[ReelInfo] = field(default_factory=list)
    unchanged: int = 0
    errors: dict[str, str] = field(default_factory=dict)


@contextlib.contextmanager
def _nonblocking_lock(lock_file: Path) -> Iterator[bool]:
    """Acquire an exclusive non-blocking file lock to prevent overlapping cron runs."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_file.open("a+", encoding="utf-8")
    acquired = False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
    except BlockingIOError:
        acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def process_pending_commands(
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
    *,
    timeout: int = 0,
) -> bool:
    """Drain pending Telegram commands. Returns True if an immediate check was requested."""
    try:
        updates = tg.get_updates(offset=state.telegram_update_offset, timeout=timeout)
    except (TelegramAPIError, Exception) as exc:
        logger.warning("Telegram getUpdates error: %s", exc)
        return False

    trigger_check = False
    for update in updates:
        update_id = int(update.get("update_id", 0))
        if update_id >= state.telegram_update_offset:
            state.telegram_update_offset = update_id + 1
            state.save()
        msg = update.get("message")
        if isinstance(msg, dict) and _handle_command_message(msg, settings, state, tg):
            trigger_check = True
    return trigger_check


def run_check_cycle(
    settings: Settings,
    state: StateStore,
    *,
    dry_run: bool = False,
    only_accounts: list[str] | None = None,
    process_commands: bool = False,
    fetcher: InstagramFetcher | None = None,
    telegram: TelegramClient | None = None,
) -> CheckSummary:
    """Check monitored accounts for new Reels, download them, and post to Telegram."""
    if not dry_run:
        settings.validate_telegram()

    summary = CheckSummary()
    lock_path = settings.state_file.with_suffix(".lock")
    with _nonblocking_lock(lock_path) as acquired:
        if not acquired:
            logger.warning("Another check cycle is already running (%s); skipping.", lock_path)
            return summary

        ig = fetcher or InstagramFetcher(cookies_file=settings.cookies_file)
        tg = telegram or (
            None
            if dry_run
            else TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        )

        if process_commands and not dry_run and tg is not None:
            process_pending_commands(settings, state, tg, timeout=0)

        accounts = (
            [normalize_handle(a) for a in only_accounts]
            if only_accounts
            else load_accounts(settings.accounts_file)
        )
        if not accounts:
            logger.warning("No accounts configured in %s", settings.accounts_file)
            return summary

        return _check_accounts(settings, state, accounts, ig, tg, dry_run=dry_run)


def _check_accounts(
    settings: Settings,
    state: StateStore,
    accounts: list[str],
    ig: InstagramFetcher,
    tg: TelegramClient | None,
    *,
    dry_run: bool,
) -> CheckSummary:
    summary = CheckSummary()
    consecutive_login_walls = 0

    for idx, username in enumerate(accounts):
        if idx > 0 and settings.request_delay_seconds > 0:
            time.sleep(settings.request_delay_seconds + random.uniform(0.0, 1.5))

        summary.checked += 1
        logger.info("Checking @%s (%d/%d)...", username, idx + 1, len(accounts))

        try:
            reels = ig.fetch_reels(username)
            consecutive_login_walls = 0
        except LoginWallError as exc:
            logger.warning("Skipping @%s: %s", username, exc)
            summary.errors[username] = str(exc)
            consecutive_login_walls += 1
            if consecutive_login_walls >= 2 and idx + 1 < len(accounts):
                logger.error(
                    "Instagram enforced a login wall on %d consecutive accounts; "
                    "stopping cycle early to avoid IP rate-limit escalation.",
                    consecutive_login_walls,
                )
                break
            continue
        except AccountAccessError as exc:
            consecutive_login_walls = 0
            logger.warning("Skipping @%s: %s", username, exc)
            summary.errors[username] = str(exc)
            continue
        except InstagramFetchError as exc:
            consecutive_login_walls = 0
            logger.error("Error fetching @%s: %s", username, exc)
            summary.errors[username] = str(exc)
            continue

        if not reels:
            logger.info("No reels found for @%s", username)
            summary.unchanged += 1
            continue

        to_post = state.select_reels_to_post(
            username, reels, max_per_check=settings.max_reels_per_check
        )
        if not to_post:
            logger.info("No new reels for @%s (latest=%s)", username, reels[0].shortcode)
            summary.unchanged += 1
            continue

        for reel in to_post:
            caption = reel.format_caption()
            if dry_run:
                logger.info("[DRY RUN] Would post: %s", caption)
                summary.posted.append(reel)
                continue

            video_path: Path | None = None
            try:
                downloaded = download_reel(
                    reel,
                    downloads_dir=settings.downloads_dir,
                    cookies_file=settings.cookies_file,
                    transcode_to_h264=settings.transcode_to_h264,
                    max_video_mb=settings.max_video_mb,
                )
                video_path = downloaded.path
                assert tg is not None
                tg.send_video(
                    video_path=downloaded.path,
                    caption=caption,
                    width=downloaded.width,
                    height=downloaded.height,
                    duration=downloaded.duration,
                )
                state.mark_posted(reel)
                state.save()
                summary.posted.append(reel)
                logger.info("Posted to Telegram: %s", caption)
            except (ReelDownloadError, TelegramAPIError) as exc:
                logger.error("Failed processing %s: %s", reel.url, exc)
                summary.errors[username] = str(exc)
                break
            finally:
                if not settings.keep_downloads:
                    if video_path:
                        video_path.unlink(missing_ok=True)
                    for leftover in settings.downloads_dir.glob(
                        f"{reel.username}_{reel.shortcode}*"
                    ):
                        leftover.unlink(missing_ok=True)

    return summary


def _is_authorized(message: dict, settings: Settings) -> bool:
    chat_id = str((message.get("chat") or {}).get("id", ""))
    user_id = (message.get("from") or {}).get("id")
    if settings.telegram_admin_ids:
        return user_id in settings.telegram_admin_ids
    return chat_id == str(settings.telegram_chat_id)


def _handle_command_message(
    message: dict,
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
) -> bool:
    """Process one Telegram message. Returns True if an immediate check was requested."""
    text = (message.get("text") or "").strip()
    if not text.startswith("/"):
        return False
    if not _is_authorized(message, settings):
        return False

    chat_id = (message.get("chat") or {}).get("id")
    parts = text.split()
    cmd = parts[0].split("@", 1)[0].lower()
    args = parts[1:]

    if cmd in {"/help", "/start"}:
        tg.send_message(
            "Instagram Reels Bot commands:\n"
            "/add @handle [...] — Add Instagram account(s)\n"
            "/remove @handle [...] — Remove Instagram account(s)\n"
            "/list — List monitored accounts\n"
            "/check — Check all accounts now",
            chat_id=chat_id,
        )
        return False

    if cmd == "/add":
        if not args:
            tg.send_message("Usage: /add @handle [handle2 ...]", chat_id=chat_id)
            return False
        added_list: list[str] = []
        existing_list: list[str] = []
        invalid_list: list[str] = []
        for raw in args:
            try:
                handle, added = add_account(settings.accounts_file, raw)
                (added_list if added else existing_list).append(f"@{handle}")
            except ValueError:
                invalid_list.append(raw)
        lines: list[str] = []
        if added_list:
            lines.append(f"Added: {', '.join(added_list)}")
        if existing_list:
            lines.append(f"Already tracked: {', '.join(existing_list)}")
        if invalid_list:
            lines.append(f"Invalid handle(s): {', '.join(invalid_list)}")
        tg.send_message("\n".join(lines), chat_id=chat_id)
        return bool(added_list)

    if cmd == "/remove":
        if not args:
            tg.send_message("Usage: /remove @handle [handle2 ...]", chat_id=chat_id)
            return False
        removed_list: list[str] = []
        missing_list: list[str] = []
        for raw in args:
            try:
                handle, removed = remove_account(settings.accounts_file, raw)
                (removed_list if removed else missing_list).append(f"@{handle}")
            except ValueError:
                missing_list.append(raw)
        lines = []
        if removed_list:
            lines.append(f"Removed: {', '.join(removed_list)}")
        if missing_list:
            lines.append(f"Not found: {', '.join(missing_list)}")
        tg.send_message("\n".join(lines), chat_id=chat_id)
        return False

    if cmd == "/list":
        accounts = load_accounts(settings.accounts_file)
        if not accounts:
            tg.send_message("No accounts are currently monitored.", chat_id=chat_id)
            return False
        lines = [f"Monitored accounts ({len(accounts)}):"]
        for acc in accounts:
            acc_state = state.get_account_state(acc)
            last_code = acc_state.get("last_shortcode") if acc_state else None
            suffix = f" (last: {last_code})" if last_code else " (pending first check)"
            lines.append(f"• @{acc}{suffix}")
        tg.send_message("\n".join(lines), chat_id=chat_id, disable_web_page_preview=True)
        return False

    if cmd == "/check":
        tg.send_message("Checking all accounts now...", chat_id=chat_id)
        return True

    return False


def run_daemon(settings: Settings, state: StateStore, *, listen_commands: bool = True) -> None:
    """Run check cycles continuously every `check_interval_minutes`."""
    settings.validate_telegram()
    tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    interval_seconds = settings.check_interval_minutes * 60
    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        logger.info("Received signal %s; shutting down gracefully...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    next_check_at = 0.0  # Check immediately on startup
    while not stop_requested:
        now = time.monotonic()
        if now >= next_check_at:
            summary = run_check_cycle(settings, state, telegram=tg)
            logger.info(
                "Cycle complete: checked=%d posted=%d unchanged=%d errors=%d",
                summary.checked,
                len(summary.posted),
                summary.unchanged,
                len(summary.errors),
            )
            next_check_at = time.monotonic() + interval_seconds

        if not listen_commands:
            sleep_for = min(5.0, max(0.0, next_check_at - time.monotonic()))
            time.sleep(sleep_for)
            continue

        poll_timeout = min(15, max(1, int(next_check_at - time.monotonic())))
        if process_pending_commands(settings, state, tg, timeout=poll_timeout):
            next_check_at = 0.0
