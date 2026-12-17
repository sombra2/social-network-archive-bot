"""Tests for caption formatting, check cycle orchestration, and Telegram commands."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from ig_reels_bot.accounts import load_accounts
from ig_reels_bot.config import Settings
from ig_reels_bot.downloader import DownloadedVideo
from ig_reels_bot.instagram import LoginWallError
from ig_reels_bot.models import ReelInfo
from ig_reels_bot.runner import _handle_command_message, _nonblocking_lock, run_check_cycle
from ig_reels_bot.state import StateStore


def test_caption_format() -> None:
    reel = ReelInfo(username="perfectunion", shortcode="DgjBgrYPtNV", pk="4045083533956272981")
    assert reel.format_caption() == (
        "👤 @perfectunion\n🔗 https://www.instagram.com/reel/DgjBgrYPtNV/"
    )


def test_run_check_cycle_posts_and_cleans_up(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@perfectunion\n", encoding="utf-8")
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    video_file = downloads_dir / "perfectunion_DgjBgrYPtNV.mp4"
    video_file.write_bytes(b"fake-mp4")

    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-1001",
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=downloads_dir,
        request_delay_seconds=0.0,
        keep_downloads=False,
    )
    state = StateStore(settings.state_file)

    fetcher = MagicMock()
    fetcher.fetch_reels.return_value = [
        ReelInfo(username="perfectunion", shortcode="DgjBgrYPtNV", pk="200"),
        ReelInfo(username="perfectunion", shortcode="OlderReel", pk="100"),
    ]
    tg = MagicMock()

    with patch(
        "ig_reels_bot.runner.download_reel",
        return_value=DownloadedVideo(path=video_file, width=1080, height=1920, duration=30),
    ):
        summary = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)

    assert summary.checked == 1
    assert len(summary.posted) == 1
    assert summary.posted[0].shortcode == "DgjBgrYPtNV"
    tg.send_video.assert_called_once_with(
        video_path=video_file,
        caption="👤 @perfectunion\n🔗 https://www.instagram.com/reel/DgjBgrYPtNV/",
        width=1080,
        height=1920,
        duration=30,
    )
    assert not video_file.exists()
    assert state.get_account_state("perfectunion")["last_shortcode"] == "DgjBgrYPtNV"

    # Second run with same reels posts nothing
    summary2 = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)
    assert summary2.posted == []
    assert summary2.unchanged == 1


def test_telegram_commands_add_remove_list(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@perfectunion\n", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    # Unauthorized chat is ignored
    assert (
        _handle_command_message(
            {"chat": {"id": -100111}, "from": {"id": 1}, "text": "/add @hacker"},
            settings,
            state,
            tg,
        )
        is False
    )
    assert load_accounts(accounts_file) == ["perfectunion"]

    # Authorized /add triggers immediate check
    assert (
        _handle_command_message(
            {"chat": {"id": -100999}, "from": {"id": 1}, "text": "/add @newcreator"},
            settings,
            state,
            tg,
        )
        is True
    )
    assert load_accounts(accounts_file) == ["perfectunion", "newcreator"]

    # /remove works
    assert (
        _handle_command_message(
            {"chat": {"id": -100999}, "from": {"id": 1}, "text": "/remove newcreator"},
            settings,
            state,
            tg,
        )
        is False
    )
    assert load_accounts(accounts_file) == ["perfectunion"]


def test_run_check_cycle_skips_when_locked(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@perfectunion\n", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    fetcher = MagicMock()
    tg = MagicMock()

    with _nonblocking_lock(settings.state_file.with_suffix(".lock")) as acquired:
        assert acquired is True
        summary = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)

    assert summary.checked == 0
    fetcher.fetch_reels.assert_not_called()


def test_run_check_cycle_drains_queued_commands_in_cron_mode(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
        request_delay_seconds=0.0,
    )
    state = StateStore(settings.state_file)
    fetcher = MagicMock()
    fetcher.fetch_reels.return_value = []
    tg = MagicMock()
    tg.get_updates.return_value = [
        {
            "update_id": 42,
            "message": {"chat": {"id": -100999}, "from": {"id": 1}, "text": "/add @freshhandle"},
        }
    ]

    summary = run_check_cycle(
        settings,
        state,
        process_commands=True,
        fetcher=fetcher,
        telegram=tg,
    )

    assert load_accounts(accounts_file) == ["freshhandle"]
    assert state.telegram_update_offset == 43
    assert summary.checked == 1
    fetcher.fetch_reels.assert_called_once_with("freshhandle")


def test_run_check_cycle_stops_early_on_consecutive_login_walls(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@acct1\n@acct2\n@acct3\n@acct4\n", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
        request_delay_seconds=0.0,
    )
    state = StateStore(settings.state_file)
    fetcher = MagicMock()
    fetcher.fetch_reels.side_effect = LoginWallError("redirected to /accounts/login/")

    summary = run_check_cycle(settings, state, dry_run=True, fetcher=fetcher)

    assert summary.checked == 2
    assert len(summary.errors) == 2
    assert fetcher.fetch_reels.call_count == 2
