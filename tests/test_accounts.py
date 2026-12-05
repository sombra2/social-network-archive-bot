"""Tests for account handle normalization and file management."""

from pathlib import Path

import pytest

from ig_reels_bot.accounts import add_account, load_accounts, normalize_handle, remove_account


def test_normalize_handle_variants() -> None:
    assert normalize_handle("@perfectunion") == "perfectunion"
    assert normalize_handle("  pano.dime  ") == "pano.dime"
    assert normalize_handle("https://www.instagram.com/senex__official/reels/") == "senex__official"
    assert normalize_handle("https://instagram.com/lemme_draw_you/") == "lemme_draw_you"


@pytest.mark.parametrize(
    "bad", ["", "   ", "@", "https://example.com/user", "bad handle!", "a" * 31]
)
def test_normalize_handle_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        normalize_handle(bad)


def test_load_add_remove_accounts(tmp_path: Path) -> None:
    accounts_file = tmp_path / "accounts.txt"
    accounts_file.write_text("# comment\n@gormtheold25\nalimcforever # inline\n", encoding="utf-8")

    assert load_accounts(accounts_file) == ["gormtheold25", "alimcforever"]

    handle, added = add_account(accounts_file, "ALIMCFOREVER")
    assert (handle, added) == ("ALIMCFOREVER", False)

    handle, added = add_account(accounts_file, "@perfectunion")
    assert (handle, added) == ("perfectunion", True)
    assert load_accounts(accounts_file) == ["gormtheold25", "alimcforever", "perfectunion"]

    handle, removed = remove_account(accounts_file, "alimcforever")
    assert (handle, removed) == ("alimcforever", True)
    assert load_accounts(accounts_file) == ["gormtheold25", "perfectunion"]
    assert "# comment" in accounts_file.read_text(encoding="utf-8")
