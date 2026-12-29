import base64
import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from spotify_taste.auth import (
    _post_form,
    build_authorization_url,
    clear_token,
    generate_pkce_pair,
    get_access_token,
)
from spotify_taste.config import AppConfig, validate_redirect_uri


class ConfigAndAuthTest(unittest.TestCase):
    def test_validate_redirect_uri_rejects_localhost(self):
        with self.assertRaises(RuntimeError) as ctx:
            validate_redirect_uri("http://localhost:8888/callback")
        self.assertIn("127.0.0.1", str(ctx.exception))

    def test_validate_redirect_uri_accepts_loopback_ip(self):
        uri = "http://127.0.0.1:8888/callback"
        self.assertEqual(validate_redirect_uri(uri), uri)

    def test_validate_redirect_uri_requires_port(self):
        self.assertRaises(RuntimeError, validate_redirect_uri, "http://127.0.0.1/callback")

    def test_validate_redirect_uri_rejects_non_loopback_and_bad_port(self):
        with self.assertRaises(RuntimeError):
            validate_redirect_uri("https://evil.example.com:443/callback")
        with self.assertRaises(RuntimeError):
            validate_redirect_uri("http://0.0.0.0:8888/callback")
        with self.assertRaises(RuntimeError):
            validate_redirect_uri("http://127.0.0.1:abc/callback")

    def test_token_path_env_override_expands_user(self):
        with patch.dict(
            os.environ,
            {"SPOTIFY_CLIENT_ID": "cid", "SPOTIFY_TOKEN_PATH": "~/tok.json"},
            clear=True,
        ):
            cfg = AppConfig.from_env(env_path=Path("/nonexistent-dir-for-test/.env"))
        self.assertEqual(cfg.token_path, Path.home() / "tok.json")

    def test_load_config_and_provider_auto_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'SPOTIFY_CLIENT_ID="cid123"\nOPENAI_API_KEY=sk-test\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                cfg = AppConfig.from_env(env_path=env_file, token_path=Path(tmp) / "tok.json")
                self.assertEqual(cfg.spotify_client_id, "cid123")
                self.assertEqual(cfg.resolve_provider("auto")[0], "openai")
                self.assertRaises(RuntimeError, cfg.resolve_provider, "gemini")

    def test_opencode_provider_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'SPOTIFY_CLIENT_ID="cid123"\nOPENCODE_API_KEY=oc_sk_test\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                cfg = AppConfig.from_env(env_path=env_file, token_path=Path(tmp) / "tok.json")
                self.assertEqual(cfg.opencode_model, "deepseek-v4.1-flash")
                self.assertEqual(
                    cfg.resolve_provider("opencode"),
                    ("opencode", "oc_sk_test", "deepseek-v4.1-flash"),
                )
                self.assertEqual(cfg.resolve_provider("auto")[0], "opencode")

    def test_auto_prefers_opencode_when_multiple_keys_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'SPOTIFY_CLIENT_ID="cid123"\n'
                "GEMINI_API_KEY=gem-key\n"
                "OPENAI_API_KEY=oa-key\n"
                "OPENCODE_API_KEY=oc_sk_test\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                cfg = AppConfig.from_env(env_path=env_file, token_path=Path(tmp) / "tok.json")
                self.assertEqual(
                    cfg.resolve_provider("auto"),
                    ("opencode", "oc_sk_test", "deepseek-v4.1-flash"),
                )

    def test_opencode_provider_requires_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text('SPOTIFY_CLIENT_ID="cid123"\n', encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                cfg = AppConfig.from_env(env_path=env_file, token_path=Path(tmp) / "tok.json")
                with self.assertRaises(RuntimeError) as ctx:
                    cfg.resolve_provider("opencode")
                self.assertIn("OPENCODE_API_KEY", str(ctx.exception))

    def test_generate_pkce_pair_matches_s256(self):
        verifier, challenge = generate_pkce_pair()
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        self.assertEqual(challenge, expected)
        self.assertGreaterEqual(len(verifier), 43)

    def test_build_authorization_url_contains_pkce_params(self):
        url = build_authorization_url("cid", "http://127.0.0.1:8888/callback", "chal", "st123")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["cid"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["code_challenge"], ["chal"])
        self.assertEqual(query["state"], ["st123"])
        self.assertIn("user-library-read", query["scope"][0])
        self.assertIn("playlist-modify-private", query["scope"][0])

    def test_post_form_invalid_json_becomes_runtime_error(self):
        class BadResponse:
            def read(self):
                return b"<html>not json</html>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        with patch("spotify_taste.auth.urlopen", return_value=BadResponse()):
            with self.assertRaises(RuntimeError) as ctx:
                _post_form("https://example.test/token", {"grant_type": "x"})
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_post_form_timeout_becomes_network_error(self):
        with patch("spotify_taste.auth.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(RuntimeError) as ctx:
                _post_form("https://example.test/token", {"grant_type": "x"})
        self.assertIn("Network error contacting Spotify auth: timed out", str(ctx.exception))

    def _write_expired_token(self, token_path: Path) -> None:
        token_path.write_text(
            '{"access_token": "old", "refresh_token": "refresh-1", "expires_at": 0}',
            encoding="utf-8",
        )

    def test_refresh_transient_failure_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            self._write_expired_token(token_path)
            with (
                patch(
                    "spotify_taste.auth.refresh_access_token",
                    side_effect=RuntimeError("Network error contacting Spotify auth: timed out"),
                ),
                patch("spotify_taste.auth.webbrowser.open") as mock_open,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    get_access_token(
                        "cid", "http://127.0.0.1:8888/callback", token_path
                    )
        self.assertIn("Could not refresh Spotify token", str(ctx.exception))
        mock_open.assert_not_called()

    def test_invalid_grant_refresh_falls_back_to_interactive_login(self):
        class FakeServer:
            def server_close(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            self._write_expired_token(token_path)
            with (
                patch(
                    "spotify_taste.auth.refresh_access_token",
                    side_effect=RuntimeError(
                        'Spotify token request failed (400): {"error": "invalid_grant"}'
                    ),
                ),
                patch(
                    "spotify_taste.auth._make_callback_server",
                    return_value=(FakeServer(), {}),
                ),
                patch("spotify_taste.auth._serve_callback", return_value="auth-code"),
                patch("spotify_taste.auth.webbrowser.open") as mock_open,
                patch(
                    "spotify_taste.auth.exchange_code_for_token",
                    return_value={"access_token": "new-token", "expires_at": 9999999999},
                ),
            ):
                token = get_access_token(
                    "cid", "http://127.0.0.1:8888/callback", token_path
                )
            mode = stat.S_IMODE(token_path.stat().st_mode)
        self.assertEqual(token, "new-token")
        mock_open.assert_called_once()
        self.assertEqual(mode, 0o600)

    def test_get_access_token_uses_cached_unexpired_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text(
                '{"access_token": "cached-tok", "expires_at": 9999999999}',
                encoding="utf-8",
            )
            token = get_access_token("cid", "http://127.0.0.1:8888/callback", token_path)
            self.assertEqual(token, "cached-tok")
            self.assertTrue(clear_token(token_path))
            self.assertFalse(clear_token(token_path))


if __name__ == "__main__":
    unittest.main()
