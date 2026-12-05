"""Fetch latest Reels metadata from Instagram profiles."""

from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import requests

from .models import ReelInfo

logger = logging.getLogger(__name__)

_JSON_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_IG_APP_ID = "936619743392459"
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
}


class InstagramFetchError(RuntimeError):
    """Raised when fetching an Instagram profile fails."""


class AccountAccessError(InstagramFetchError):
    """Raised when an account is unavailable, private, age-gated, or login-walled."""


def _find_key_recursive(obj: Any, target_key: str) -> Any:
    """Depth-first search for `target_key` inside nested dicts/lists."""
    if isinstance(obj, dict):
        if target_key in obj:
            return obj[target_key]
        for value in obj.values():
            found = _find_key_recursive(value, target_key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key_recursive(item, target_key)
            if found is not None:
                return found
    return None


def parse_reels_from_html(username: str, html: str) -> tuple[list[ReelInfo], bool]:
    """Extract Reels from Instagram profile/reels HTML.

    Returns `(reels, user_found_flag)`. If `user_found_flag` is False, Instagram
    likely returned a login wall, age-gate (`xig_user_by_username: null`), or 404 page.
    """
    reels: list[ReelInfo] = []
    seen_codes: set[str] = set()
    saw_user_payload = False
    saw_null_user = False

    for raw_json in _JSON_SCRIPT_RE.findall(html):
        if (
            "polaris_clips_connection" not in raw_json
            and "polaris_ordered_timeline_connection" not in raw_json
            and "xig_user_by_username" not in raw_json
        ):
            continue
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue

        user_obj = _find_key_recursive(payload, "xig_user_by_username")
        if user_obj is None and "xig_user_by_username" in raw_json:
            saw_null_user = True
        elif isinstance(user_obj, dict) and user_obj:
            saw_user_payload = True

        clips_conn = _find_key_recursive(payload, "polaris_clips_connection")
        if isinstance(clips_conn, dict):
            saw_user_payload = True
            for edge in clips_conn.get("edges", []):
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                code = str(node.get("code") or "").strip()
                pk = str(node.get("pk") or "").strip()
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                pinned_ids = node.get("clips_tab_pinned_user_ids") or []
                reels.append(
                    ReelInfo(
                        username=username,
                        shortcode=code,
                        pk=pk,
                        is_pinned=bool(pinned_ids),
                    )
                )

        if not reels:
            timeline_conn = _find_key_recursive(payload, "polaris_ordered_timeline_connection")
            if isinstance(timeline_conn, dict):
                saw_user_payload = True
                for edge in timeline_conn.get("edges", []):
                    node = edge.get("node") if isinstance(edge, dict) else None
                    if not isinstance(node, dict):
                        continue
                    product_type = str(node.get("product_type") or "").lower()
                    typename = str(node.get("__typename") or "")
                    if product_type != "clips" and "Video" not in typename:
                        continue
                    code = str(node.get("code") or "").strip()
                    pk = str(node.get("pk") or "").strip()
                    if not code or code in seen_codes:
                        continue
                    seen_codes.add(code)
                    reels.append(
                        ReelInfo(
                            username=username,
                            shortcode=code,
                            pk=pk,
                            is_pinned=bool(node.get("clips_tab_pinned_user_ids")),
                        )
                    )

    if saw_user_payload:
        return reels, True

    title_match = _TITLE_RE.search(html)
    title = title_match.group(1).strip() if title_match else ""
    if saw_null_user or title == "Instagram":
        return [], False
    return reels, bool(reels)


class InstagramFetcher:
    """Fetches recent Reels for public (or cookie-accessible) Instagram accounts."""

    def __init__(
        self,
        cookies_file: Path | None = None,
        timeout_seconds: float = 20.0,
        session: requests.Session | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.session = session or requests.Session()
        self.session.headers.update(_DEFAULT_HEADERS)
        self.has_auth_cookie = False

        if cookies_file and cookies_file.exists():
            jar = http.cookiejar.MozillaCookieJar(str(cookies_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            self.session.cookies.update(jar)
            self.has_auth_cookie = any(c.name == "sessionid" and c.value for c in jar)
            logger.info(
                "Loaded Instagram cookies from %s (authenticated=%s)",
                cookies_file,
                self.has_auth_cookie,
            )

    def _get_with_retry(self, url: str, headers: dict[str, str] | None = None) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.session.get(url, headers=headers, timeout=self.timeout_seconds)
                if resp.status_code in (429, 500, 502, 503, 504):
                    delay = 2.0 * (2**attempt)
                    logger.warning(
                        "HTTP %s from %s; retrying in %.1fs", resp.status_code, url, delay
                    )
                    time.sleep(delay)
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                delay = 2.0 * (2**attempt)
                logger.warning("Request error for %s (%s); retrying in %.1fs", url, exc, delay)
                time.sleep(delay)
        raise InstagramFetchError(f"Failed to fetch {url}: {last_exc}")

    def _fetch_authenticated_clips(self, username: str) -> list[ReelInfo]:
        """Fallback using authenticated web API endpoints when `sessionid` cookie is set."""
        csrf = self.session.cookies.get("csrftoken", "")
        api_headers = {
            "X-IG-App-ID": _IG_APP_ID,
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://www.instagram.com/{username}/reels/",
            "Accept": "*/*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
        }
        profile_resp = self._get_with_retry(
            f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}",
            headers=api_headers,
        )
        if profile_resp.status_code != 200:
            raise AccountAccessError(
                f"Authenticated profile lookup failed for @{username} "
                f"(HTTP {profile_resp.status_code})."
            )

        user_data = (profile_resp.json().get("data") or {}).get("user")
        if not isinstance(user_data, dict) or not user_data.get("id"):
            raise AccountAccessError(f"@{username} could not be resolved via Instagram API.")

        user_id = str(user_data["id"])
        clips_resp = self.session.post(
            "https://www.instagram.com/api/v1/clips/user/",
            headers=api_headers,
            data={
                "target_user_id": user_id,
                "page_size": "12",
                "include_feed_video": "true",
            },
            timeout=self.timeout_seconds,
        )
        if clips_resp.status_code == 200:
            reels: list[ReelInfo] = []
            for item in clips_resp.json().get("items", []):
                media = item.get("media") if isinstance(item, dict) else None
                if not isinstance(media, dict):
                    continue
                code = str(media.get("code") or "").strip()
                pk = str(media.get("pk") or "").strip()
                if code:
                    reels.append(
                        ReelInfo(
                            username=username,
                            shortcode=code,
                            pk=pk,
                            is_pinned=bool(media.get("clips_tab_pinned_user_ids")),
                        )
                    )
            if reels:
                return reels

        # Fallback to timeline edges returned inside web_profile_info
        edges = (user_data.get("edge_owner_to_timeline_media") or {}).get("edges") or []
        reels = []
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict) or not node.get("is_video"):
                continue
            code = str(node.get("shortcode") or "").strip()
            pk = str(node.get("id") or "").strip()
            if code:
                reels.append(ReelInfo(username=username, shortcode=code, pk=pk))
        return reels

    def fetch_reels(self, username: str) -> list[ReelInfo]:
        """Return recent Reels for `username` (newest-first)."""
        reels_url = f"https://www.instagram.com/{username}/reels/"
        resp = self._get_with_retry(reels_url)
        if resp.status_code == 404:
            raise AccountAccessError(f"Instagram account @{username} returned 404 Not Found.")
        if resp.status_code != 200:
            raise InstagramFetchError(
                f"Unexpected HTTP {resp.status_code} fetching @{username}/reels/."
            )

        reels, user_found = parse_reels_from_html(username, resp.text)
        if reels:
            return sorted(reels, key=lambda r: r.pk_int, reverse=True)

        # Fallback to profile main page (covers accounts whose Reels appear in timeline)
        if not user_found or not reels:
            profile_resp = self._get_with_retry(f"https://www.instagram.com/{username}/")
            if profile_resp.status_code == 200:
                profile_reels, profile_found = parse_reels_from_html(username, profile_resp.text)
                user_found = user_found or profile_found
                if profile_reels:
                    return sorted(profile_reels, key=lambda r: r.pk_int, reverse=True)

        if self.has_auth_cookie:
            auth_reels = self._fetch_authenticated_clips(username)
            if auth_reels:
                return sorted(auth_reels, key=lambda r: r.pk_int, reverse=True)

        if not user_found:
            raise AccountAccessError(
                f"@{username} is login-walled, age-gated, private, or does not exist. "
                "Provide IG_COOKIES_FILE with a logged-in session if the account is restricted."
            )
        return []
