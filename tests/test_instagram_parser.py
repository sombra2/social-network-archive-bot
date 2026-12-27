"""Tests for Instagram HTML embedded JSON parsing."""

import json
from unittest.mock import MagicMock

import pytest

from ig_reels_bot.instagram import (
    AccountAccessError,
    InstagramFetcher,
    LoginWallError,
    extract_instagram_media_urls,
    extract_instagram_share_urls,
    has_instagram_profile_url,
    parse_reels_from_html,
    resolve_instagram_share_url,
)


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


def test_parse_logged_in_xdt_clips_connection() -> None:
    html = _wrap_script(
        {
            "data": {
                "xdt_api__v1__clips__user__connection_v2": {
                    "edges": [
                        {
                            "node": {
                                "media": {
                                    "code": "AUTH_REEL_1",
                                    "pk": "9001",
                                    "clips_tab_pinned_user_ids": [],
                                }
                            }
                        }
                    ]
                }
            }
        }
    )

    reels, user_found = parse_reels_from_html("perfectunion", html)
    assert user_found is True
    assert [(r.shortcode, r.pk) for r in reels] == [("AUTH_REEL_1", "9001")]


def test_fetch_reels_detects_login_redirect_without_second_request() -> None:
    redirect_resp = MagicMock()
    redirect_resp.status_code = 302
    redirect_resp.headers = {
        "location": "https://www.instagram.com/accounts/login/?next=%2Fperfectunion%2Freels%2F"
    }

    session = MagicMock()
    session.get.return_value = redirect_resp

    fetcher = InstagramFetcher(session=session)
    with pytest.raises(LoginWallError):
        fetcher.fetch_reels("perfectunion")

    session.get.assert_called_once()


def test_fetch_reels_uses_graphql_when_authenticated_html_has_profile_id() -> None:
    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.text = (
        '<html><head><title>More Perfect Union (@perfectunion)</title></head>'
        '<body><script>{"profile_id":"42058280528"}</script>'
        '<script>["DTSGInitialData",[],{"token":"dtsg_tok"}]</script>'
        '<script>["LSD",[],{"token":"lsd_tok"}]</script></body></html>'
    )

    gql_resp = MagicMock()
    gql_resp.status_code = 200
    gql_resp.json.return_value = {
        "data": {
            "fetch__XDTUserDict": {
                "clips_connection": {
                    "edges": [
                        {
                            "node": {
                                "media": {
                                    "code": "DhB0GmzC8og",
                                    "pk": "4053750292004194848",
                                    "clips_tab_pinned_user_ids": [],
                                }
                            }
                        }
                    ]
                }
            }
        }
    }

    session = MagicMock()
    session.cookies.get.side_effect = lambda name, default="": {
        "csrftoken": "csrf_tok",
        "ds_user_id": "123",
    }.get(name, default)
    session.get.return_value = html_resp
    session.post.return_value = gql_resp

    fetcher = InstagramFetcher(session=session)
    reels = fetcher.fetch_reels("perfectunion")

    assert [(r.shortcode, r.pk) for r in reels] == [("DhB0GmzC8og", "4053750292004194848")]
    session.post.assert_called_once()


def test_extract_instagram_media_urls() -> None:
    msg = (
        "Check this https://www.instagram.com/reel/DhJB4UrBhPd/?igsh=abc "
        "and https://instagram.com/perfectunion/reels/DhB0GmzC8og/ "
        "plus https://m.instagram.com/p/Dg-z1PBBdG-/ "
        "and share https://www.instagram.com/share/reel/BAJxyz123/ "
        "and duplicate https://www.instagram.com/reel/DhJB4UrBhPd/"
    )
    assert extract_instagram_media_urls(msg) == [
        ("https://www.instagram.com/reel/DhJB4UrBhPd/", "DhJB4UrBhPd", None),
        ("https://www.instagram.com/reel/DhB0GmzC8og/", "DhB0GmzC8og", "perfectunion"),
        ("https://www.instagram.com/p/Dg-z1PBBdG-/", "Dg-z1PBBdG-", None),
    ]
    assert extract_instagram_share_urls(msg) == [
        "https://www.instagram.com/share/reel/BAJxyz123/",
    ]


def test_extract_instagram_share_urls_variants() -> None:
    msg = (
        "https://www.instagram.com/share/BAJabc99/?igsh=123 "
        "and https://instagram.com/share/p/BAJdef77/"
    )
    assert extract_instagram_share_urls(msg) == [
        "https://www.instagram.com/share/BAJabc99/",
        "https://instagram.com/share/p/BAJdef77/",
    ]


def test_resolve_instagram_share_url_via_redirect_and_login_next() -> None:
    # 1. Direct redirect to /reel/<shortcode>/
    resp = MagicMock()
    resp.history = []
    resp.headers = {}
    resp.url = "https://www.instagram.com/reel/DhB0GmzC8og/?igsh=123"
    resp.text = ""
    session = MagicMock()
    session.get.return_value = resp
    assert resolve_instagram_share_url(
        "https://www.instagram.com/share/reel/BAJ123/", session=session
    ) == ("https://www.instagram.com/reel/DhB0GmzC8og/", "DhB0GmzC8og", None)

    # 2. Login redirect carrying ?next=https://www.instagram.com/reel/<shortcode>/
    login_resp = MagicMock()
    login_resp.history = []
    login_resp.headers = {}
    login_resp.url = (
        "https://www.instagram.com/accounts/login/"
        "?next=https%3A%2F%2Fwww.instagram.com%2Freel%2FDhJB4UrBhPd%2F"
    )
    login_resp.text = ""
    session.get.return_value = login_resp
    assert resolve_instagram_share_url(
        "https://www.instagram.com/share/BAJ999/", session=session
    ) == ("https://www.instagram.com/reel/DhJB4UrBhPd/", "DhJB4UrBhPd", None)

    # 3. Unresolvable login wall raises AccountAccessError
    dead_resp = MagicMock()
    dead_resp.history = []
    dead_resp.headers = {}
    dead_resp.url = "https://www.instagram.com/accounts/login/"
    dead_resp.text = "<html></html>"
    session.get.return_value = dead_resp
    with pytest.raises(AccountAccessError):
        resolve_instagram_share_url(
            "https://www.instagram.com/share/BAJdead/", session=session
        )


def test_has_instagram_profile_url() -> None:
    assert has_instagram_profile_url("https://www.instagram.com/perfectunion/") is True
    assert has_instagram_profile_url("https://www.instagram.com/perfectunion/reels/") is True
    assert has_instagram_profile_url("https://www.instagram.com/share/BAJ123/") is False
    assert has_instagram_profile_url("https://www.instagram.com/reel/DhJB4UrBhPd/") is False


def test_fetcher_raises_login_wall_on_challenge_redirect() -> None:
    resp = MagicMock()
    resp.status_code = 302
    resp.headers = {
        "Location": (
            "https://www.instagram.com/accounts/update_risky_contactpoint/"
            "?challenge_context=abc&__coig_challenge_redirected=1"
        )
    }
    resp.text = ""
    session = MagicMock()
    session.get.return_value = resp

    fetcher = InstagramFetcher(session=session)
    with pytest.raises(LoginWallError, match="challenge"):
        fetcher.fetch_reels("perfectunion")


def test_fetcher_falls_back_to_profile_when_reels_tab_redirects_to_profile() -> None:
    redir_resp = MagicMock()
    redir_resp.status_code = 302
    redir_resp.headers = {"Location": "https://www.instagram.com/thismustbe.fake/"}
    redir_resp.text = ""

    profile_html = _wrap_script(
        {
            "xdt_api__v1__clips__user__connection_v2": {
                "edges": [{"node": {"media": {"code": "DhTebpwASjU", "pk": "987654321"}}}]
            }
        }
    )
    profile_resp = MagicMock()
    profile_resp.status_code = 200
    profile_resp.headers = {}
    profile_resp.text = profile_html

    session = MagicMock()
    session.get.side_effect = [redir_resp, profile_resp]

    fetcher = InstagramFetcher(session=session)
    reels = fetcher.fetch_reels("thismustbe.fake")
    assert [r.shortcode for r in reels] == ["DhTebpwASjU"]
