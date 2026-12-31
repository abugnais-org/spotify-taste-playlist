# AGENTS.md

Guidance for coding agents working on `spotify-taste-playlist`.

## Project overview

Zero-dependency Python CLI (stdlib only) that reads Spotify Liked Songs, asks an LLM
for recommendations matching the user's taste/vibe, resolves them on Spotify, and
creates or appends to a playlist.

Source layout:

- `spotify_taste/cli.py` — CLI flags, pipeline orchestration, artifacts, history.
- `spotify_taste/recommender.py` — prompts, LLM providers, parsing, refinement,
  artist quotas/caps, filters, track selection/shuffling inputs.
- `spotify_taste/spotify.py` — Spotify Web API client (liked songs, search,
  playlists, retries).
- `spotify_taste/auth.py` — PKCE OAuth, token refresh/storage, localhost callback.
- `spotify_taste/store.py` — SQLite caches and run history (schema version 7).
- `spotify_taste/config.py` — `.env` loading, env config, provider resolution.
- `spotify_taste/artifacts.py` — private per-run prompt/suggestion/metadata files.
- `spotify_taste/models.py` — `Track`, `Suggestion`, `Playlist`, text normalization.
- `scripts/offline_dry_run.py` — full pipeline debug run without any Spotify calls.
- `tests/` — `unittest` suite; CI runs only Python 3.15.

## Setup

Requirements: Python 3.10+ (CI/dev uses 3.15), zero runtime dependencies. Ruff is
used for lint (`ruff==0.17.8` in CI).

1. Create a Spotify app at <https://developer.spotify.com/dashboard>.
   - Add redirect URI `http://127.0.0.1:8888/callback` (`localhost` is rejected by
     Spotify and by this app).
   - App owner needs Spotify Premium; allowlist your account if in Development Mode.
2. Copy `.env.example` to `.env` and fill in:
   - `SPOTIFY_CLIENT_ID`
   - at least one of `OPENCODE_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`
   - Auto provider order is OpenCode → Gemini → OpenAI.
3. Never print, commit, or paste `.env` or the cached token contents.
4. Optional editable install: `pip install -e .` (provides `spotify-taste`).

Relevant env overrides: `SPOTIFY_REDIRECT_URI`, `SPOTIFY_TOKEN_PATH`,
`SPOTIFY_DB_PATH`, `SPOTIFY_ARTIFACTS_DIR`, `OPENCODE_MODEL`, `GEMINI_MODEL`,
`OPENAI_MODEL`.

## Running

```bash
python3 -m spotify_taste.cli --dry-run
python3 -m spotify_taste.cli
python3 -m spotify_taste.cli --vibe "dinner party" --exclude-genre rap --prefer-genre soul
python3 -m spotify_taste.cli --count 60
python3 -m spotify_taste.cli --append-to-playlist "Running Mix" --vibe running
```

Current common flags: `--count`, `--provider`, `--model`, `--append-to-playlist`,
`--dry-run`, `--seed`, `--vibe`/`--theme`, `--avoid`, `--new-artist-ratio`,
`--exclude-live`, `--min-year`, `--max-year`, `--exclude-genre`, `--prefer-genre`,
`--bpm-min`, `--bpm-max`, `--no-refine-sample`, `--no-browser`,
`--refresh-liked-songs`, `--logout`.

Do not reintroduce removed flags without an explicit request: `--update` (renamed
`--append-to-playlist`), `--name`, `--description`, `--artifacts-dir`,
`--no-artifacts`, `--public`, `--temperature`, `--clean`/`--no-explicit`,
`--max-track-minutes`, `--max-liked-in-prompt`, `--half-life-days`,
`--max-per-artist`, `--allow-repeats`, `--import-playlist`.

## CI and branch protection

- `.github/workflows/tests.yml` runs lint + unit tests; `.github/workflows/ai-review.yml`
  has a caller-side fork guard, then calls the reusable `abugnais-org/ai-review-workflow`
  workflow pinned by SHA on `pull_request_target` for same-repo PRs against `main`
  (no PR code executed), using the organization-level `OPENCODE_API_KEY` secret.
- The required status check context is `ai-review / ai-review` (caller job /
  reusable job); fork PRs fail the guard before the reusable workflow runs.
- Reviewer script and tests live in `abugnais-org/ai-review-workflow`; pin both
  `uses` and `reviewer_ref` to the same reviewed commit SHA when bumping it.
- `main` is protected: changes must go through a PR, the required `ai-review / ai-review`
  status check must pass, direct pushes/force pushes/deletions are blocked, and
  only the repository owner (`abugnais`) can merge.

## Offline debugging (no Spotify API calls)

Use the offline script when testing prompts, LLM behavior, refinement, quotas,
filters, or multi-round selection without touching Spotify:

```bash
python3 scripts/offline_dry_run.py --vibe "sunday afternoon" --prefer-genre soul --prefer-genre jazz
python3 scripts/offline_dry_run.py --count 60
```

- Reuses the normal CLI pipeline and always runs as a dry-run.
- Loads Liked Songs from the SQLite cache (ignores TTL; errors if cache is empty).
- Patches out OAuth/token refresh; Spotify searches return synthetic
  `offline-<hash>` tracks and are **not** written to the real `search_cache`.
- Rejects `--append-to-playlist`, `--logout`, and `--refresh-liked-songs`; other
  normal flags pass through.
- Prints the refined Liked Songs and artists lists, a table of every round's LLM
  suggestions with outcomes/details/reasons, and the final selected tracks.
- Still writes normal dry-run artifacts and history to the configured DB/runs dir.

Offline limitations: all synthetic tracks resolve successfully, have no release
year/live metadata, and contain no real Spotify IDs/URIs, so year/live filters and
real search resolution behavior are not exercised faithfully.

## State and artifact locations

Defaults (all overrideable via env):

- SQLite DB: `~/.config/spotify-taste-playlist/app.db` (`SPOTIFY_DB_PATH`)
  - `runs` / `generated_tracks`: dry-run history and created-playlist history used
    to exclude previously created tracks (history exclusion is always on).
  - `search_cache`: Spotify search resolutions, keyed by normalized title/artist.
  - `liked_tracks_cache`: ordered Liked Songs snapshot, TTL 2 days; stale list is
    used as a fallback if Spotify refresh fails (e.g. rate limit).
- Track cache/token: `~/.config/spotify-taste-playlist/token.json`
  (`SPOTIFY_TOKEN_PATH`); OAuth token file is private (`0600`).
- Run artifacts: `~/.config/spotify-taste-playlist/runs/<UTC timestamp>-<pid>[-N]/`
  (`SPOTIFY_ARTIFACTS_DIR`). Artifacts are always enabled; directories `0700`,
  files `0600`.
  - `prompts/round-1.txt`, `round-2.txt`, ... — exact prompt sent each round.
  - `suggestions.json` — list of rounds with each LLM suggestion, `outcome`,
    `detail`, and `reason`.
  - `metadata.json` — provider/model, flags, liked count, planned playlist
    name/description, playlist details for created runs.

Important debugging notes:

- The final selected tracks are shuffled before being printed and before creating/
  appending to the playlist. That shuffled playlist order is **not** persisted in
  `suggestions.json`; artifacts keep the pre-shuffle selection order (known array
  then new array). Use `--seed` for reproducible sampling/shuffle.
- `suggestions.json` outcomes include `selected`, `liked`, `history`, `avoided`,
  `over_target`, `artist_cap`, `known_artist_quota`, `new_artist_quota`,
  `not_on_spotify`, `excluded_after_resolution`, `filtered`, `already_tried`.
- Spotify 429 responses with `Retry-After > 60s` fail fast with a clear error
  instead of sleeping; short rate limits still retry.

## Behavior invariants

- Zero third-party runtime dependencies; use `urllib`, `sqlite3`, `json`, `unittest`.
- Genre handling is prompt-only; do not add code-level genre classification.
- Main LLM prompt requires JSON with separate
  `known_artist_recommendations` and `new_artist_recommendations` arrays, max 1
  song per primary artist, exact estimated artist mix, and playlist name/description.
- Refinement: when a vibe or genre flag is set and Liked Songs > 250, one pre-filter
  LLM call selects up to 150 tracks and up to 25 artists from the full Liked Songs/
  Artists lists (`keep_ids`, `keep_artists`). The remaining prompt sample is filled
  with normal sampling. `--no-refine-sample` disables it.
- Selection enforces both known and new artist quotas (half-up split) and artist
  cap of 1 per primary artist; `--new-artist-ratio` is validated in `[0, 1]`, and
  `--count` is limited to 1–100.
- Fixes like test coverage, cache migrations, and provider parity should preserve
  stdlib-only runtime and existing cache compatibility.

## Tests and lint

```bash
python3 -m unittest discover -s tests -v
ruff check .   # e.g. /path/to/ruff-venv/bin/ruff if not on PATH
```

- Tests must not make real Spotify/LLM network calls; existing tests inject fake
  openers/searchers and temp dirs. Use `SPOTIFY_ARTIFACTS_DIR` / temp DBs in tests.
- CI runs on Python 3.15 and `ruff check .` (config in `pyproject.toml`:
  `E4,E7,E9,F,I,UP,B`, target py310).
- When fixing a bug, add a regression test and run the full suite plus ruff.
