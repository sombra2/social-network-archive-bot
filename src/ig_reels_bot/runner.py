"""Core check cycle, daemon loop, and Telegram admin command handler."""

from __future__ import annotations

import logging
import random
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

from .accounts import add_account, load_accounts, normalize_handle, remove_account
from .config import Settings
from .downloader import ReelDownloadError, download_reel
from .instagram import AccountAccessError, InstagramFetcher, InstagramFetchError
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


def run_check_cycle(
    settings: Settings,
    state: StateStore,
    *,
    dry_run: bool = False,
    only_accounts: list[str] | None = None,
    fetcher: InstagramFetcher | None = None,
    telegram: TelegramClient | None = None,
) -> CheckSummary:
    """Check monitored accounts for new Reels, download them, and post to Telegram."""
    if not dry_run:
        settings.validate_telegram()

    accounts = (
        [normalize_handle(a) for a in only_accounts]
        if only_accounts
        else load_accounts(settings.accounts_file)
    )
    summary = CheckSummary()
    if not accounts:
        logger.warning("No accounts configured in %s", settings.accounts_file)
        return summary

    ig = fetcher or InstagramFetcher(cookies_file=settings.cookies_file)
    tg = telegram or (
        None if dry_run else TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    )

    for idx, username in enumerate(accounts):
        if idx > 0 and settings.request_delay_seconds > 0:
            time.sleep(settings.request_delay_seconds + random.uniform(0.0, 1.5))

        summary.checked += 1
        logger.info("Checking @%s (%d/%d)...", username, idx + 1, len(accounts))

        try:
            reels = ig.fetch_reels(username)
        except AccountAccessError as exc:
            logger.warning("Skipping @%s: %s", username, exc)
            summary.errors[username] = str(exc)
            continue
        except InstagramFetchError as exc:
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
                if video_path and not settings.keep_downloads:
                    video_path.unlink(missing_ok=True)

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
        try:
            updates = tg.get_updates(offset=state.telegram_update_offset, timeout=poll_timeout)
        except (TelegramAPIError, Exception) as exc:
            logger.warning("Telegram getUpdates error: %s", exc)
            time.sleep(5)
            continue

        trigger_check = False
        for update in updates:
            update_id = int(update.get("update_id", 0))
            if update_id >= state.telegram_update_offset:
                state.telegram_update_offset = update_id + 1
                state.save()
            msg = update.get("message")
            if isinstance(msg, dict) and _handle_command_message(msg, settings, state, tg):
                trigger_check = True

        if trigger_check:
            next_check_at = 0.0
