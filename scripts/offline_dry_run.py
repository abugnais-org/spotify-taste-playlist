#!/usr/bin/env python3
"""Run the recommendation pipeline offline, using cached Liked Songs only.

Reuses the normal CLI flow (prompt building, sample refinement, LLM calls,
filtering, quota/artist-cap logic, artifacts and SQLite history) with a
synthetic Spotify client that never makes network requests.
"""

import hashlib
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from spotify_taste import cli  # noqa: E402
from spotify_taste.config import AppConfig  # noqa: E402
from spotify_taste.models import Track  # noqa: E402
from spotify_taste.store import TasteStore  # noqa: E402

UNSUPPORTED_FLAGS = {"--logout", "--update", "--import-playlist"}
UNSUPPORTED_DESCRIPTIONS = {
    "--logout": "clearing the Spotify token",
    "--update": "updating a real Spotify playlist",
    "--import-playlist": "importing a real Spotify playlist",
}


class OfflineSpotifyClient:
    """No-network stand-in for SpotifyClient used by the offline test script."""

    def __init__(self, liked_tracks: list[Track]) -> None:
        self._liked_tracks = list(liked_tracks)

    def get_all_liked_tracks(self) -> list[Track]:
        return list(self._liked_tracks)

    def search_track(self, title: str, artist: str, limit: int = 5) -> Track:
        digest = hashlib.sha1(
            f"{title}\x1f{artist}".encode()
        ).hexdigest()[:16]
        return Track(
            id=f"offline-{digest}",
            uri="",
            name=title.strip(),
            artists=(artist.strip(),),
            album="",
            url="",
            explicit=False,
            release_year=None,
            duration_ms=None,
        )

    def __getattr__(self, name: str):
        raise RuntimeError(
            f"Offline test script does not support Spotify operation: {name}"
        )


def _print_round_suggestions(event: dict) -> None:
    suggestions = event.get("suggestions") or []
    rows = []
    for idx, item in enumerate(suggestions, start=1):
        outcome = str(item.get("outcome") or "")
        detail = str(item.get("detail") or "")
        outcome_text = f"{outcome} ({detail})" if detail else outcome
        track = f"{item.get('artist', '')} - {item.get('title', '')}"
        reason = str(item.get("reason") or "")
        rows.append((str(idx), outcome_text, track, reason))
    headers = ("#", "outcome", "track", "reason")
    widths = [len(headers[col]) for col in range(4)]
    for row in rows:
        for col in range(4):
            widths[col] = max(widths[col], len(row[col]))
    print(f"\nRound {event.get('round', '?')} suggestions ({len(rows)}):")
    print(
        f"{headers[0]:>{widths[0]}}  {headers[1]:<{widths[1]}}  "
        f"{headers[2]:<{widths[2]}}  {headers[3]}"
    )
    print(
        f"{'-' * widths[0]}  {'-' * widths[1]}  "
        f"{'-' * widths[2]}  {'-' * widths[3]}"
    )
    for row in rows:
        print(
            f"{row[0]:>{widths[0]}}  {row[1]:<{widths[1]}}  "
            f"{row[2]:<{widths[2]}}  {row[3]}"
        )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "-h" in args or "--help" in args:
        return cli.main(["--help"])

    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag in UNSUPPORTED_FLAGS:
            print(
                f"Error: {flag} is not supported by the offline test script "
                f"({UNSUPPORTED_DESCRIPTIONS[flag]} requires Spotify).",
                file=sys.stderr,
            )
            return 2

    os.environ.setdefault("SPOTIFY_CLIENT_ID", "offline-test-client")
    try:
        config = AppConfig.from_env()
        store = TasteStore(config.db_path)
        liked_tracks = store.get_liked_tracks_cache(max_age_seconds=float("inf"))
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"Error: could not read cached Liked Songs: {exc}", file=sys.stderr)
        return 1

    if not liked_tracks:
        print(
            "Error: No cached Liked Songs found in "
            f"{config.db_path}. Run the real CLI once (or populate the cache) "
            "before using the offline script.",
            file=sys.stderr,
        )
        return 1

    def make_offline_client(_access_token: str) -> OfflineSpotifyClient:
        return OfflineSpotifyClient(liked_tracks)

    original_generate = cli.generate_unique_tracks

    def generate_with_suggestion_table(*call_args, **call_kwargs):
        user_on_round = call_kwargs.get("on_round")

        def on_round(event: dict) -> None:
            if user_on_round is not None:
                user_on_round(event)
            _print_round_suggestions(event)

        call_kwargs["on_round"] = on_round
        return original_generate(*call_args, **call_kwargs)

    original_refine = cli._refined_prompt_sample

    def refine_with_preview(liked_tracks, *, store, provider, api_key, model, args):
        result = original_refine(
            liked_tracks,
            store=store,
            provider=provider,
            api_key=api_key,
            model=model,
            args=args,
        )
        if result is not None:
            pool_limit = max(
                1, int(args.max_liked_in_prompt * cli.REFINE_CURATED_RATIO)
            )
            cache_key = cli._refine_cache_key(
                liked_tracks,
                vibe=args.vibe,
                prefer_genres=args.prefer_genre,
                exclude_genres=args.exclude_genre,
                limit=pool_limit,
                artist_limit=cli.ARTIST_SAMPLE_SIZE,
                provider=provider,
                model=model,
                temperature=args.temperature,
            )
            by_id = {track.id: track for track in liked_tracks}
            try:
                cached = store.get_sample_cache(cache_key) or ([], [])
            except (OSError, sqlite3.Error):
                cached = ([], [])
            curated_ids, curated_artists = cached
            curated = [
                by_id[track_id] for track_id in curated_ids if track_id in by_id
            ][:pool_limit]
            if not curated:
                curated = result[0][:pool_limit]
            print(f"\nRefined Liked Songs list ({len(curated)} curated):")
            for idx, track in enumerate(curated, start=1):
                print(f"{idx:2d}. {track.display()}")
            print(f"\nRefined Liked Artists list ({len(curated_artists)}):")
            for idx, artist in enumerate(curated_artists, start=1):
                print(f"{idx:2d}. {artist}")
        return result

    with (
        patch.object(cli, "get_access_token", return_value="offline-token"),
        patch.object(cli, "SpotifyClient", make_offline_client),
        patch.object(
            cli, "generate_unique_tracks", side_effect=generate_with_suggestion_table
        ),
        patch.object(cli, "_refined_prompt_sample", side_effect=refine_with_preview),
        # Synthetic resolutions must never pollute the real search cache.
        patch.object(
            cli.TasteStore,
            "put_search_cache",
            lambda self, title, artist, track: None,
        ),
    ):
        print(
            f"Offline test mode: using {len(liked_tracks)} cached Liked Songs; "
            "Spotify API calls are disabled.",
            flush=True,
        )
        return cli.main(["--dry-run", *args])


if __name__ == "__main__":
    raise SystemExit(main())
