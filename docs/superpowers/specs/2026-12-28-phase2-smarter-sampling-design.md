# Phase 2: Smarter sampling — recency weighting + artist stratification

## Intent

Phase 1 made sampling random with a fixed size. Phase 2 makes that random
sample reflect *current* taste: recently Liked songs are more likely to be
shown to the LLM, and no single artist dominates the sample — while keeping
the sample size fixed and `--seed` runs reproducible.

## Approaches considered

- **A (chosen):** date-based recency weighting + soft artist cap. Interpretable
  and tunable (`--half-life-days`, `--max-per-artist`); needs `added_at` kept
  on `Track`.
- B: rank-based decay from list position. Simpler, no date parsing, but couples
  sampling to Spotify's ordering and duplicates the information in `added_at`.
- C: artist round-robin stratification only. Strongest diversity, but discards
  both recency and taste proportionality (a 19-song artist counts like a
  1-song artist).

## Constraints

- Zero third-party dependencies; Python 3.10+ stdlib only.
- Sample size stays fixed at `--max-liked-in-prompt` (default 250); libraries
  at or below the size are still sent whole.
- `--seed` reproducibility preserved: same seed + same library ⇒ same sample.
- No DB schema change; search-cache tracks simply keep `added_at=""`.

## Design

### Data plumbing

- `Track` gains `added_at: str = ""` (ISO-8601 string as returned by Spotify).
- `_parse_track(raw, added_at="")`; `get_all_liked_tracks` passes each item's
  `added_at`. Search-result tracks keep `""`.

### Sampling (`sample_tracks`)

Signature: `sample_tracks(tracks, max_items, rng=None, *, half_life_days=365.0, max_per_artist=0)`.

- Parse each `added_at` (`Z` → `+00:00`, `fromisoformat`; naive values assumed
  UTC). Reference time = newest parsed value. Age in days =
  `(reference - ts).total_seconds() / 86400`, clamped ≥ 0.
  Missing/unparseable `added_at` counts as 365 days old (one default
  half-life) when any date exists; with no dates at all, all weights are 1.
- Weight: `0.5 ** (age_days / half_life_days)`; `half_life_days <= 0` means
  uniform weights (recency off).
- Weighted sampling without replacement via Efraimidis–Spirakis keys
  `rng.random() ** (1.0 / weight)`, descending; ties keep input order.
  Unseeded runs use the `random` module as today.
- Artist cap: resolved cap is `max_per_artist` if > 0, else auto
  `max(3, ceil(0.02 * max_items))` (250 → 5, 20 → 3). Cap key is
  `normalize_text(primary_artist)`. First pass respects the cap; a second
  pass over the remaining candidates (same key order, cap ignored) fills the
  sample, guaranteeing the fixed size.

### Plumbing

- `build_prompt(..., half_life_days=365.0, max_per_artist=0)` and
  `generate_unique_tracks(..., half_life_days=365.0, max_per_artist=0)` pass
  both through to `sample_tracks`.
- CLI: `--half-life-days` (float, default 365; `0` = uniform) and
  `--max-per-artist` (int, default 0 = auto). Negative values are a CLI error
  (exit 1, `--flag` named on stderr), matching `--count`/`--temperature`.

## Tests

- `added_at` survives `_parse_track`/`get_all_liked_tracks` pagination.
- Same-seed reproducibility of the weighted sampler.
- Recency bias: with a fixed seed, a small set of recent tracks is sampled
  far more heavily than many 10-year-old tracks.
- Explicit artist cap respected; auto cap respected when other artists can
  fill the sample; fill pass still returns a full-size sample when one
  artist dominates the library; `half_life_days=0` is uniform.
- CLI: negative `--half-life-days`/`--max-per-artist` rejected; values reach
  `generate_unique_tracks` kwargs.

## Non-goals

- Phase 3 (run artifacts, CI, scheduling) — unchanged.
- Prompt wording/top-artist list unchanged; only sample composition changes.
- No persistence of `added_at` in the search cache (search tracks have none).

## Builder calls (correct me if any are wrong)

- Missing `added_at` defaults to a 365-day age rather than newest/oldest.
- Artist cap groups by normalized primary artist; all-artists-artist tracks
  group under `""` together (the fill pass still guarantees size).
- Auto cap formula `max(3, ceil(2% of sample))` rather than a fixed cap.
