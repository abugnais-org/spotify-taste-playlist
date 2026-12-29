import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spotify_taste.config import AppConfig
from spotify_taste.models import Track, normalize_text, normalize_title
from spotify_taste.store import TasteStore


class TasteStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TasteStore(Path(self._tmp.name) / "app.db")
        self.track = Track(
            id="t1",
            uri="spotify:track:t1",
            name="Song (Remastered)",
            artists=("The Artist", "Guest"),
            album="Album",
            url="https://open.spotify.com/track/t1",
            release_year=1999,
        )

    def _record_run(self, dry_run: bool, tracks=None) -> int:
        return self.store.record_run(
            provider="gemini",
            model="gemini-3.5-flash",
            seed=42,
            temperature=0.9,
            theme=None,
            dry_run=dry_run,
            playlist_id=None if dry_run else "pl1",
            playlist_name=None if dry_run else "My Finds",
            playlist_url=None if dry_run else "https://open.spotify.com/playlist/pl1",
            tracks=tracks,
        )

    def test_recorded_created_run_excludes_tracks(self):
        self._record_run(dry_run=False, tracks=[self.track])

        self.assertEqual(self.store.excluded_track_ids(), {"t1"})
        expected_key = (normalize_title(self.track.name), normalize_text(self.track.primary_artist))
        self.assertEqual(self.store.excluded_dedup_keys(), {expected_key})

    def test_dry_run_does_not_exclude(self):
        self._record_run(dry_run=True, tracks=[self.track])

        self.assertEqual(self.store.excluded_track_ids(), set())
        self.assertEqual(self.store.excluded_dedup_keys(), set())

    def test_search_cache_round_trip_and_miss(self):
        self.assertIsNone(self.store.get_search_cache("Song", "The Artist"))

        self.store.put_search_cache("Song", "The Artist", self.track)

        cached = self.store.get_search_cache("Song (Remastered)", "the artist")
        self.assertEqual(cached, self.track)

    def test_search_cache_ignores_corrupted_artists_json(self):
        self.store.put_search_cache("Song", "Artist", self.track)
        conn = sqlite3.connect(self.store.path)
        conn.execute("UPDATE search_cache SET artists_json = 'not json'")
        conn.commit()
        conn.close()
        self.assertIsNone(self.store.get_search_cache("Song", "Artist"))

    def test_old_search_cache_schema_is_migrated_and_cleared(self):
        path = Path(self._tmp.name) / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE search_cache (
                norm_title TEXT, norm_artist TEXT, track_id TEXT, uri TEXT,
                name TEXT, artists_json TEXT, album TEXT, url TEXT,
                cached_at TEXT, PRIMARY KEY(norm_title, norm_artist)
            );
            INSERT INTO search_cache VALUES
                ('old song', 'old artist', 't9', 'u9', 'Old Song', '["Old Artist"]',
                 'Album', '', '2026-01-01');
            PRAGMA user_version = 1;
            """
        )
        conn.close()

        store = TasteStore(path)
        self.assertIsNone(store.get_search_cache("Old Song", "Old Artist"))
        conn = sqlite3.connect(path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(search_cache)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        self.assertEqual(
            columns,
            {
                "norm_title",
                "norm_artist",
                "track_id",
                "uri",
                "name",
                "artists_json",
                "album",
                "url",
                "release_year",
                "cached_at",
            },
        )
        self.assertEqual(version, 6)

    def test_sample_cache_round_trip_and_miss(self):
        self.assertIsNone(self.store.get_sample_cache("missing"))
        self.store.put_sample_cache("key1", ["t1", "t2"], ["Artist 1", "Artist 2"])
        self.assertEqual(
            self.store.get_sample_cache("key1"),
            (["t1", "t2"], ["Artist 1", "Artist 2"]),
        )

    def test_old_sample_cache_without_artists_is_cleared_on_migration(self):
        path = Path(self._tmp.name) / "old-sample.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sample_cache (
                cache_key TEXT PRIMARY KEY,
                track_ids_json TEXT,
                created_at TEXT
            );
            INSERT INTO sample_cache VALUES ('key1', '["t1"]', '2026-01-01');
            PRAGMA user_version = 5;
            """
        )
        conn.close()

        store = TasteStore(path)

        self.assertIsNone(store.get_sample_cache("key1"))
        conn = sqlite3.connect(path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sample_cache)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        self.assertIn("artists_json", columns)
        self.assertEqual(version, 6)

    def test_liked_tracks_cache_round_trip_and_replaces(self):
        first = Track(
            id="a1",
            uri="spotify:track:a1",
            name="Alpha",
            artists=("Artist A",),
            album="Album A",
            url="https://open.spotify.com/track/a1",
            added_at="2026-01-01T00:00:00Z",
            release_year=2001,
        )
        second = Track(
            id="b2",
            uri="spotify:track:b2",
            name="Beta",
            artists=("Artist B", "Guest"),
            album="Album B",
            url="https://open.spotify.com/track/b2",
            added_at="2026-02-02T00:00:00Z",
            release_year=2002,
        )
        self.assertIsNone(self.store.get_liked_tracks_cache(max_age_seconds=100))

        self.store.put_liked_tracks_cache([first, second])
        self.assertEqual(
            self.store.get_liked_tracks_cache(max_age_seconds=100),
            [first, second],
        )

        self.store.put_liked_tracks_cache([second])
        self.assertEqual(
            self.store.get_liked_tracks_cache(max_age_seconds=100),
            [second],
        )

    def test_liked_tracks_cache_expires(self):
        self.store.put_liked_tracks_cache([self.track])
        conn = sqlite3.connect(self.store.path)
        conn.execute(
            "UPDATE liked_tracks_cache SET cached_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )
        conn.commit()
        conn.close()

        self.assertIsNone(self.store.get_liked_tracks_cache(max_age_seconds=2 * 24 * 3600))

    def test_store_files_and_parent_dir_are_private(self):
        path = Path(self._tmp.name) / "private" / "app.db"
        TasteStore(path)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_v3_migration_recomputes_generated_track_keys_and_clears_cache(self):
        path = Path(self._tmp.name) / "v2.db"
        store = TasteStore(path)
        track = Track(
            id="u1", uri="u:u1", name="夜に駆ける", artists=("YOASOBI",)
        )
        store.record_run(
            provider="opencode",
            model="m",
            seed=None,
            temperature=0.9,
            theme=None,
            dry_run=False,
            playlist_id="pl1",
            playlist_name="List",
            playlist_url="url",
            tracks=[track],
        )
        store.put_search_cache("Old", "Artist", track)
        conn = sqlite3.connect(path)
        conn.execute("UPDATE generated_tracks SET norm_title = '', norm_artist = ''")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()

        TasteStore(path)

        conn = sqlite3.connect(path)
        row = conn.execute(
            "SELECT norm_title, norm_artist FROM generated_tracks"
        ).fetchone()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        cache_count = conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
        conn.close()
        self.assertEqual(row, (normalize_title("夜に駆ける"), normalize_text("YOASOBI")))
        self.assertEqual(version, 6)
        self.assertEqual(cache_count, 0)

    def test_config_db_path_env_override_expands_user(self):
        with patch.dict(
            os.environ,
            {"SPOTIFY_CLIENT_ID": "cid", "SPOTIFY_DB_PATH": "~/tmp-x/app.db"},
            clear=True,
        ):
            config = AppConfig.from_env(env_path=Path(self._tmp.name) / "missing.env")
        self.assertEqual(config.db_path, Path.home() / "tmp-x" / "app.db")


if __name__ == "__main__":
    unittest.main()
