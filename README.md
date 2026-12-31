# spotify-taste-playlist

Zero-dependency Python CLI that reads your Spotify Liked Songs, asks an LLM for new tracks matching your taste, and creates or appends to a Spotify playlist.

## Requirements

- Python **3.10+** (no third-party packages)
- A **Spotify Premium** account (needed to own a Development Mode Spotify app)
- One API key: **OpenCode** (`OPENCODE_API_KEY`, default provider/model `deepseek-v4.1-flash`), **Gemini** (`GEMINI_API_KEY`), or **OpenAI** (`OPENAI_API_KEY`)

## Setup

1. Create an app at [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard), add the Redirect URI `http://127.0.0.1:8888/callback`, allowlist your Spotify account, and copy the Client ID.
2. Configure the environment:
   ```bash
   cp .env.example .env
   # fill in SPOTIFY_CLIENT_ID and one of OPENCODE_API_KEY / GEMINI_API_KEY / OPENAI_API_KEY
   ```
3. Optionally install the `spotify-taste` command: `pip install -e .`

Provider auto-detection prefers OpenCode, then Gemini, then OpenAI.

Optional env overrides: `SPOTIFY_REDIRECT_URI`, `SPOTIFY_DB_PATH`, `SPOTIFY_ARTIFACTS_DIR`, `OPENCODE_MODEL`, `GEMINI_MODEL`, `OPENAI_MODEL`.

## Usage

```bash
python3 -m spotify_taste.cli --dry-run          # preview name, description, tracks
python3 -m spotify_taste.cli                    # create a playlist
python3 -m spotify_taste.cli --vibe "running"   # steer picks toward a vibe/activity
python3 -m spotify_taste.cli --append-to-playlist "Running Mix" --vibe running   # append to a rolling playlist
```

Offline prompt/LLM testing (no Spotify API calls, uses cached Liked Songs; normal flags work except `--append-to-playlist`, `--logout`, `--refresh-liked-songs`):

```bash
python3 scripts/offline_dry_run.py --vibe "sunday afternoon" --prefer-genre soul --prefer-genre jazz
```

It prints the refined Liked Songs list (when sample refinement runs), a per-round table of every LLM suggestion with its outcome/detail/reason, and the final selected tracks. It still writes dry-run run history and artifacts; Spotify searches are replaced by synthetic tracks and are not saved to the search cache.

Common flags:

- `--vibe TEXT` — activity/mood/setting (e.g. running, chilling, gym workout, dinner, road trip); `--theme` is an alias
- `--count N` — tracks per run (default 20, max 100)
- `--new-artist-ratio 0.5` — share of tracks from artists **not** in your Liked Songs (default 0.5)
- `--exclude-live`, `--min-year`, `--max-year` — track filters
- `--exclude-genre GENRE` — ask the model to avoid a genre/subgenre, e.g. `rap` or `hip-hop` (repeatable; prompt-only)
- `--prefer-genre GENRE` — ask the model to favor a genre/subgenre, e.g. `rock`, `metal`, `soul` (repeatable; prompt-only)
- `--bpm-min` / `--bpm-max` — prompt-guided tempo range (estimated, not a hard filter)
- `--append-to-playlist NAME_OR_URL` — rolling playlist: append new tracks to the existing playlist, or create it with that exact name if missing
- `--avoid ARTIST`, `--seed`, `--provider`, `--model`
- `--refresh-liked-songs` — ignore the 2-day Liked Songs cache and fetch a fresh list from Spotify
- `--no-refine-sample`, `--no-browser`, `--logout`

## CI and AI review

- `tests.yml` runs `ruff` and the `unittest` suite on pushes and pull requests.
- `ai-review.yml` has a caller-side fork guard and then calls the centralized reusable workflow in [`abugnais-org/ai-review-workflow`](https://github.com/abugnais-org/ai-review-workflow) pinned to a commit SHA. It runs on `pull_request_target` from the trusted base workflow, posts an update-in-place PR comment, and fails the required `ai-review / ai-review` check (caller job / reusable job) when DeepSeek requests changes. It uses the organization-level `OPENCODE_API_KEY` secret; fork PRs are rejected by the guard before the reusable workflow is invoked, and Dependabot PRs are skipped with a passing check because GitHub does not expose repository secrets to them.

To reuse this reviewer in another repository, copy the caller workflow example from the [`abugnais-org/ai-review-workflow`](https://github.com/abugnais-org/ai-review-workflow) README, rely on the organization-level `OPENCODE_API_KEY` secret shared with all organization repositories, allow `pull_request_target` for `.github/workflows/ai-review.yml` in its Actions policy (required for public repos), and require the `ai-review / ai-review` status check.

The `OPENCODE_API_KEY` is stored as an organization-level Actions secret in `abugnais-org`, so all repositories in the org can use the reviewer without duplicating the key.

## How it works

- Spotify OAuth uses PKCE; the token is cached at `~/.config/spotify-taste-playlist/token.json`.
- One LLM request returns recommendations plus a playlist name and one-sentence description. Known-artist and new-artist picks are requested in separate arrays, with at most one song per primary artist. The date is appended to the playlist name.
- Final selected tracks are shuffled before printing/creating/appending to the playlist (`--seed` makes the order reproducible).
- Suggestions are resolved on Spotify, preferring album versions over live recordings, and deduplicated against Liked Songs and previously generated playlists (remaster/edition suffixes ignored).
- Song sampling is recency-weighted; the prompt shows 25 liked artists with song counts, and the sampled Liked Songs grouped by artist.
- When `--vibe` or genre flags are set, a pre-filter LLM call over the full Liked Songs and Liked Artists lists selects vibe/genre-relevant tracks (up to 60% of the prompt sample) and up to 25 liked artists for the `LIKED ARTISTS SAMPLE`; the remaining tracks are filled with the normal sampler. `--no-refine-sample` disables this.
- Your Liked Songs, run history, and search cache live in SQLite at `~/.config/spotify-taste-playlist/app.db`. Dry runs never exclude tracks.
- Liked Songs are cached for 2 days to avoid refetching them from Spotify on every run; if refreshing fails (e.g. rate limit), the CLI warns and falls back to the stale cached list.
- Run artifacts (exact prompts, suggestions, metadata) are saved privately under `~/.config/spotify-taste-playlist/runs/` (dirs `0700`, files `0600`).
- `--append-to-playlist` requires the `playlist-read-private` scope; if your cached token predates it, run `--logout` once to re-authorize.
- Built for Spotify's 2026 Web API rules (no deprecated `/recommendations`, `/audio-features`, `/related-artists`, or `/artists/{id}/top-tracks` endpoints).

To schedule weekly runs, point launchd/cron at `python3 -m spotify_taste.cli --append-to-playlist "Running Mix" --vibe running`.

## Run tests

```bash
python3 -m unittest discover -s tests -v
ruff check .   # lint (pip install ruff)
```

Both run on GitHub Actions on pushes/PRs to `main` (tests on Python 3.15, plus ruff lint).

This line exists only to exercise the AI review workflow on a dummy pull request.
