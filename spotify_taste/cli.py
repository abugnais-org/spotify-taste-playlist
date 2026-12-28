import argparse
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from .artifacts import RunRecorder, create_run_dir
from .auth import clear_token, get_access_token
from .config import AppConfig, load_dotenv, resolve_token_path
from .models import Playlist, Track
from .recommender import (
    ARTIST_SAMPLE_SIZE,
    generate_unique_tracks,
    sample_tracks,
    select_liked_tracks,
)
from .spotify import PlaylistAddError, SpotifyClient, extract_playlist_id
from .store import TasteStore

REFINE_CURATED_RATIO = 0.6
LIKED_SONGS_CACHE_TTL_SECONDS = 2 * 24 * 60 * 60


def _refine_cache_key(
    liked_tracks: list[Track],
    *,
    vibe: str | None,
    prefer_genres: Sequence[str] | None,
    exclude_genres: Sequence[str] | None,
    limit: int,
    artist_limit: int,
    provider: str,
    model: str,
    temperature: float,
) -> str:
    payload = {
        "library": sorted(track.id for track in liked_tracks),
        "vibe": vibe or "",
        "prefer_genres": sorted(prefer_genres or []),
        "exclude_genres": sorted(exclude_genres or []),
        "limit": limit,
        "artist_limit": artist_limit,
        "provider": provider,
        "model": model,
        "temperature": temperature,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _complete_artist_sample(
    liked_tracks: list[Track],
    artist_names: Sequence[str],
    curated_tracks: Sequence[Track],
    *,
    limit: int,
    rng: random.Random | None,
) -> list[str]:
    valid_artists = {t.primary_artist for t in liked_tracks if t.primary_artist}
    chosen: list[str] = []
    for name in artist_names:
        if name in valid_artists and name not in chosen:
            chosen.append(name)
    if len(chosen) < limit:
        curated_artists = sorted(
            {t.primary_artist for t in curated_tracks if t.primary_artist}
        )
        remaining = [name for name in curated_artists if name not in chosen]
        if rng is not None:
            rng.shuffle(remaining)
        chosen.extend(remaining[: limit - len(chosen)])
    if len(chosen) < limit:
        remaining = sorted(name for name in valid_artists if name not in chosen)
        if rng is not None:
            rng.shuffle(remaining)
        chosen.extend(remaining[: limit - len(chosen)])
    return chosen[:limit]


def _refined_prompt_sample(
    liked_tracks: list[Track],
    *,
    store: TasteStore,
    provider: str,
    api_key: str,
    model: str,
    args,
) -> tuple[list[Track], list[str]] | None:
    pool_limit = max(1, int(args.max_liked_in_prompt * REFINE_CURATED_RATIO))
    artist_limit = ARTIST_SAMPLE_SIZE
    cache_key = _refine_cache_key(
        liked_tracks,
        vibe=args.vibe,
        prefer_genres=args.prefer_genre,
        exclude_genres=args.exclude_genre,
        limit=pool_limit,
        artist_limit=artist_limit,
        provider=provider,
        model=model,
        temperature=args.temperature,
    )
    by_id = {track.id: track for track in liked_tracks}
    cached = None
    try:
        cached = store.get_sample_cache(cache_key)
    except (OSError, sqlite3.Error):
        cached = None
    curated: list[Track] = []
    artist_names: list[str] = []
    if cached is not None:
        cached_ids, cached_artists = cached
        curated = [
            by_id[track_id] for track_id in cached_ids if track_id in by_id
        ][:pool_limit]
        artist_names = list(cached_artists)
    if not curated:
        try:
            curated, artist_names = select_liked_tracks(
                liked_tracks,
                limit=pool_limit,
                artist_limit=artist_limit,
                provider=provider,
                api_key=api_key,
                model=model,
                vibe=args.vibe,
                prefer_genres=args.prefer_genre,
                exclude_genres=args.exclude_genre,
                temperature=args.temperature,
            )
        except RuntimeError as exc:
            print(
                f"Warning: could not refine Liked Songs sample ({exc}); using standard sample.",
                file=sys.stderr,
            )
            return None
        curated = curated[:pool_limit]
        if not curated:
            print(
                "Warning: vibe/genre refinement selected no Liked Songs; using standard sample.",
                file=sys.stderr,
            )
            return None
        artist_names = _complete_artist_sample(
            liked_tracks,
            artist_names,
            curated,
            limit=artist_limit,
            rng=random.Random(args.seed) if args.seed is not None else None,
        )
        try:
            store.put_sample_cache(
                cache_key, [track.id for track in curated], artist_names
            )
        except (OSError, sqlite3.Error):
            pass
    else:
        artist_names = _complete_artist_sample(
            liked_tracks,
            artist_names,
            curated,
            limit=artist_limit,
            rng=random.Random(args.seed) if args.seed is not None else None,
        )
    curated_ids = {track.id for track in curated}
    fill_count = args.max_liked_in_prompt - len(curated)
    fill: list[Track] = []
    if fill_count > 0:
        remaining = [track for track in liked_tracks if track.id not in curated_ids]
        fill = sample_tracks(
            remaining,
            fill_count,
            rng=random.Random(args.seed) if args.seed is not None else None,
            half_life_days=args.half_life_days,
            max_per_artist=args.max_per_artist,
        )
    return curated + fill, artist_names


class _CachedSearcher:
    """TrackSearcher wrapper that caches positive Spotify search results in SQLite."""

    def __init__(self, searcher, store: TasteStore) -> None:
        self._searcher = searcher
        self._store = store

    def search_track(self, title: str, artist: str, limit: int = 5) -> Track | None:
        try:
            cached = self._store.get_search_cache(title, artist)
        except (OSError, sqlite3.Error):
            cached = None
        if cached is not None:
            return cached
        track = self._searcher.search_track(title, artist, limit=limit)
        if track is not None:
            try:
                self._store.put_search_cache(title, artist, track)
            except (OSError, sqlite3.Error):
                pass
        return track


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
        choices=("auto", "gemini", "openai", "opencode"),
        default="auto",
        help=(
            "LLM provider to use (default: auto-detect, preferring OPENCODE_API_KEY, "
            "then GEMINI_API_KEY, then OPENAI_API_KEY)."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override the LLM model name (e.g. gemini-3.5-flash, gpt-6.2-sol, deepseek-v4.1-flash).",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Exact playlist name (default: AI-generated name with today's date appended).",
    )
    parser.add_argument(
        "--description",
        default=None,
        help="Optional playlist description.",
    )
    parser.add_argument(
        "--update",
        default=None,
        metavar="NAME_OR_URL",
        help=(
            "Rolling playlist: append new tracks to the existing playlist with this "
            "exact name or URL, or create it with this exact name if missing."
        ),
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
        "--half-life-days",
        type=float,
        default=365.0,
        help="Recency half-life in days for sampling liked songs (default: 365; 0 = uniform).",
    )
    parser.add_argument(
        "--max-per-artist",
        type=int,
        default=0,
        help="Max songs per primary artist in the prompt sample (default: 0 = auto).",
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
        "--vibe",
        "--theme",
        dest="vibe",
        default=None,
        help=(
            "Optional vibe/activity for this playlist (e.g. running, chilling, gym, "
            "road trip); steers recommendations toward it."
        ),
    )
    parser.add_argument(
        "--avoid",
        action="append",
        default=None,
        help="Artist to avoid recommending (repeatable).",
    )
    parser.add_argument(
        "--new-artist-ratio",
        type=float,
        default=0.5,
        help="Target share of tracks by artists not in Liked Songs, 0–1 (default: 0.5).",
    )
    parser.add_argument(
        "--exclude-live",
        action="store_true",
        help="Exclude live recordings from the playlist.",
    )
    parser.add_argument(
        "--no-explicit",
        "--clean",
        dest="no_explicit",
        action="store_true",
        help="Exclude tracks with explicit lyrics (alias: --clean).",
    )
    parser.add_argument(
        "--min-year",
        type=int,
        default=None,
        help="Only include tracks released in or after this year.",
    )
    parser.add_argument(
        "--max-year",
        type=int,
        default=None,
        help="Only include tracks released in or before this year.",
    )
    parser.add_argument(
        "--exclude-genre",
        action="append",
        default=None,
        metavar="GENRE",
        help="Ask the model to avoid a genre/style, e.g. rap or hip-hop (repeatable).",
    )
    parser.add_argument(
        "--prefer-genre",
        action="append",
        default=None,
        metavar="GENRE",
        help="Ask the model to favor a genre/style, e.g. rock, metal, or soul (repeatable).",
    )
    parser.add_argument(
        "--max-track-minutes",
        type=float,
        default=None,
        help="Exclude tracks longer than this many minutes.",
    )
    parser.add_argument(
        "--bpm-min",
        type=int,
        default=None,
        help="Prompt the model to favor songs at or above this BPM (estimated).",
    )
    parser.add_argument(
        "--bpm-max",
        type=int,
        default=None,
        help="Prompt the model to favor songs at or below this BPM (estimated).",
    )
    parser.add_argument(
        "--no-refine-sample",
        action="store_true",
        help=(
            "Disable the LLM pre-filter that picks vibe/genre-relevant Liked Songs for "
            "the prompt (automatic when --vibe or genre flags are set)."
        ),
    )
    parser.add_argument(
        "--import-playlist",
        action="append",
        default=None,
        metavar="URL_OR_ID",
        help=(
            "Import a playlist's tracks into history and exit, so they're not recommended "
            "again (repeatable; needs playlist-read-private, so run --logout once after upgrading)."
        ),
    )
    parser.add_argument(
        "--no-artifacts",
        action="store_true",
        help="Do not write per-run prompt/suggestion artifacts.",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=None,
        help=(
            "Directory for per-run artifacts (default: env SPOTIFY_ARTIFACTS_DIR "
            "or ~/.config/spotify-taste-playlist/runs)."
        ),
    )
    parser.add_argument(
        "--allow-repeats",
        action="store_true",
        help="Allow tracks from previously generated playlists to be recommended again.",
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


def _is_playlist_reference(spec: str) -> bool:
    text = spec.strip()
    return (
        "/playlist/" in text
        or text.startswith("spotify:playlist:")
        or bool(re.fullmatch(r"[A-Za-z0-9]{22}", text))
    )


def _resolve_rolling_playlist(spotify: SpotifyClient, spec: str) -> dict:
    if _is_playlist_reference(spec):
        playlist_id = extract_playlist_id(spec)
        name, tracks = spotify.get_playlist_tracks(playlist_id)
        return {
            "id": playlist_id,
            "name": name,
            "url": f"https://open.spotify.com/playlist/{playlist_id}",
            "tracks": tracks,
            "exists": True,
        }
    found = spotify.find_playlist_by_name(spec)
    if found is None:
        return {"id": None, "name": spec, "url": None, "tracks": [], "exists": False}
    playlist_id = str(found["id"])
    name = str(found.get("name") or spec)
    url = str(
        (found.get("external_urls") or {}).get("spotify")
        or f"https://open.spotify.com/playlist/{playlist_id}"
    )
    fetched_name, tracks = spotify.get_playlist_tracks(playlist_id)
    return {
        "id": playlist_id,
        "name": fetched_name or name,
        "url": url,
        "tracks": tracks,
        "exists": True,
    }


def _run_metadata(
    args,
    *,
    provider: str,
    model: str,
    liked_count: int,
    playlist=None,
    planned_playlist_name: str | None = None,
    planned_playlist_description: str | None = None,
) -> dict:
    return {
        "provider": provider,
        "model": model,
        "seed": args.seed,
        "temperature": args.temperature,
        "vibe": args.vibe,
        "avoid": args.avoid,
        "count": args.count,
        "max_liked_in_prompt": args.max_liked_in_prompt,
        "half_life_days": args.half_life_days,
        "max_per_artist": args.max_per_artist,
        "new_artist_ratio": args.new_artist_ratio,
        "exclude_live": args.exclude_live,
        "no_explicit": args.no_explicit,
        "min_year": args.min_year,
        "max_year": args.max_year,
        "max_track_minutes": args.max_track_minutes,
        "exclude_genres": args.exclude_genre,
        "prefer_genres": args.prefer_genre,
        "bpm_min": args.bpm_min,
        "bpm_max": args.bpm_max,
        "imported_playlists": args.import_playlist,
        "update_playlist": args.update,
        "refine_sample": (
            not args.no_refine_sample
            and args.max_liked_in_prompt > 0
            and liked_count > args.max_liked_in_prompt
            and bool(args.vibe or args.prefer_genre or args.exclude_genre)
        ),
        "dry_run": args.dry_run,
        "allow_repeats": args.allow_repeats,
        "liked_count": liked_count,
        "planned_playlist_name": planned_playlist_name,
        "planned_playlist_description": planned_playlist_description,
        "playlist_id": playlist.id if playlist is not None else None,
        "playlist_name": playlist.name if playlist is not None else None,
        "playlist_url": playlist.url if playlist is not None else None,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.logout:
        try:
            load_dotenv()
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        token_path = resolve_token_path()
        removed = clear_token(token_path)
        if removed:
            print(f"Cleared cached Spotify token at {token_path}")
        else:
            print("No cached Spotify token found.")
        return 0

    if args.count < 1:
        print("Error: --count must be at least 1.", file=sys.stderr)
        return 1

    if args.update and args.name:
        print("Error: use either --update or --name, not both.", file=sys.stderr)
        return 1

    if not 0 <= args.temperature <= 2:
        print("Error: --temperature must be between 0 and 2.", file=sys.stderr)
        return 1

    if args.half_life_days < 0:
        print(
            "Error: --half-life-days must be at least 0 (0 disables recency weighting).",
            file=sys.stderr,
        )
        return 1

    if args.max_per_artist < 0:
        print(
            "Error: --max-per-artist must be at least 0 (0 means auto).",
            file=sys.stderr,
        )
        return 1

    if not 0 <= args.new_artist_ratio <= 1:
        print("Error: --new-artist-ratio must be between 0 and 1.", file=sys.stderr)
        return 1

    if (
        args.min_year is not None
        and args.max_year is not None
        and args.min_year > args.max_year
    ):
        print("Error: --min-year cannot be greater than --max-year.", file=sys.stderr)
        return 1

    if args.max_track_minutes is not None and args.max_track_minutes <= 0:
        print("Error: --max-track-minutes must be greater than 0.", file=sys.stderr)
        return 1

    if (args.bpm_min is not None and args.bpm_min <= 0) or (
        args.bpm_max is not None and args.bpm_max <= 0
    ):
        print("Error: --bpm-min and --bpm-max must be greater than 0.", file=sys.stderr)
        return 1

    if (
        args.bpm_min is not None
        and args.bpm_max is not None
        and args.bpm_min > args.bpm_max
    ):
        print("Error: --bpm-min cannot be greater than --bpm-max.", file=sys.stderr)
        return 1

    recorder: RunRecorder | None = None
    if not args.no_artifacts:
        artifacts_base = Path(
            args.artifacts_dir
            or os.environ.get(
                "SPOTIFY_ARTIFACTS_DIR",
                str(Path.home() / ".config" / "spotify-taste-playlist" / "runs"),
            )
        ).expanduser()
        try:
            recorder = RunRecorder(create_run_dir(artifacts_base))
        except OSError as exc:
            print(
                f"Error: could not create artifacts directory under {artifacts_base}: {exc}",
                file=sys.stderr,
            )
            return 1

    try:
        config = AppConfig.from_env()
        provider, api_key, default_model = config.resolve_provider(args.provider)
        model = args.model.strip() if args.model else default_model

        try:
            store = TasteStore(config.db_path)
        except (OSError, sqlite3.Error) as exc:
            print(
                f"Error: could not open history database at {config.db_path}: {exc}",
                file=sys.stderr,
            )
            return 1

        access_token = get_access_token(
            client_id=config.spotify_client_id,
            redirect_uri=config.spotify_redirect_uri,
            token_path=config.token_path,
            open_browser=not args.no_browser,
        )
        spotify = SpotifyClient(access_token)

        for playlist_spec in args.import_playlist or []:
            playlist_id = extract_playlist_id(playlist_spec)
            try:
                playlist_name, playlist_tracks = spotify.get_playlist_tracks(playlist_id)
                store.record_created_run(
                    provider="import",
                    model="",
                    seed=None,
                    temperature=0.0,
                    theme=None,
                    playlist_id=playlist_id,
                    playlist_name=playlist_name,
                    playlist_url=f"https://open.spotify.com/playlist/{playlist_id}",
                    tracks=playlist_tracks,
                )
            except (OSError, sqlite3.Error) as exc:
                print(
                    f"Error: could not import playlist {playlist_id} into history: {exc}",
                    file=sys.stderr,
                )
                return 1
            print(f"Imported {len(playlist_tracks)} tracks from playlist '{playlist_name}'.")

        if args.import_playlist:
            return 0

        rolling: dict | None = None
        if args.update:
            rolling = _resolve_rolling_playlist(spotify, args.update)
            if rolling["exists"]:
                print(
                    f"Found rolling playlist '{rolling['name']}' "
                    f"({len(rolling['tracks'])} tracks)."
                )
            else:
                print(f"No playlist named '{rolling['name']}' found; will create it.")

        try:
            if args.allow_repeats:
                excluded_track_ids: set[str] = set()
                excluded_dedup_keys: set[tuple[str, str]] = set()
            else:
                excluded_track_ids = store.excluded_track_ids()
                excluded_dedup_keys = store.excluded_dedup_keys()
        except (OSError, sqlite3.Error) as exc:
            print(
                f"Error: could not read history database at {config.db_path}: {exc}",
                file=sys.stderr,
            )
            return 1

        if rolling is not None and rolling["exists"]:
            excluded_track_ids |= {track.id for track in rolling["tracks"]}
            excluded_dedup_keys |= {track.dedup_key for track in rolling["tracks"]}

        liked_tracks: list[Track] | None = None
        try:
            liked_tracks = store.get_liked_tracks_cache(
                max_age_seconds=LIKED_SONGS_CACHE_TTL_SECONDS
            )
        except (OSError, sqlite3.Error):
            liked_tracks = None
        if liked_tracks is not None:
            print(f"Using cached Liked Songs ({len(liked_tracks)} songs from the last 2 days).")
        else:
            print("Fetching your Spotify Liked Songs...")
            try:
                liked_tracks = spotify.get_all_liked_tracks()
            except RuntimeError as exc:
                stale: list[Track] | None = None
                try:
                    stale = store.get_liked_tracks_cache(max_age_seconds=float("inf"))
                except (OSError, sqlite3.Error):
                    stale = None
                if stale is None:
                    raise
                print(
                    f"Warning: could not refresh Liked Songs ({exc}); "
                    "using stale cached list.",
                    file=sys.stderr,
                )
                liked_tracks = stale
            else:
                if liked_tracks:
                    try:
                        store.put_liked_tracks_cache(liked_tracks)
                    except (OSError, sqlite3.Error) as exc:
                        print(
                            f"Warning: could not cache Liked Songs: {exc}",
                            file=sys.stderr,
                        )
        if not liked_tracks:
            print("Error: no liked songs found in your Spotify library.", file=sys.stderr)
            return 1
        print(f"Loaded {len(liked_tracks)} liked songs.")

        sample_override: list[Track] | None = None
        artist_sample_override: list[str] | None = None
        refine_enabled = (
            not args.no_refine_sample
            and args.max_liked_in_prompt > 0
            and len(liked_tracks) > args.max_liked_in_prompt
            and bool(args.vibe or args.prefer_genre or args.exclude_genre)
        )
        if refine_enabled:
            refined = _refined_prompt_sample(
                liked_tracks,
                store=store,
                provider=provider,
                api_key=api_key,
                model=model,
                args=args,
            )
            if refined is not None:
                sample_override, artist_sample_override = refined
                print(
                    f"Refined Liked Songs sample: {len(sample_override)} songs and "
                    f"{len(artist_sample_override)} artists selected using "
                    "vibe/genre pre-filter."
                )

        def record_round(event: dict) -> None:
            nonlocal recorder
            if recorder is None:
                return
            try:
                recorder.record_round(event)
            except OSError as exc:
                print(
                    f"Warning: could not write run artifacts in {recorder.run_dir}: {exc}",
                    file=sys.stderr,
                )
                recorder = None

        (
            tracks,
            reasons,
            suggested_name,
            suggested_description,
        ) = generate_unique_tracks(
            liked_tracks,
            _CachedSearcher(spotify, store),
            provider=provider,
            api_key=api_key,
            model=model,
            target_count=args.count,
            max_liked_in_prompt=args.max_liked_in_prompt,
            on_status=print,
            seed=args.seed,
            temperature=args.temperature,
            vibe=args.vibe,
            avoid_artists=args.avoid,
            excluded_track_ids=excluded_track_ids,
            excluded_dedup_keys=excluded_dedup_keys,
            half_life_days=args.half_life_days,
            max_per_artist=args.max_per_artist,
            on_round=record_round if recorder is not None else None,
            new_artist_ratio=args.new_artist_ratio,
            exclude_live=args.exclude_live,
            exclude_explicit=args.no_explicit,
            min_year=args.min_year,
            max_year=args.max_year,
            max_track_minutes=args.max_track_minutes,
            exclude_genres=args.exclude_genre,
            prefer_genres=args.prefer_genre,
            sample_override=sample_override,
            artist_sample_override=artist_sample_override,
            bpm_min=args.bpm_min,
            bpm_max=args.bpm_max,
        )

        if not tracks:
            print("Error: could not find any matching new tracks on Spotify.", file=sys.stderr)
            return 1

        shuffle_rng = random.Random(args.seed) if args.seed is not None else random.Random()
        shuffle_rng.shuffle(tracks)

        def write_metadata(
            playlist=None,
            *,
            planned_playlist_name=None,
            planned_playlist_description=None,
        ) -> bool:
            if recorder is None:
                return True
            try:
                recorder.write_metadata(
                    _run_metadata(
                        args,
                        provider=provider,
                        model=model,
                        liked_count=len(liked_tracks),
                        playlist=playlist,
                        planned_playlist_name=planned_playlist_name,
                        planned_playlist_description=planned_playlist_description,
                    )
                )
            except OSError as exc:
                print(
                    f"Error: could not write run metadata in {recorder.run_dir}: {exc}",
                    file=sys.stderr,
                )
                return False
            return True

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

        if rolling is not None:
            playlist_name = rolling["name"]
        elif args.name:
            playlist_name = args.name
        elif suggested_name:
            playlist_name = f"{suggested_name} ({date.today().isoformat()})"
        else:
            playlist_name = f"Taste Discovery ({date.today().isoformat()})"
        playlist_desc = (
            args.description
            or suggested_description
            or f"Generated from {len(liked_tracks)} liked songs using {provider} ({model})."
        )

        if args.dry_run:
            try:
                store.record_run(
                    provider=provider,
                    model=model,
                    seed=args.seed,
                    temperature=args.temperature,
                    theme=args.vibe,
                    dry_run=True,
                )
            except (OSError, sqlite3.Error) as exc:
                print(
                    f"Error: could not record dry run in history database at "
                    f"{config.db_path}: {exc}",
                    file=sys.stderr,
                )
                return 1
            if rolling is not None:
                mode = "append to existing" if rolling["exists"] else "create new"
                print(f"\nRolling playlist: {playlist_name} ({mode})")
                if not rolling["exists"]:
                    print(f"Playlist description: {playlist_desc}")
            else:
                print(f"\nPlaylist name: {playlist_name}")
                print(f"Playlist description: {playlist_desc}")
            print("Dry run enabled — no playlist was created.")
            if not write_metadata(
                planned_playlist_name=playlist_name,
                planned_playlist_description=playlist_desc,
            ):
                return 1
            if recorder is not None:
                print(f"Artifacts: {recorder.run_dir}")
            return 0

        updating_existing = rolling is not None and rolling["exists"]
        action_verb = "Updated" if updating_existing else "Created"
        action_past = "updated" if updating_existing else "created"
        playlist: Playlist | None = None
        add_error: PlaylistAddError | None = None
        if updating_existing:
            assert rolling is not None
            try:
                spotify.add_tracks_to_playlist(
                    rolling["id"],
                    tracks,
                    playlist_name=rolling["name"],
                    playlist_url=rolling["url"],
                )
                playlist = Playlist(
                    id=rolling["id"],
                    name=rolling["name"],
                    url=rolling["url"],
                    tracks=tuple(tracks),
                )
            except PlaylistAddError as exc:
                add_error = exc
        else:
            try:
                playlist = spotify.build_playlist(
                    name=playlist_name,
                    tracks=tracks,
                    description=playlist_desc,
                    public=args.public,
                )
            except PlaylistAddError as exc:
                add_error = exc

        if add_error is not None:
            partial = Playlist(
                id=add_error.playlist_id,
                name=add_error.playlist_name,
                url=add_error.playlist_url,
                tracks=add_error.added_tracks,
            )
            try:
                store.record_created_run(
                    provider=provider,
                    model=model,
                    seed=args.seed,
                    temperature=args.temperature,
                    theme=args.vibe,
                    playlist_id=partial.id,
                    playlist_name=partial.name,
                    playlist_url=partial.url,
                    tracks=list(partial.tracks),
                )
            except (OSError, sqlite3.Error) as exc:
                print(
                    f"Error: playlist was {action_past} but history was not recorded in "
                    f"{config.db_path}: {exc}",
                    file=sys.stderr,
                )
            print(f"\n{action_verb} playlist: {partial.name}")
            print(f"URL: {partial.url}")
            print(
                f"Error: only {len(partial.tracks)}/{len(tracks)} tracks were added: {add_error}",
                file=sys.stderr,
            )
            write_metadata(
                partial,
                planned_playlist_name=playlist_name,
                planned_playlist_description=playlist_desc,
            )
            if recorder is not None:
                print(f"Artifacts: {recorder.run_dir}")
            return 1

        assert playlist is not None
        try:
            store.record_created_run(
                provider=provider,
                model=model,
                seed=args.seed,
                temperature=args.temperature,
                theme=args.vibe,
                playlist_id=playlist.id,
                playlist_name=playlist.name,
                playlist_url=playlist.url,
                tracks=tracks,
            )
        except (OSError, sqlite3.Error) as exc:
            print(f"\n{action_verb} playlist: {playlist.name}")
            print(f"URL: {playlist.url}")
            print(
                f"Error: playlist was {action_past} but history was not recorded in "
                f"{config.db_path}: {exc}",
                file=sys.stderr,
            )
            return 1
        print(f"\n{action_verb} playlist: {playlist.name}")
        print(f"URL: {playlist.url}")
        if not write_metadata(
            playlist,
            planned_playlist_name=playlist_name,
            planned_playlist_description=playlist_desc,
        ):
            return 1
        if recorder is not None:
            print(f"Artifacts: {recorder.run_dir}")
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
