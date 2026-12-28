# spotify-taste-playlist

Zero-dependency Python CLI app that:

1. Connects to your Spotify account using **OAuth 2.0 PKCE** (no client secret needed).
2. Fetches **all** of your Liked Songs (`GET /v1/me/tracks`).
3. Sends your top artists and a diverse sample of your Liked Songs to **Gemini** or **ChatGPT (OpenAI)** to recommend tracks matching your taste.
4. Resolves each suggestion on Spotify (`GET /v1/search`, respecting the Development Mode `limit <= 10` cap), deduplicates against **every** song in your Liked Songs (by track ID and normalized title/artist, ignoring `(Remastered)`, `(feat. ...)`, etc.), and loops if needed to fill your target count.
5. Creates a new playlist via `POST /v1/me/playlists` and adds the tracks via `POST /v1/playlists/{id}/items`.

Built for **Spotify's 2026 Web API rules** — does not use the deprecated `/recommendations`, `/audio-features`, `/related-artists`, `/artists/{id}/top-tracks`, or `POST /users/{id}/playlists` endpoints.

## Requirements

- Python **3.10+** (no third-party packages required)
- A **Spotify Premium** account (required by Spotify to own a Development Mode app)
- A **Gemini API key** (`GEMINI_API_KEY`) or **OpenAI API key** (`OPENAI_API_KEY`)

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
Fill in `SPOTIFY_CLIENT_ID` and at least one of `GEMINI_API_KEY` or `OPENAI_API_KEY` in `.env`.

Optional overrides:
- `SPOTIFY_REDIRECT_URI` (default: `http://127.0.0.1:8888/callback`)
- `GEMINI_MODEL` (default: `gemini-3.5-flash`)
- `OPENAI_MODEL` (default: `gpt-6.2-sol`)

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

Common flags:
```bash
spotify-taste --count 20 --provider gemini --name "Late Night Finds"
spotify-taste --provider openai --model gpt-6.2-sol --public
spotify-taste --max-liked-in-prompt 300
spotify-taste --no-browser   # print auth URL instead of opening browser
spotify-taste --logout       # remove cached token (~/.config/spotify-taste-playlist/token.json)
```

## Run tests
```bash
python3 -m unittest discover -s tests -v
```
