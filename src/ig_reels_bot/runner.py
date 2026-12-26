"""Core check cycle, daemon loop, always-on listener, and Telegram command/link handler."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import random
import signal
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .accounts import add_account, load_accounts, normalize_handle, remove_account
from .config import Settings
from .downloader import ReelDownloadError, download_reel, download_reel_from_url
from .instagram import (
    AccountAccessError,
    InstagramFetcher,
    InstagramFetchError,
    LoginWallError,
    extract_instagram_media_urls,
    extract_instagram_share_urls,
    has_instagram_profile_url,
    resolve_instagram_share_url,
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
    skipped_locked: bool = False


@contextlib.contextmanager
def _nonblocking_lock(lock_file: Path) -> Iterator[bool]:
    """Acquire an exclusive non-blocking file lock to prevent overlapping check sweeps."""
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


def _is_lock_held(lock_file: Path) -> bool:
    """Return True if another process currently holds `lock_file`."""
    if not lock_file.exists():
        return False
    with _nonblocking_lock(lock_file) as acquired:
        return not acquired


def _is_authorized(message: dict, settings: Settings) -> bool:
    """Allow interaction strictly from configured TELEGRAM_ADMIN_IDS only."""
    if not settings.telegram_admin_ids:
        return False
    sender = message.get("from") or {}
    if sender.get("is_bot"):
        return False
    user_id = sender.get("id")
    if user_id is None:
        return False
    try:
        return int(user_id) in settings.telegram_admin_ids
    except (TypeError, ValueError):
        return False


def _cleanup_download(downloads_dir: Path, video_path: Path | None, pattern: str) -> None:
    if video_path:
        video_path.unlink(missing_ok=True)
    for leftover in downloads_dir.glob(pattern):
        leftover.unlink(missing_ok=True)


_MAX_CUSTOM_CAPTION_CHARS = 900


def _post_resolved_links(
    resolved_links: list[tuple[str, str, str | None]],
    custom_caption: str | None,
    chat_id: int | str | None,
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
) -> None:
    """Download each resolved link and upload it to the target Telegram group."""
    is_dm = str(chat_id) != str(settings.telegram_chat_id)
    if is_dm:
        noun = "link" if len(resolved_links) == 1 else f"{len(resolved_links)} links"
        tg.send_message(
            f"⏳ Downloading {noun} and posting to group...",
            chat_id=chat_id,
        )

    for url, shortcode, url_username in resolved_links:
        video_path: Path | None = None
        try:
            reel, downloaded = download_reel_from_url(
                url,
                shortcode,
                settings.downloads_dir,
                url_username=url_username,
                cookies_file=settings.cookies_file,
                transcode_to_h264=settings.transcode_to_h264,
                max_video_mb=settings.max_video_mb,
            )
            video_path = downloaded.path
            caption = reel.format_caption(custom_caption=custom_caption)
            if len(caption) > 1024:
                raise ReelDownloadError(
                    f"Combined Telegram caption exceeds 1024 characters ({len(caption)})."
                )
            tg.send_video(
                video_path=downloaded.path,
                caption=caption,
                chat_id=settings.telegram_chat_id,
                width=downloaded.width,
                height=downloaded.height,
                duration=downloaded.duration,
            )
            state.mark_posted(reel)
            logger.info("Posted pasted link to Telegram group: %s", caption)
            if is_dm:
                tg.send_message(
                    f"✅ Posted to group:\n{caption}",
                    chat_id=chat_id,
                    disable_web_page_preview=True,
                )
        except (ReelDownloadError, TelegramAPIError, Exception) as exc:
            logger.error("Failed processing pasted link %s: %s", url, exc)
            with contextlib.suppress(TelegramAPIError, Exception):
                tg.send_message(
                    f"❌ Failed to process {url}:\n{exc}",
                    chat_id=chat_id,
                    disable_web_page_preview=True,
                )
        finally:
            if not settings.keep_downloads:
                _cleanup_download(settings.downloads_dir, video_path, f"*_{shortcode}*")


def _queue_pasted_links(
    text: str,
    chat_id: int | str,
    user_id: int | str,
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
) -> bool:
    """Resolve pasted Instagram links and prompt the owner for an optional caption."""
    direct_links = extract_instagram_media_urls(text)
    share_links = extract_instagram_share_urls(text)

    if not direct_links and not share_links:
        return False

    resolved_links: list[tuple[str, str, str | None]] = list(direct_links)
    seen_codes = {code for _, code, _ in resolved_links}

    for share_url in share_links:
        try:
            canon_url, shortcode, url_username = resolve_instagram_share_url(
                share_url,
                cookies_file=settings.cookies_file,
            )
            logger.info("Resolved share link %s -> %s", share_url, canon_url)
            if shortcode not in seen_codes:
                seen_codes.add(shortcode)
                resolved_links.append((canon_url, shortcode, url_username))
        except (InstagramFetchError, Exception) as exc:
            logger.error("Failed resolving share link %s: %s", share_url, exc)
            with contextlib.suppress(TelegramAPIError, Exception):
                tg.send_message(
                    f"❌ Failed to process {share_url}:\n{exc}",
                    chat_id=chat_id,
                    disable_web_page_preview=True,
                )

    if not resolved_links:
        return True

    state.set_pending_link(chat_id, user_id, resolved_links)
    preview_urls = "\n".join(f"• {u}" for u, _, _ in resolved_links)
    tg.send_message(
        f"✏️ Send a caption to include above the video:\n{preview_urls}\n\n"
        "Format:\n"
        "<your caption>\n"
        "👤 @account\n"
        "🔗 link\n\n"
        "Send /skip (or -) to post without extra caption, or /cancel to abort.",
        chat_id=chat_id,
        disable_web_page_preview=True,
    )
    return True


def _handle_command_message(
    message: dict,
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
) -> bool:
    """Process one authorized Telegram command or link message.

    Returns True if an immediate sweep was requested via `/check`.
    """
    if not _is_authorized(message, settings):
        return False

    text = (message.get("text") or message.get("caption") or "").strip()
    if not text:
        return False

    chat_id = (message.get("chat") or {}).get("id")
    user_id = (message.get("from") or {}).get("id")
    if chat_id is None or user_id is None:
        return False

    is_dm = str(chat_id) != str(settings.telegram_chat_id)
    pending = state.get_pending_link(chat_id, user_id)

    if text.startswith("/"):
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]

        if cmd == "/skip":
            if not pending:
                tg.send_message("No pending link to skip caption for.", chat_id=chat_id)
                return False
            links = [
                (str(item["url"]), str(item["shortcode"]), item.get("url_username"))
                for item in pending
            ]
            state.clear_pending_link(chat_id, user_id)
            _post_resolved_links(links, None, chat_id, settings, state, tg)
            return False

        if cmd == "/cancel":
            if pending:
                state.clear_pending_link(chat_id, user_id)
                tg.send_message("Cancelled pending link.", chat_id=chat_id)
            else:
                tg.send_message("Nothing pending to cancel.", chat_id=chat_id)
            return False
    else:
        if _queue_pasted_links(text, chat_id, user_id, settings, state, tg):
            return False

        if pending is not None:
            if has_instagram_profile_url(text) or "instagram.com" in text.lower():
                tg.send_message(
                    "⚠️ Unrecognized Instagram link (previous pending link is still waiting).\n"
                    "Send a caption, /skip, or /cancel.",
                    chat_id=chat_id,
                    disable_web_page_preview=True,
                )
                return False

            custom_caption = None if text == "-" else text
            if custom_caption and len(custom_caption) > _MAX_CUSTOM_CAPTION_CHARS:
                tg.send_message(
                    f"⚠️ Caption is too long ({len(custom_caption)}/{_MAX_CUSTOM_CAPTION_CHARS} "
                    "chars max). Send a shorter caption, /skip, or /cancel.",
                    chat_id=chat_id,
                )
                return False

            links = [
                (str(item["url"]), str(item["shortcode"]), item.get("url_username"))
                for item in pending
            ]
            state.clear_pending_link(chat_id, user_id)
            _post_resolved_links(links, custom_caption, chat_id, settings, state, tg)
            return False

        if has_instagram_profile_url(text):
            tg.send_message(
                "That looks like an Instagram profile URL.\n"
                "Use /add <handle_or_url> to follow it, or paste a Reel/Share link "
                "(/reel/..., /share/..., or /p/...) to download and post it to the group.",
                chat_id=chat_id,
                disable_web_page_preview=True,
            )
            return False
        if "instagram.com" in text.lower():
            tg.send_message(
                "⚠️ Unrecognized Instagram link.\n"
                "Paste a /reel/..., /share/..., or /p/... link to download and post it, "
                "or use /add @handle to follow an account.",
                chat_id=chat_id,
                disable_web_page_preview=True,
            )
            return False
        if is_dm:
            tg.send_message(
                "Paste an Instagram Reel/Share link to download and post it to the group, "
                "or send /help for commands.",
                chat_id=chat_id,
            )
        return False

    if cmd in {"/help", "/start"}:
        tg.send_message(
            "Instagram Reels Bot commands:\n"
            "/add @handle [...] — Follow Instagram account(s)\n"
            "/remove @handle [...] — Unfollow Instagram account(s)\n"
            "/list — List followed accounts\n"
            "/check — Check all followed accounts now\n"
            "/skip — Post pending link without a custom caption\n"
            "/cancel — Cancel pending link\n\n"
            "Or paste any Instagram Reel/Share/Post link and I'll ask for a caption "
            "before posting it to the group.",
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


def process_pending_commands(
    settings: Settings,
    state: StateStore,
    tg: TelegramClient,
    *,
    timeout: int = 0,
) -> list[int | str]:
    """Drain pending Telegram updates.

    Returns chat IDs from authorized senders that requested an immediate `/check`
    (or added new accounts).
    """
    try:
        updates = tg.get_updates(offset=state.telegram_update_offset, timeout=timeout)
    except (TelegramAPIError, Exception) as exc:
        logger.warning("Telegram getUpdates error: %s", exc)
        if timeout > 0:
            time.sleep(5)
        return []

    check_requesters: list[int | str] = []
    for update in updates:
        update_id = int(update.get("update_id", 0))
        if update_id >= state.telegram_update_offset:
            state.telegram_update_offset = update_id + 1
        msg = update.get("message")
        if not isinstance(msg, dict):
            continue
        try:
            if _handle_command_message(msg, settings, state, tg):
                chat_id = (msg.get("chat") or {}).get("id")
                if chat_id is not None:
                    check_requesters.append(chat_id)
        except Exception as exc:
            logger.exception("Unhandled error processing Telegram message: %s", exc)
            chat_id = (msg.get("chat") or {}).get("id")
            if chat_id is not None and _is_authorized(msg, settings):
                with contextlib.suppress(TelegramAPIError, Exception):
                    tg.send_message(f"❌ Bot error: {exc}", chat_id=chat_id)
    return check_requesters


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
    listener_lock_path = settings.state_file.with_name("listener.lock")
    with _nonblocking_lock(lock_path) as acquired:
        if not acquired:
            logger.warning("Another check cycle is already running (%s); skipping.", lock_path)
            summary.skipped_locked = True
            return summary

        ig = fetcher or InstagramFetcher(cookies_file=settings.cookies_file)
        tg = telegram or (
            None
            if dry_run
            else TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        )

        if (
            process_commands
            and not dry_run
            and tg is not None
            and not _is_lock_held(listener_lock_path)
        ):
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


def _notify_session_blocked(
    settings: Settings,
    state: StateStore,
    tg: TelegramClient | None,
    reason: str,
) -> None:
    """Alert the bot admin(s) once when Instagram blocks sweeps with a challenge/login wall."""
    if tg is None or state.session_alert_sent:
        return
    recipients: list[int | str] = (
        sorted(settings.telegram_admin_ids)
        if settings.telegram_admin_ids
        else [settings.telegram_chat_id]
    )
    msg = (
        "⚠️ Instagram session needs attention: "
        f"{reason}\n\n"
        "Scheduled account sweeps are paused until cookies.txt is refreshed "
        "(open Instagram in your browser, complete any verification/login check, "
        "and re-export cookies.txt).\n"
        "Pasting public /reel/ or /share/ links directly still works without cookies."
    )
    sent = False
    for chat_id in recipients:
        with contextlib.suppress(TelegramAPIError, Exception):
            tg.send_message(msg, chat_id=chat_id, disable_web_page_preview=True)
            sent = True
    if sent:
        state.session_alert_sent = True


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
            if state.session_alert_sent:
                state.session_alert_sent = False
        except LoginWallError as exc:
            logger.warning("Skipping @%s: %s", username, exc)
            summary.errors[username] = str(exc)
            consecutive_login_walls += 1
            if consecutive_login_walls >= 2:
                _notify_session_blocked(settings, state, tg, str(exc))
                if idx + 1 < len(accounts):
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
                summary.posted.append(reel)
                logger.info("Posted to Telegram: %s", caption)
            except (ReelDownloadError, TelegramAPIError) as exc:
                logger.error("Failed processing %s: %s", reel.url, exc)
                summary.errors[username] = str(exc)
                break
            finally:
                if not settings.keep_downloads:
                    _cleanup_download(
                        settings.downloads_dir,
                        video_path,
                        f"{reel.username}_{reel.shortcode}*",
                    )

    return summary


def _install_signal_handlers() -> list[bool]:
    stop_flag = [False]

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down gracefully...", signum)
        stop_flag[0] = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    return stop_flag


def _next_scheduled_run(hours: list[int], now: datetime | None = None) -> datetime:
    """Return the next local wall-clock datetime matching one of `hours` at :00:00."""
    current = now or datetime.now()
    for hour in hours:
        candidate = current.replace(hour=hour, minute=0, second=0, microsecond=0)
        if candidate > current:
            return candidate
    tomorrow = current + timedelta(days=1)
    return tomorrow.replace(hour=hours[0], minute=0, second=0, microsecond=0)


def _format_summary_message(summary: CheckSummary) -> str:
    if summary.skipped_locked:
        return "A scheduled sweep is already in progress; skipped duplicate check."
    msg = (
        f"Check complete: checked={summary.checked}, posted={len(summary.posted)}, "
        f"unchanged={summary.unchanged}, errors={len(summary.errors)}"
    )
    if summary.errors:
        err_lines = [f"• @{user}: {err}" for user, err in list(summary.errors.items())[:5]]
        msg += "\n" + "\n".join(err_lines)
    return msg


def run_listener(settings: Settings, state: StateStore) -> None:
    """Always-on Telegram listener for owner commands and pasted Reel links."""
    settings.validate_telegram()
    settings.validate_admin_ids()
    listener_lock_path = settings.state_file.with_name("listener.lock")
    listener_pid_path = settings.state_file.with_name("listener.pid")
    with _nonblocking_lock(listener_lock_path) as acquired:
        if not acquired:
            logger.warning("Listener already running (%s); exiting.", listener_lock_path)
            return

        listener_pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        try:
            tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
            stop_flag = _install_signal_handlers()

            logger.info(
                "Listening on Telegram for owner ID(s) %s (target chat=%s)...",
                sorted(settings.telegram_admin_ids),
                settings.telegram_chat_id,
            )
            while not stop_flag[0]:
                try:
                    requesters = process_pending_commands(settings, state, tg, timeout=20)
                    if requesters:
                        summary = run_check_cycle(
                            settings,
                            state,
                            process_commands=False,
                            telegram=tg,
                        )
                        reply = _format_summary_message(summary)
                        for chat_id in dict.fromkeys(requesters):
                            with contextlib.suppress(TelegramAPIError, Exception):
                                tg.send_message(
                                    reply, chat_id=chat_id, disable_web_page_preview=True
                                )
                except Exception as exc:
                    logger.exception("Listener loop error (retrying in 5s): %s", exc)
                    time.sleep(5)
        finally:
            listener_pid_path.unlink(missing_ok=True)


def run_daemon(settings: Settings, state: StateStore, *, listen_commands: bool = True) -> None:
    """Run check cycles on schedule (`CHECK_SCHEDULE_HOURS` or `CHECK_INTERVAL_MINUTES`)."""
    settings.validate_telegram()
    if listen_commands:
        settings.validate_admin_ids()
    tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    stop_flag = _install_signal_handlers()

    schedule_hours = settings.check_schedule_hours
    interval_seconds = settings.check_interval_minutes * 60

    if schedule_hours:
        next_wall_check = _next_scheduled_run(schedule_hours)
        next_monotonic_check = 0.0
        logger.info(
            "Daemon running on fixed hours %s (next check at %s)",
            schedule_hours,
            next_wall_check.strftime("%Y-%m-%d %H:%M:%S"),
        )
    else:
        next_wall_check = None
        next_monotonic_check = 0.0  # Check immediately on startup

    while not stop_flag[0]:
        should_check = (
            datetime.now() >= next_wall_check
            if next_wall_check is not None
            else time.monotonic() >= next_monotonic_check
        )
        if should_check:
            summary = run_check_cycle(settings, state, telegram=tg)
            logger.info(
                "Cycle complete: checked=%d posted=%d unchanged=%d errors=%d",
                summary.checked,
                len(summary.posted),
                summary.unchanged,
                len(summary.errors),
            )
            if schedule_hours:
                next_wall_check = _next_scheduled_run(schedule_hours)
            else:
                next_monotonic_check = time.monotonic() + interval_seconds

        if not listen_commands:
            if next_wall_check is not None:
                remaining = max(0.0, (next_wall_check - datetime.now()).total_seconds())
            else:
                remaining = max(0.0, next_monotonic_check - time.monotonic())
            time.sleep(min(5.0, remaining))
            continue

        if next_wall_check is not None:
            remaining = max(1, int((next_wall_check - datetime.now()).total_seconds()))
        else:
            remaining = max(1, int(next_monotonic_check - time.monotonic()))
        poll_timeout = min(20, remaining)

        requesters = process_pending_commands(settings, state, tg, timeout=poll_timeout)
        if requesters:
            summary = run_check_cycle(settings, state, process_commands=False, telegram=tg)
            reply = _format_summary_message(summary)
            for chat_id in dict.fromkeys(requesters):
                with contextlib.suppress(TelegramAPIError, Exception):
                    tg.send_message(reply, chat_id=chat_id, disable_web_page_preview=True)
            if schedule_hours:
                next_wall_check = _next_scheduled_run(schedule_hours)
            else:
                next_monotonic_check = time.monotonic() + interval_seconds
