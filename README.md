# spotify-taste-playlist

Zero-dependency Python CLI app that:

1. Connects to your Spotify account using **OAuth 2.0 PKCE** (no client secret needed).
2. Fetches **all** of your Liked Songs (`GET /v1/me/tracks`).
3. Sends your top artists and a diverse sample of your Liked Songs to **Gemini**, **ChatGPT (OpenAI)**, or **OpenCode Models** to recommend new tracks matching your taste (artists you already like are not excluded — only songs already in your Liked Songs are).
4. Resolves each suggestion on Spotify (`GET /v1/search`, respecting the Development Mode `limit <= 10` cap), preferring the album version when several editions match (live recordings rank below studio versions), deduplicates against **every** song in your Liked Songs and tracks from earlier generated playlists (by track ID and normalized title/artist, ignoring `(Remastered)`, `(feat. ...)`, etc.), and loops if needed to fill your target count.
5. Creates a new playlist via `POST /v1/me/playlists` and adds the tracks via `POST /v1/playlists/{id}/items`.

Built for **Spotify's 2026 Web API rules** — does not use the deprecated `/recommendations`, `/audio-features`, `/related-artists`, `/artists/{id}/top-tracks`, or `POST /users/{id}/playlists` endpoints.

## Requirements

- Python **3.10+** (no third-party packages required)
- A **Spotify Premium** account (required by Spotify to own a Development Mode app)
- A **Gemini API key** (`GEMINI_API_KEY`), **OpenAI API key** (`OPENAI_API_KEY`), or **OpenCode API key** (`OPENCODE_API_KEY`, with an OpenCode Go subscription for the default `deepseek-v4.1-flash`)

## Setup

### 1. Create a Spotify app
1. Go to the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and click **Create app**.
2. Add this exact **Redirect URI** (Spotify blocks `localhost` — you must use `127.0.0.1`):
   ```
   http://127.0.0.1:8888/callback
   ```
3. Under **User Management**, make sure your Spotify account email is allowlisted.
4. Copy the **Client ID**.

### 2. Configure environment variables
```bash
cp .env.example .env
```
Fill in `SPOTIFY_CLIENT_ID` and at least one of `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `OPENCODE_API_KEY` in `.env`.

Optional overrides:
- `SPOTIFY_REDIRECT_URI` (default: `http://127.0.0.1:8888/callback`)
- `SPOTIFY_DB_PATH` (default: `~/.config/spotify-taste-playlist/app.db`)
- `GEMINI_MODEL` (default: `gemini-3.5-flash`)
- `OPENAI_MODEL` (default: `gpt-6.2-sol`)
- `OPENCODE_MODEL` (default: `deepseek-v4.1-flash`)

The OpenCode provider calls OpenCode's Go inference endpoint (`https://opencode.ai/inference/go/openai/v1/chat/completions`) with an API key from [opencode.ai/console](https://opencode.ai/console). It is the default provider: auto-detection prefers OpenCode, then Gemini, then OpenAI. Use `--provider` to choose another explicitly.

### 3. Install (optional)
You can run directly as a module or install the `spotify-taste` command:
```bash
pip install -e .
```

## Usage

Preview 20 recommended tracks without creating a playlist:
```bash
spotify-taste --dry-run
# or without installing:
python3 -m spotify_taste.cli --dry-run
```

Create a private playlist of 20 new songs matching your taste:
```bash
spotify-taste
```

By default the same LLM response that returns the recommendations also includes a suggested playlist name, and today's date is appended (e.g. `Late Night Soul (2026-12-28)`). Pass `--name "My Name"` to use an exact name without a date instead. Dry runs also print the proposed name (as `Playlist name: ...`) without creating a playlist.

Common flags:
```bash
spotify-taste --count 20 --provider gemini --name "Late Night Finds"
spotify-taste --provider openai --model gpt-6.2-sol --public
spotify-taste --provider opencode --model deepseek-v4.1-flash
spotify-taste --max-liked-in-prompt 300
spotify-taste --seed 42 --vibe "road trip" --avoid "Bad Artist" --temperature 0.7
spotify-taste --vibe "gym workout"   # also: running, chilling, etc.
spotify-taste --half-life-days 180 --max-per-artist 3   # stronger recency bias, tighter artist cap
spotify-taste --allow-repeats   # include tracks from earlier generated playlists
spotify-taste --no-browser   # print auth URL instead of opening browser
spotify-taste --logout       # remove cached token (~/.config/spotify-taste-playlist/token.json)
```

## History, cache, and reproducibility

- Runs are recorded in a local SQLite database (`SPOTIFY_DB_PATH`, default above). Tracks from playlists that were actually created are excluded from future runs; use `--allow-repeats` to include them again. Dry runs are recorded but never exclude tracks.
- Positive Spotify search resolutions are cached in the same database, so repeated suggestions don't re-hit `GET /v1/search`.
- LLM calls retry HTTP 429/503 responses with 1s/2s/4s backoff. Each round asks for the missing tracks plus an overfetch buffer of 30 (capped at 50 per round), so filtering duplicates rarely leaves the list short.
- `--seed` makes the liked-song sampling reproducible (the LLM's own output still varies), `--temperature` (0–2, default 0.9) controls randomness, `--vibe TEXT` (e.g. running, chilling, gym workout, road trip) tells the model to adapt recommendations to that activity/mood/setting (`--theme` is accepted as an alias), and repeatable `--avoid ARTIST` both steers the prompt and hard-filters that artist.
- Recommendations are balanced 50/50 between artists already in your Liked Songs and artists not in your Liked Songs; selection caps known-artist tracks at half the playlist so a 20-song run includes at least 10 tracks from new artists when available.
- The prompt sample is recency-weighted by when each song was liked (default 365-day half-life; `--half-life-days 0` disables recency weighting) and softly capped per primary artist (`--max-per-artist`, default `0` = auto: at least 3, otherwise 2% of the sample). A fill pass guarantees the sample still reaches `--max-liked-in-prompt`.

## Run artifacts

Every run saves its exact inputs and outcomes under `~/.config/spotify-taste-playlist/runs/<timestamp>-<pid>/` (override with `--artifacts-dir PATH` or `SPOTIFY_ARTIFACTS_DIR`, disable with `--no-artifacts`):

- `prompts/round-N.txt` — the exact prompt sent to the LLM for each round.
- `suggestions.json` — every suggestion per round with its outcome (`selected`, `liked`, `history`, `already_tried`, `avoided`, `not_on_spotify`, `excluded_after_resolution`, `known_artist_quota`, `over_target`).
- `metadata.json` — flags, provider/model, liked count, `planned_playlist_name`, and created playlist id/name/url (or `dry_run`).

Artifacts contain your Liked Songs titles/artists but never API keys or tokens.

## Run tests
```bash
python3 -m unittest discover -s tests -v
```
The same command runs on GitHub Actions (`.github/workflows/tests.yml`) for Python 3.10 and 3.13 on every push/PR to `main`.

## Scheduling (macOS launchd)

Run one successful manual run first (cached Spotify token + `.env` are required). Then create `~/Library/LaunchAgents/com.example.spotify-taste.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.spotify-taste</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>python3</string>
    <string>-m</string>
    <string>spotify_taste.cli</string>
    <string>--count</string><string>20</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/spotify-taste-playlist</string>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>/tmp/spotify-taste.out.log</string>
  <key>StandardErrorPath</key><string>/tmp/spotify-taste.err.log</string>
</dict>
</plist>
```

This runs every Monday at 09:00 local time. Load and inspect it:

```bash
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.spotify-taste.plist
launchctl print gui/$UID/com.example.spotify-taste   # check last exit status/logs
```

Use your actual `python3` path (`which python3`) and repo path. Spotify's Development Mode API limits apply; check the err log if scheduled runs stop producing playlists.
