"""Persistent state tracking for seen reels and Telegram polling offset."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import ReelInfo


class StateStore:
    """JSON-backed state store with atomic writes."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"accounts": {}, "telegram_update_offset": 0}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Corrupt state file {self.state_file}: {exc}") from exc
        if not isinstance(raw, dict):
            return {"accounts": {}, "telegram_update_offset": 0}
        raw.setdefault("accounts", {})
        raw.setdefault("telegram_update_offset", 0)
        return raw

    def save(self) -> None:
        """Persist state atomically to disk."""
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

    def get_account_state(self, username: str) -> dict[str, Any] | None:
        """Return stored state dict for `username` (case-insensitive) or None."""
        accounts = self._data.get("accounts", {})
        key = username.lower()
        for existing_key, value in accounts.items():
            if existing_key.lower() == key:
                return value
        return None

    def mark_posted(self, reel: ReelInfo) -> None:
        """Record `reel` as the latest posted reel for `reel.username`."""
        accounts = self._data.setdefault("accounts", {})
        key = reel.username.lower()
        # Preserve existing casing key if already present, else store lowercase
        existing_key = next((k for k in accounts if k.lower() == key), key)
        accounts[existing_key] = {
            "last_shortcode": reel.shortcode,
            "last_pk": reel.pk,
            "last_url": reel.url,
            "updated_at": datetime.now(UTC).isoformat(),
        }

    @property
    def telegram_update_offset(self) -> int:
        return int(self._data.get("telegram_update_offset", 0))

    @telegram_update_offset.setter
    def telegram_update_offset(self, value: int) -> None:
        self._data["telegram_update_offset"] = int(value)

    def select_reels_to_post(
        self, username: str, reels: list[ReelInfo], max_per_check: int = 3
    ) -> list[ReelInfo]:
        """Determine which reels are new and should be posted in chronological order.

        - On first run (account not in state): returns only the single latest reel.
        - On subsequent runs: returns reels newer than the stored `last_pk`,
          ordered oldest-to-newest and capped at `max_per_check`.
        """
        if not reels:
            return []

        # Sort newest first using numeric pk (monotonically increasing with post time)
        ordered_desc = sorted(reels, key=lambda r: r.pk_int, reverse=True)
        prev = self.get_account_state(username)
        if not prev or not prev.get("last_shortcode"):
            return [ordered_desc[0]]

        last_shortcode = str(prev["last_shortcode"])
        try:
            last_pk = int(prev.get("last_pk") or 0)
        except (TypeError, ValueError):
            last_pk = 0

        if last_pk > 0:
            newer = [
                r for r in ordered_desc if r.pk_int > last_pk and r.shortcode != last_shortcode
            ]
        else:
            # Fallback if pk wasn't numeric: take until we hit last_shortcode
            newer = []
            for r in ordered_desc:
                if r.shortcode == last_shortcode:
                    break
                newer.append(r)

        if not newer:
            return []

        # Return oldest-to-newest among the new items, capped at max_per_check
        # (taking the most recent `max_per_check` if there's a large backlog)
        latest_slice = newer[:max_per_check]
        latest_slice.reverse()
        return latest_slice
