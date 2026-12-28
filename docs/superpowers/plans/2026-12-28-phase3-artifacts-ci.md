# Phase 3 Artifacts, CI & Scheduling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Save exact prompts and per-round suggestion outcomes for every run, add GitHub Actions tests, and document weekly scheduling.

**Architecture:** `generate_unique_tracks` gains one optional `on_round` callback emitting per-round prompt+outcome events; `artifacts.py` owns run-dir creation and file writing; `cli.py` wires recorder + flags. Defaults preserve current recommendation behaviour.

**Tech Stack:** Python 3.10+ stdlib only (`json`, `pathlib`, `datetime`, `os`), GitHub Actions YAML.

**Spec:** `docs/superpowers/specs/2026-12-28-phase3-artifacts-ci-design.md`

## Global Constraints

- Zero third-party dependencies; artifacts default ON at `~/.config/spotify-taste-playlist/runs` (env `SPOTIFY_ARTIFACTS_DIR`, flag `--artifacts-dir`), `--no-artifacts` disables.
- Artifacts contain no API keys/tokens; run dirs are local config, never committed.
- `on_round=None` (default) ⇒ identical behaviour to today; exceptions in the LLM/search flow propagate unchanged (callback only fires after a successful round).
- Run dir name `YYYYMMDD-HHMMSS-<pid>` (UTC), suffixed `-2`, `-3`… if it exists; files: `metadata.json`, `prompts/round-N.txt`, `suggestions.json`.
- Outcome values: `selected`, `liked`, `history`, `already_tried`, `avoided`, `not_on_spotify`, `excluded_after_resolution`, `over_target`.

## Review Focus

- Dry-run artifacts: exact prompt text saved, suggestions.json records outcomes, no playlist fields — Task 2/3 tests.
- `--no-artifacts`: no directory created anywhere — Task 3 test.
- Unwritable artifacts dir: clean `Error:` + exit 1 before Spotify/auth work — Task 3 test.
- Mid-generation LLM failure: no callback fired for the failed round, exception still propagates — Task 2 test.
- Artifacts never contain API keys (only prompt/metadata content) — Task 2 test on written files.

## File Structure

- Create `spotify_taste/artifacts.py`, `tests/test_artifacts.py` — run dirs + `RunRecorder`.
- Modify `spotify_taste/recommender.py` — `on_round` emission + outcome classification.
- Modify `spotify_taste/cli.py` — flags, recorder wiring, `Artifacts:` print.
- Modify `tests/test_recommender.py`, `tests/test_cli.py` — tests.
- Create `.github/workflows/tests.yml`.
- Modify `README.md` — artifacts section, CI note, launchd scheduling example.

---

### Task 1: Artifacts module

**Files:**
- Create: `spotify_taste/artifacts.py`, `tests/test_artifacts.py`

**Interfaces:**
- Produces: `create_run_dir(base_dir: Path) -> Path`; `RunRecorder(run_dir: Path)` with `record_round(event: dict) -> None` (writes `prompts/round-<event["round"]>.txt` from `event["prompt"]`, appends the event minus `prompt` to an in-memory list and rewrites `suggestions.json` cumulatively) and `write_metadata(metadata: dict) -> None` (writes `metadata.json`, indent 2).

- [ ] **Step 1: Write failing tests** — temp dir: two `create_run_dir` calls with the same base return different existing dirs; `record_round` with `{"round": 1, "prompt": "PROMPT TEXT", "suggestions": [{"title": "T", "artist": "A", "reason": "", "outcome": "selected", "detail": ""}]}` writes `prompts/round-1.txt` containing exactly `PROMPT TEXT` and `suggestions.json` parseable with `round == 1` and that suggestion; `write_metadata({"provider": "gemini"})` round-trips through `json.loads`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_artifacts -v` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** per Interfaces (stdlib `json`/`os`/`pathlib`/`datetime`).
- [ ] **Step 4: Run** artifacts tests — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/artifacts.py tests/test_artifacts.py && git commit -m "feat: add run artifact recorder"`.

### Task 2: `on_round` events in the recommender

**Files:**
- Modify: `spotify_taste/recommender.py` (`generate_unique_tracks`), `tests/test_recommender.py`

**Interfaces:**
- Produces: `generate_unique_tracks(..., on_round: Callable[[dict], None] | None = None)`; event `{"round": int, "prompt": str, "suggestions": [{"title", "artist", "reason", "outcome", "detail"}]}` emitted once per successful LLM round with every suggestion returned that round (including skipped ones), outcomes from Global Constraints.

- [ ] **Step 1: Write failing tests** — use a fake suggest returning: a liked-track suggestion (outcome `liked`), an avoided artist (`avoided`), a history-excluded suggestion (`history`), a not-found suggestion (`not_on_spotify`), and a fresh resolvable track (`selected`); a second round repeats the fresh suggestion (`already_tried`). Capture events with a list-append callback; assert outcomes per suggestion, that `prompt` equals the prompt the fake suggest received, and that no event exists for a round whose suggest raises `RuntimeError` (exception still propagates).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_recommender -v` — Expected: FAIL (unexpected `on_round` kwarg).
- [ ] **Step 3: Implement** — collect an outcome entry for every suggestion in the round (mirror the existing filter order: `over_target` once target reached, `avoided`, liked/history/already-tried via dedup keys, `not_on_spotify`, `excluded_after_resolution`, else `selected`); emit `on_round(event)` after the round's selection loop; default `None` = no-op.
- [ ] **Step 4: Run** recommender tests + full suite — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/recommender.py tests/test_recommender.py && git commit -m "feat: emit per-round prompt and suggestion outcomes"`.

### Task 3: CLI artifacts wiring

**Files:**
- Modify: `spotify_taste/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 1 `create_run_dir`/`RunRecorder`, Task 2 `on_round` events.
- Produces: flags `--no-artifacts`, `--artifacts-dir` (default from env `SPOTIFY_ARTIFACTS_DIR` or `~/.config/spotify-taste-playlist/runs`); completion print `Artifacts: <run_dir>`.

- [ ] **Step 1: Write failing tests** — extend `_invoke_cli` to accept an `artifacts_dir` (default: a fresh temp dir per test) and pass it via CLI args. (a) dry-run creates `prompts/round-1.txt` + `suggestions.json` + `metadata.json` with `dry_run: true`; (b) `--no-artifacts` leaves the temp dir empty; (c) artifacts dir whose parent is a regular file → `cli.main` returns 1 with `Error:` on stderr and `get_access_token` never called; (d) created-run metadata includes `playlist_id/name/url`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_cli -v` — Expected: FAIL (unrecognized flags / no artifacts).
- [ ] **Step 3: Implement** — resolve artifacts dir unless `--no-artifacts`; `create_run_dir` wrapped so `OSError` → `Error: ...`, return 1 before auth; pass `on_round=recorder.record_round`; write metadata after generation (dry-run and created paths, created includes playlist fields); print `Artifacts: <path>` before exiting 0.
- [ ] **Step 4: Run** CLI tests + full suite — Expected: PASS.
- [ ] **Step 5: Commit** — `git add spotify_taste/cli.py tests/test_cli.py && git commit -m "feat: save per-run prompt and suggestion artifacts"`.

### Task 4: CI + scheduling docs + verification

**Files:**
- Create: `.github/workflows/tests.yml`
- Modify: `README.md`

- [ ] **Step 1: Add CI** — `tests.yml`: `on: {push: {branches: [main]}, pull_request: {branches: [main]}}`; job `unittest`, `runs-on: ubuntu-latest`, matrix `python-version: ["3.10", "3.13"]`; steps `actions/checkout@v4`, `actions/setup-python@v5` (`with: python-version`), `run: python3 -m unittest discover -s tests -v`.
- [ ] **Step 2: Document** — README: artifacts location/contents/`--no-artifacts`/`--artifacts-dir`; CI badge-less note that tests run on GitHub Actions for 3.10/3.13; `launchd` example plist + `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.spotify-taste.plist` and log paths, with the prerequisite of one successful manual run first.
- [ ] **Step 3: Verify** — `python3 -m unittest discover -s tests -v` PASS; tracked-files secret scan (Client ID/Gemini key) shows no hits; `python3 -c "import yaml"` not required — validate workflow structurally by reading it; `--help` lists new flags.
- [ ] **Step 4: Commit** — `git add .github/workflows/tests.yml README.md && git commit -m "ci: add GitHub Actions tests and document artifacts/scheduling"`.
