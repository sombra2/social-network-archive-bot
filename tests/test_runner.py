"""Tests for caption formatting, check cycle orchestration, and Telegram commands."""

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from ig_reels_bot.accounts import load_accounts
from ig_reels_bot.config import Settings
from ig_reels_bot.downloader import DownloadedVideo, ReelDownloadError
from ig_reels_bot.instagram import LoginWallError
from ig_reels_bot.models import ReelInfo
from ig_reels_bot.runner import (
    _handle_command_message,
    _next_scheduled_run,
    _nonblocking_lock,
    process_pending_commands,
    run_check_cycle,
)
from ig_reels_bot.state import StateStore
from ig_reels_bot.telegram_client import TelegramAPIError


def test_caption_format() -> None:
    reel = ReelInfo(username="perfectunion", shortcode="DgjBgrYPtNV", pk="4045083533956272981")
    assert reel.format_caption() == (
        "👤 @perfectunion\n🔗 https://www.instagram.com/reel/DgjBgrYPtNV/"
    )
    assert reel.format_caption("Great breakdown") == (
        "Great breakdown\n👤 @perfectunion\n🔗 https://www.instagram.com/reel/DgjBgrYPtNV/"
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


def test_telegram_commands_add_remove_list_owner_only(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@perfectunion\n", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    # Non-owner inside the same group is ignored
    assert (
        _handle_command_message(
            {"chat": {"id": -100999}, "from": {"id": 999}, "text": "/add @hacker"},
            settings,
            state,
            tg,
        )
        is False
    )
    assert load_accounts(accounts_file) == ["perfectunion"]

    # Bot sender is ignored even if id matches
    assert (
        _handle_command_message(
            {"chat": {"id": 1}, "from": {"id": 1, "is_bot": True}, "text": "/add @hacker"},
            settings,
            state,
            tg,
        )
        is False
    )

    # Empty telegram_admin_ids rejects everyone (fail-closed)
    no_admin_settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids=set(),
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    assert (
        _handle_command_message(
            {"chat": {"id": -100999}, "from": {"id": 1}, "text": "/add @hacker"},
            no_admin_settings,
            state,
            tg,
        )
        is False
    )
    assert load_accounts(accounts_file) == ["perfectunion"]

    # Authorized owner /add via DM triggers immediate check
    assert (
        _handle_command_message(
            {"chat": {"id": 1}, "from": {"id": 1}, "text": "/add @newcreator"},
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
            {"chat": {"id": 1}, "from": {"id": 1}, "text": "/remove newcreator"},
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
        telegram_admin_ids={1},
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
        telegram_admin_ids={1},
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


def test_pasted_link_posts_to_channel_and_prevents_sweep_duplicate(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("", encoding="utf-8")
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    video_file = downloads_dir / "link_DhB0GmzC8og.mp4"
    video_file.write_bytes(b"fake-mp4")

    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=downloads_dir,
        request_delay_seconds=0.0,
        keep_downloads=False,
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    pasted_reel = ReelInfo(
        username="perfectunion", shortcode="DhB0GmzC8og", pk="4053750292004194848"
    )
    # Step 1: pasting a link prompts for a caption instead of posting immediately
    _handle_command_message(
        {
            "chat": {"id": 1},
            "from": {"id": 1},
            "text": "https://www.instagram.com/reel/DhB0GmzC8og/?igsh=xyz",
        },
        settings,
        state,
        tg,
    )
    assert state.get_pending_link(1, 1) is not None
    tg.send_video.assert_not_called()

    # Step 2: replying with a custom caption downloads, formats, and posts
    with patch(
        "ig_reels_bot.runner.download_reel_from_url",
        return_value=(pasted_reel, DownloadedVideo(path=video_file, width=1080, height=1920)),
    ):
        _handle_command_message(
            {
                "chat": {"id": 1},
                "from": {"id": 1},
                "text": "My custom caption",
            },
            settings,
            state,
            tg,
        )

    assert state.get_pending_link(1, 1) is None
    tg.send_video.assert_called_once_with(
        video_path=video_file,
        caption=(
            "My custom caption\n"
            "👤 @perfectunion\n"
            "🔗 https://www.instagram.com/reel/DhB0GmzC8og/"
        ),
        chat_id="-100999",
        width=1080,
        height=1920,
        duration=None,
    )
    assert not video_file.exists()

    # Now subscribe to @perfectunion and run a sweep returning that same reel
    _handle_command_message(
        {"chat": {"id": 1}, "from": {"id": 1}, "text": "/add @perfectunion"},
        settings,
        state,
        tg,
    )
    fetcher = MagicMock()
    fetcher.fetch_reels.return_value = [pasted_reel]
    summary = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)
    assert summary.posted == []
    assert summary.unchanged == 1


def test_pasted_link_error_notifies_owner_in_telegram(tmp_path: Path) -> None:
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=tmp_path / "accounts.txt",
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    _handle_command_message(
        {
            "chat": {"id": 1},
            "from": {"id": 1},
            "text": "https://www.instagram.com/p/ImagePost123/",
        },
        settings,
        state,
        tg,
    )
    with patch(
        "ig_reels_bot.runner.download_reel_from_url",
        side_effect=ReelDownloadError("Instagram link is an image post, not a video/Reel."),
    ):
        _handle_command_message(
            {
                "chat": {"id": 1},
                "from": {"id": 1},
                "text": "/skip",
            },
            settings,
            state,
            tg,
        )

    tg.send_video.assert_not_called()
    assert state.get_pending_link(1, 1) is None
    sent_texts = [call.args[0] for call in tg.send_message.call_args_list]
    assert any("Failed to process" in txt and "image post" in txt for txt in sent_texts)


def test_pasted_share_link_resolves_downloads_and_posts(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    video_file = downloads_dir / "link_DhB0GmzC8og.mp4"
    video_file.write_bytes(b"fake-mp4")

    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=tmp_path / "accounts.txt",
        state_file=tmp_path / "state.json",
        downloads_dir=downloads_dir,
        keep_downloads=False,
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    pasted_reel = ReelInfo(
        username="perfectunion", shortcode="DhB0GmzC8og", pk="4053750292004194848"
    )
    with patch(
        "ig_reels_bot.runner.resolve_instagram_share_url",
        return_value=("https://www.instagram.com/reel/DhB0GmzC8og/", "DhB0GmzC8og", None),
    ) as mock_resolve:
        _handle_command_message(
            {
                "chat": {"id": 1},
                "from": {"id": 1},
                "text": "https://www.instagram.com/share/reel/BAJxyz123/?igsh=abc",
            },
            settings,
            state,
            tg,
        )

    mock_resolve.assert_called_once()
    with patch(
        "ig_reels_bot.runner.download_reel_from_url",
        return_value=(pasted_reel, DownloadedVideo(path=video_file, width=1080, height=1920)),
    ):
        _handle_command_message(
            {"chat": {"id": 1}, "from": {"id": 1}, "text": "-"},
            settings,
            state,
            tg,
        )

    tg.send_video.assert_called_once_with(
        video_path=video_file,
        caption="👤 @perfectunion\n🔗 https://www.instagram.com/reel/DhB0GmzC8og/",
        chat_id="-100999",
        width=1080,
        height=1920,
        duration=None,
    )
    sent_texts = [call.args[0] for call in tg.send_message.call_args_list]
    assert any("Posted to group" in txt for txt in sent_texts)
    assert not video_file.exists()


def test_pending_caption_cancel_and_length_guard(tmp_path: Path) -> None:
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=tmp_path / "accounts.txt",
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    _handle_command_message(
        {
            "chat": {"id": 1},
            "from": {"id": 1},
            "text": "https://www.instagram.com/reel/DhB0GmzC8og/",
        },
        settings,
        state,
        tg,
    )
    assert state.get_pending_link(1, 1) is not None

    # Oversized caption warns without losing pending link
    _handle_command_message(
        {"chat": {"id": 1}, "from": {"id": 1}, "text": "x" * 950},
        settings,
        state,
        tg,
    )
    assert state.get_pending_link(1, 1) is not None

    # /cancel clears pending link
    _handle_command_message(
        {"chat": {"id": 1}, "from": {"id": 1}, "text": "/cancel"},
        settings,
        state,
        tg,
    )
    assert state.get_pending_link(1, 1) is None


def test_unrecognized_instagram_link_replies_in_group_and_dm(tmp_path: Path) -> None:
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=tmp_path / "accounts.txt",
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()

    _handle_command_message(
        {
            "chat": {"id": -100999},
            "from": {"id": 1},
            "text": "https://www.instagram.com/stories/perfectunion/12345/",
        },
        settings,
        state,
        tg,
    )

    sent_texts = [call.args[0] for call in tg.send_message.call_args_list]
    assert any("Unrecognized Instagram link" in txt for txt in sent_texts)


def test_next_scheduled_run_fixed_hours() -> None:
    hours = [8, 16, 20]
    assert _next_scheduled_run(hours, datetime(2026, 12, 21, 7, 30)) == datetime(
        2026, 12, 21, 8, 0
    )
    assert _next_scheduled_run(hours, datetime(2026, 12, 21, 8, 0)) == datetime(
        2026, 12, 21, 16, 0
    )
    assert _next_scheduled_run(hours, datetime(2026, 12, 21, 20, 5)) == datetime(
        2026, 12, 22, 8, 0
    )


def test_session_blocked_alerts_once_and_resets_on_recovery(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("@acct1\n@acct2\n@acct3\n", encoding="utf-8")
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=accounts_file,
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
        request_delay_seconds=0.0,
    )
    state = StateStore(settings.state_file)
    fetcher = MagicMock()
    fetcher.fetch_reels.side_effect = LoginWallError("Instagram challenge redirect")
    tg = MagicMock()

    summary1 = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)
    assert summary1.checked == 2
    assert state.session_alert_sent is True
    tg.send_message.assert_called_once()
    assert tg.send_message.call_args.kwargs["chat_id"] == 1
    assert "session needs attention" in tg.send_message.call_args.args[0]

    # Second blocked cycle does not spam Telegram again
    tg.send_message.reset_mock()
    summary2 = run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)
    assert summary2.checked == 2
    tg.send_message.assert_not_called()

    # Successful fetch clears session_alert_sent so future outages alert again
    fetcher.fetch_reels.side_effect = None
    fetcher.fetch_reels.return_value = []
    run_check_cycle(settings, state, fetcher=fetcher, telegram=tg)
    assert state.session_alert_sent is False


def test_process_pending_commands_sleeps_on_error_only_when_polling(tmp_path: Path) -> None:
    settings = Settings(
        base_dir=tmp_path,
        telegram_bot_token="123:abc",
        telegram_chat_id="-100999",
        telegram_admin_ids={1},
        accounts_file=tmp_path / "accounts.txt",
        state_file=tmp_path / "state.json",
        downloads_dir=tmp_path / "downloads",
    )
    state = StateStore(settings.state_file)
    tg = MagicMock()
    tg.get_updates.side_effect = TelegramAPIError("502 Bad Gateway")

    with patch("ig_reels_bot.runner.time.sleep") as mock_sleep:
        assert process_pending_commands(settings, state, tg, timeout=0) == []
        mock_sleep.assert_not_called()

        assert process_pending_commands(settings, state, tg, timeout=30) == []
        mock_sleep.assert_called_once_with(5)
