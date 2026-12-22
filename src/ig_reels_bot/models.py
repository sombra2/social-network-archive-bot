"""Data models shared across the Instagram Reels bot."""

from dataclasses import dataclass

_IG_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_IG_ALPHABET_INDEX = {ch: idx for idx, ch in enumerate(_IG_SHORTCODE_ALPHABET)}


def shortcode_to_pk(shortcode: str) -> int:
    """Decode a standard Instagram media shortcode into its numeric media PK.

    Returns 0 if `shortcode` is empty, longer than 11 characters, or contains
    characters outside Instagram's base64 alphabet.
    """
    code = shortcode.strip()
    if not code or len(code) > 11:
        return 0
    value = 0
    for ch in code:
        digit = _IG_ALPHABET_INDEX.get(ch)
        if digit is None:
            return 0
        value = value * 64 + digit
    return value


@dataclass(frozen=True, slots=True)
class ReelInfo:
    """Metadata describing a single Instagram Reel."""

    username: str
    shortcode: str
    pk: str = ""
    is_pinned: bool = False

    @property
    def url(self) -> str:
        """Return the canonical Instagram Reel URL."""
        return f"https://www.instagram.com/reel/{self.shortcode}/"

    @property
    def pk_int(self) -> int:
        """Return numeric media primary key for chronological ordering, or 0."""
        try:
            parsed = int(self.pk)
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
        return shortcode_to_pk(self.shortcode)

    def format_caption(self, custom_caption: str | None = None) -> str:
        """Format the Telegram caption in the exact requested style."""
        base = f"👤 @{self.username}\n🔗 {self.url}"
        cleaned = (custom_caption or "").strip()
        return f"{cleaned}\n{base}" if cleaned else base
