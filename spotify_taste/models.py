from dataclasses import dataclass
import re
import unicodedata

_PAREN_NOISE_RE = re.compile(
    r"\s*[\(\[][^\)\]]*(?:remaster(?:ed)?|feat\.?|ft\.?|version|edit|mix|mono|stereo|deluxe|bonus|live)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_DASH_NOISE_RE = re.compile(
    r"\s*-\s*(?:(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?|radio edit|single version|album version|mono|stereo|live).*$",
    re.IGNORECASE,
)
_FEAT_INLINE_RE = re.compile(r"\s+(?:feat\.?|ft\.?)\s+.*$", re.IGNORECASE)
_LIVE_TITLE_RE = re.compile(
    r"[\(\[][^\)\]]*\blive\b[^\)\]]*[\)\]]|\s[-–—]\s*live\b|\blive\s+(?:at|in|from|on)\b",
    re.IGNORECASE,
)


def is_live_title(name: str) -> bool:
    """True when a title carries an edition marker for a live recording."""
    return bool(_LIVE_TITLE_RE.search(name))


def normalize_text(value: str) -> str:
    """Fold case/width and replace punctuation with spaces while keeping all scripts."""
    raw = unicodedata.normalize("NFKC", value).casefold().strip()
    cleaned = " ".join(
        "".join(ch if ch.isalnum() else " " for ch in raw).split()
    )
    # Punctuation/emoji-only values keep their raw text so distinct titles never collapse to "".
    return cleaned or raw


def normalize_title(title: str) -> str:
    """Strip common edition/remaster/feat suffixes so duplicates match across releases."""
    cleaned = _PAREN_NOISE_RE.sub("", title)
    cleaned = _DASH_NOISE_RE.sub("", cleaned)
    cleaned = _FEAT_INLINE_RE.sub("", cleaned)
    return normalize_text(cleaned)


@dataclass(frozen=True)
class Track:
    id: str
    uri: str
    name: str
    artists: tuple[str, ...]
    album: str = ""
    url: str = ""
    added_at: str = ""
    explicit: bool = False
    release_year: int | None = None
    duration_ms: int | None = None

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def dedup_key(self) -> tuple[str, str]:
        return (normalize_title(self.name), normalize_text(self.primary_artist))

    def display(self) -> str:
        artist_str = ", ".join(self.artists) if self.artists else "Unknown Artist"
        return f"{artist_str} - {self.name}"


@dataclass(frozen=True)
class Suggestion:
    title: str
    artist: str
    reason: str = ""

    @property
    def dedup_key(self) -> tuple[str, str]:
        return (normalize_title(self.title), normalize_text(self.artist))


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str
    url: str
    tracks: tuple[Track, ...]
