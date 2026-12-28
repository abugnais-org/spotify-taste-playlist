import json
import re
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import Playlist, Track, is_live_title, normalize_text, normalize_title

API_BASE = "https://api.spotify.com/v1"
MAX_LIKED_PAGE_SIZE = 50
MAX_SEARCH_LIMIT = 10  # Spotify Development Mode cap (Feb 2026)
MAX_PLAYLIST_ADD_BATCH = 100
MAX_RETRIES = 3


def extract_playlist_id(value: str) -> str:
    """Accept a Spotify playlist URL/URI or bare ID and return the playlist ID."""
    raw = value.strip()
    match = re.search(r"(?:playlist[/:])([A-Za-z0-9]+)", raw)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9]+", raw):
        return raw
    raise RuntimeError(f"Invalid Spotify playlist URL or ID: {value!r}")


def _parse_track(raw: dict[str, Any] | None, added_at: str = "") -> Track | None:
    if not raw or raw.get("is_local"):
        return None
    track_id = raw.get("id")
    uri = raw.get("uri")
    name = raw.get("name")
    if not track_id or not uri or not name:
        return None
    artists = tuple(
        a["name"] for a in raw.get("artists", []) if isinstance(a, dict) and a.get("name")
    )
    album_obj = raw.get("album") or {}
    external_urls = raw.get("external_urls") or {}
    release_date = str(album_obj.get("release_date") or "")
    release_year = int(release_date[:4]) if release_date[:4].isdigit() else None
    duration_raw = raw.get("duration_ms")
    duration_ms = (
        int(duration_raw)
        if isinstance(duration_raw, (int, float)) and not isinstance(duration_raw, bool)
        else None
    )
    return Track(
        id=str(track_id),
        uri=str(uri),
        name=str(name),
        artists=artists,
        album=str(album_obj.get("name", "")),
        url=str(external_urls.get("spotify", "")),
        added_at=added_at,
        explicit=bool(raw.get("explicit")),
        release_year=release_year,
        duration_ms=duration_ms,
    )


def _artist_matches(candidate: Track, expected_artist: str) -> bool:
    expected = normalize_text(expected_artist)
    if not expected:
        return True
    for artist in candidate.artists:
        norm = normalize_text(artist)
        if norm == expected or expected in norm or norm in expected:
            return True
    return False


def _pick_best_match(candidates: list[Track], title: str, artist: str) -> Track | None:
    """Pick the best candidate: album version beats live, exact title beats partial."""
    norm_title = normalize_title(title)
    matching_artist = [c for c in candidates if _artist_matches(c, artist)]

    ranked: list[tuple[bool, int, int, Track]] = []
    for index, candidate in enumerate(matching_artist):
        cand_title = normalize_title(candidate.name)
        if cand_title == norm_title:
            title_rank = 0
        elif norm_title and (norm_title in cand_title or cand_title in norm_title):
            title_rank = 1
        else:
            continue
        # Index keeps Spotify's relevance order for candidates that tie.
        ranked.append((is_live_title(candidate.name), title_rank, index, candidate))
    if not ranked:
        return None
    return min(ranked)[3]


class SpotifyClient:
    def __init__(
        self,
        access_token: str,
        *,
        opener: Callable[..., Any] = urlopen,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout: int = 30,
    ) -> None:
        self._access_token = access_token
        self._opener = opener
        self._sleep = sleep_fn
        self._timeout = timeout

    def _request(
        self,
        method: str,
        url_or_path: str,
        *,
        params: dict[str, str | int] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = url_or_path if url_or_path.startswith("http") else f"{API_BASE}{url_or_path}"
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urlencode(params)}"

        headers = {"Authorization": f"Bearer {self._access_token}"}
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(MAX_RETRIES + 1):
            req = Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener(req, timeout=self._timeout) as resp:
                    body = resp.read().decode("utf-8")
                    return json.loads(body) if body else {}
            except HTTPError as exc:
                if exc.code == 429 and attempt < MAX_RETRIES:
                    retry_after = float(exc.headers.get("Retry-After", 1))
                    self._sleep(max(retry_after, 0.5))
                    continue
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401:
                    raise RuntimeError(
                        "Spotify access token was rejected (401). Try running with --logout to re-authorize."
                    ) from exc
                if exc.code == 403:
                    raise RuntimeError(
                        f"Spotify denied access (403) for {method} {url}. Confirm the app owner has "
                        f"Spotify Premium and your account is allowlisted in the Developer Dashboard. Details: {body}"
                    ) from exc
                raise RuntimeError(f"Spotify API error ({exc.code}) for {method} {url}: {body}") from exc
            except OSError as exc:
                if attempt < MAX_RETRIES:
                    self._sleep(0.5 * (attempt + 1))
                    continue
                detail = exc.reason if isinstance(exc, URLError) else str(exc)
                raise RuntimeError(f"Network error contacting Spotify API: {detail}") from exc

        raise RuntimeError(f"Exceeded retry limit for {method} {url}")

    def get_all_liked_tracks(self) -> list[Track]:
        """Fetch every saved/liked track for the current user."""
        tracks: list[Track] = []
        next_url: str | None = f"{API_BASE}/me/tracks?limit={MAX_LIKED_PAGE_SIZE}"
        while next_url:
            page = self._request("GET", next_url)
            for item in page.get("items", []):
                is_dict = isinstance(item, dict)
                parsed = _parse_track(
                    item.get("track") if is_dict else None,
                    added_at=str(item.get("added_at") or "") if is_dict else "",
                )
                if parsed is not None:
                    tracks.append(parsed)
            next_url = page.get("next")
        return tracks

    def get_user_playlists(self) -> list[dict[str, Any]]:
        """Return every playlist in the current user's library."""
        playlists: list[dict[str, Any]] = []
        next_url: str | None = f"{API_BASE}/me/playlists?limit=50"
        while next_url:
            page = self._request("GET", next_url)
            playlists.extend(p for p in page.get("items", []) if isinstance(p, dict))
            next_url = page.get("next")
        return playlists

    def find_playlist_by_name(self, name: str) -> dict[str, Any] | None:
        """Find one of the user's playlists by exact case-insensitive name."""
        target = name.strip().casefold()
        for playlist in self.get_user_playlists():
            if str(playlist.get("name") or "").strip().casefold() == target:
                return playlist
        return None

    def get_playlist_tracks(self, playlist_id: str) -> tuple[str, list[Track]]:
        """Fetch a playlist's name and every track in it (for history import)."""
        meta = self._request("GET", f"/playlists/{playlist_id}")
        name = str(meta.get("name") or playlist_id)
        tracks: list[Track] = []
        next_url: str | None = f"{API_BASE}/playlists/{playlist_id}/items?limit=100"
        while next_url:
            page = self._request("GET", next_url)
            for raw_item in page.get("items", []):
                if not isinstance(raw_item, dict):
                    continue
                parsed = _parse_track(raw_item.get("item") or raw_item.get("track"))
                if parsed is not None:
                    tracks.append(parsed)
            next_url = page.get("next")
        return name, tracks

    def search_track(self, title: str, artist: str, limit: int = 5) -> Track | None:
        """Search Spotify for a specific song, respecting the limit<=10 API cap."""
        bounded_limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        query = f'track:"{title}" artist:"{artist}"'
        data = self._request(
            "GET",
            "/search",
            params={"q": query, "type": "track", "limit": bounded_limit},
        )
        raw_items = (data.get("tracks") or {}).get("items", [])
        candidates = [t for t in (_parse_track(item) for item in raw_items) if t is not None]
        match = _pick_best_match(candidates, title, artist)
        if match is not None:
            return match

        # Fallback to an unquoted search (helps with punctuation/stylized titles).
        fallback_data = self._request(
            "GET",
            "/search",
            params={"q": f"{title} {artist}", "type": "track", "limit": bounded_limit},
        )
        fallback_items = (fallback_data.get("tracks") or {}).get("items", [])
        fallback_candidates = [
            t for t in (_parse_track(item) for item in fallback_items) if t is not None
        ]
        return _pick_best_match(fallback_candidates, title, artist)

    def create_playlist(
        self,
        name: str,
        description: str = "",
        public: bool = False,
    ) -> dict[str, Any]:
        """Create a playlist for the current user via POST /v1/me/playlists."""
        return self._request(
            "POST",
            "/me/playlists",
            payload={
                "name": name,
                "description": description,
                "public": public,
            },
        )

    def add_tracks_to_playlist(self, playlist_id: str, track_uris: list[str]) -> None:
        """Append track URIs in batches to POST /v1/playlists/{id}/items."""
        for start in range(0, len(track_uris), MAX_PLAYLIST_ADD_BATCH):
            batch = track_uris[start : start + MAX_PLAYLIST_ADD_BATCH]
            self._request(
                "POST",
                f"/playlists/{playlist_id}/items",
                payload={"uris": batch},
            )

    def build_playlist(
        self,
        name: str,
        tracks: list[Track],
        description: str = "",
        public: bool = False,
    ) -> Playlist:
        created = self.create_playlist(name=name, description=description, public=public)
        playlist_id = str(created["id"])
        external_urls = created.get("external_urls") or {}
        url = str(external_urls.get("spotify", f"https://open.spotify.com/playlist/{playlist_id}"))
        if tracks:
            self.add_tracks_to_playlist(playlist_id, [t.uri for t in tracks])
        return Playlist(id=playlist_id, name=name, url=url, tracks=tuple(tracks))
