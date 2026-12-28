import io
import unittest
from unittest.mock import patch

from spotify_taste import cli
from spotify_taste.config import AppConfig
from spotify_taste.models import Playlist, Track


class CliTest(unittest.TestCase):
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

    def test_dry_run_skips_playlist_creation(self):
        fake_cfg = AppConfig(
            spotify_client_id="cid",
            spotify_redirect_uri="http://127.0.0.1:8888/callback",
            token_path=cli.DEFAULT_TOKEN_PATH,
            gemini_api_key="gem-key",
            gemini_model="gemini-3.5-flash",
            openai_api_key=None,
            openai_model="gpt-6.2-sol",
        )
        liked = [Track(id="l1", uri="spotify:track:l1", name="Liked", artists=("Art",))]
        rec = Track(id="r1", uri="spotify:track:r1", name="New Song", artists=("New Art",))

        with (
            patch.object(cli.AppConfig, "from_env", return_value=fake_cfg),
            patch.object(cli, "get_access_token", return_value="tok"),
            patch.object(cli.SpotifyClient, "get_all_liked_tracks", return_value=liked),
            patch.object(cli, "generate_unique_tracks", return_value=([rec], {"r1": "fits mood"})),
            patch.object(cli.SpotifyClient, "build_playlist") as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            code = cli.main(["--count", "1", "--dry-run"])

        self.assertEqual(code, 0)
        mock_build.assert_not_called()
        self.assertIn("New Art - New Song", stdout.getvalue())
        self.assertIn("Dry run enabled", stdout.getvalue())

    def test_creates_playlist_end_to_end(self):
        fake_cfg = AppConfig(
            spotify_client_id="cid",
            spotify_redirect_uri="http://127.0.0.1:8888/callback",
            token_path=cli.DEFAULT_TOKEN_PATH,
            gemini_api_key="gem-key",
            gemini_model="gemini-3.5-flash",
            openai_api_key=None,
            openai_model="gpt-6.2-sol",
        )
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
            patch.object(cli, "generate_unique_tracks", return_value=([rec], {})),
            patch.object(cli.SpotifyClient, "build_playlist", return_value=created) as mock_build,
            patch("sys.stdout", new=io.StringIO()) as stdout,
        ):
            code = cli.main(["--count", "1", "--name", "My Finds"])

        self.assertEqual(code, 0)
        mock_build.assert_called_once()
        self.assertIn("Created playlist: My Finds", stdout.getvalue())
        self.assertIn("https://open.spotify.com/playlist/pl1", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
