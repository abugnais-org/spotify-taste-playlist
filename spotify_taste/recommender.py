from collections import Counter
from datetime import datetime, timezone
import json
import math
import random
import re
import time
import uuid
from typing import Any, Callable, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import Suggestion, Track, normalize_text

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
OPENCODE_CHAT_URL = "https://opencode.ai/inference/go/openai/v1/chat/completions"
OPENCODE_USER_AGENT = "spotify-taste-playlist/0.1.0"
_OPENCODE_SESSION_ID = uuid.uuid4().hex
MAX_ROUNDS = 3
OVERFETCH_BUFFER = 15
MAX_SUGGESTIONS_PER_ROUND = 50
LLM_RETRY_STATUSES = (429, 503)
LLM_RETRY_DELAYS = (1.0, 2.0, 4.0)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class TrackSearcher(Protocol):
    def search_track(self, title: str, artist: str, limit: int = 5) -> Track | None: ...


def _parse_added_at(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def sample_tracks(
    tracks: list[Track],
    max_items: int,
    rng: random.Random | None = None,
    *,
    half_life_days: float = 365.0,
    max_per_artist: int = 0,
) -> list[Track]:
    """Return a recency-weighted random fixed-size sample, softly capped per artist.

    Weights decay with a ``half_life_days`` half-life based on ``added_at``
    (``<= 0`` disables recency). The per-artist cap (explicit, or auto
    ``max(3, ceil(2% of max_items))`` when ``max_per_artist <= 0``) is soft:
    a second pass ignoring the cap fills the sample to ``max_items``.
    """
    if max_items <= 0 or len(tracks) <= max_items:
        return list(tracks)

    sampler = rng if rng is not None else random
    parsed_dates = [_parse_added_at(t.added_at) for t in tracks]
    known_dates = [d for d in parsed_dates if d is not None]
    reference = max(known_dates) if known_dates else None

    scored: list[tuple[float, int, Track]] = []
    for idx, (track, added_at) in enumerate(zip(tracks, parsed_dates, strict=True)):
        if half_life_days <= 0 or reference is None:
            weight = 1.0
        else:
            age_days = (
                365.0
                if added_at is None
                else max(0.0, (reference - added_at).total_seconds() / 86400)
            )
            weight = 0.5 ** (age_days / half_life_days)
        key = sampler.random() ** (1.0 / weight) if weight > 0 else 0.0
        scored.append((key, idx, track))
    scored.sort(key=lambda item: item[0], reverse=True)

    cap = (
        max_per_artist
        if max_per_artist > 0
        else max(3, math.ceil(0.02 * max_items))
    )
    selected: list[Track] = []
    picked: set[int] = set()
    per_artist: Counter[str] = Counter()
    for _, idx, track in scored:
        if len(selected) >= max_items:
            break
        artist_key = normalize_text(track.primary_artist)
        if per_artist[artist_key] >= cap:
            continue
        per_artist[artist_key] += 1
        picked.add(idx)
        selected.append(track)
    if len(selected) < max_items:
        for _, idx, track in scored:
            if len(selected) >= max_items:
                break
            if idx not in picked:
                picked.add(idx)
                selected.append(track)
    return selected


def build_prompt(
    liked_tracks: list[Track],
    count: int,
    *,
    excluded_suggestions: list[Suggestion] | None = None,
    max_liked_in_prompt: int = 250,
    rng: random.Random | None = None,
    theme: str | None = None,
    avoid_artists: Sequence[str] | None = None,
    half_life_days: float = 365.0,
    max_per_artist: int = 0,
) -> str:
    artist_counts = Counter(t.primary_artist for t in liked_tracks if t.primary_artist)
    top_artists = ", ".join(f"{name} ({n})" for name, n in artist_counts.most_common(25))
    sampled = sample_tracks(
        liked_tracks,
        max_liked_in_prompt,
        rng=rng,
        half_life_days=half_life_days,
        max_per_artist=max_per_artist,
    )
    liked_lines = "\n".join(f"- {t.display()}" for t in sampled)

    theme_section = (
        f"Theme for this run: {theme}. Prefer songs fitting this theme.\n\n" if theme else ""
    )
    avoid_section = (
        "Avoid these artists - do NOT recommend songs by them: "
        f"{', '.join(avoid_artists)}\n\n"
        if avoid_artists
        else ""
    )

    exclude_section = ""
    if excluded_suggestions:
        excluded_lines = "\n".join(f"- {s.artist} - {s.title}" for s in excluded_suggestions)
        exclude_section = (
            "\n\nAlso DO NOT suggest any of these already-considered tracks:\n"
            f"{excluded_lines}"
        )

    return (
        "You are an expert music curator. Analyze the user's Spotify Liked Songs below "
        "and recommend REAL songs that exist on Spotify and closely match their taste "
        "(mood, genre, era, production style, and vocal feel).\n\n"
        f"Return EXACTLY {count} songs in strict JSON matching this schema:\n"
        '{"recommendations": [{"title": "Song Title", "artist": "Primary Artist", "reason": "short 5-12 word reason"}]}\n\n'
        "Rules:\n"
        "- Recommend new songs: do not recommend any song already in Liked Songs (including alternate editions or remasters).\n"
        "- Do not exclude artists because they appear in Liked Songs — only the individual songs are off-limits.\n"
        "- Use exact official song titles and primary artist names so Spotify search finds them.\n"
        "- Return JSON only, with no markdown fences or extra prose.\n\n"
        f"{theme_section}{avoid_section}"
        f"Top liked artists (from {len(liked_tracks)} total liked songs): {top_artists}\n\n"
        f"Liked Songs sample ({len(sampled)} of {len(liked_tracks)}):\n"
        f"{liked_lines}"
        f"{exclude_section}"
    )


def parse_suggestions(raw_text: str) -> list[Suggestion]:
    """Parse LLM JSON output into deduplicated Suggestion objects."""
    cleaned = raw_text.strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        match = re.search(r"(\{.*\}|\[.*\])", cleaned, re.DOTALL)
        if not match:
            raise RuntimeError(f"LLM returned invalid JSON: {exc}") from exc
        try:
            parsed = json.loads(match.group(1))
        except json.JSONDecodeError as inner_exc:
            raise RuntimeError(f"LLM returned invalid JSON: {inner_exc}") from inner_exc

    items: Any
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        items = parsed.get("recommendations") or parsed.get("songs") or parsed.get("tracks")
    else:
        items = None

    if not isinstance(items, list):
        raise RuntimeError("LLM JSON response did not contain a 'recommendations' list.")

    suggestions: list[Suggestion] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        artist = str(item.get("artist") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not title or not artist:
            continue
        suggestion = Suggestion(title=title, artist=artist, reason=reason)
        if suggestion.dedup_key in seen:
            continue
        seen.add(suggestion.dedup_key)
        suggestions.append(suggestion)
    return suggestions


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    provider_label: str,
    opener: Callable[..., Any] = urlopen,
    timeout: int = 90,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    all_headers = {"Content-Type": "application/json", **headers}
    for attempt in range(len(LLM_RETRY_DELAYS) + 1):
        req = Request(url, data=data, headers=all_headers, method="POST")
        try:
            with opener(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in LLM_RETRY_STATUSES and attempt < len(LLM_RETRY_DELAYS):
                sleep_fn(LLM_RETRY_DELAYS[attempt])
                continue
            raise RuntimeError(f"{provider_label} API error ({exc.code}): {body}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error contacting {provider_label} API: {exc.reason}") from exc
        except OSError as exc:
            raise RuntimeError(f"Network error contacting {provider_label} API: {exc}") from exc
    raise RuntimeError(f"{provider_label} API error: exceeded retry limit")  # pragma: no cover


def call_gemini(
    prompt: str,
    *,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> str:
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }
    response = _post_json(
        url,
        payload,
        {"x-goog-api-key": api_key},
        provider_label="Gemini",
        opener=opener,
    )
    candidates = response.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {response}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    if not text:
        raise RuntimeError("Gemini returned an empty response.")
    return text


def _call_openai_compatible(
    prompt: str,
    *,
    url: str,
    api_key: str,
    model: str,
    provider_label: str,
    opener: Callable[..., Any],
    temperature: float,
    extra_headers: dict[str, str] | None = None,
) -> str:
    payload = {
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": "You are a music curator who responds with strict JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", **(extra_headers or {})}
    response = _post_json(
        url,
        payload,
        headers,
        provider_label=provider_label,
        opener=opener,
    )
    choices = response.get("choices") or []
    if not choices:
        raise RuntimeError(f"{provider_label} returned no choices: {response}")
    content = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError(f"{provider_label} returned an empty response.")
    return content


def call_openai(
    prompt: str,
    *,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> str:
    return _call_openai_compatible(
        prompt,
        url=OPENAI_CHAT_URL,
        api_key=api_key,
        model=model,
        provider_label="OpenAI",
        opener=opener,
        temperature=temperature,
    )


def call_opencode(
    prompt: str,
    *,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> str:
    return _call_openai_compatible(
        prompt,
        url=OPENCODE_CHAT_URL,
        api_key=api_key,
        model=model,
        provider_label="OpenCode",
        opener=opener,
        temperature=temperature,
        extra_headers={
            "User-Agent": OPENCODE_USER_AGENT,
            "x-opencode-session": _OPENCODE_SESSION_ID,
        },
    )


def request_suggestions(
    prompt: str,
    *,
    provider: str,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> list[Suggestion]:
    if provider == "gemini":
        raw_text = call_gemini(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    elif provider == "openai":
        raw_text = call_openai(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    elif provider == "opencode":
        raw_text = call_opencode(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    else:
        raise RuntimeError(f"Unsupported LLM provider: {provider!r}")
    return parse_suggestions(raw_text)


def _parse_playlist_name(raw_text: str) -> str | None:
    cleaned = _CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    if not isinstance(parsed, dict):
        return None
    name = parsed.get("playlist_name") or parsed.get("name") or parsed.get("title")
    if not isinstance(name, str):
        return None
    name = " ".join(name.strip().strip("\"'").split())
    return name[:80] or None


def generate_playlist_name(
    tracks: list[Track],
    *,
    provider: str,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
    theme: str | None = None,
) -> str | None:
    """Ask the LLM for a creative playlist name based on the selected tracks."""
    track_lines = "\n".join(f"- {t.display()}" for t in tracks)
    theme_line = f"Playlist theme: {theme}.\n" if theme else ""
    prompt = (
        "You are an expert music curator. Suggest one short, catchy, memorable name for a "
        "Spotify playlist containing these songs:\n"
        f"{track_lines}\n\n"
        f"{theme_line}"
        "Do not include a date or quotes in the name. Return strict JSON only: "
        '{"playlist_name": "Playlist Name"}'
    )
    if provider == "gemini":
        raw_text = call_gemini(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    elif provider == "openai":
        raw_text = call_openai(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    elif provider == "opencode":
        raw_text = call_opencode(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    else:
        raise RuntimeError(f"Unsupported LLM provider: {provider!r}")
    return _parse_playlist_name(raw_text)


def generate_unique_tracks(
    liked_tracks: list[Track],
    searcher: TrackSearcher,
    *,
    provider: str,
    api_key: str,
    model: str,
    target_count: int = 20,
    max_liked_in_prompt: int = 250,
    suggest_fn: Callable[..., list[Suggestion]] = request_suggestions,
    on_status: Callable[[str], None] | None = None,
    seed: int | None = None,
    temperature: float = 0.9,
    theme: str | None = None,
    avoid_artists: Sequence[str] | None = None,
    excluded_track_ids: set[str] | None = None,
    excluded_dedup_keys: set[tuple[str, str]] | None = None,
    half_life_days: float = 365.0,
    max_per_artist: int = 0,
    on_round: Callable[[dict], None] | None = None,
) -> tuple[list[Track], dict[str, str]]:
    """Ask the LLM for recommendations and resolve target_count tracks not in liked_tracks."""
    liked_ids = {t.id for t in liked_tracks}
    liked_keys = {t.dedup_key for t in liked_tracks}
    rng = random.Random(seed) if seed is not None else None
    avoid_norm = {normalize_text(a) for a in avoid_artists or ()}
    excluded_ids = excluded_track_ids or set()
    excluded_keys = excluded_dedup_keys or set()

    selected: list[Track] = []
    reasons: dict[str, str] = {}
    selected_ids: set[str] = set()
    selected_keys: set[tuple[str, str]] = set()
    tried_suggestions: list[Suggestion] = []
    tried_keys: set[tuple[str, str]] = set()

    for round_num in range(1, MAX_ROUNDS + 1):
        remaining = target_count - len(selected)
        if remaining <= 0:
            break
        ask_count = min(remaining + OVERFETCH_BUFFER, MAX_SUGGESTIONS_PER_ROUND)
        if on_status:
            on_status(
                f"Round {round_num}/{MAX_ROUNDS}: asking {provider} ({model}) for {ask_count} recommendations..."
            )
        prompt = build_prompt(
            liked_tracks,
            ask_count,
            excluded_suggestions=tried_suggestions or None,
            max_liked_in_prompt=max_liked_in_prompt,
            rng=rng,
            theme=theme,
            avoid_artists=avoid_artists,
            half_life_days=half_life_days,
            max_per_artist=max_per_artist,
        )
        suggestions = suggest_fn(
            prompt, provider=provider, api_key=api_key, model=model, temperature=temperature
        )

        outcomes: list[dict] = []
        for suggestion in suggestions:
            entry = {
                "title": suggestion.title,
                "artist": suggestion.artist,
                "reason": suggestion.reason,
                "outcome": "",
                "detail": "",
            }
            outcomes.append(entry)
            if len(selected) >= target_count:
                entry["outcome"] = "over_target"
                continue
            if normalize_text(suggestion.artist) in avoid_norm:
                entry["outcome"] = "avoided"
                continue
            if suggestion.dedup_key in liked_keys:
                entry["outcome"] = "liked"
                continue
            if suggestion.dedup_key in excluded_keys:
                entry["outcome"] = "history"
                continue
            if suggestion.dedup_key in tried_keys:
                entry["outcome"] = "already_tried"
                continue
            tried_keys.add(suggestion.dedup_key)
            tried_suggestions.append(suggestion)

            track = searcher.search_track(suggestion.title, suggestion.artist)
            if track is None:
                entry["outcome"] = "not_on_spotify"
                continue
            if (
                track.id in liked_ids
                or track.dedup_key in liked_keys
                or track.id in selected_ids
                or track.dedup_key in selected_keys
                or track.id in excluded_ids
                or track.dedup_key in excluded_keys
                or any(normalize_text(a) in avoid_norm for a in track.artists)
            ):
                entry["outcome"] = "excluded_after_resolution"
                continue

            entry["outcome"] = "selected"
            selected.append(track)
            selected_ids.add(track.id)
            selected_keys.add(track.dedup_key)
            if suggestion.reason:
                reasons[track.id] = suggestion.reason

        if on_round is not None:
            on_round({"round": round_num, "prompt": prompt, "suggestions": outcomes})

        if on_status:
            on_status(f"Matched {len(selected)}/{target_count} unique Spotify tracks so far.")

    return selected, reasons
