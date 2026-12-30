import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spotify_taste import cli
from spotify_taste.config import DEFAULT_TOKEN_PATH, AppConfig
from spotify_taste.models import Track
from spotify_taste.store import TasteStore


def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "offline_dry_run.py"
    spec = importlib.util.spec_from_file_location("offline_dry_run_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OfflineDryRunScriptTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "app.db"
        self.artifacts_dir = self.tmp_path / "artifacts"
        env_patch = patch.dict(
            os.environ, {"SPOTIFY_ARTIFACTS_DIR": str(self.artifacts_dir)}
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.store = TasteStore(self.db_path)
        self.liked = [
            Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))
        ]
        self.store.put_liked_tracks_cache(self.liked)
        self.script = _load_script()

    def _fake_config(self) -> AppConfig:
        return AppConfig(
            spotify_client_id="cid",
            spotify_redirect_uri="http://127.0.0.1:8888/callback",
            token_path=DEFAULT_TOKEN_PATH,
            gemini_api_key="gem-key",
            gemini_model="gemini-3.5-flash",
            openai_api_key=None,
            openai_model="gpt-6.2-sol",
            db_path=self.db_path,
        )

    def test_runs_without_spotify_and_does_not_cache_synthetic_tracks(self):
        seen = {}

        def fake_generate(liked_tracks, searcher, **kwargs):
            seen["liked"] = liked_tracks
            track = searcher.search_track("New Song", "New Art")
            seen["track"] = track
            return [track], {track.id: "reason"}, "Offline Mix", "Offline description"

        with (
            patch.object(cli.AppConfig, "from_env", return_value=self._fake_config()),
            patch.object(
                cli, "get_access_token", side_effect=AssertionError("no token refresh")
            ),
            patch.object(cli, "generate_unique_tracks", side_effect=fake_generate),
            patch(
                "spotify_taste.spotify.SpotifyClient._request",
                side_effect=AssertionError("no Spotify requests"),
            ),
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(
                ["--count", "1"]
            )

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(seen["liked"], self.liked)
        self.assertEqual(seen["track"].name, "New Song")
        self.assertTrue(seen["track"].id.startswith("offline-"))
        self.assertIn("Offline test mode", stdout.getvalue())
        self.assertIsNone(self.store.get_search_cache("New Song", "New Art"))
        self.assertEqual(
            self.store.get_liked_tracks_cache(max_age_seconds=float("inf")),
            self.liked,
        )

    def test_prints_refined_list_and_final_selection(self):
        liked = [
            Track(
                id=f"l{i}",
                uri=f"spotify:track:l{i}",
                name=f"Liked {i}",
                artists=(f"Artist {i}",),
            )
            for i in range(5)
        ]
        self.store.put_liked_tracks_cache(liked)
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        seen = {}

        def fake_generate(liked_tracks, searcher, **kwargs):
            seen["override"] = kwargs["sample_override"]
            seen["artists"] = kwargs["artist_sample_override"]
            return [rec], {}, "Offline Mix", "Offline description"

        with (
            patch.object(cli, "MAX_LIKED_IN_PROMPT", 3),
            patch.object(cli.AppConfig, "from_env", return_value=self._fake_config()),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(
                cli,
                "select_liked_tracks",
                return_value=([liked[4]], ["Artist 4"]),
            ) as mock_refine,
            patch.object(cli, "generate_unique_tracks", side_effect=fake_generate),
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(
                [
                    "--count", "1", "--vibe", "running",
                ]
            )

        self.assertEqual(code, 0, stderr.getvalue())
        mock_refine.assert_called_once()
        override = seen["override"]
        self.assertEqual(len(override), 3)
        self.assertEqual(override[0].id, "l4")
        self.assertEqual(seen["artists"][0], "Artist 4")
        out = stdout.getvalue()
        self.assertIn("Refined Liked Songs list (1 curated):", out)
        self.assertIn("1. Artist 4 - Liked 4", out)
        self.assertIn("Refined Liked Artists list (5):", out)
        self.assertIn("1. Artist 4", out)
        self.assertIn("Selected 1 tracks:", out)
        self.assertIn("1. New Art - New Song", out)

    def test_prints_round_suggestion_table_with_outcomes(self):
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))

        def fake_generate(liked_tracks, searcher, **kwargs):
            kwargs["on_round"](
                {
                    "round": 1,
                    "prompt": "PROMPT",
                    "suggestions": [
                        {
                            "title": "New Song",
                            "artist": "New Art",
                            "reason": "good pick",
                            "outcome": "selected",
                            "detail": "",
                        },
                        {
                            "title": "Old Song",
                            "artist": "Old Art",
                            "reason": "already heard",
                            "outcome": "history",
                            "detail": "",
                        },
                    ],
                }
            )
            return [rec], {rec.id: "good pick"}, "Offline Mix", "Offline description"

        with (
            patch.object(cli.AppConfig, "from_env", return_value=self._fake_config()),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli, "generate_unique_tracks", side_effect=fake_generate),
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = self.script.main(
                ["--count", "1"]
            )

        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("Round 1 suggestions (2):", out)
        self.assertIn("#", out)
        self.assertIn("outcome", out)
        self.assertIn("selected", out)
        self.assertIn("New Art - New Song", out)
        self.assertIn("good pick", out)
        self.assertIn("history", out)
        self.assertIn("Old Art - Old Song", out)
        self.assertIn("already heard", out)

    def test_rejects_spotify_mutating_or_import_flags(self):
        for flag, value in (
            ("--append-to-playlist", "Mix"),
            ("--logout", None),
            ("--refresh-liked-songs", None),
        ):
            argv = [flag] if value is None else [flag, value]
            with patch("sys.stderr", new=io.StringIO()) as stderr:
                code = self.script.main(argv)
            self.assertEqual(code, 2, flag)
            self.assertIn("not supported", stderr.getvalue())

    def test_errors_when_liked_cache_is_missing(self):
        empty_db = self.tmp_path / "empty.db"
        config = AppConfig(
            spotify_client_id="cid",
            spotify_redirect_uri="http://127.0.0.1:8888/callback",
            token_path=DEFAULT_TOKEN_PATH,
            gemini_api_key="gem-key",
            gemini_model="gemini-3.5-flash",
            openai_api_key=None,
            openai_model="gpt-6.2-sol",
            db_path=empty_db,
        )
        with (
            patch.object(cli.AppConfig, "from_env", return_value=config),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(["--count", "1"])
        self.assertEqual(code, 1)
        self.assertIn("No cached Liked Songs", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
