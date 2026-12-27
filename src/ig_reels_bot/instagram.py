"""Fetch latest Reels metadata from Instagram profiles."""

from __future__ import annotations

import contextlib
import http.cookiejar
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import requests

from .models import ReelInfo

logger = logging.getLogger(__name__)

_JSON_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_SCRIPT_SRC_RE = re.compile(r'<script[^>]*src=["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_PROFILE_ID_RE = re.compile(
    r'"profile_id":"(\d+)"|"props":\{"id":"(\d+)"'
)
_DTSG_RE = re.compile(r'"DTSGInitialData",\[\],\{"token":"([^"]+)"')
_LSD_RE = re.compile(r'"LSD",\[\],\{"token":"([^"]+)"')
_JAZOEST_RE = re.compile(r"jazoest=(\d+)")
_DOC_ID_RE = re.compile(
    r'__d\("PolarisProfileReelsTabContentQuery_instagramRelayOperation"'
    r'[^;]*a\.exports="(\d+)"'
)
_MEDIA_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/"
    r"(?:(?!share/)([A-Za-z0-9._]+)/)?"
    r"(reel|reels|p|tv)/([A-Za-z0-9_-]+)/?"
    r"(?:\?[^\s<>()]+)?",
    re.IGNORECASE,
)
_SHARE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/"
    r"share/(?:(?:reel|reels|p|tv)/)?([A-Za-z0-9_-]+)/?"
    r"(?:\?[^\s<>()]+)?",
    re.IGNORECASE,
)
_PROFILE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/([A-Za-z0-9._]+)/?(?:reels/?)?(?:\?[^\s<>()]+)?(?:\s|$)",
    re.IGNORECASE,
)
_CANONICAL_OR_OG_RE = re.compile(
    r'(?:rel=["\']canonical["\']|property=["\']og:url["\'])\s+content=["\']([^"\']+)["\']'
    r'|href=["\']([^"\']+)["\']\s+rel=["\']canonical["\']'
    r'|content=["\']([^"\']+)["\']\s+property=["\']og:url["\']',
    re.IGNORECASE,
)
_NON_PROFILE_SEGMENTS = {
    "reel",
    "reels",
    "p",
    "tv",
    "share",
    "stories",
    "explore",
    "accounts",
    "direct",
}

_DEFAULT_REELS_DOC_ID = "29460803340213850"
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


def cookies_has_sessionid(cookies_file: Path | None) -> bool:
    """Return True if `cookies_file` exists and contains a non-empty `sessionid` cookie."""
    if not cookies_file or not cookies_file.exists():
        return False
    jar = http.cookiejar.MozillaCookieJar(str(cookies_file))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return False
    return any(c.name == "sessionid" and c.value for c in jar)


def extract_instagram_media_urls(text: str) -> list[tuple[str, str, str | None]]:
    """Extract normalized direct Instagram Reel/post URLs from arbitrary message text.

    Returns a deduplicated list of `(normalized_url, shortcode, url_username)` tuples.
    Share URLs (`/share/...`) are excluded here and handled by `extract_instagram_share_urls`.
    """
    results: list[tuple[str, str, str | None]] = []
    seen_codes: set[str] = set()
    for match in _MEDIA_URL_RE.finditer(text):
        maybe_user, kind, shortcode = match.group(1), match.group(2).lower(), match.group(3)
        if shortcode in seen_codes:
            continue
        seen_codes.add(shortcode)
        canonical_kind = "reel" if kind == "reels" else kind
        normalized_url = f"https://www.instagram.com/{canonical_kind}/{shortcode}/"
        url_user = (
            maybe_user
            if maybe_user and maybe_user.lower() not in _NON_PROFILE_SEGMENTS
            else None
        )
        results.append((normalized_url, shortcode, url_user))
    return results


def extract_instagram_share_urls(text: str) -> list[str]:
    """Extract Instagram `/share/...` URLs from message text."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in _SHARE_URL_RE.finditer(text):
        clean_url = match.group(0).split("?", 1)[0].rstrip("/") + "/"
        if clean_url not in seen:
            seen.add(clean_url)
            urls.append(clean_url)
    return urls


def _extract_media_from_url_or_next(candidate_url: str) -> tuple[str, str, str | None] | None:
    """Match a direct media URL, including inside `/accounts/login/?next=...`."""
    direct = extract_instagram_media_urls(candidate_url)
    if direct:
        return direct[0]
    parsed = urlparse(candidate_url)
    next_vals = parse_qs(parsed.query).get("next") or []
    for raw_next in next_vals:
        unquoted = unquote(raw_next)
        direct = extract_instagram_media_urls(unquoted)
        if direct:
            return direct[0]
    return None


def resolve_instagram_share_url(
    share_url: str,
    *,
    cookies_file: Path | None = None,
    session: requests.Session | None = None,
    timeout_seconds: float = 15.0,
) -> tuple[str, str, str | None]:
    """Resolve an Instagram `/share/...` URL to `(canonical_url, shortcode, url_username)`.

    First tries link-preview crawler User-Agents without cookies (Instagram issues a
    direct 302 redirect to `/reel/<shortcode>/` without touching or requiring an account
    session), then falls back to browser User-Agents with optional cookies.
    """
    attempts: list[tuple[requests.Session, str]] = []
    if session is not None:
        attempts.extend([
            (session, "facebookexternalhit/1.1"),
            (session, _DEFAULT_HEADERS["User-Agent"]),
        ])
    else:
        anon_sess = requests.Session()
        attempts.extend([
            (anon_sess, "facebookexternalhit/1.1"),
            (anon_sess, "WhatsApp/2.23.20.0"),
        ])
        browser_sess = requests.Session()
        if cookies_file and cookies_file.exists():
            jar = http.cookiejar.MozillaCookieJar(str(cookies_file))
            with contextlib.suppress(Exception):
                jar.load(ignore_discard=True, ignore_expires=True)
                browser_sess.cookies.update(jar)
        attempts.extend([
            (browser_sess, _DEFAULT_HEADERS["User-Agent"]),
            (
                browser_sess,
                "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
            ),
        ])

    saw_login_wall = False
    saw_challenge = False

    for sess, ua in attempts:
        headers = {**_DEFAULT_HEADERS, "User-Agent": ua}
        try:
            resp = sess.get(
                share_url,
                headers=headers,
                timeout=timeout_seconds,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            raise InstagramFetchError(
                f"Network error resolving share link {share_url}: {exc}"
            ) from exc

        for hop in [*resp.history, resp]:
            loc = hop.headers.get("location") or ""
            for candidate in (getattr(hop, "url", "") or "", loc):
                if not candidate:
                    continue
                low = candidate.lower()
                if "/accounts/login" in low:
                    saw_login_wall = True
                if any(
                    marker in low
                    for marker in (
                        "update_risky_contactpoint",
                        "/challenge/",
                        "/checkpoint",
                        "__coig_challenge",
                        "/accounts/suspended",
                    )
                ):
                    saw_challenge = True
                resolved = _extract_media_from_url_or_next(candidate)
                if resolved:
                    return resolved

        for match in _CANONICAL_OR_OG_RE.finditer(resp.text):
            href = match.group(1) or match.group(2) or match.group(3) or ""
            resolved = _extract_media_from_url_or_next(href)
            if resolved:
                return resolved

        embedded = extract_instagram_media_urls(resp.text.replace("\\/", "/"))
        if embedded:
            return embedded[0]

    hint = ""
    if not cookies_has_sessionid(cookies_file):
        hint = (
            " (note: cookies.txt has no active 'sessionid' cookie; re-export cookies.txt "
            "with HttpOnly cookies from a logged-in Instagram session)"
        )
    if saw_challenge:
        raise AccountAccessError(
            f"Instagram session hit a verification challenge while resolving {share_url}; "
            "verify the account in Instagram and re-export cookies.txt."
        )
    if saw_login_wall:
        raise AccountAccessError(
            f"Instagram redirected share link {share_url} to login wall{hint}."
        )
    raise AccountAccessError(
        f"Could not resolve share link {share_url} to a Reel/Post{hint}."
    )


def has_instagram_profile_url(text: str) -> bool:
    """Return True if `text` contains an Instagram profile URL (not a Reel/post link)."""
    for match in _PROFILE_URL_RE.finditer(text):
        segment = match.group(1).lower()
        if segment not in _NON_PROFILE_SEGMENTS:
            return True
    return False


class LoginWallError(AccountAccessError):
    """Raised when Instagram enforces a login redirect (/accounts/login/)."""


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


def _extract_media_node(edge: Any) -> dict[str, Any] | None:
    """Normalize Relay edge nodes across logged-out and logged-in schemas."""
    if not isinstance(edge, dict):
        return None
    node = edge.get("node")
    if not isinstance(node, dict):
        return None
    media = node.get("media")
    return media if isinstance(media, dict) else node


def _append_reel_if_new(
    reels: list[ReelInfo],
    seen_codes: set[str],
    username: str,
    media: dict[str, Any],
) -> None:
    code = str(media.get("code") or media.get("shortcode") or "").strip()
    pk = str(media.get("pk") or media.get("id") or "").strip()
    if not code or code in seen_codes:
        return
    seen_codes.add(code)
    pinned_ids = media.get("clips_tab_pinned_user_ids") or []
    reels.append(
        ReelInfo(
            username=username,
            shortcode=code,
            pk=pk,
            is_pinned=bool(pinned_ids),
        )
    )


def _is_video_or_reel(media: dict[str, Any]) -> bool:
    product_type = str(media.get("product_type") or "").lower()
    typename = str(media.get("__typename") or "")
    media_type = media.get("media_type")
    return (
        product_type == "clips"
        or "Video" in typename
        or media_type == 2
        or bool(media.get("is_video"))
    )


def _extract_profile_id(html: str) -> str | None:
    match = _PROFILE_ID_RE.search(html)
    if not match:
        return None
    return match.group(1) or match.group(2)


def parse_reels_from_html(username: str, html: str) -> tuple[list[ReelInfo], bool]:
    """Extract Reels from Instagram profile/reels HTML.

    Returns `(reels, user_found_flag)`. If `user_found_flag` is False, Instagram
    likely returned a login wall, age-gate (`xig_user_by_username: null`), or 404 page.
    """
    reels: list[ReelInfo] = []
    seen_codes: set[str] = set()
    saw_user_payload = False
    saw_null_user = False

    interesting_keys = (
        "polaris_clips_connection",
        "polaris_ordered_timeline_connection",
        "xdt_api__v1__clips__user__connection_v2",
        "xdt_api__v1__feed__user_timeline_graphql_connection",
        "xig_user_by_username",
    )

    for raw_json in _JSON_SCRIPT_RE.findall(html):
        if not any(k in raw_json for k in interesting_keys):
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

        for clips_key in (
            "polaris_clips_connection",
            "xdt_api__v1__clips__user__connection_v2",
        ):
            clips_conn = _find_key_recursive(payload, clips_key)
            if isinstance(clips_conn, dict):
                saw_user_payload = True
                for edge in clips_conn.get("edges", []):
                    media = _extract_media_node(edge)
                    if media is not None:
                        _append_reel_if_new(reels, seen_codes, username, media)

        if not reels:
            for timeline_key in (
                "polaris_ordered_timeline_connection",
                "xdt_api__v1__feed__user_timeline_graphql_connection",
            ):
                timeline_conn = _find_key_recursive(payload, timeline_key)
                if isinstance(timeline_conn, dict):
                    saw_user_payload = True
                    for edge in timeline_conn.get("edges", []):
                        media = _extract_media_node(edge)
                        if media is not None and _is_video_or_reel(media):
                            _append_reel_if_new(reels, seen_codes, username, media)

    if saw_user_payload:
        return reels, True

    title_match = _TITLE_RE.search(html)
    title = title_match.group(1).strip() if title_match else ""
    if saw_null_user or title == "Instagram" or "Log in" in title:
        return [], False
    return reels, bool(reels)


def _redirect_block_reason(resp: requests.Response) -> str | None:
    """Return a clear reason if `resp` redirects to an Instagram auth or challenge gate."""
    if resp.status_code not in (301, 302, 303, 307, 308):
        return None
    location = (resp.headers.get("location") or resp.headers.get("Location") or "").lower()
    if any(
        marker in location
        for marker in (
            "update_risky_contactpoint",
            "/challenge/",
            "/checkpoint",
            "__coig_challenge",
            "/accounts/suspended",
        )
    ):
        return (
            "Instagram requires account verification/checkpoint on the session in cookies.txt "
            "(redirected to challenge). Open Instagram in your browser, complete the check, "
            "and re-export cookies.txt."
        )
    if "/accounts/login" in location or "is_from_rle" in location:
        return (
            "redirected to Instagram login wall (/accounts/login/). "
            "Provide or refresh IG_COOKIES_FILE (cookies.txt) from a logged-in session."
        )
    return None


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
        self._reels_doc_id = _DEFAULT_REELS_DOC_ID
        self._doc_id_refreshed = False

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

    def _get_with_retry(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        allow_redirects: bool = False,
    ) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.session.get(
                    url,
                    headers=headers,
                    timeout=self.timeout_seconds,
                    allow_redirects=allow_redirects,
                )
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

    def _ensure_csrf_cookie(self) -> str:
        csrf = self.session.cookies.get("csrftoken", "")
        if csrf:
            return csrf
        with contextlib.suppress(InstagramFetchError):
            self._get_with_retry("https://www.instagram.com/", allow_redirects=True)
        return self.session.cookies.get("csrftoken", "")

    def _discover_reels_doc_id(self, html: str) -> str | None:
        """Scan page JS bundles for the active PolarisProfileReelsTabContentQuery doc_id."""
        for src in _SCRIPT_SRC_RE.findall(html):
            if "static.cdninstagram.com" not in src or not (
                src.endswith(".js") or ".js?" in src
            ):
                continue
            try:
                resp = self.session.get(src, timeout=10.0)
                if resp.status_code != 200:
                    continue
            except requests.RequestException:
                continue
            match = _DOC_ID_RE.search(resp.text)
            if match:
                return match.group(1)
        return None

    def _query_graphql_reels(
        self,
        username: str,
        profile_id: str,
        html: str,
        doc_id: str,
    ) -> list[ReelInfo] | None:
        csrf = self._ensure_csrf_cookie()
        fb_dtsg = (_DTSG_RE.findall(html) or [""])[0]
        lsd = (_LSD_RE.findall(html) or [""])[0]
        jazoest = (_JAZOEST_RE.findall(html) or [""])[0]

        variables = {
            "data": {
                "include_feed_video": True,
                "page_size": 12,
                "target_user_id": profile_id,
            },
            "user_id": profile_id,
            "__relay_internal__pv__PolarisProductTagIndicatorEnabledrelayprovider": False,
            "__relay_internal__pv__PolarisShortDramaEnabledrelayprovider": False,
        }
        headers = {
            "X-IG-App-ID": _IG_APP_ID,
            "X-CSRFToken": csrf,
            "X-FB-LSD": lsd,
            "X-FB-Friendly-Name": "PolarisProfileReelsTabContentQuery",
            "X-ASBD-ID": "129477",
            "Referer": f"https://www.instagram.com/{username}/reels/",
            "Origin": "https://www.instagram.com",
            "Accept": "*/*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        data = {
            "av": self.session.cookies.get("ds_user_id", "0"),
            "__user": "0",
            "__a": "1",
            "__req": "1",
            "__comet_req": "7",
            "fb_dtsg": fb_dtsg,
            "jazoest": jazoest,
            "lsd": lsd,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": "PolarisProfileReelsTabContentQuery",
            "variables": json.dumps(variables),
            "server_timestamps": "true",
            "doc_id": doc_id,
        }
        resp = self.session.post(
            "https://www.instagram.com/graphql/query",
            headers=headers,
            data=data,
            timeout=self.timeout_seconds,
            allow_redirects=False,
        )
        if _redirect_block_reason(resp) is not None or resp.status_code in (401, 403):
            raise LoginWallError(
                f"Instagram session cookie expired or rejected for @{username}; "
                "re-export cookies.txt."
            )
        if resp.status_code != 200:
            return None

        try:
            payload = resp.json()
        except ValueError:
            return None

        if payload.get("errors") and not (payload.get("data") or {}).get("fetch__XDTUserDict"):
            return None

        user_dict = (payload.get("data") or {}).get("fetch__XDTUserDict")
        if user_dict is None:
            return None

        edges = ((user_dict.get("clips_connection") or {}).get("edges")) or []
        reels: list[ReelInfo] = []
        seen_codes: set[str] = set()
        for edge in edges:
            media = _extract_media_node(edge)
            if media is not None:
                _append_reel_if_new(reels, seen_codes, username, media)
        return reels

    def _fetch_graphql_reels(self, username: str, html: str) -> list[ReelInfo] | None:
        profile_id = _extract_profile_id(html)
        if not profile_id:
            return None

        reels = self._query_graphql_reels(username, profile_id, html, self._reels_doc_id)
        if reels is not None:
            return reels

        if not self._doc_id_refreshed:
            self._doc_id_refreshed = True
            discovered = self._discover_reels_doc_id(html)
            if discovered and discovered != self._reels_doc_id:
                logger.info("Updated PolarisProfileReelsTabContentQuery doc_id=%s", discovered)
                self._reels_doc_id = discovered
                return self._query_graphql_reels(username, profile_id, html, discovered)
        return None

    def fetch_reels(self, username: str) -> list[ReelInfo]:
        """Return recent Reels for `username` (newest-first)."""
        reels_url = f"https://www.instagram.com/{username}/reels/"
        resp = self._get_with_retry(reels_url, allow_redirects=False)

        if (block_reason := _redirect_block_reason(resp)) is not None:
            raise LoginWallError(f"@{username}: {block_reason}")

        if resp.status_code == 404:
            raise AccountAccessError(f"Instagram account @{username} returned 404 Not Found.")

        reels: list[ReelInfo] = []
        user_found = False
        if resp.status_code in (301, 302, 303, 307, 308):
            location = (resp.headers.get("location") or resp.headers.get("Location") or "").strip()
            target_path = urlparse(location).path.strip("/").lower()
            if target_path != username.lower():
                loc_note = f" (-> {location})" if location else ""
                raise InstagramFetchError(
                    f"Unexpected HTTP {resp.status_code} fetching @{username}/reels/{loc_note}."
                )
        elif resp.status_code != 200:
            raise InstagramFetchError(
                f"Unexpected HTTP {resp.status_code} fetching @{username}/reels/."
            )
        else:
            reels, user_found = parse_reels_from_html(username, resp.text)
            if reels:
                return sorted(reels, key=lambda r: r.pk_int, reverse=True)

            gql_reels = self._fetch_graphql_reels(username, resp.text)
            if gql_reels is not None:
                return sorted(gql_reels, key=lambda r: r.pk_int, reverse=True)

        # Fallback to profile main page (covers accounts whose Reels appear in timeline)
        if not user_found:
            profile_resp = self._get_with_retry(
                f"https://www.instagram.com/{username}/", allow_redirects=False
            )
            if (profile_reason := _redirect_block_reason(profile_resp)) is not None:
                raise LoginWallError(f"@{username}: {profile_reason}")
            if profile_resp.status_code == 200:
                profile_reels, profile_found = parse_reels_from_html(username, profile_resp.text)
                user_found = user_found or profile_found
                if profile_reels:
                    return sorted(profile_reels, key=lambda r: r.pk_int, reverse=True)
                gql_profile_reels = self._fetch_graphql_reels(username, profile_resp.text)
                if gql_profile_reels is not None:
                    return sorted(gql_profile_reels, key=lambda r: r.pk_int, reverse=True)

        if not user_found:
            raise AccountAccessError(
                f"@{username} is login-walled, age-gated, private, or does not exist. "
                "Provide IG_COOKIES_FILE with a logged-in session if the account is restricted."
            )
        return []
