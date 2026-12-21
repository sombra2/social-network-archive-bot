"""Tests for persistent state and chronological Reel selection."""

from pathlib import Path

from ig_reels_bot.models import ReelInfo
from ig_reels_bot.state import StateStore


def test_first_run_selects_only_latest_unpinned_or_highest_pk(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    reels = [
        ReelInfo(username="pano.dime", shortcode="OLD_PIN", pk="386667623087", is_pinned=True),
        ReelInfo(username="pano.dime", shortcode="NEWEST", pk="404508353395", is_pinned=False),
        ReelInfo(username="pano.dime", shortcode="OLDER", pk="404200000000", is_pinned=False),
    ]

    selected = store.select_reels_to_post("pano.dime", reels, max_per_check=3)
    assert [r.shortcode for r in selected] == ["NEWEST"]


def test_subsequent_runs_post_newer_chronologically(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = StateStore(state_file)
    first = ReelInfo(username="perfectunion", shortcode="AAA", pk="100")
    store.mark_posted(first)
    store.save()

    reloaded = StateStore(state_file)
    reels = [
        ReelInfo(username="perfectunion", shortcode="CCC", pk="300"),
        ReelInfo(username="perfectunion", shortcode="BBB", pk="200"),
        ReelInfo(username="perfectunion", shortcode="AAA", pk="100"),
    ]
    selected = reloaded.select_reels_to_post("perfectunion", reels, max_per_check=3)
    assert [r.shortcode for r in selected] == ["BBB", "CCC"]

    # Once marked posted, nothing new remains
    for r in selected:
        reloaded.mark_posted(r)
    assert reloaded.select_reels_to_post("perfectunion", reels, max_per_check=3) == []


def test_shortcode_to_pk_fallback_in_reel_info() -> None:
    reel = ReelInfo(username="perfectunion", shortcode="DhB0GmzC8og")
    assert reel.pk_int == 4053750292004194848


def test_manual_link_before_subscribing_prevents_duplicate_on_first_sweep(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    pasted = ReelInfo(username="perfectunion", shortcode="DhB0GmzC8og")
    store.mark_posted(pasted)

    # User then subscribes to @perfectunion and the next sweep fetches its latest reels
    reels = [
        ReelInfo(username="perfectunion", shortcode="DhB0GmzC8og", pk="4053750292004194848"),
        ReelInfo(username="perfectunion", shortcode="DhBIEjlI4b7", pk="4053556637064201979"),
    ]
    assert store.select_reels_to_post("perfectunion", reels, max_per_check=3) == []

    # When a newer reel is published later, it IS selected
    reels_with_new = [
        ReelInfo(username="perfectunion", shortcode="DhJB4UrBhPd", pk="4054900000000000000"),
        *reels,
    ]
    selected = store.select_reels_to_post("perfectunion", reels_with_new, max_per_check=3)
    assert [r.shortcode for r in selected] == ["DhJB4UrBhPd"]


def test_marking_older_reel_does_not_regress_high_watermark(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.mark_posted(ReelInfo(username="perfectunion", shortcode="NEWEST", pk="500"))
    store.mark_posted(ReelInfo(username="perfectunion", shortcode="OLDER", pk="300"))

    acc = store.get_account_state("perfectunion")
    assert acc is not None
    assert acc["last_shortcode"] == "NEWEST"
    assert acc["last_pk"] == "500"
    assert set(acc["posted_shortcodes"]) == {"NEWEST", "OLDER"}

    reels = [
        ReelInfo(username="perfectunion", shortcode="NEWEST", pk="500"),
        ReelInfo(username="perfectunion", shortcode="MIDDLE", pk="400"),
        ReelInfo(username="perfectunion", shortcode="OLDER", pk="300"),
    ]
    assert store.select_reels_to_post("perfectunion", reels, max_per_check=3) == []
