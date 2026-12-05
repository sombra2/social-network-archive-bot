"""Manage the monitored Instagram accounts file."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def normalize_handle(raw: str) -> str:
    """Normalize an Instagram handle or profile URL to a bare username.

    Accepts formats such as `@perfectunion`, `perfectunion`,
    or `https://www.instagram.com/perfectunion/reels/`.
    """
    value = raw.strip()
    if not value:
        raise ValueError("Instagram handle cannot be empty.")

    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        if "instagram.com" not in parsed.netloc.lower():
            raise ValueError(f"Not an Instagram URL: {raw!r}")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            raise ValueError(f"Could not extract username from URL: {raw!r}")
        value = segments[0]

    value = value.lstrip("@").strip().rstrip("/")
    if not _USERNAME_RE.match(value):
        raise ValueError(
            f"Invalid Instagram handle {raw!r}. Expected 1-30 chars of letters, digits, '.' or '_'."
        )
    return value


def load_accounts(accounts_file: Path) -> list[str]:
    """Load and deduplicate normalized handles from `accounts_file`."""
    if not accounts_file.exists():
        return []

    handles: list[str] = []
    seen: set[str] = set()
    for line_no, raw_line in enumerate(accounts_file.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Support inline comments like `@handle # note`
        candidate = stripped.split("#", 1)[0].strip()
        if not candidate:
            continue
        try:
            handle = normalize_handle(candidate)
        except ValueError as exc:
            raise ValueError(f"{accounts_file}:{line_no}: {exc}") from exc

        key = handle.lower()
        if key not in seen:
            seen.add(key)
            handles.append(handle)
    return handles


def add_account(accounts_file: Path, raw_handle: str) -> tuple[str, bool]:
    """Add a handle to `accounts_file` if not already present.

    Returns `(normalized_handle, was_added)`.
    """
    handle = normalize_handle(raw_handle)
    existing = load_accounts(accounts_file)
    if any(item.lower() == handle.lower() for item in existing):
        return handle, False

    accounts_file.parent.mkdir(parents=True, exist_ok=True)
    if accounts_file.exists():
        content = accounts_file.read_text(encoding="utf-8")
        prefix = "" if (not content or content.endswith("\n")) else "\n"
        accounts_file.write_text(f"{content}{prefix}@{handle}\n", encoding="utf-8")
    else:
        accounts_file.write_text(f"@{handle}\n", encoding="utf-8")
    return handle, True


def remove_account(accounts_file: Path, raw_handle: str) -> tuple[str, bool]:
    """Remove a handle from `accounts_file`, preserving comments.

    Returns `(normalized_handle, was_removed)`.
    """
    handle = normalize_handle(raw_handle)
    if not accounts_file.exists():
        return handle, False

    target_lower = handle.lower()
    kept_lines: list[str] = []
    removed = False

    for line in accounts_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            kept_lines.append(line)
            continue
        candidate = stripped.split("#", 1)[0].strip()
        try:
            line_handle = normalize_handle(candidate)
        except ValueError:
            kept_lines.append(line)
            continue

        if line_handle.lower() == target_lower:
            removed = True
            continue
        kept_lines.append(line)

    if removed:
        text = "\n".join(kept_lines)
        if text and not text.endswith("\n"):
            text += "\n"
        accounts_file.write_text(text, encoding="utf-8")
    return handle, removed
