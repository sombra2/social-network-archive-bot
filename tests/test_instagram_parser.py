"""Tests for Instagram HTML embedded JSON parsing."""

import json

from ig_reels_bot.instagram import parse_reels_from_html


def _wrap_script(payload: dict) -> str:
    body = f'<script type="application/json">{json.dumps(payload)}</script>'
    return f"<html><head><title>Profile</title></head><body>{body}</body></html>"


def test_parse_polaris_clips_connection() -> None:
    html = _wrap_script(
        {
            "require": [
                [
                    "RelayPrefetchedStreamCache",
                    "next",
                    [],
                    [
                        "adp_PolarisLoggedOutDesktopWWWProfileReelsTabContentQuery",
                        {
                            "__bbox": {
                                "result": {
                                    "data": {
                                        "xig_user_by_username": {
                                            "pk": "42",
                                            "polaris_clips_connection": {
                                                "edges": [
                                                    {
                                                        "node": {
                                                            "code": "PINNED1",
                                                            "pk": "100",
                                                            "clips_tab_pinned_user_ids": ["42"],
                                                        }
                                                    },
                                                    {
                                                        "node": {
                                                            "code": "LATEST1",
                                                            "pk": "500",
                                                            "clips_tab_pinned_user_ids": [],
                                                        }
                                                    },
                                                ]
                                            },
                                        }
                                    }
                                }
                            }
                        },
                    ],
                ]
            ]
        }
    )

    reels, user_found = parse_reels_from_html("perfectunion", html)
    assert user_found is True
    assert [(r.shortcode, r.pk, r.is_pinned) for r in reels] == [
        ("PINNED1", "100", True),
        ("LATEST1", "500", False),
    ]


def test_parse_null_user_returns_access_blocked() -> None:
    html = _wrap_script({"data": {"xig_user_by_username": None}})
    reels, user_found = parse_reels_from_html("lemme_draw_you", html)
    assert reels == []
    assert user_found is False
