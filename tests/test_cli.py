import io
import json
import random
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from spotify_taste import cli
from spotify_taste.config import DEFAULT_TOKEN_PATH, AppConfig
from spotify_taste.models import Playlist, Track, normalize_text, normalize_title
from spotify_taste.store import TasteStore


class CliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "app.db"
        self.artifacts_dir = Path(self._tmp.name) / "artifacts"

    def _fake_config(self, db_path: Path | None = None) -> AppConfig:
        return AppConfig(
            spotify_client_id="cid",
            spotify_redirect_uri="http://127.0.0.1:8888/callback",
            token_path=DEFAULT_TOKEN_PATH,
            gemini_api_key="gem-key",
            gemini_model="gemini-3.5-flash",
            openai_api_key=None,
            openai_model="gpt-6.2-sol",
            db_path=db_path or self.db_path,
        )

    def _invoke_cli(
        self,
        argv,
        db_path: Path | None = None,
        generated_name="Test Playlist",
        generated_description="Test description",
    ):
        fake_cfg = self._fake_config(db_path)
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        created = Playlist(
            id="pl1",
            name="My Finds",
            url="https://open.spotify.com/playlist/pl1",
            tracks=(rec,),
        )

        def fake_generate(liked_tracks, searcher, **kwargs):
            on_round = kwargs.get("on_round")
            if on_round is not None:
                on_round(
                    {
                        "round": 1,
                        "prompt": "PROMPT TEXT",
                        "suggestions": [
                            {
                                "title": rec.name,
                                "artist": rec.primary_artist,
                                "reason": "good",
                                "outcome": "selected",
                                "detail": "",
                            }
                        ],
                    }
                )
            return [rec], {}, generated_name, generated_description

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok") as mock_token,
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(cli, "generate_unique_tracks", side_effect=fake_generate) as mock_gen,
            patch.object(
                cli.SpotifyClient, "build_playlist", return_value=created
            ) as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = cli.main(["--artifacts-dir", str(self.artifacts_dir), *argv])
        return code, mock_gen, mock_build, stdout.getvalue(), stderr.getvalue(), mock_token

    def test_invalid_count_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--count", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--count", stderr.getvalue())

    def test_temperature_out_of_range_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--temperature", "3"])
        self.assertEqual(code, 1)
        self.assertIn("--temperature", stderr.getvalue())

    def test_liked_songs_are_cached_across_runs(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        args = [
            "--count", "1", "--dry-run",
            "--artifacts-dir", str(self.artifacts_dir),
        ]
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(
                cli.SpotifyClient, "get_all_liked_tracks", return_value=liked
            ) as mock_liked,
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, "N", "D")
            ),
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main(args), 0)

        self.assertEqual(mock_liked.call_count, 1)
        self.assertIn("cached", stdout.getvalue().lower())

    def test_expired_liked_songs_cache_is_refetched(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        args = [
            "--count", "1", "--dry-run",
            "--artifacts-dir", str(self.artifacts_dir),
        ]
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(
                cli.SpotifyClient, "get_all_liked_tracks", return_value=liked
            ) as mock_liked,
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, "N", "D")
            ),
            patch("sys.stdout", new=io.StringIO()),
        ):
            self.assertEqual(cli.main(args), 0)
            conn = sqlite3.connect(self.db_path)
            conn.execute(
                "UPDATE liked_tracks_cache SET cached_at = ?",
                ("2020-01-01T00:00:00+00:00",),
            )
            conn.commit()
            conn.close()
            self.assertEqual(cli.main(args), 0)

        self.assertEqual(mock_liked.call_count, 2)

    def test_expired_liked_songs_cache_used_when_refresh_fails(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        args = [
            "--count", "1", "--dry-run",
            "--artifacts-dir", str(self.artifacts_dir),
        ]
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(
                cli.SpotifyClient, "get_all_liked_tracks", return_value=liked
            ),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, "N", "D")
            ),
            patch("sys.stdout", new=io.StringIO()),
        ):
            self.assertEqual(cli.main(args), 0)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE liked_tracks_cache SET cached_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )
        conn.commit()
        conn.close()

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(
                cli.SpotifyClient,
                "get_all_liked_tracks",
                side_effect=RuntimeError("Spotify rate limit exceeded"),
            ),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, "N", "D")
            ) as mock_gen,
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = cli.main(args)

        self.assertEqual(code, 0)
        self.assertEqual(mock_gen.call_args.args[0], liked)
        self.assertIn("stale", stderr.getvalue().lower())

    def test_sampling_flags_reach_generation(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            [
                "--count", "1", "--name", "My Finds",
                "--half-life-days", "30", "--max-per-artist", "2",
            ]
        )
        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["half_life_days"], 30.0)
        self.assertEqual(kwargs["max_per_artist"], 2)

    def test_negative_half_life_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--half-life-days", "-1"])
        self.assertEqual(code, 1)
        self.assertIn("--half-life-days", stderr.getvalue())

    def test_negative_max_per_artist_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--max-per-artist", "-1"])
        self.assertEqual(code, 1)
        self.assertIn("--max-per-artist", stderr.getvalue())

    def test_new_artist_ratio_out_of_range_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--new-artist-ratio", "1.5"])
        self.assertEqual(code, 1)
        self.assertIn("--new-artist-ratio", stderr.getvalue())

    def test_min_year_after_max_year_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--min-year", "2020", "--max-year", "1990"])
        self.assertEqual(code, 1)
        self.assertIn("--min-year", stderr.getvalue())

    def test_max_track_minutes_nonpositive_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--max-track-minutes", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--max-track-minutes", stderr.getvalue())

    def test_quick_win_flags_reach_generation(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            [
                "--count", "1", "--name", "My Finds",
                "--new-artist-ratio", "0.7", "--exclude-live", "--clean",
                "--min-year", "1990", "--max-year", "2020",
                "--max-track-minutes", "6",
            ]
        )
        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["new_artist_ratio"], 0.7)
        self.assertTrue(kwargs["exclude_live"])
        self.assertTrue(kwargs["exclude_explicit"])
        self.assertEqual(kwargs["min_year"], 1990)
        self.assertEqual(kwargs["max_year"], 2020)
        self.assertEqual(kwargs["max_track_minutes"], 6.0)

    def test_bpm_flags_reach_generation(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            ["--count", "1", "--name", "My Finds", "--bpm-min", "90", "--bpm-max", "120"]
        )
        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["bpm_min"], 90)
        self.assertEqual(kwargs["bpm_max"], 120)

    def test_bpm_min_after_max_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--bpm-min", "130", "--bpm-max", "100"])
        self.assertEqual(code, 1)
        self.assertIn("--bpm-min", stderr.getvalue())

    def test_nonpositive_bpm_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--bpm-min", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--bpm-min", stderr.getvalue())

    def test_exclude_genre_flags_reach_generation(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            [
                "--count", "1", "--name", "My Finds",
                "--exclude-genre", "rap", "--exclude-genre", "hip-hop",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(mock_gen.call_args.kwargs["exclude_genres"], ["rap", "hip-hop"])

    def test_prefer_genre_flags_reach_generation(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            [
                "--count", "1", "--name", "My Finds",
                "--prefer-genre", "rock", "--prefer-genre", "metal",
                "--prefer-genre", "soul",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            mock_gen.call_args.kwargs["prefer_genres"], ["rock", "metal", "soul"]
        )

    def test_vibe_sample_refinement_uses_cache_and_fills(self):
        liked = [
            Track(
                id=f"l{i}",
                uri=f"spotify:track:l{i}",
                name=f"Liked {i}",
                artists=(f"Artist {i}",),
            )
            for i in range(10)
        ]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        args = [
            "--count", "1", "--dry-run", "--vibe", "running",
            "--max-liked-in-prompt", "5", "--seed", "42",
            "--artifacts-dir", str(self.artifacts_dir),
        ]
        fake_cfg = self._fake_config()
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, None, None)
            ) as mock_gen,
            patch.object(
                cli, "select_liked_tracks", return_value=([liked[7]], ["Artist 7"])
            ) as mock_select,
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = cli.main(args)

        self.assertEqual(code, 0)
        mock_select.assert_called_once()
        override = mock_gen.call_args.kwargs["sample_override"]
        self.assertEqual(len(override), 5)
        self.assertEqual(override[0].id, "l7")
        self.assertEqual(len({t.id for t in override}), 5)
        artists = mock_gen.call_args.kwargs["artist_sample_override"]
        self.assertEqual(len(artists), 10)
        self.assertEqual(artists[0], "Artist 7")
        self.assertEqual(set(artists), {f"Artist {i}" for i in range(10)})

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, None, None)
            ) as mock_gen2,
            patch.object(cli, "select_liked_tracks") as mock_select2,
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code2 = cli.main(args)

        self.assertEqual(code2, 0)
        mock_select2.assert_not_called()
        override2 = mock_gen2.call_args.kwargs["sample_override"]
        self.assertEqual([t.id for t in override2], [t.id for t in override])
        artists2 = mock_gen2.call_args.kwargs["artist_sample_override"]
        self.assertEqual(artists2, artists)

    def test_vibe_sample_refinement_falls_back_on_error(self):
        liked = [
            Track(
                id=f"l{i}",
                uri=f"spotify:track:l{i}",
                name=f"Liked {i}",
                artists=(f"Artist {i}",),
            )
            for i in range(10)
        ]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        fake_cfg = self._fake_config()
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, None, None)
            ) as mock_gen,
            patch.object(
                cli, "select_liked_tracks", side_effect=RuntimeError("prefilter down")
            ),
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = cli.main(
                [
                    "--count", "1", "--dry-run", "--vibe", "running",
                    "--max-liked-in-prompt", "5",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 0)
        self.assertIsNone(mock_gen.call_args.kwargs["sample_override"])
        self.assertIsNone(mock_gen.call_args.kwargs["artist_sample_override"])
        self.assertIn("Warning: could not refine Liked Songs sample", stderr.getvalue())

    def test_no_refine_sample_skips_prefilter(self):
        liked = [
            Track(
                id=f"l{i}",
                uri=f"spotify:track:l{i}",
                name=f"Liked {i}",
                artists=(f"Artist {i}",),
            )
            for i in range(10)
        ]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        fake_cfg = self._fake_config()
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, None, None)
            ) as mock_gen,
            patch.object(cli, "select_liked_tracks") as mock_select,
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = cli.main(
                [
                    "--count", "1", "--dry-run", "--vibe", "running",
                    "--max-liked-in-prompt", "5", "--no-refine-sample",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 0)
        mock_select.assert_not_called()
        self.assertIsNone(mock_gen.call_args.kwargs["sample_override"])
        self.assertIsNone(mock_gen.call_args.kwargs["artist_sample_override"])

    def test_ai_description_used_by_default(self):
        code, _, mock_build, _, _, _ = self._invoke_cli(
            ["--count", "1"], generated_description="Warm soul and sharp boom-bap."
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            mock_build.call_args.kwargs["description"], "Warm soul and sharp boom-bap."
        )

    def test_explicit_description_overrides_ai(self):
        code, _, mock_build, _, _, _ = self._invoke_cli(
            ["--count", "1", "--description", "My own description."],
            generated_description="Ignored AI description.",
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            mock_build.call_args.kwargs["description"], "My own description."
        )

    def test_dry_run_shows_and_records_description(self):
        code, _, _, stdout, _, _ = self._invoke_cli(
            ["--count", "1", "--dry-run"], generated_description="Sunny afternoon soul."
        )
        self.assertEqual(code, 0)
        self.assertIn("Playlist description: Sunny afternoon soul.", stdout)
        run_dir = next(p for p in self.artifacts_dir.iterdir() if p.is_dir())
        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertEqual(metadata["planned_playlist_description"], "Sunny afternoon soul.")

    def test_update_and_name_conflict_returns_error(self):
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = cli.main(["--update", "Running Mix", "--name", "Other"])
        self.assertEqual(code, 1)
        self.assertIn("--update", stderr.getvalue())

    def test_tracks_are_shuffled_before_playlist_creation(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        recs = [
            Track(
                id=f"r{i}",
                uri=f"spotify:track:r{i}",
                name=f"Song {i}",
                artists=("New Art",),
            )
            for i in range(5)
        ]
        created = Playlist(
            id="pl1",
            name="Shuffled",
            url="https://open.spotify.com/playlist/pl1",
            tracks=tuple(recs),
        )
        expected = [track.id for track in recs]
        random.Random(42).shuffle(expected)
        self.assertNotEqual(expected, [track.id for track in recs])

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=(recs, {}, "Test", "Desc")
            ),
            patch.object(cli.SpotifyClient, "build_playlist", return_value=created) as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            code = cli.main(
                [
                    "--count", "5", "--seed", "42", "--name", "Shuffled",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 0)
        played = mock_build.call_args.kwargs["tracks"]
        self.assertEqual([track.id for track in played], expected)
        out = stdout.getvalue()
        selected_block = out.split("Selected 5 tracks:\n", 1)[1].split("\n\n", 1)[0]
        printed_titles = [
            line.split(". ", 1)[1].split("  (", 1)[0]
            for line in selected_block.splitlines()
        ]
        self.assertEqual(
            printed_titles,
            [f"New Art - Song {track_id[1:]}" for track_id in expected],
        )

    def test_update_existing_playlist_appends_tracks_and_excludes_old_ones(self):
        found = {
            "id": "plold",
            "name": "Running Mix",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/plold"},
        }
        existing = Track(id="old1", uri="spotify:track:old1", name="Old Track", artists=("Old Art",))
        with (
            patch.object(cli.SpotifyClient, "find_playlist_by_name", return_value=found) as mock_find,
            patch.object(
                cli.SpotifyClient, "get_playlist_tracks", return_value=("Running Mix", [existing])
            ) as mock_tracks,
            patch.object(cli.SpotifyClient, "add_tracks_to_playlist") as mock_add,
        ):
            code, mock_gen, mock_build, stdout, _, _ = self._invoke_cli(
                ["--count", "1", "--update", "Running Mix"]
            )

        self.assertEqual(code, 0)
        mock_find.assert_called_once_with("Running Mix")
        mock_tracks.assert_called_once_with("plold")
        mock_add.assert_called_once()
        add_args = mock_add.call_args
        self.assertEqual(add_args.args[0], "plold")
        self.assertEqual([t.id for t in add_args.args[1]], ["r1"])
        self.assertEqual(add_args.kwargs["playlist_name"], "Running Mix")
        mock_build.assert_not_called()
        kwargs = mock_gen.call_args.kwargs
        self.assertIn("old1", kwargs["excluded_track_ids"])
        self.assertIn(
            (normalize_title(existing.name), normalize_text(existing.primary_artist)),
            kwargs["excluded_dedup_keys"],
        )
        self.assertIn("Updated playlist: Running Mix", stdout)
        store = TasteStore(self.db_path)
        self.assertIn("r1", store.excluded_track_ids())

    def test_update_missing_playlist_creates_with_exact_name(self):
        with patch.object(cli.SpotifyClient, "find_playlist_by_name", return_value=None):
            code, _, mock_build, _, _, _ = self._invoke_cli(
                ["--count", "1", "--update", "Roadtrip"],
                generated_name="Ignored AI Name",
                generated_description="Open road sounds.",
            )

        self.assertEqual(code, 0)
        mock_build.assert_called_once()
        kwargs = mock_build.call_args.kwargs
        self.assertEqual(kwargs["name"], "Roadtrip")
        self.assertEqual(kwargs["description"], "Open road sounds.")

    def test_update_dry_run_does_not_modify_playlist(self):
        found = {
            "id": "plold",
            "name": "Running Mix",
            "external_urls": {"spotify": "https://open.spotify.com/playlist/plold"},
        }
        existing = Track(id="old1", uri="spotify:track:old1", name="Old Track", artists=("Old Art",))
        with (
            patch.object(cli.SpotifyClient, "find_playlist_by_name", return_value=found),
            patch.object(
                cli.SpotifyClient, "get_playlist_tracks", return_value=("Running Mix", [existing])
            ),
            patch.object(cli.SpotifyClient, "add_tracks_to_playlist") as mock_add,
        ):
            code, mock_gen, mock_build, stdout, _, _ = self._invoke_cli(
                ["--count", "1", "--dry-run", "--update", "Running Mix"]
            )

        self.assertEqual(code, 0)
        mock_add.assert_not_called()
        mock_build.assert_not_called()
        self.assertIn("Rolling playlist: Running Mix (append to existing)", stdout)
        self.assertIn("old1", mock_gen.call_args.kwargs["excluded_track_ids"])

    def test_update_by_url_resolves_playlist_id(self):
        playlist_id = "79mQvfeT0kAzzWCrcsMf93"
        with (
            patch.object(cli.SpotifyClient, "find_playlist_by_name") as mock_find,
            patch.object(
                cli.SpotifyClient, "get_playlist_tracks", return_value=("URL Mix", [])
            ) as mock_tracks,
            patch.object(cli.SpotifyClient, "add_tracks_to_playlist") as mock_add,
        ):
            code, _, _, _, _, _ = self._invoke_cli(
                ["--count", "1", "--update", f"https://open.spotify.com/playlist/{playlist_id}"]
            )

        self.assertEqual(code, 0)
        mock_find.assert_not_called()
        mock_tracks.assert_called_once_with(playlist_id)
        mock_add.assert_called_once()
        add_args = mock_add.call_args
        self.assertEqual(add_args.args[0], playlist_id)
        self.assertEqual([t.id for t in add_args.args[1]], ["r1"])

    def test_import_playlist_imports_and_exits_without_generating(self):
        old = Track(id="old1", uri="spotify:track:old1", name="Old Song", artists=("Old Artist",))
        with patch.object(
            cli.SpotifyClient, "get_playlist_tracks", return_value=("Old Mix", [old])
        ) as mock_playlist:
            code, mock_gen, mock_build, stdout, _, _ = self._invoke_cli(
                ["--import-playlist", "https://open.spotify.com/playlist/abc123xyz"]
            )

        self.assertEqual(code, 0)
        mock_playlist.assert_called_once_with("abc123xyz")
        mock_gen.assert_not_called()
        mock_build.assert_not_called()
        self.assertIn("Imported 1 tracks", stdout)
        store = TasteStore(self.db_path)
        self.assertIn("old1", store.excluded_track_ids())

        code, mock_gen, _, _, _, _ = self._invoke_cli(["--count", "1", "--dry-run"])
        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertIn("old1", kwargs["excluded_track_ids"])
        self.assertIn(
            (normalize_title(old.name), normalize_text(old.primary_artist)),
            kwargs["excluded_dedup_keys"],
        )

    def test_partial_playlist_failure_reports_url_and_records_history(self):
        from spotify_taste.spotify import PlaylistAddError

        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        error = PlaylistAddError(
            "failed after adding 0/1 tracks: timeout",
            playlist_id="plpart",
            playlist_name="My Finds",
            playlist_url="https://open.spotify.com/playlist/plpart",
            added_tracks=(),
        )
        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(
                cli, "generate_unique_tracks", return_value=([rec], {}, None, None)
            ),
            patch.object(cli.SpotifyClient, "build_playlist", side_effect=error),
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = cli.main(
                [
                    "--count", "1", "--name", "My Finds",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 1)
        self.assertIn("Created playlist: My Finds", stdout.getvalue())
        self.assertIn("https://open.spotify.com/playlist/plpart", stdout.getvalue())
        self.assertIn("only 0/1 tracks were added", stderr.getvalue())
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT playlist_id, playlist_name, playlist_url FROM runs WHERE playlist_id='plpart'"
        ).fetchone()
        conn.close()
        self.assertEqual(
            row,
            ("plpart", "My Finds", "https://open.spotify.com/playlist/plpart"),
        )

    def test_dry_run_skips_playlist_creation(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(cli, "generate_unique_tracks", return_value=([rec], {"r1": "fits mood"}, "Test Playlist", "Test description")),
            patch.object(cli.SpotifyClient, "build_playlist") as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            code = cli.main(
                [
                    "--count", "1", "--dry-run",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 0)
        mock_build.assert_not_called()
        self.assertIn("New Art - New Song", stdout.getvalue())
        self.assertIn("Dry run enabled", stdout.getvalue())

    def test_creates_playlist_end_to_end(self):
        fake_cfg = self._fake_config()
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        created = Playlist(
            id="pl1",
            name="My Finds",
            url="https://open.spotify.com/playlist/pl1",
            tracks=(rec,),
        )

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(cli, "generate_unique_tracks", return_value=([rec], {}, None, None)),
            patch.object(cli.SpotifyClient, "build_playlist", return_value=created) as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            code = cli.main(
                [
                    "--count", "1", "--name", "My Finds",
                    "--artifacts-dir", str(self.artifacts_dir),
                ]
            )

        self.assertEqual(code, 0)
        mock_build.assert_called_once()
        self.assertIn("Created playlist: My Finds", stdout.getvalue())
        self.assertIn("https://open.spotify.com/playlist/pl1", stdout.getvalue())

    def test_ai_generated_playlist_name_gets_date_suffix(self):
        code, _, mock_build, _, _, _ = self._invoke_cli(
            ["--count", "1"], generated_name="Late Night Soul"
        )

        self.assertEqual(code, 0)
        expected = f"Late Night Soul ({date.today().isoformat()})"
        self.assertEqual(mock_build.call_args.kwargs["name"], expected)

    def test_dry_run_generates_and_shows_playlist_name(self):
        code, _, mock_build, stdout, _, _ = self._invoke_cli(
            ["--count", "1", "--dry-run"], generated_name="Midnight Mix"
        )

        self.assertEqual(code, 0)
        mock_build.assert_not_called()
        expected = f"Midnight Mix ({date.today().isoformat()})"
        self.assertIn(f"Playlist name: {expected}", stdout)
        run_dir = next(p for p in self.artifacts_dir.iterdir() if p.is_dir())
        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertEqual(metadata["planned_playlist_name"], expected)

    def test_explicit_playlist_name_overrides_generated_name(self):
        code, _, mock_build, _, _, _ = self._invoke_cli(
            ["--count", "1", "--name", "My Finds"], generated_name="Ignored Name"
        )

        self.assertEqual(code, 0)
        self.assertEqual(mock_build.call_args.kwargs["name"], "My Finds")

    def test_playlist_name_falls_back_when_model_returns_none(self):
        code, _, mock_build, _, _, _ = self._invoke_cli(
            ["--count", "1"], generated_name=None
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            mock_build.call_args.kwargs["name"],
            f"Taste Discovery ({date.today().isoformat()})",
        )

    def test_created_run_excludes_previously_generated_tracks(self):
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        store = TasteStore(self.db_path)
        run_id = store.record_run(
            provider="gemini",
            model="gemini-3.5-flash",
            seed=None,
            temperature=0.9,
            theme=None,
            dry_run=False,
            playlist_id="pl0",
            playlist_name="Earlier",
            playlist_url="https://open.spotify.com/playlist/pl0",
        )
        store.record_generated_tracks(run_id, [rec])

        code, mock_gen, _, _, _, _ = self._invoke_cli(
            [
                "--count", "1", "--name", "My Finds",
                "--seed", "7", "--temperature", "0.5",
                "--vibe", "running", "--avoid", "Bad Artist",
            ]
        )

        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["excluded_track_ids"], {"r1"})
        self.assertEqual(
            kwargs["excluded_dedup_keys"],
            {(normalize_title(rec.name), normalize_text(rec.primary_artist))},
        )
        self.assertEqual(kwargs["seed"], 7)
        self.assertEqual(kwargs["temperature"], 0.5)
        self.assertEqual(kwargs["vibe"], "running")
        self.assertEqual(kwargs["avoid_artists"], ["Bad Artist"])

    def test_theme_alias_sets_vibe(self):
        code, mock_gen, _, _, _, _ = self._invoke_cli(
            ["--count", "1", "--name", "My Finds", "--theme", "road trip"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(mock_gen.call_args.kwargs["vibe"], "road trip")

    def test_vibe_reaches_artifacts_metadata(self):
        code, _, _, _, _, _ = self._invoke_cli(
            ["--count", "1", "--dry-run", "--vibe", "gym workout"]
        )
        self.assertEqual(code, 0)
        run_dir = next(p for p in self.artifacts_dir.iterdir() if p.is_dir())
        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertEqual(metadata["vibe"], "gym workout")

    def test_allow_repeats_skips_history_exclusions(self):
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))
        store = TasteStore(self.db_path)
        run_id = store.record_run(
            provider="gemini",
            model="gemini-3.5-flash",
            seed=None,
            temperature=0.9,
            theme=None,
            dry_run=False,
            playlist_id="pl0",
        )
        store.record_generated_tracks(run_id, [rec])

        code, mock_gen, _, _, _, _ = self._invoke_cli(
            ["--count", "1", "--name", "My Finds", "--allow-repeats"]
        )

        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["excluded_track_ids"], set())
        self.assertEqual(kwargs["excluded_dedup_keys"], set())

    def test_dry_run_does_not_poison_future_exclusions(self):
        code, _, _, _, _, _ = self._invoke_cli(["--count", "1", "--dry-run"])
        self.assertEqual(code, 0)

        code, mock_gen, _, _, _, _ = self._invoke_cli(["--count", "1", "--name", "My Finds"])
        self.assertEqual(code, 0)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["excluded_track_ids"], set())
        self.assertEqual(kwargs["excluded_dedup_keys"], set())

    def test_cached_searcher_delegates_once_then_uses_cache(self):
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))

        class FakeSearcher:
            def __init__(self):
                self.calls = 0

            def search_track(self, title, artist, limit=5):
                self.calls += 1
                return rec

        fake = FakeSearcher()
        store = TasteStore(self.db_path)
        wrapper = cli._CachedSearcher(fake, store)

        self.assertEqual(wrapper.search_track("New Song", "New Art"), rec)
        self.assertEqual(wrapper.search_track("New Song", "New Art"), rec)
        self.assertEqual(fake.calls, 1)

    def test_exclusion_load_failure_returns_error(self):
        with patch.object(
            TasteStore, "excluded_track_ids", side_effect=sqlite3.OperationalError("locked")
        ):
            code, _, _, _, stderr, _ = self._invoke_cli(["--count", "1", "--name", "My Finds"])
        self.assertEqual(code, 1)
        self.assertIn("Error:", stderr)

    def test_dry_run_recording_failure_returns_error(self):
        with patch.object(
            TasteStore, "record_run", side_effect=sqlite3.OperationalError("disk full")
        ):
            code, _, _, _, stderr, _ = self._invoke_cli(["--count", "1", "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("Error:", stderr)

    def test_created_recording_failure_still_prints_playlist_url(self):
        with patch.object(
            TasteStore,
            "record_created_run",
            side_effect=sqlite3.OperationalError("disk full"),
        ):
            code, _, _, stdout, stderr, _ = self._invoke_cli(
                ["--count", "1", "--name", "My Finds"]
            )
        self.assertEqual(code, 1)
        self.assertIn("Created playlist: My Finds", stdout)
        self.assertIn("https://open.spotify.com/playlist/pl1", stdout)
        self.assertIn("Error:", stderr)
        self.assertIn("history", stderr)

    def test_cached_searcher_swallows_store_failures(self):
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))

        class FakeSearcher:
            def __init__(self):
                self.calls = 0

            def search_track(self, title, artist, limit=5):
                self.calls += 1
                return rec

        class ExplodingStore:
            def get_search_cache(self, title, artist):
                raise sqlite3.OperationalError("locked")

            def put_search_cache(self, title, artist, track):
                raise sqlite3.OperationalError("locked")

        fake = FakeSearcher()
        wrapper = cli._CachedSearcher(fake, ExplodingStore())

        self.assertEqual(wrapper.search_track("New Song", "New Art"), rec)
        self.assertEqual(wrapper.search_track("New Song", "New Art"), rec)
        self.assertEqual(fake.calls, 2)

    def test_dry_run_writes_artifacts(self):
        code, _, _, _, _, _ = self._invoke_cli(["--count", "1", "--dry-run"])
        self.assertEqual(code, 0)

        run_dirs = [p for p in self.artifacts_dir.iterdir() if p.is_dir()]
        self.assertEqual(len(run_dirs), 1)
        run_dir = run_dirs[0]
        self.assertEqual((run_dir / "prompts" / "round-1.txt").read_text(), "PROMPT TEXT")
        self.assertTrue((run_dir / "suggestions.json").is_file())
        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertTrue(metadata["dry_run"])
        self.assertEqual(metadata["provider"], "gemini")

    def test_created_run_metadata_includes_playlist(self):
        code, _, _, _, _, _ = self._invoke_cli(["--count", "1", "--name", "My Finds"])
        self.assertEqual(code, 0)

        run_dir = next(p for p in self.artifacts_dir.iterdir() if p.is_dir())
        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertFalse(metadata["dry_run"])
        self.assertEqual(metadata["playlist_id"], "pl1")
        self.assertEqual(metadata["playlist_name"], "My Finds")
        self.assertEqual(metadata["playlist_url"], "https://open.spotify.com/playlist/pl1")

    def test_no_artifacts_creates_no_directory(self):
        code, _, _, _, _, _ = self._invoke_cli(["--count", "1", "--dry-run", "--no-artifacts"])
        self.assertEqual(code, 0)
        self.assertFalse(self.artifacts_dir.exists())

    def test_mid_run_artifact_write_failure_warns_and_continues(self):
        with patch.object(cli.RunRecorder, "record_round", side_effect=OSError("disk full")):
            code, _, _, stdout, stderr, _ = self._invoke_cli(
                ["--count", "1", "--name", "My Finds"]
            )
        self.assertEqual(code, 0)
        self.assertIn("https://open.spotify.com/playlist/pl1", stdout)
        self.assertIn("Warning:", stderr)

    def test_unwritable_artifacts_dir_fails_before_auth(self):
        blocker = Path(self._tmp.name) / "artifact-blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        self.artifacts_dir = blocker / "runs"

        code, _, _, _, stderr, mock_token = self._invoke_cli(["--count", "1"])

        self.assertEqual(code, 1)
        self.assertIn("Error:", stderr)
        mock_token.assert_not_called()

    def test_unwritable_db_path_returns_error(self):
        blocker = Path(self._tmp.name) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        bad_db_path = blocker / "app.db"

        code, _, _, _, stderr, _ = self._invoke_cli(["--count", "1"], db_path=bad_db_path)

        self.assertEqual(code, 1)
        self.assertIn("Error:", stderr)


if __name__ == "__main__":
    unittest.main()
