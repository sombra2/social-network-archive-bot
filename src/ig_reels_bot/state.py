"""Persistent state tracking for seen reels and Telegram polling offset."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import ReelInfo

_MAX_ACCOUNT_HISTORY = 200
_MAX_GLOBAL_HISTORY = 500


class StateStore:
    """JSON-backed state store with file locking and atomic writes."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._lock_file = state_file.with_name(f"{state_file.name}.lock")
        self._data: dict[str, Any] = self._load()

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        self._lock_file.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_file.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {
                "accounts": {},
                "pending_links": {},
                "recent_shortcodes": [],
                "session_alert_sent": False,
                "telegram_update_offset": 0,
            }
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Corrupt state file {self.state_file}: {exc}") from exc
        if not isinstance(raw, dict):
            return {
                "accounts": {},
                "pending_links": {},
                "recent_shortcodes": [],
                "session_alert_sent": False,
                "telegram_update_offset": 0,
            }
        raw.setdefault("accounts", {})
        raw.setdefault("pending_links", {})
        raw.setdefault("recent_shortcodes", [])
        raw.setdefault("session_alert_sent", False)
        raw.setdefault("telegram_update_offset", 0)
        return raw

    def reload(self) -> None:
        """Reload state from disk under lock so concurrent processes stay in sync."""
        with self._file_lock():
            self._data = self._load()

    def _write_unlocked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.state_file.parent), prefix=".state_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.state_file)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def save(self) -> None:
        """Persist current in-memory state atomically to disk under lock."""
        with self._file_lock():
            self._write_unlocked()

    def _mutate(self, updater: Callable[[dict[str, Any]], None]) -> None:
        """Reload latest disk state, apply `updater`, and atomically persist under lock."""
        with self._file_lock():
            self._data = self._load()
            updater(self._data)
            self._write_unlocked()

    def get_account_state(self, username: str) -> dict[str, Any] | None:
        """Return stored state dict for `username` (case-insensitive) or None."""
        self.reload()
        accounts = self._data.get("accounts", {})
        key = username.lower()
        for existing_key, value in accounts.items():
            if existing_key.lower() == key:
                return value
        return None

    def mark_posted(self, reel: ReelInfo) -> None:
        """Record `reel` as posted without regressing the account's high-watermark."""

        def _update(data: dict[str, Any]) -> None:
            accounts = data.setdefault("accounts", {})
            key = reel.username.lower()
            existing_key = next((k for k in accounts if k.lower() == key), key)
            prev = accounts.get(existing_key) or {}

            history = [str(s) for s in prev.get("posted_shortcodes", []) if s]
            if prev.get("last_shortcode") and prev["last_shortcode"] not in history:
                history.append(str(prev["last_shortcode"]))
            if reel.shortcode not in history:
                history.append(reel.shortcode)
            history = history[-_MAX_ACCOUNT_HISTORY:]

            recent = [str(s) for s in data.get("recent_shortcodes", []) if s]
            if reel.shortcode not in recent:
                recent.append(reel.shortcode)
            data["recent_shortcodes"] = recent[-_MAX_GLOBAL_HISTORY:]

            new_pk = reel.pk_int
            try:
                old_pk = int(prev.get("last_pk") or 0)
            except (TypeError, ValueError):
                old_pk = 0

            should_advance_watermark = (
                not prev.get("last_shortcode")
                or (new_pk > 0 and old_pk > 0 and new_pk >= old_pk)
                or (old_pk == 0 and new_pk > 0)
                or (old_pk == 0 and new_pk == 0)
            )

            if should_advance_watermark:
                pk_str = str(reel.pk) if str(reel.pk).strip() else (str(new_pk) if new_pk else "")
                accounts[existing_key] = {
                    "last_shortcode": reel.shortcode,
                    "last_pk": pk_str,
                    "last_url": reel.url,
                    "posted_shortcodes": history,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            else:
                updated = dict(prev)
                updated["posted_shortcodes"] = history
                accounts[existing_key] = updated

        self._mutate(_update)

    def get_pending_link(
        self, chat_id: int | str, user_id: int | str
    ) -> list[dict[str, str | None]] | None:
        """Return queued links awaiting a caption for `(chat_id, user_id)` or None."""
        self.reload()
        pending = self._data.get("pending_links", {})
        entry = pending.get(f"{chat_id}:{user_id}")
        if isinstance(entry, list) and entry:
            return entry
        return None

    def set_pending_link(
        self,
        chat_id: int | str,
        user_id: int | str,
        links: list[tuple[str, str, str | None]],
    ) -> None:
        """Persist resolved Instagram links awaiting a user caption."""
        serialized = [
            {"url": url, "shortcode": shortcode, "url_username": url_username}
            for url, shortcode, url_username in links
        ]

        def _update(data: dict[str, Any]) -> None:
            pending = data.setdefault("pending_links", {})
            pending[f"{chat_id}:{user_id}"] = serialized

        self._mutate(_update)

    def clear_pending_link(self, chat_id: int | str, user_id: int | str) -> None:
        """Remove any pending caption prompt for `(chat_id, user_id)`."""

        def _update(data: dict[str, Any]) -> None:
            pending = data.get("pending_links")
            if isinstance(pending, dict):
                pending.pop(f"{chat_id}:{user_id}", None)

        self._mutate(_update)

    @property
    def session_alert_sent(self) -> bool:
        self.reload()
        return bool(self._data.get("session_alert_sent", False))

    @session_alert_sent.setter
    def session_alert_sent(self, value: bool) -> None:
        flag = bool(value)

        def _update(data: dict[str, Any]) -> None:
            data["session_alert_sent"] = flag

        self._mutate(_update)

    @property
    def telegram_update_offset(self) -> int:
        self.reload()
        return int(self._data.get("telegram_update_offset", 0))

    @telegram_update_offset.setter
    def telegram_update_offset(self, value: int) -> None:
        new_offset = int(value)

        def _update(data: dict[str, Any]) -> None:
            current = int(data.get("telegram_update_offset", 0))
            if new_offset > current:
                data["telegram_update_offset"] = new_offset

        self._mutate(_update)

    def select_reels_to_post(
        self, username: str, reels: list[ReelInfo], max_per_check: int = 3
    ) -> list[ReelInfo]:
        """Determine which reels are new and should be posted in chronological order.

        - On first run (account not in state): returns only the single latest reel
          (unless it was already posted manually via a pasted link).
        - On subsequent runs: returns reels newer than the stored `last_pk`
          (excluding any already-posted shortcodes), ordered oldest-to-newest
          and capped at `max_per_check`.
        """
        if not reels:
            return []

        self.reload()
        ordered_desc = sorted(reels, key=lambda r: r.pk_int, reverse=True)

        accounts = self._data.get("accounts", {})
        key = username.lower()
        prev = next(
            (val for existing_key, val in accounts.items() if existing_key.lower() == key),
            None,
        )

        seen_shortcodes: set[str] = {
            str(s) for s in self._data.get("recent_shortcodes", []) if s
        }
        if prev:
            if prev.get("last_shortcode"):
                seen_shortcodes.add(str(prev["last_shortcode"]))
            for code in prev.get("posted_shortcodes", []):
                if code:
                    seen_shortcodes.add(str(code))

        if not prev or not prev.get("last_shortcode"):
            latest = ordered_desc[0]
            return [] if latest.shortcode in seen_shortcodes else [latest]

        last_shortcode = str(prev["last_shortcode"])
        try:
            last_pk = int(prev.get("last_pk") or 0)
        except (TypeError, ValueError):
            last_pk = 0

        if last_pk > 0:
            newer = [
                r
                for r in ordered_desc
                if r.pk_int > last_pk and r.shortcode not in seen_shortcodes
            ]
        else:
            # Fallback if pk wasn't numeric: take until we hit last_shortcode
            newer = []
            for r in ordered_desc:
                if r.shortcode == last_shortcode:
                    break
                if r.shortcode not in seen_shortcodes:
                    newer.append(r)

        if not newer:
            return []

        latest_slice = newer[:max_per_check]
        latest_slice.reverse()
        return latest_slice
