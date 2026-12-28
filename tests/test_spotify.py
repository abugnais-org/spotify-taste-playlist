import io
import json
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from spotify_taste.models import Track
from spotify_taste.spotify import (
    PlaylistAddError,
    SpotifyClient,
    _artist_matches,
    _parse_track,
    extract_playlist_id,
)


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def _raw_track(track_id: str, name: str, artist: str) -> dict:
    return {
        "id": track_id,
        "uri": f"spotify:track:{track_id}",
        "name": name,
        "artists": [{"name": artist}],
        "album": {"name": "Album"},
        "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
    }


class SpotifyClientTest(unittest.TestCase):
    def test_get_all_liked_tracks_paginates(self):
        calls: list[str] = []

        def fake_open(req, timeout=30):
            calls.append(req.full_url)
            if "offset=50" in req.full_url:
                return _FakeResponse(
                    {
                        "items": [
                            {
                                "track": _raw_track("2", "B", "Art2"),
                                "added_at": "2025-06-07T08:09:10Z",
                            }
                        ],
                        "next": None,
                    }
                )
            return _FakeResponse(
                {
                    "items": [
                        {
                            "track": _raw_track("1", "A", "Art1"),
                            "added_at": "2024-01-02T03:04:05Z",
                        },
                        {"track": {"id": "local", "uri": "local", "name": "L", "is_local": True}},
                    ],
                    "next": "https://api.spotify.com/v1/me/tracks?limit=50&offset=50",
                }
            )

        client = SpotifyClient("tok", opener=fake_open)
        tracks = client.get_all_liked_tracks()
        self.assertEqual([t.id for t in tracks], ["1", "2"])
        self.assertEqual(
            [t.added_at for t in tracks],
            ["2024-01-02T03:04:05Z", "2025-06-07T08:09:10Z"],
        )
        self.assertEqual(len(calls), 2)

    def test_search_track_enforces_limit_cap_and_matches_artist(self):
        seen_limits: list[int] = []

        def fake_open(req, timeout=30):
            query = parse_qs(urlparse(req.full_url).query)
            seen_limits.append(int(query["limit"][0]))
            return _FakeResponse(
                {
                    "tracks": {
                        "items": [
                            _raw_track("wrong", "Dreams", "Wrong Artist"),
                            _raw_track("right", "Dreams (2004 Remaster)", "Fleetwood Mac"),
                        ]
                    }
                }
            )

        client = SpotifyClient("tok", opener=fake_open)
        found = client.search_track("Dreams", "Fleetwood Mac", limit=50)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.id, "right")
        self.assertEqual(seen_limits, [10])

    def test_search_track_prefers_album_version_over_live(self):
        def fake_open(req, timeout=30):
            return _FakeResponse(
                {
                    "tracks": {
                        "items": [
                            _raw_track("live", "Wasted Years - Live in Monterrey 22 February 2008", "Iron Maiden"),
                            _raw_track("album", "Wasted Years", "Iron Maiden"),
                        ]
                    }
                }
            )

        client = SpotifyClient("tok", opener=fake_open)
        found = client.search_track("Wasted Years", "Iron Maiden")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.id, "album")

    def test_search_track_does_not_treat_live_in_song_title_as_live_recording(self):
        def fake_open(req, timeout=30):
            return _FakeResponse(
                {
                    "tracks": {
                        "items": [
                            _raw_track("live", "Live Forever - Live at Knebworth", "Oasis"),
                            _raw_track("album", "Live Forever", "Oasis"),
                        ]
                    }
                }
            )

        client = SpotifyClient("tok", opener=fake_open)
        found = client.search_track("Live Forever", "Oasis")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.id, "album")

    def test_parse_track_keeps_filter_metadata(self):
        raw = _raw_track("1", "Song", "Artist")
        raw["explicit"] = True
        raw["duration_ms"] = 240_000
        raw["album"]["release_date"] = "1999-05-01"
        track = _parse_track(raw)
        self.assertIsNotNone(track)
        assert track is not None
        self.assertTrue(track.explicit)
        self.assertEqual(track.release_year, 1999)
        self.assertEqual(track.duration_ms, 240_000)

    def test_parse_track_missing_metadata_defaults(self):
        track = _parse_track(_raw_track("1", "Song", "Artist"))
        self.assertIsNotNone(track)
        assert track is not None
        self.assertFalse(track.explicit)
        self.assertIsNone(track.release_year)
        self.assertIsNone(track.duration_ms)

    def test_artist_matches_rejects_substring_false_positives(self):
        adele = Track(id="1", uri="u:1", name="Hello", artists=("Adele",))
        asia = Track(id="2", uri="u:2", name="Chandelier", artists=("Asia",))
        weeknd = Track(id="3", uri="u:3", name="Blinding Lights", artists=("The Weeknd",))
        sia = Track(id="4", uri="u:4", name="Chandelier", artists=("Sia",))
        self.assertFalse(_artist_matches(adele, "A"))
        self.assertFalse(_artist_matches(asia, "Sia"))
        self.assertTrue(_artist_matches(weeknd, "Weeknd"))
        self.assertTrue(_artist_matches(sia, "Sia"))
        self.assertFalse(_artist_matches(sia, ""))

    def test_request_invalid_json_becomes_runtime_error(self):
        class RawResponse:
            def read(self):
                return b"not json"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        client = SpotifyClient("tok", opener=lambda req, timeout=30: RawResponse())
        with self.assertRaises(RuntimeError) as ctx:
            client.get_all_liked_tracks()
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_long_rate_limit_raises_instead_of_sleeping(self):
        sleeps: list[float] = []

        def rate_limited_open(req, timeout=30):
            raise HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                {"Retry-After": "35216"},
                io.BytesIO(
                    b'{"error":{"status":429,"message":"Too many requests","reason":"QUOTA_EXCEEDED"}}'
                ),
            )

        client = SpotifyClient("tok", opener=rate_limited_open, sleep_fn=sleeps.append)
        with self.assertRaises(RuntimeError) as ctx:
            client.get_all_liked_tracks()
        self.assertIn("retry after 35216s", str(ctx.exception))
        self.assertIn("QUOTA_EXCEEDED", str(ctx.exception))
        self.assertEqual(sleeps, [])

    def test_post_timeout_is_not_retried(self):
        attempts = 0
        sleeps = []

        def timing_out_open(req, timeout=30):
            nonlocal attempts
            attempts += 1
            raise TimeoutError("timed out")

        client = SpotifyClient("tok", opener=timing_out_open, sleep_fn=sleeps.append)
        with self.assertRaises(RuntimeError):
            client.create_playlist("Test")
        self.assertEqual(attempts, 1)
        self.assertEqual(sleeps, [])

    def test_partial_add_failure_reports_created_playlist_and_progress(self):
        tracks = [
            Track(id=f"t{i}", uri=f"spotify:track:t{i}", name=f"Song {i}", artists=("A",))
            for i in range(105)
        ]
        item_calls = 0

        def fake_open(req, timeout=30):
            nonlocal item_calls
            if req.full_url.endswith("/me/playlists"):
                return _FakeResponse(
                    {
                        "id": "pl123",
                        "external_urls": {"spotify": "https://open.spotify.com/playlist/pl123"},
                    }
                )
            item_calls += 1
            if item_calls == 1:
                return _FakeResponse({"snapshot_id": "snap1"})
            raise TimeoutError("boom")

        client = SpotifyClient("tok", opener=fake_open)
        with self.assertRaises(PlaylistAddError) as ctx:
            client.build_playlist("My Taste", tracks)
        exc = ctx.exception
        self.assertEqual(exc.playlist_id, "pl123")
        self.assertEqual(exc.playlist_name, "My Taste")
        self.assertEqual(exc.playlist_url, "https://open.spotify.com/playlist/pl123")
        self.assertEqual([t.id for t in exc.added_tracks], [f"t{i}" for i in range(100)])

    def test_extract_playlist_id(self):
        self.assertEqual(
            extract_playlist_id("https://open.spotify.com/playlist/abc123XYZ?si=q"),
            "abc123XYZ",
        )
        self.assertEqual(extract_playlist_id("spotify:playlist:abc123XYZ"), "abc123XYZ")
        self.assertEqual(extract_playlist_id("abc123XYZ"), "abc123XYZ")
        with self.assertRaises(RuntimeError):
            extract_playlist_id("not a playlist url!")

    def test_find_playlist_by_name_is_case_insensitive_and_paginated(self):
        calls = []

        def fake_open(req, timeout=30):
            calls.append(req.full_url)
            if "offset=50" in req.full_url:
                return _FakeResponse(
                    {
                        "items": [
                            {
                                "id": "plfound",
                                "name": "Running Mix",
                                "external_urls": {"spotify": "https://open.spotify.com/playlist/plfound"},
                            }
                        ],
                        "next": None,
                    }
                )
            return _FakeResponse(
                {
                    "items": [{"id": "plother", "name": "Chill"}],
                    "next": "https://api.spotify.com/v1/me/playlists?limit=50&offset=50",
                }
            )

        client = SpotifyClient("tok", opener=fake_open)
        found = client.find_playlist_by_name("running mix")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["id"], "plfound")
        self.assertEqual(len(calls), 2)
        self.assertIsNone(client.find_playlist_by_name("missing mix"))

    def test_get_playlist_tracks_reads_name_and_paginates(self):
        def fake_open(req, timeout=30):
            if "/items" in req.full_url:
                if "offset=100" in req.full_url:
                    return _FakeResponse(
                        {
                            "items": [{"item": _raw_track("2", "Second", "Artist 2")}],
                            "next": None,
                        }
                    )
                return _FakeResponse(
                    {
                        "items": [
                            {"item": _raw_track("1", "First", "Artist 1")},
                            {"item": None},
                        ],
                        "next": "https://api.spotify.com/v1/playlists/pl123/items?limit=100&offset=100",
                    }
                )
            return _FakeResponse({"name": "Old Mix"})

        client = SpotifyClient("tok", opener=fake_open)
        name, tracks = client.get_playlist_tracks("pl123")
        self.assertEqual(name, "Old Mix")
        self.assertEqual([t.id for t in tracks], ["1", "2"])

    def test_build_playlist_uses_me_playlists_and_items_endpoint(self):
        requests: list[tuple[str, str, dict]] = []

        def fake_open(req, timeout=30):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            requests.append((req.get_method(), req.full_url, body))
            if req.full_url.endswith("/me/playlists"):
                return _FakeResponse(
                    {
                        "id": "pl123",
                        "external_urls": {"spotify": "https://open.spotify.com/playlist/pl123"},
                    }
                )
            return _FakeResponse({"snapshot_id": "snap1"})

        tracks = [
            Track(id=f"t{i}", uri=f"spotify:track:t{i}", name=f"Song {i}", artists=("Artist",))
            for i in range(105)
        ]
        client = SpotifyClient("tok", opener=fake_open)
        playlist = client.build_playlist("My Taste", tracks, description="desc", public=False)

        self.assertEqual(playlist.id, "pl123")
        self.assertEqual(requests[0][0], "POST")
        self.assertTrue(requests[0][1].endswith("/v1/me/playlists"))
        self.assertEqual(requests[1][1].split("/v1")[1], "/playlists/pl123/items")
        self.assertEqual(len(requests[1][2]["uris"]), 100)
        self.assertEqual(len(requests[2][2]["uris"]), 5)

    def test_timeout_retries_then_network_error(self):
        attempts = 0
        sleeps: list[float] = []

        def timing_out_open(req, timeout=30):
            nonlocal attempts
            attempts += 1
            raise TimeoutError("timed out")

        client = SpotifyClient("tok", opener=timing_out_open, sleep_fn=sleeps.append)
        with self.assertRaises(RuntimeError) as ctx:
            client.get_all_liked_tracks()

        self.assertIn("Network error contacting Spotify API: timed out", str(ctx.exception))
        self.assertEqual(attempts, 4)
        self.assertEqual(sleeps, [0.5, 1.0, 1.5])

    def test_rate_limit_retries_with_retry_after(self):
        attempts = 0
        sleeps: list[float] = []

        def fake_open(req, timeout=30):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "2"}, None)
            return _FakeResponse({"items": [], "next": None})

        client = SpotifyClient("tok", opener=fake_open, sleep_fn=sleeps.append)
        self.assertEqual(client.get_all_liked_tracks(), [])
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [2.0])


if __name__ == "__main__":
    unittest.main()
