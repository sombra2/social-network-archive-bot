"""Data models shared across the Instagram Reels bot."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReelInfo:
    """Metadata describing a single Instagram Reel."""

    username: str
    shortcode: str
    pk: str
    is_pinned: bool = False

    @property
    def url(self) -> str:
        """Return the canonical Instagram Reel URL."""
        return f"https://www.instagram.com/reel/{self.shortcode}/"

    @property
    def pk_int(self) -> int:
        """Return numeric media primary key for chronological ordering, or 0."""
        try:
            return int(self.pk)
        except (TypeError, ValueError):
            return 0

    def format_caption(self) -> str:
        """Format the Telegram caption in the exact requested style."""
        return f"👤 @{self.username}\n🔗 {self.url}"
