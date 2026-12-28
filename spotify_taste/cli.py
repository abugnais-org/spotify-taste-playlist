import argparse
from collections.abc import Sequence
from datetime import date
import os
from pathlib import Path
import sys

from .auth import clear_token, get_access_token
from .config import AppConfig, DEFAULT_TOKEN_PATH, load_dotenv
from .recommender import generate_unique_tracks
from .spotify import SpotifyClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spotify-taste",
        description=(
            "Fetch your Spotify Liked Songs, ask Gemini or ChatGPT for recommendations "
            "matching your taste, and create a new playlist of tracks not in your Liked Songs."
        ),
    )
    parser.add_argument(
        "--count",
        type=int,
        default=20,
        help="Number of recommended songs to put in the playlist (default: 20).",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "gemini", "openai"),
        default="auto",
        help="LLM provider to use (default: auto-detect from GEMINI_API_KEY / OPENAI_API_KEY).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override the LLM model name (e.g. gemini-3.5-flash, gpt-6.2-sol).",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Playlist name (default: 'Taste Discovery (YYYY-MM-DD)').",
    )
    parser.add_argument(
        "--description",
        default=None,
        help="Optional playlist description.",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help="Create a public playlist instead of a private one.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the matched songs without creating a Spotify playlist.",
    )
    parser.add_argument(
        "--max-liked-in-prompt",
        type=int,
        default=250,
        help="Max liked songs included in the LLM prompt sample (default: 250; dedup always checks all).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Seed for reproducible liked-song sampling (default: random each run).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.9,
        help="LLM temperature between 0 and 2 (default: 0.9).",
    )
    parser.add_argument(
        "--theme",
        default=None,
        help="Optional theme/vibe to steer recommendations toward.",
    )
    parser.add_argument(
        "--avoid",
        action="append",
        default=None,
        help="Artist to avoid recommending (repeatable).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser during Spotify authorization.",
    )
    parser.add_argument(
        "--logout",
        action="store_true",
        help="Clear the cached Spotify token and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.logout:
        load_dotenv()
        token_path = Path(os.environ.get("SPOTIFY_TOKEN_PATH", str(DEFAULT_TOKEN_PATH)))
        removed = clear_token(token_path)
        if removed:
            print(f"Cleared cached Spotify token at {token_path}")
        else:
            print("No cached Spotify token found.")
        return 0

    if args.count < 1:
        print("Error: --count must be at least 1.", file=sys.stderr)
        return 1

    if not 0 <= args.temperature <= 2:
        print("Error: --temperature must be between 0 and 2.", file=sys.stderr)
        return 1

    try:
        config = AppConfig.from_env()
        provider, api_key, default_model = config.resolve_provider(args.provider)
        model = args.model.strip() if args.model else default_model

        access_token = get_access_token(
            client_id=config.spotify_client_id,
            redirect_uri=config.spotify_redirect_uri,
            token_path=config.token_path,
            open_browser=not args.no_browser,
        )
        spotify = SpotifyClient(access_token)

        print("Fetching your Spotify Liked Songs...")
        liked_tracks = spotify.get_all_liked_tracks()
        if not liked_tracks:
            print("Error: no liked songs found in your Spotify library.", file=sys.stderr)
            return 1
        print(f"Fetched {len(liked_tracks)} liked songs.")

        tracks, reasons = generate_unique_tracks(
            liked_tracks,
            spotify,
            provider=provider,
            api_key=api_key,
            model=model,
            target_count=args.count,
            max_liked_in_prompt=args.max_liked_in_prompt,
            on_status=print,
            seed=args.seed,
            temperature=args.temperature,
            theme=args.theme,
            avoid_artists=args.avoid,
        )

        if not tracks:
            print("Error: could not find any matching new tracks on Spotify.", file=sys.stderr)
            return 1

        if len(tracks) < args.count:
            print(
                f"Warning: only found {len(tracks)}/{args.count} unique matching tracks on Spotify.",
                file=sys.stderr,
            )

        print(f"\nSelected {len(tracks)} tracks:")
        for idx, track in enumerate(tracks, start=1):
            reason = reasons.get(track.id)
            suffix = f"  ({reason})" if reason else ""
            print(f"{idx:2d}. {track.display()}{suffix}")

        if args.dry_run:
            print("\nDry run enabled — no playlist was created.")
            return 0

        playlist_name = args.name or f"Taste Discovery ({date.today().isoformat()})"
        playlist_desc = (
            args.description
            or f"Generated from {len(liked_tracks)} liked songs using {provider} ({model})."
        )
        playlist = spotify.build_playlist(
            name=playlist_name,
            tracks=tracks,
            description=playlist_desc,
            public=args.public,
        )
        print(f"\nCreated playlist: {playlist.name}")
        print(f"URL: {playlist.url}")
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
