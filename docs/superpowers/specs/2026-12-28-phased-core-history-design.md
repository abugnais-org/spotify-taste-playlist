# Phased evolution — Phase 1: SQLite history/cache, LLM retry, seed & steering

## Intent

Make repeated runs better instead of stateless: don't recommend tracks already
put in previously generated playlists, survive transient Gemini 503s without a
manual rerun, and make a run's sampling/steering reproducible and steerable.

## Approaches considered

- **Phased (chosen):** Phase 1 = this doc. Phase 2 = smarter sampling
  (recency/stratification). Phase 3 = run artifacts + CI/scheduling notes.
  Smaller reviewable steps; each phase gets its own design/plan.
- All at once: one large change covering Phases 1–3. Rejected: harder to
  review/test, mixes storage changes with sampling changes.
- Core only, defer 5–6 indefinitely: rejected by the user ("5 and 6 are also
  good"), but they remain later phases, not Phase 1 scope.

## Constraints

- Keep zero third-party dependencies: Python stdlib `sqlite3` only.
- Python 3.10+; keep respecting Spotify 2026 rules in the README (no
  deprecated endpoints).
- Default behaviour with no new flags stays the same, except LLM 429/503
  retries and history exclusion.

## Phase 1 design

### SQLite store (`spotify_taste/store.py`, new)

- DB path: `~/.config/spotify-taste-playlist/app.db` (beside the token file),
  overridable via `SPOTIFY_DB_PATH`. Added to `AppConfig` as
  `db_path` with that default.
- Tables (created `IF NOT EXISTS`; `PRAGMA user_version` for future migrations):
  - `runs`: id, created_at (UTC ISO), provider, model, seed (nullable),
    temperature, theme (nullable), playlist_id/name/url (nullable), dry_run.
  - `generated_tracks`: run_id, track_id, uri, title, primary_artist,
    normalized title/artist dedup key, created_at.
  - `search_cache`: normalized title + artist (unique), track_id, uri, name,
    artists (JSON), album, url, cached_at. Positive Spotify search hits only.
- A small `TasteStore` wraps connections/commits; parent dir is created.

### History flow (CLI)

- On each run, load excluded track IDs/dedup keys from `generated_tracks`
  belonging to runs that actually created a playlist (`dry_run = 0`). Pass
  them into `generate_unique_tracks(...)` as a new exclusion set, applied the
  same way Liked Songs already are (suggestion and resolved-track checks).
- `--allow-repeats` skips loading exclusions.
- After a playlist is created, record the run + its tracks. Dry runs record a
  `dry_run` run row only, so previews never poison future exclusion.
- Search caching: CLI wraps `SpotifyClient` search in a caching searcher —
  DB hit first, otherwise Spotify search, then store positive hits.

### LLM retry (recommender `_post_json`)

- Retry HTTP 429 and 503 up to 3 times with 1s/2s/4s backoff, via an
  injectable `sleep_fn` (mirrors `SpotifyClient`'s pattern, testable).
  Other errors keep today's immediate `RuntimeError` behaviour/message.

### Seed & steering flags (CLI → recommender)

- `--seed N`: one `random.Random(seed)` created per generation and threaded
  through `build_prompt` → `sample_tracks(rng=...)`, so the whole run's
  sampling sequence is reproducible (Gemini's own output still isn't).
- `--temperature F` (default 0.9, validated 0–2): threaded through
  `generate_unique_tracks` → `request_suggestions` → `call_gemini`/`call_openai`.
- `--theme TEXT`: optional prompt section in `build_prompt`.
- `--avoid ARTIST` (repeatable): prompt section **and** a hard post-filter on
  suggestion artist, so avoidance doesn't rely on the LLM obeying.
- `sample_tracks`/`build_prompt`/`generate_unique_tracks` gain optional
  keyword parameters with defaults preserving today's behaviour.

### Tests

- Store tests against a temp DB: record/exclude round-trip, dry-run runs do
  not exclude, search-cache hit/miss.
- Retry test: fake opener returns 503 twice then succeeds; assert attempts
  and injected sleeps.
- Seed test: two `sample_tracks` calls with `random.Random(42)` agree; CLI
  flag parsing for `--temperature` range error.
- Update CLI tests to point `db_path` at a temp file.

## Non-goals / later phases

- Phase 2: `added_at`-based recency weighting and artist-stratified sampling
  (needs `_parse_track` to keep `added_at`; deliberately not now).
- Phase 3: per-run artifacts (full prompts/rejected suggestions), GitHub
  Actions CI, scheduling documentation.
- Importing the pre-existing "Taste Discovery (2026-12-28)" playlist into
  history, and reusing/appending to an existing playlist (possible Phase 4).
- No LLM response caching (would defeat discovery); cache is search
  resolution only.

## Calls made by the builder (correct me if any are wrong)

- Exclusion is by dedup key + track ID, like Liked Songs filtering today.
- `--avoid` is enforced in code, not just requested in the prompt.
- Retry covers 429/503 only; URLError/network behaviour unchanged.
