"""Command-line interface for the Instagram Reels Telegram Bot."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
from pathlib import Path

from .accounts import add_account, load_accounts, remove_account
from .config import Settings
from .runner import run_check_cycle, run_daemon, run_listener
from .state import StateStore
from .telegram_client import TelegramClient


def _configure_logging(level_name: str, log_file: Path | None = None) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        # WatchedFileHandler automatically reopens the log if cloud-sync replaces its inode.
        handlers = [logging.handlers.WatchedFileHandler(log_file, encoding="utf-8")]
    for h in handlers:
        h.setFormatter(fmt)
    logging.basicConfig(level=level, handlers=handlers, force=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ig-reels-bot",
        description=(
            "Download the latest Instagram Reels from monitored accounts and post to Telegram."
        ),
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=None,
        help="Project root containing .env, accounts.txt, and data/ (defaults to CWD).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="Run a single check cycle across monitored accounts.")
    check_p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Fetch reels and show what would be posted without downloading or sending to Telegram."
        ),
    )
    check_p.add_argument(
        "--account",
        action="append",
        dest="accounts",
        help="Only check specific handle(s) (repeatable).",
    )
    check_p.add_argument(
        "--no-commands",
        action="store_true",
        help="Skip processing queued Telegram /add, /remove, /list commands before checking.",
    )

    run_p = sub.add_parser(
        "run",
        help="Run continuously on CHECK_SCHEDULE_HOURS or CHECK_INTERVAL_MINUTES.",
    )
    run_p.add_argument(
        "--no-commands",
        action="store_true",
        help="Disable polling Telegram for /add, /remove, /list, /check commands and links.",
    )

    sub.add_parser(
        "listen",
        help="Listen continuously for owner Telegram commands and pasted Reel links (for launchd).",
    )
    sub.add_parser(
        "whoami",
        help=(
            "Peek at recent Telegram messages to show your numeric user ID for TELEGRAM_ADMIN_IDS."
        ),
    )

    add_p = sub.add_parser("add", help="Add one or more Instagram handles to accounts.txt.")
    add_p.add_argument("handles", nargs="+", help="Instagram handles or profile URLs.")

    rm_p = sub.add_parser("remove", help="Remove one or more Instagram handles from accounts.txt.")
    rm_p.add_argument("handles", nargs="+", help="Instagram handles to remove.")

    sub.add_parser("list", help="List monitored accounts and their last posted Reel.")
    sub.add_parser("verify", help="Verify Telegram bot credentials and configuration.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    settings = Settings.from_env(base_dir=args.base_dir)
    listener_log = (
        (settings.base_dir / "logs" / "listener.log") if args.command == "listen" else None
    )
    _configure_logging(settings.log_level, log_file=listener_log)
    state = StateStore(settings.state_file)

    if args.command == "add":
        for raw in args.handles:
            try:
                handle, added = add_account(settings.accounts_file, raw)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            status = "Added" if added else "Already present"
            print(f"{status}: @{handle}")
        return 0

    if args.command == "remove":
        for raw in args.handles:
            try:
                handle, removed = remove_account(settings.accounts_file, raw)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            status = "Removed" if removed else "Not found"
            print(f"{status}: @{handle}")
        return 0

    if args.command == "list":
        accounts = load_accounts(settings.accounts_file)
        if not accounts:
            print(f"No accounts configured in {settings.accounts_file}.")
            return 0
        print(f"Monitored accounts ({len(accounts)}):")
        for acc in accounts:
            acc_state = state.get_account_state(acc)
            if acc_state and acc_state.get("last_shortcode"):
                last_code = acc_state["last_shortcode"]
                last_url = acc_state.get("last_url", "")
                print(f"  @{acc:<26} last={last_code} ({last_url})")
            else:
                print(f"  @{acc:<26} pending first run")
        return 0

    if args.command == "verify":
        settings.validate_telegram()
        tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        me = tg.get_me()
        print(
            f"Telegram bot OK: @{me.get('username')} (id={me.get('id')}) "
            f"-> target chat_id={settings.telegram_chat_id}"
        )
        admins = sorted(settings.telegram_admin_ids)
        print(f"Owner user ID(s): {admins if admins else 'NOT SET (required for listen mode)'}")
        accounts = load_accounts(settings.accounts_file)
        print(f"Monitored accounts: {len(accounts)} ({', '.join('@' + a for a in accounts)})")
        print(f"Cookies file: {settings.cookies_file or 'none (anonymous public access)'}")
        return 0

    if args.command == "whoami":
        settings.validate_telegram()
        tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        updates = tg.get_updates(offset=state.telegram_update_offset, timeout=0)
        if not updates:
            print(
                "No pending messages found. Send /start to your bot on Telegram first, "
                "then re-run `python bot.py whoami`."
            )
            return 0
        print("Recent Telegram senders (copy your user_id into TELEGRAM_ADMIN_IDS in .env):")
        for update in updates:
            msg = update.get("message") or {}
            sender = msg.get("from") or {}
            chat = msg.get("chat") or {}
            if not sender:
                continue
            print(
                f"  user_id={sender.get('id')} username=@{sender.get('username')} "
                f"chat_id={chat.get('id')} text={msg.get('text')!r}"
            )
        return 0

    if args.command == "check":
        summary = run_check_cycle(
            settings,
            state,
            dry_run=args.dry_run,
            only_accounts=args.accounts,
            process_commands=not args.no_commands,
        )
        print(
            f"Done: checked={summary.checked}, posted={len(summary.posted)}, "
            f"unchanged={summary.unchanged}, errors={len(summary.errors)}"
        )
        for reel in summary.posted:
            print(f"  -> {reel.format_caption()}")
        for user, err in summary.errors.items():
            print(f"  [!] @{user}: {err}", file=sys.stderr)
        return 0 if summary.checked > len(summary.errors) or summary.checked == 0 else 1

    if args.command == "listen":
        run_listener(settings, state)
        return 0

    if args.command == "run":
        run_daemon(settings, state, listen_commands=not args.no_commands)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
