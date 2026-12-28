import os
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
        )

    def _record_run(self, dry_run: bool) -> int:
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
        )

    def test_recorded_created_run_excludes_tracks(self):
        run_id = self._record_run(dry_run=False)
        self.store.record_generated_tracks(run_id, [self.track])

        self.assertEqual(self.store.excluded_track_ids(), {"t1"})
        expected_key = (normalize_title(self.track.name), normalize_text(self.track.primary_artist))
        self.assertEqual(self.store.excluded_dedup_keys(), {expected_key})

    def test_dry_run_does_not_exclude(self):
        run_id = self._record_run(dry_run=True)
        self.store.record_generated_tracks(run_id, [self.track])

        self.assertEqual(self.store.excluded_track_ids(), set())
        self.assertEqual(self.store.excluded_dedup_keys(), set())

    def test_search_cache_round_trip_and_miss(self):
        self.assertIsNone(self.store.get_search_cache("Song", "The Artist"))

        self.store.put_search_cache("Song", "The Artist", self.track)

        cached = self.store.get_search_cache("Song (Remastered)", "the artist")
        self.assertEqual(cached, self.track)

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
