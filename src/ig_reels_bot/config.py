"""Configuration loading from environment variables and .env files."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_admin_ids(value: str | None) -> set[int]:
    if not value:
        return set()
    ids: set[int] = set()
    for part in value.split(","):
        cleaned = part.strip()
        if cleaned:
            ids.add(int(cleaned))
    return ids


def _parse_schedule_hours(value: str | None) -> list[int]:
    if not value or not value.strip():
        return []
    hours: set[int] = set()
    for part in value.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        hour = int(cleaned)
        if not 0 <= hour <= 23:
            raise ValueError(f"CHECK_SCHEDULE_HOURS entry {hour!r} must be between 0 and 23.")
        hours.add(hour)
    return sorted(hours)


@dataclass(slots=True)
class Settings:
    """Runtime configuration for the bot."""

    base_dir: Path
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_admin_ids: set[int] = field(default_factory=set)
    accounts_file: Path = field(default_factory=lambda: Path("accounts.txt"))
    state_file: Path = field(default_factory=lambda: Path("data/state.json"))
    downloads_dir: Path = field(default_factory=lambda: Path("data/downloads"))
    cookies_file: Path | None = None
    check_interval_minutes: int = 30
    check_schedule_hours: list[int] = field(default_factory=list)
    request_delay_seconds: float = 3.0
    max_reels_per_check: int = 3
    transcode_to_h264: bool = True
    keep_downloads: bool = False
    max_video_mb: float = 49.0
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> Settings:
        """Load settings from `.env` (if present) and environment variables."""
        root = (base_dir or Path.cwd()).resolve()
        env_path = root / ".env"
        if env_path.exists():
            load_dotenv(env_path)
        else:
            load_dotenv()

        def resolve_path(raw: str | None, default_rel: str) -> Path:
            candidate = Path(raw.strip()) if raw and raw.strip() else Path(default_rel)
            return candidate if candidate.is_absolute() else (root / candidate)

        cookies_raw = os.getenv("IG_COOKIES_FILE", "").strip()
        cookies_path: Path | None = None
        if cookies_raw:
            p = Path(cookies_raw)
            cookies_path = p if p.is_absolute() else (root / p)
        elif (root / "cookies.txt").exists():
            cookies_path = root / "cookies.txt"

        return cls(
            base_dir=root,
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            telegram_admin_ids=_parse_admin_ids(os.getenv("TELEGRAM_ADMIN_IDS")),
            accounts_file=resolve_path(os.getenv("ACCOUNTS_FILE"), "accounts.txt"),
            state_file=resolve_path(os.getenv("STATE_FILE"), "data/state.json"),
            downloads_dir=resolve_path(os.getenv("DOWNLOADS_DIR"), "data/downloads"),
            cookies_file=cookies_path,
            check_interval_minutes=max(1, int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))),
            check_schedule_hours=_parse_schedule_hours(os.getenv("CHECK_SCHEDULE_HOURS")),
            request_delay_seconds=max(0.0, float(os.getenv("REQUEST_DELAY_SECONDS", "3.0"))),
            max_reels_per_check=max(1, int(os.getenv("MAX_REELS_PER_CHECK", "3"))),
            transcode_to_h264=_parse_bool(os.getenv("TRANSCODE_TO_H264"), True),
            keep_downloads=_parse_bool(os.getenv("KEEP_DOWNLOADS"), False),
            max_video_mb=max(1.0, float(os.getenv("MAX_VIDEO_MB", "49.0"))),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )

    def validate_telegram(self) -> None:
        """Ensure Telegram credentials are present and non-placeholder."""
        if not self.telegram_bot_token or "replace-with" in self.telegram_bot_token:
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is missing. Set it in .env or environment variables."
            )
        if not self.telegram_chat_id:
            raise ValueError(
                "TELEGRAM_CHAT_ID is missing. Set it in .env or environment variables."
            )

    def validate_admin_ids(self) -> None:
        """Ensure at least one owner Telegram user ID is configured for bot interaction."""
        if not self.telegram_admin_ids:
            raise ValueError(
                "TELEGRAM_ADMIN_IDS is required so the bot only listens to you. "
                "Set TELEGRAM_ADMIN_IDS=<your-telegram-user-id> in .env "
                "(tip: message the bot in Telegram and run `python bot.py whoami`)."
            )
