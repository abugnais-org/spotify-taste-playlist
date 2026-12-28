# Phase 3: Run artifacts, CI, scheduling docs

## Intent

Stop reconstructing prompts after the fact (a recurring ask): every run saves
its exact prompts and per-round suggestion outcomes locally, tests run on
GitHub Actions, and README documents how to schedule weekly runs.

## Approaches considered

- **A (chosen):** recommender emits per-round events via one optional
  callback + always-on artifacts + CI + docs. `generate_unique_tracks` keeps
  its return type and gains a single optional keyword.
- B: artifacts only (metadata + prompts). Too thin — loses which suggestions
  were rejected and why, the second recurring question.
- C: full run-history CLI + automated scheduling implementation. Larger than
  the requested Phase 3; possible future phase.

## Constraints

- Zero third-party dependencies; Python 3.10+ stdlib only.
- Artifacts contain no API keys/tokens (prompts contain the user's Liked Songs
  titles/artists only). Directory is local config, never committed.
- Default behaviour: artifacts ON; generation/recommendation behaviour is
  unchanged whether or not capture is enabled.

## Design

### Artifacts module (`spotify_taste/artifacts.py`, new)

- `create_run_dir(base_dir: Path) -> Path`: `base_dir / timestamp("YYYYMMDD-HHMMSS")-pid`,
  created with `mkdir(parents=True)`; a `-2`, `-3`, … suffix if it exists.
- `RunRecorder(run_dir)` writes:
  - `metadata.json` (once, at run end): provider, model, seed, temperature,
    theme, avoid, count, max_liked_in_prompt, half_life_days, max_per_artist,
    dry_run, allow_repeats, liked_count, created playlist id/name/url or null.
  - `prompts/round-<N>.txt`: exact prompt text per round, captured at call time.
  - `suggestions.json`: `[{round, prompt_file, suggestions: [{title, artist,
    reason, outcome, detail}]}]`, appended after each round (rewritten
    cumulatively so an interrupted run still has earlier rounds).
- Outcome values: `selected`, `liked`, `history`, `already_tried`, `avoided`,
  `not_on_spotify`, `excluded_after_resolution` (liked/history/duplicate/
  avoided after resolution), `over_target`.

### CLI wiring

- New flags: `--no-artifacts` (opt out), `--artifacts-dir PATH`
  (default `~/.config/spotify-taste-playlist/runs`, env `SPOTIFY_ARTIFACTS_DIR`).
- `generate_unique_tracks(..., on_round: Callable[[dict], None] | None = None)`
  emits one dict per round: `{round, prompt, suggestions: [{title, artist,
  reason, outcome, detail}]}` with the outcome values above. The callback is
  invoked only after a successful LLM round; exceptions propagate unchanged.
- The CLI's recorder writes `prompts/round-N.txt` and accumulates each
  round's outcomes into `suggestions.json` (metadata at run end).
- If artifact writing fails (unwritable dir), print `Error: ...` and exit 1
  before any Spotify/LLM work; mid-run write failures are reported as errors
  but don't discard an already-created playlist (URL still printed).
- The run directory path is printed once (`Artifacts: <path>`) on completion.

### CI (`.github/workflows/tests.yml`, new)

- `on: push`/`pull_request` to `main`; matrix Python 3.10 and 3.13 on
  `ubuntu-latest`; steps: checkout, setup-python, run
  `python3 -m unittest discover -s tests -v`. No secrets required.

### Scheduling docs (README)

- Prerequisites: one successful manual run (cached token + `.env`), no
  Spotify Development Mode limits claim beyond the README's existing notes.
- A `launchd` plist example (`~/Library/LaunchAgents/…plist`) running
  `python3 -m spotify_taste.cli --count 20` weekly with `WorkingDirectory`
  set to the repo and stdout/stderr logs; `launchctl bootstrap`/`print`
  commands to load/inspect. Documentation only — nothing is installed.

## Tests

- `create_run_dir` unique-dir creation; `RunRecorder` round-trip writes
  metadata/prompt/suggestions files with the exact schema above.
- CLI: artifacts created on dry-run and created runs (prompt file content
  matches the prompt the suggest mock received; outcomes for selected/liked/
  not-on-spotify present); `--no-artifacts` creates no directory; unwritable
  artifacts dir → clean error, exit 1, no Spotify calls.
- CI file exists and contains the unittest command (checked in review, not a
  Python test).

## Non-goals

- No run-history browsing CLI (`spotify-taste runs`), no retention/cleanup
  policy, no prompt content in SQLite, no scheduling installation.

## Builder calls (correct me if any are wrong)

- Default artifacts ON rather than opt-in, since disk cost is tiny and the
  recurring ask was "what did you send?".
- Capture is one optional `on_round` callback in the recommender rather than
  CLI wrappers (duplicated outcome classification would be fragile); default
  `None` preserves all existing behaviour/tests.
- CI matrix is 3.10 + 3.13 only (floor + current dev version).
