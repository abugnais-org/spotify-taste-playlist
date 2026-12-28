import json
import os
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .models import Track, normalize_text, normalize_title

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT,
    provider TEXT,
    model TEXT,
    seed INTEGER,
    temperature REAL,
    theme TEXT,
    dry_run INTEGER,
    playlist_id TEXT,
    playlist_name TEXT,
    playlist_url TEXT
);
CREATE TABLE IF NOT EXISTS generated_tracks (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES runs(id),
    track_id TEXT,
    uri TEXT,
    title TEXT,
    primary_artist TEXT,
    norm_title TEXT,
    norm_artist TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS search_cache (
    norm_title TEXT,
    norm_artist TEXT,
    track_id TEXT,
    uri TEXT,
    name TEXT,
    artists_json TEXT,
    album TEXT,
    url TEXT,
    explicit INTEGER,
    release_year INTEGER,
    duration_ms INTEGER,
    cached_at TEXT,
    PRIMARY KEY(norm_title, norm_artist)
);
CREATE TABLE IF NOT EXISTS sample_cache (
    cache_key TEXT PRIMARY KEY,
    track_ids_json TEXT,
    artists_json TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS liked_tracks_cache (
    position INTEGER PRIMARY KEY,
    track_id TEXT,
    uri TEXT,
    name TEXT,
    artists_json TEXT,
    album TEXT,
    url TEXT,
    added_at TEXT,
    explicit INTEGER,
    release_year INTEGER,
    duration_ms INTEGER,
    cached_at TEXT
);
"""

_CACHE_EXTRA_COLUMNS = (
    ("explicit", "INTEGER"),
    ("release_year", "INTEGER"),
    ("duration_ms", "INTEGER"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TasteStore:
    """Local SQLite store for generation history and search-resolution cache."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                conn.executescript(_SCHEMA)
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(search_cache)")
                }
                migrated = False
                for name, column_type in _CACHE_EXTRA_COLUMNS:
                    if name not in columns:
                        conn.execute(
                            f"ALTER TABLE search_cache ADD COLUMN {name} {column_type}"
                        )
                        migrated = True
                if migrated:
                    # Cached rows lack the new metadata; drop them so they're re-resolved.
                    conn.execute("DELETE FROM search_cache")
                if version < 3:
                    # Normalization rules changed (Unicode-safe keys): recompute stored keys
                    # and clear cached search resolutions keyed with the old rules.
                    for row_id, title, artist in conn.execute(
                        "SELECT id, title, primary_artist FROM generated_tracks"
                    ).fetchall():
                        conn.execute(
                            "UPDATE generated_tracks SET norm_title = ?, norm_artist = ? WHERE id = ?",
                            (normalize_title(title), normalize_text(artist), row_id),
                        )
                    conn.execute("DELETE FROM search_cache")
                sample_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(sample_cache)")
                }
                if "artists_json" not in sample_columns:
                    conn.execute("ALTER TABLE sample_cache ADD COLUMN artists_json TEXT")
                    conn.execute("DELETE FROM sample_cache")
                conn.execute("PRAGMA user_version = 6")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _insert_run(
        conn: sqlite3.Connection,
        *,
        provider: str,
        model: str,
        seed: int | None,
        temperature: float,
        theme: str | None,
        dry_run: bool,
        playlist_id: str | None,
        playlist_name: str | None,
        playlist_url: str | None,
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO runs (
                created_at, provider, model, seed, temperature, theme,
                dry_run, playlist_id, playlist_name, playlist_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _utc_now_iso(),
                provider,
                model,
                seed,
                temperature,
                theme,
                int(dry_run),
                playlist_id,
                playlist_name,
                playlist_url,
            ),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _insert_generated_tracks(
        conn: sqlite3.Connection, run_id: int, tracks: Sequence[Track]
    ) -> None:
        now = _utc_now_iso()
        conn.executemany(
            """
            INSERT INTO generated_tracks (
                run_id, track_id, uri, title, primary_artist,
                norm_title, norm_artist, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    run_id,
                    track.id,
                    track.uri,
                    track.name,
                    track.primary_artist,
                    normalize_title(track.name),
                    normalize_text(track.primary_artist),
                    now,
                )
                for track in tracks
            ],
        )

    def record_run(
        self,
        *,
        provider: str,
        model: str,
        seed: int | None,
        temperature: float,
        theme: str | None,
        dry_run: bool,
        playlist_id: str | None = None,
        playlist_name: str | None = None,
        playlist_url: str | None = None,
    ) -> int:
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                return self._insert_run(
                    conn,
                    provider=provider,
                    model=model,
                    seed=seed,
                    temperature=temperature,
                    theme=theme,
                    dry_run=dry_run,
                    playlist_id=playlist_id,
                    playlist_name=playlist_name,
                    playlist_url=playlist_url,
                )

    def record_created_run(
        self,
        *,
        provider: str,
        model: str,
        seed: int | None,
        temperature: float,
        theme: str | None,
        playlist_id: str | None,
        playlist_name: str | None,
        playlist_url: str | None,
        tracks: Sequence[Track],
    ) -> int:
        """Record a playlist-creating run and its tracks in one transaction."""
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                run_id = self._insert_run(
                    conn,
                    provider=provider,
                    model=model,
                    seed=seed,
                    temperature=temperature,
                    theme=theme,
                    dry_run=False,
                    playlist_id=playlist_id,
                    playlist_name=playlist_name,
                    playlist_url=playlist_url,
                )
                self._insert_generated_tracks(conn, run_id, tracks)
            return run_id

    def record_generated_tracks(self, run_id: int, tracks: Sequence[Track]) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                self._insert_generated_tracks(conn, run_id, tracks)

    def excluded_track_ids(self) -> set[str]:
        with closing(sqlite3.connect(self.path)) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT g.track_id
                FROM generated_tracks g
                JOIN runs r ON r.id = g.run_id
                WHERE r.dry_run = 0
                """
            ).fetchall()
        return {str(row[0]) for row in rows}

    def excluded_dedup_keys(self) -> set[tuple[str, str]]:
        with closing(sqlite3.connect(self.path)) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT g.norm_title, g.norm_artist
                FROM generated_tracks g
                JOIN runs r ON r.id = g.run_id
                WHERE r.dry_run = 0
                """
            ).fetchall()
        return {(str(row[0]), str(row[1])) for row in rows}

    def get_search_cache(self, title: str, artist: str) -> Track | None:
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                """
                SELECT track_id, uri, name, artists_json, album, url,
                       explicit, release_year, duration_ms
                FROM search_cache
                WHERE norm_title = ? AND norm_artist = ?
                """,
                (normalize_title(title), normalize_text(artist)),
            ).fetchone()
        if row is None:
            return None
        artists = json.loads(row[3]) if row[3] else []
        return Track(
            id=str(row[0]),
            uri=str(row[1]),
            name=str(row[2]),
            artists=tuple(str(a) for a in artists),
            album=str(row[4] or ""),
            url=str(row[5] or ""),
            explicit=bool(row[6]),
            release_year=int(row[7]) if row[7] is not None else None,
            duration_ms=int(row[8]) if row[8] is not None else None,
        )

    def get_sample_cache(
        self, cache_key: str
    ) -> tuple[list[str], list[str]] | None:
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                """
                SELECT track_ids_json, artists_json
                FROM sample_cache
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            values = json.loads(row[0])
            artists = json.loads(row[1])
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(values, list) or not isinstance(artists, list):
            return None
        return [str(value) for value in values], [str(artist) for artist in artists]

    def get_liked_tracks_cache(self, *, max_age_seconds: float) -> list[Track] | None:
        with closing(sqlite3.connect(self.path)) as conn:
            rows = conn.execute(
                """
                SELECT track_id, uri, name, artists_json, album, url, added_at,
                       explicit, release_year, duration_ms, cached_at
                FROM liked_tracks_cache
                ORDER BY position
                """
            ).fetchall()
        if not rows:
            return None
        try:
            cached_at = datetime.fromisoformat(str(rows[0][10]))
        except (TypeError, ValueError):
            return None
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - cached_at).total_seconds()
        if age_seconds > max_age_seconds:
            return None
        tracks: list[Track] = []
        for row in rows:
            try:
                artists = json.loads(row[3]) if row[3] else []
            except (TypeError, json.JSONDecodeError):
                artists = []
            tracks.append(
                Track(
                    id=str(row[0]),
                    uri=str(row[1]),
                    name=str(row[2]),
                    artists=tuple(str(a) for a in artists),
                    album=str(row[4] or ""),
                    url=str(row[5] or ""),
                    added_at=str(row[6] or ""),
                    explicit=bool(row[7]),
                    release_year=int(row[8]) if row[8] is not None else None,
                    duration_ms=int(row[9]) if row[9] is not None else None,
                )
            )
        return tracks

    def put_liked_tracks_cache(self, tracks: Sequence[Track]) -> None:
        now = _utc_now_iso()
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                conn.execute("DELETE FROM liked_tracks_cache")
                conn.executemany(
                    """
                    INSERT INTO liked_tracks_cache (
                        position, track_id, uri, name, artists_json, album, url,
                        added_at, explicit, release_year, duration_ms, cached_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            position,
                            track.id,
                            track.uri,
                            track.name,
                            json.dumps(list(track.artists)),
                            track.album,
                            track.url,
                            track.added_at,
                            int(track.explicit),
                            track.release_year,
                            track.duration_ms,
                            now,
                        )
                        for position, track in enumerate(tracks)
                    ],
                )

    def put_sample_cache(
        self,
        cache_key: str,
        track_ids: Sequence[str],
        artist_names: Sequence[str],
    ) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sample_cache (
                        cache_key, track_ids_json, artists_json, created_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        json.dumps(list(track_ids)),
                        json.dumps(list(artist_names)),
                        _utc_now_iso(),
                    ),
                )

    def put_search_cache(self, title: str, artist: str, track: Track) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO search_cache (
                        norm_title, norm_artist, track_id, uri, name,
                        artists_json, album, url, explicit, release_year,
                        duration_ms, cached_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        normalize_title(title),
                        normalize_text(artist),
                        track.id,
                        track.uri,
                        track.name,
                        json.dumps(list(track.artists)),
                        track.album,
                        track.url,
                        int(track.explicit),
                        track.release_year,
                        track.duration_ms,
                        _utc_now_iso(),
                    ),
                )
