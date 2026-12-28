# Phase 1 History, Retry & Steering Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add SQLite generation history/search cache, LLM 429/503 retry, and `--seed/--temperature/--theme/--avoid` steering to the CLI.

**Architecture:** A stdlib-`sqlite3` store (`store.py`) owns persistence; `recommender.py` gains retry + seeded sampling/steering parameters; `cli.py` wires store, exclusions, and search caching together. Defaults preserve current behaviour except retry and exclusion of previously created-playlist tracks.

**Tech Stack:** Python 3.10+ stdlib only (`sqlite3`, `random`, `argparse`, `unittest`).

**Spec:** `docs/superpowers/specs/2026-12-28-phased-core-history-design.md`

## Global Constraints

- Zero third-party dependencies; stdlib `sqlite3` only.
- DB path `~/.config/spotify-taste-playlist/app.db`, override env `SPOTIFY_DB_PATH` (expanduser).
- Retry HTTP 429/503 only, 3 retries, delays 1s/2s/4s; other errors unchanged.
- Temperature default `0.9`, valid range 0–2 inclusive.
- Only runs that created a playlist (`dry_run = 0`) exclude future tracks; `--allow-repeats` disables exclusion.
- No Phase 2 sampling changes (`added_at` untouched) and no Phase 3 artifacts/CI in this plan.

## Review Focus

- Same-day rerun after a created playlist: previously generated tracks excluded, including remaster/live variants via dedup key — Task 5 tests.
- Dry-run followed by a real run: dry-run tracks are **not** excluded — Task 5 tests.
- Gemini 503 twice then success: one run succeeds without manual retry; persistent 503 errors after 3 retries and records no history — Task 2 tests.
- `--avoid` artist returned by the LLM despite the prompt: hard-filtered in code — Task 3 tests.
- Unwritable `SPOTIFY_DB_PATH`: CLI surfaces a clear `RuntimeError`, not a traceback — Task 5 implementation + test.

## File Structure

- Create `spotify_taste/store.py` — `TasteStore`: schema, run/track recording, exclusion queries, search cache.
- Create `tests/test_store.py` — store tests against temp DBs.
- Modify `spotify_taste/config.py` — `DEFAULT_DB_PATH`, `AppConfig.db_path`, `SPOTIFY_DB_PATH` in `from_env`.
- Modify `spotify_taste/recommender.py` — retry in `_post_json`; `rng`/`theme`/`avoid_artists` in sampling/prompt/generation; `temperature` through LLM calls; exclusion sets in generation.
- Modify `spotify_taste/cli.py` — `--seed/--temperature/--theme/--avoid/--allow-repeats`, store wiring, `_CachedSearcher`, run recording.
- Modify `tests/test_recommender.py`, `tests/test_cli.py` — new/updated tests.
- Modify `README.md`, `.env.example` — document flags, DB path/env, history behaviour.

---

### Task 1: SQLite store + config

**Files:**
- Create: `spotify_taste/store.py`, `tests/test_store.py`
- Modify: `spotify_taste/config.py`

**Interfaces:**
- Produces: `TasteStore(path: Path)`; `record_run(*, provider: str, model: str, seed: int | None, temperature: float, theme: str | None, dry_run: bool, playlist_id: str | None = None, playlist_name: str | None = None, playlist_url: str | None = None) -> int`; `record_generated_tracks(run_id: int, tracks: Sequence[Track]) -> None`; `excluded_track_ids() -> set[str]`; `excluded_dedup_keys() -> set[tuple[str, str]]`; `get_search_cache(title: str, artist: str) -> Track | None`; `put_search_cache(title: str, artist: str, track: Track) -> None`.
- Produces: `AppConfig.db_path: Path`; `DEFAULT_DB_PATH`.
- Schema: `runs(id INTEGER PRIMARY KEY, created_at TEXT, provider TEXT, model TEXT, seed INTEGER, temperature REAL, theme TEXT, dry_run INTEGER, playlist_id TEXT, playlist_name TEXT, playlist_url TEXT)`; `generated_tracks(id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), track_id TEXT, uri TEXT, title TEXT, primary_artist TEXT, norm_title TEXT, norm_artist TEXT, created_at TEXT)`; `search_cache(norm_title TEXT, norm_artist TEXT, track_id TEXT, uri TEXT, name TEXT, artists_json TEXT, album TEXT, url TEXT, cached_at TEXT, PRIMARY KEY(norm_title, norm_artist))`; `PRAGMA user_version = 1`.

- [ ] **Step 1: Write failing tests** — `test_recorded_created_run_excludes_tracks` (record created run + track, assert ID and `(normalize_title(name), normalize_text(primary))` in exclusion sets); `test_dry_run_does_not_exclude`; `test_search_cache_round_trip_and_miss` (`None` before put, equal `Track` after, keyed by normalized title/artist); temp DB via `tempfile.TemporaryDirectory`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_store -v` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `store.py` per schema above (parent `mkdir(parents=True, exist_ok=True)`, commit per write) and config changes (`SPOTIFY_DB_PATH` with `expanduser()`; `db_path` field default `DEFAULT_DB_PATH` so existing `AppConfig(...)` constructions keep working).
- [ ] **Step 4: Run** `python3 -m unittest tests.test_store -v` — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/store.py spotify_taste/config.py tests/test_store.py && git commit -m "feat: add SQLite store for history and search cache"`.

### Task 2: LLM 429/503 retry

**Files:**
- Modify: `spotify_taste/recommender.py` (`_post_json`), `tests/test_recommender.py`

**Interfaces:**
- Produces: `_post_json(..., sleep_fn: Callable[[float], None] = time.sleep)`; constants `LLM_RETRY_STATUSES = (429, 503)`, `LLM_RETRY_DELAYS = (1.0, 2.0, 4.0)` (3 retries after the first attempt).

- [ ] **Step 1: Write failing tests** — fake opener raising `HTTPError(503)` twice then returning a valid response: assert result parsed, 3 opener calls, sleeps `[1.0, 2.0]`; fake opener raising 400: assert immediate `RuntimeError`, 1 call, no sleeps.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_recommender -v` — Expected: FAIL (no retry / unexpected `sleep_fn`).
- [ ] **Step 3: Implement** loop in `_post_json`: on `HTTPError` with code in `LLM_RETRY_STATUSES` and attempts remaining, `sleep_fn(LLM_RETRY_DELAYS[attempt])` and retry; otherwise raise the existing `RuntimeError(f"{provider_label} API error ({exc.code}): {body}")`. `URLError` unchanged.
- [ ] **Step 4: Run** recommender tests — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py tests/test_recommender.py && git commit -m "feat: retry LLM 429/503 responses with backoff"`.

### Task 3: Seeded sampling + theme/avoid/temperature in recommender

**Files:**
- Modify: `spotify_taste/recommender.py`, `tests/test_recommender.py`

**Interfaces:**
- Produces: `sample_tracks(tracks, max_items, rng: random.Random | None = None)`; `build_prompt(..., rng=None, theme: str | None = None, avoid_artists: Sequence[str] | None = None)`; `call_gemini(..., temperature: float = 0.9)`, `call_openai(..., temperature: float = 0.9)`, `request_suggestions(..., temperature: float = 0.9)`; `generate_unique_tracks(..., seed: int | None = None, temperature: float = 0.9, theme: str | None = None, avoid_artists: Sequence[str] | None = None)`.

- [ ] **Step 1: Write failing tests** — same-seed reproducibility: `sample_tracks(tracks, 5, rng=random.Random(42))` twice gives identical ID lists; `build_prompt` with theme/avoid contains exact lines `Theme for this run: <theme>. Prefer songs fitting this theme.` and `Avoid these artists - do NOT recommend songs by them: <joined>`, and omits both by default; generation test where fake suggest returns an avoided artist first — assert it is skipped; `call_gemini` test asserting request JSON `generationConfig.temperature == 0.5` when passed `0.5`.
- [ ] **Step 2: Run** recommender tests — Expected: FAIL (unexpected kwargs).
- [ ] **Step 3: Implement** — `rng or random` sampling (`rng.sample` when `rng` given); prompt sections inserted after `Rules:` block, before Top artists; in `generate_unique_tracks` create `rng = random.Random(seed) if seed is not None else None` once and pass it to every round's `build_prompt`; avoid set = `{normalize_text(a) for a in avoid_artists or ()}`, skip suggestions whose `normalize_text(suggestion.artist)` is in it (do not add to `tried_suggestions`); thread `temperature` into both provider payloads.
- [ ] **Step 4: Run** recommender tests — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py tests/test_recommender.py && git commit -m "feat: add seeded sampling and theme/avoid/temperature steering"`.

### Task 4: CLI steering flags

**Files:**
- Modify: `spotify_taste/cli.py`, `tests/test_cli.py`, `.env.example` (commented `SPOTIFY_DB_PATH`)

**Interfaces:**
- Consumes: Task 3 `generate_unique_tracks(..., seed, temperature, theme, avoid_artists)`.
- Produces: flags `--seed` (int, default `None`), `--temperature` (float, default `0.9`), `--theme` (str, default `None`), `--avoid` (`action="append"`, default `None`).

- [ ] **Step 1: Write failing tests** — `test_temperature_out_of_range_returns_error`: `cli.main(["--temperature", "3"])` returns 1 and stderr mentions `--temperature`; update dry-run/created tests' `fake_cfg` to include `db_path` in a temp dir (Task 5 wiring lands next task; for now asserting existing output unchanged is enough — if construction breaks, add the field with the default path).
- [ ] **Step 2: Run** CLI tests — Expected: FAIL (no such flags / range check).
- [ ] **Step 3: Implement** — argparse flags above; after the `--count` check, `if not 0 <= args.temperature <= 2: print("Error: --temperature must be between 0 and 2.", file=sys.stderr); return 1`; pass `seed=args.seed, temperature=args.temperature, theme=args.theme, avoid_artists=args.avoid` into `generate_unique_tracks`.
- [ ] **Step 4: Run** CLI tests — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/cli.py tests/test_cli.py .env.example && git commit -m "feat: add --seed/--temperature/--theme/--avoid CLI flags"`.

### Task 5: SQLite history + search cache in CLI

**Files:**
- Modify: `spotify_taste/recommender.py` (`generate_unique_tracks` exclusion params), `spotify_taste/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 1 `TasteStore`; Task 3 generation signature.
- Produces: `generate_unique_tracks(..., excluded_track_ids: set[str] | None = None, excluded_dedup_keys: set[tuple[str, str]] | None = None)`; CLI flag `--allow-repeats`; class `_CachedSearcher(searcher, store)` with `search_track(title, artist, limit=5) -> Track | None`.

- [ ] **Step 1: Write failing tests** — (a) exclusion: seed temp store with a created run containing track R, run CLI created-flow with mocked client/generation capturing kwargs, assert `excluded_track_ids == {"r1"}`; repeat with `--allow-repeats`, assert empty/`None`; (b) dry-run: after a dry-run CLI run, a second run's exclusions are still empty; (c) `_CachedSearcher`: fake searcher counted — first call delegates+stores, second identical call returns cache without delegating; (d) generation-level: suggestion matching an excluded remaster variant is skipped; (e) unwritable DB path (parent is a file) → `cli.main` returns 1 with `Error:` on stderr, no traceback.
- [ ] **Step 2: Run** CLI + recommender tests — Expected: FAIL.
- [ ] **Step 3: Implement** — exclusion filtering in the suggestion/resolved-track checks (same style as liked filtering); in `main`: build store (wrap `TasteStore(config.db_path)` init in `try/except (OSError, sqlite3.Error)` → print `Error: ...`, return 1), load exclusions unless `--allow-repeats`, wrap `spotify` searcher in `_CachedSearcher` for `generate_unique_tracks`; record a dry-run run row only (no generated tracks) before returning 0; record created run (playlist id/name/url) + tracks only after `build_playlist` succeeds.
- [ ] **Step 4: Run** full suite `python3 -m unittest discover -s tests -v` — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py spotify_taste/cli.py tests/test_cli.py && git commit -m "feat: record generation history in SQLite and cache searches"`.

### Task 6: Docs + final verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Document** — new flags (`--seed/--temperature/--theme/--avoid/--allow-repeats`), DB location/env override, history exclusion + dry-run rule, 429/503 retry; note Phases 2–3 as future work.
- [ ] **Step 2: Verify** — `python3 -m unittest discover -s tests -v` PASS; `git grep -n "<client-id suffix from .env>"` or equivalent secret scan over tracked files shows no secrets; `python3 -m spotify_taste.cli --help` lists new flags.
- [ ] **Step 3: Commit** — `git add README.md docs/superpowers/specs/2026-12-28-phased-core-history-design.md docs/superpowers/plans/2026-12-28-phase1-history-retry-steering.md && git commit -m "docs: document Phase 1 history, retry and steering"`.
