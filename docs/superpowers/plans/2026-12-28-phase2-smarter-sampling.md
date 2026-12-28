# Phase 2 Smarter Sampling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Liked Songs prompt sample recency-weighted and artist-stratified while keeping its size fixed and seeded runs reproducible.

**Architecture:** `Track.added_at` is populated from `/me/tracks`; `sample_tracks` switches from uniform `random.sample` to Efraimidis–Spirakis weighted sampling (weight `0.5 ** (age_days / half_life_days)`) with a soft per-artist cap plus a fill pass; `build_prompt`/`generate_unique_tracks`/CLI thread `--half-life-days` and `--max-per-artist` through.

**Tech Stack:** Python 3.10+ stdlib only (`datetime`, `math`, `random`, `unittest`).

**Spec:** `docs/superpowers/specs/2026-12-28-phase2-smarter-sampling-design.md`

## Global Constraints

- Zero third-party dependencies; sample size stays fixed at `--max-liked-in-prompt` (default 250); libraries ≤ size are sent whole.
- `--seed` reproducibility: same seed + same library ⇒ same sample.
- Missing/unparseable `added_at` counts as 365 days old when any date exists; no dates at all ⇒ all weights 1. `half_life_days <= 0` ⇒ uniform weights.
- Auto artist cap: `max(3, ceil(0.02 * max_items))`; cap key `normalize_text(primary_artist)`; fill pass ignoring the cap guarantees full size.
- No DB schema change; no prompt-wording change beyond sample composition.

## Review Focus

- Missing/garbage `added_at` values: sampled at neutral weight, no crash — Task 2 tests.
- Library dominated by one artist: sample still reaches full fixed size via the fill pass — Task 2 tests.
- Explicit artist cap: never exceeded when other artists can fill the sample — Task 2 tests.
- Recency bias: recent tracks sampled far more heavily than decade-old ones at a fixed seed — Task 2 tests.
- Negative `--half-life-days`/`--max-per-artist`: rejected before any Spotify/LLM work — Task 3 tests.

## File Structure

- Modify `spotify_taste/models.py` — `Track.added_at` field.
- Modify `spotify_taste/spotify.py` — `_parse_track(raw, added_at="")`, liked-items plumbing.
- Modify `spotify_taste/recommender.py` — weighted/stratified `sample_tracks`, threading through `build_prompt`/`generate_unique_tracks`.
- Modify `spotify_taste/cli.py` — `--half-life-days`, `--max-per-artist` flags + validation.
- Modify `tests/test_spotify.py`, `tests/test_recommender.py`, `tests/test_cli.py` — tests.
- Modify `README.md` — sampling docs.

---

### Task 1: Keep `added_at` on Track

**Files:**
- Modify: `spotify_taste/models.py:29-37`, `spotify_taste/spotify.py:17-37,127-138`
- Test: `tests/test_spotify.py`

**Interfaces:**
- Produces: `Track.added_at: str = ""`; `_parse_track(raw: dict | None, added_at: str = "") -> Track | None` setting it verbatim.

- [ ] **Step 1: Write failing test** — extend `test_get_all_liked_tracks_paginates` fixtures with `"added_at": "2024-01-02T03:04:05Z"` (page 1) and `"2025-06-07T08:09:10Z"` (page 2); assert `[t.added_at for t in tracks] == ["2024-01-02T03:04:05Z", "2025-06-07T08:09:10Z"]`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_spotify -v` — Expected: FAIL (`added_at` attribute/field missing).
- [ ] **Step 3: Implement** the field and plumbing exactly as in Interfaces; search-result callers keep the default `""`.
- [ ] **Step 4: Run** spotify tests + full suite — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/models.py spotify_taste/spotify.py tests/test_spotify.py && git commit -m "feat: keep added_at on Track"`.

### Task 2: Recency-weighted, artist-stratified sampling

**Files:**
- Modify: `spotify_taste/recommender.py:26-33`
- Test: `tests/test_recommender.py`

**Interfaces:**
- Produces: `sample_tracks(tracks, max_items, rng=None, *, half_life_days: float = 365.0, max_per_artist: int = 0) -> list[Track]` implementing Global Constraints (parse `Z`→`+00:00`, naive = UTC, reference = newest parsed, age clamp ≥ 0 days, ES keys `rng.random() ** (1.0 / weight)` descending stable, cap pass then fill pass in same order; unseeded uses `random` module).

- [ ] **Step 1: Write failing tests** — `test_sample_tracks_recency_bias`: 10 tracks `added_at="2026-12-01T00:00:00Z"` with unique artists + 90 tracks `added_at="2016-01-01T00:00:00Z"` unique artists, `sample_tracks(tracks, 10, rng=random.Random(42))` → at least 9 of 10 sampled are recent. `test_sample_tracks_explicit_artist_cap`: 50 tracks artist "Band" + 50 unique artists, `max_items=10, max_per_artist=2` (no dates) → sampled "Band" count ≤ 2 and size 10. `test_sample_tracks_auto_cap_and_fill`: all 100 tracks artist "Band", `max_items=10` default cap → size still 10 (fill pass); plus 50 "Band" + 50 unique artists, `max_items=10` default cap → "Band" count ≤ 3 (auto cap `max(3, ceil(0.02*10))`), size 10. `test_sample_tracks_bad_dates_neutral`: mix of `""`/`"not-a-date"`/valid dates, seeded twice → equal ID lists, correct size, no exception. `test_sample_tracks_half_life_zero_uniform`: `half_life_days=0` with `Random(42)` twice → identical ID lists.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_recommender -v` — Expected: FAIL (unexpected kwargs / uniform sampling).
- [ ] **Step 3: Implement** per Interfaces/Global Constraints.
- [ ] **Step 4: Run** recommender tests + full suite — Expected: PASS (verify the recency-bias seed outcome concretely; if fewer than 9 recent are picked, adjust the *test data ages/counts*, not the algorithm spec).
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py tests/test_recommender.py && git commit -m "feat: recency-weighted, artist-stratified sampling"`.

### Task 3: Thread flags through prompt/generation/CLI

**Files:**
- Modify: `spotify_taste/recommender.py` (`build_prompt`, `generate_unique_tracks`), `spotify_taste/cli.py` (parser, validation, call)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 2 `sample_tracks(..., half_life_days, max_per_artist)`.
- Produces: `build_prompt(..., half_life_days: float = 365.0, max_per_artist: int = 0)`, `generate_unique_tracks(..., half_life_days: float = 365.0, max_per_artist: int = 0)`; CLI `--half-life-days` (float, default 365.0), `--max-per-artist` (int, default 0).

- [ ] **Step 1: Write failing tests** — `test_sampling_flags_reach_generation`: via `_invoke_cli(["--count","1","--name","My Finds","--half-life-days","30","--max-per-artist","2"])` assert mock generation kwargs `half_life_days == 30.0`, `max_per_artist == 2`. `test_negative_half_life_returns_error` and `test_negative_max_per_artist_returns_error`: `cli.main([...])` returns 1, stderr names the flag.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_cli -v` — Expected: FAIL (unrecognized flags).
- [ ] **Step 3: Implement** — thread params; CLI validation after `--temperature` check: `args.half_life_days < 0` / `args.max_per_artist < 0` → `Error: --<flag> must be …`, return 1, following the `--temperature` pattern/string style.
- [ ] **Step 4: Run** CLI tests + full suite — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py spotify_taste/cli.py tests/test_cli.py && git commit -m "feat: add --half-life-days/--max-per-artist flags"`.

### Task 4: Docs + final verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Document** — sampling is now recency-weighted (365-day half-life default, `--half-life-days 0` = uniform) with an auto/explicit per-artist cap (`--max-per-artist`, 0 = auto); update the "History, cache, and reproducibility" section and flag examples; Phase 3 remains future work.
- [ ] **Step 2: Verify** — `python3 -m unittest discover -s tests -v` PASS; tracked-files secret scan (Client ID/Gemini key) shows no hits; `--help` lists both new flags.
- [ ] **Step 3: Commit** — `git add README.md && git commit -m "docs: document smarter sampling"`.
