"""Telegram Bot API client for uploading Reels and handling bot commands."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)


class TelegramAPIError(RuntimeError):
    """Raised when the Telegram Bot API returns an error."""


class TelegramClient:
    """Minimal, resilient Telegram Bot API HTTP client."""

    def __init__(
        self,
        bot_token: str,
        default_chat_id: str,
        session: requests.Session | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.default_chat_id = str(default_chat_id)
        self.base_url = f"https://api.telegram.org/bot{bot_token}"
        self.session = session or requests.Session()

    def _request(
        self,
        method: str,
        *,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> Any:
        url = f"{self.base_url}/{method}"
        for attempt in range(3):
            resp = self.session.post(url, data=data, files=files, timeout=timeout)
            try:
                payload = resp.json()
            except ValueError as exc:
                raise TelegramAPIError(
                    f"Telegram {method} returned non-JSON HTTP {resp.status_code}: "
                    f"{resp.text[:200]}"
                ) from exc

            if payload.get("ok"):
                return payload.get("result")

            error_code = payload.get("error_code")
            description = payload.get("description", "Unknown Telegram API error")
            if error_code == 429:
                retry_after = int((payload.get("parameters") or {}).get("retry_after", 5))
                if attempt < 2:
                    logger.warning("Telegram rate limited; sleeping %ss", retry_after)
                    time.sleep(retry_after + 1)
                    continue
            raise TelegramAPIError(f"Telegram {method} failed ({error_code}): {description}")
        raise TelegramAPIError(f"Telegram {method} failed after retries.")

    def get_me(self) -> dict[str, Any]:
        """Return basic bot information to validate the token."""
        return self._request("getMe", timeout=15.0)

    def send_message(
        self,
        text: str,
        chat_id: str | int | None = None,
        disable_web_page_preview: bool = False,
    ) -> dict[str, Any]:
        """Send a plain text message to `chat_id` (defaults to configured group)."""
        return self._request(
            "sendMessage",
            data={
                "chat_id": str(chat_id or self.default_chat_id),
                "text": text,
                "disable_web_page_preview": str(disable_web_page_preview).lower(),
            },
            timeout=30.0,
        )

    def send_video(
        self,
        video_path: Path,
        caption: str,
        chat_id: str | int | None = None,
        width: int | None = None,
        height: int | None = None,
        duration: int | None = None,
    ) -> dict[str, Any]:
        """Upload a video file with caption to Telegram."""
        data: dict[str, Any] = {
            "chat_id": str(chat_id or self.default_chat_id),
            "caption": caption,
            "supports_streaming": "true",
        }
        if width:
            data["width"] = str(width)
        if height:
            data["height"] = str(height)
        if duration:
            data["duration"] = str(duration)

        with video_path.open("rb") as fh:
            return self._request(
                "sendVideo",
                data=data,
                files={"video": (video_path.name, fh, "video/mp4")},
                timeout=300.0,
            )

    def get_updates(self, offset: int = 0, timeout: int = 20) -> list[dict[str, Any]]:
        """Long-poll Telegram for incoming bot updates."""
        result = self._request(
            "getUpdates",
            data={
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": '["message"]',
            },
            timeout=float(timeout + 10),
        )
        return result if isinstance(result, list) else []
