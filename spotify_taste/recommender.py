import json
import math
import random
import re
import time
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import Suggestion, Track, is_live_title, normalize_text

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
OPENCODE_CHAT_URL = "https://opencode.ai/inference/go/openai/v1/chat/completions"
OPENCODE_USER_AGENT = "spotify-taste-playlist/0.1.0"
_OPENCODE_SESSION_ID = uuid.uuid4().hex
MAX_ROUNDS = 3
OVERFETCH_BUFFER = 30
MAX_SUGGESTIONS_PER_ROUND = 50
ARTIST_SAMPLE_SIZE = 25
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


def sample_artists(
    tracks: list[Track], max_items: int = 25, rng: random.Random | None = None
) -> list[str]:
    """Return a random sample of unique primary artists from the liked tracks."""
    artists = sorted({t.primary_artist for t in tracks if t.primary_artist})
    if max_items <= 0 or len(artists) <= max_items:
        return artists
    sampler = rng if rng is not None else random
    return sampler.sample(artists, max_items)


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
    vibe: str | None = None,
    avoid_artists: Sequence[str] | None = None,
    half_life_days: float = 365.0,
    max_per_artist: int = 0,
    new_artist_ratio: float = 0.5,
    bpm_min: int | None = None,
    bpm_max: int | None = None,
    exclude_genres: Sequence[str] | None = None,
    prefer_genres: Sequence[str] | None = None,
    sampled_tracks: list[Track] | None = None,
    artist_sample_override: Sequence[str] | None = None,
) -> str:
    prompt_new_count = int(count * new_artist_ratio + 0.5)
    prompt_known_count = count - prompt_new_count
    tempo_line = ""
    if bpm_min is not None and bpm_max is not None:
        tempo_line = (
            f"TEMPO: aim for songs around {bpm_min}-{bpm_max} BPM "
            "(use your best tempo estimate)."
        )
    elif bpm_min is not None:
        tempo_line = (
            f"TEMPO: aim for songs at or above roughly {bpm_min} BPM "
            "(use your best tempo estimate)."
        )
    elif bpm_max is not None:
        tempo_line = (
            f"TEMPO: aim for songs at or below roughly {bpm_max} BPM "
            "(use your best tempo estimate)."
        )
    artist_counts = Counter(t.primary_artist for t in liked_tracks if t.primary_artist)
    if sampled_tracks is not None:
        sampled = list(sampled_tracks)
        artist_source = sampled
    else:
        sampled = sample_tracks(
            liked_tracks,
            max_liked_in_prompt,
            rng=rng,
            half_life_days=half_life_days,
            max_per_artist=max_per_artist,
        )
        artist_source = liked_tracks
    if artist_sample_override is not None:
        sampled_artists = [name for name in artist_sample_override if name]
    else:
        sampled_artists = sample_artists(artist_source, ARTIST_SAMPLE_SIZE, rng=rng)
    grouped: dict[str, list[str]] = {}
    for track in sampled:
        artist = track.primary_artist or "Unknown Artist"
        grouped.setdefault(artist, [])
        if track.name not in grouped[artist]:
            grouped[artist].append(track.name)
    liked_lines = "\n".join(
        f"- {artist} ({len(titles)}): {'; '.join(titles)}"
        for artist, titles in grouped.items()
    )

    sections: list[str] = [
        "You are an expert music curator. Recommend EXACTLY "
        f"{count} real songs on Spotify tailored to the user's taste, adjusted for the vibe below.",
        "",
    ]
    if vibe:
        sections += [f"VIBE: {vibe}", ""]
    if prefer_genres:
        sections += [
            f"PRIORITIZE GENRES: {', '.join(prefer_genres)} (also welcome: related subgenres)",
            "",
        ]
    if exclude_genres:
        excluded = ", ".join(exclude_genres)
        sections += [
            f"EXCLUDE GENRES: {excluded} "
            f"(ignore any {excluded} tracks present in the user's Liked Songs when choosing mood and sound)",
            "",
        ]
    if tempo_line:
        sections += [tempo_line, ""]
    if avoid_artists:
        sections += [
            f"AVOID ARTISTS: {', '.join(avoid_artists)} (do NOT recommend songs by them)",
            "",
        ]

    sections += [
        "CONSTRAINTS:",
        f"1. Exact count: Return exactly {count} unique songs, numbered 1 to {count}.",
        "2. No duplicates: Do not recommend any song already in the user's Liked Songs "
        "— including alternate editions/remasters and Liked Songs not shown in the sample below.",
        "3. Artist cap: Maximum 1 song per primary artist.",
        f"4. Artist mix: Put exactly {prompt_known_count} songs by artists found in LIKED ARTISTS "
        "in known_artist_recommendations, and exactly "
        f"{prompt_new_count} songs by NEW artists not in LIKED ARTISTS in new_artist_recommendations.",
        "5. Accuracy: Use exact official Spotify track titles and primary artist names.",
        "",
        "OUTPUT FORMAT (valid JSON only, no markdown fences):",
        "{",
        '  "playlist_name": "Short catchy name (no dates)",',
        '  "playlist_description": "One sentence capturing the mood/sound (no dates)",',
        '  "known_artist_recommendations": [',
        "    {",
        '      "id": 1,',
        '      "title": "Exact Track Title",',
        '      "artist": "Primary Artist",',
        '      "reason": "5-12 word reason linking to vibe and taste"',
        "    }",
        "  ],",
        '  "new_artist_recommendations": [',
        "    {",
        '      "id": 1,',
        '      "title": "Exact Track Title",',
        '      "artist": "Primary Artist",',
        '      "reason": "5-12 word reason linking to vibe and taste"',
        "    }",
        "  ]",
        "}",
        "",
        "LIKED ARTISTS SAMPLE:",
    ]
    sections += [f"- {name} ({artist_counts[name]})" for name in sampled_artists]
    sections += [
        "",
        "LIKED SONGS SAMPLE (DO NOT RECOMMEND ANY LIKED SONG):",
        liked_lines,
    ]
    if excluded_suggestions:
        excluded_lines = "\n".join(
            f"- {s.artist} - {s.title}" for s in excluded_suggestions
        )
        sections += [
            "",
            "ALREADY CONSIDERED (DO NOT RECOMMEND):",
            excluded_lines,
        ]
    return "\n".join(sections)


def parse_recommendations(
    raw_text: str,
) -> tuple[list[Suggestion], str | None, str | None]:
    """Parse LLM JSON output into suggestions, optional name, and optional description."""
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
    playlist_name: str | None = None
    playlist_description: str | None = None
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        split_keys = ("known_artist_recommendations", "new_artist_recommendations")
        if "recommendations" in parsed:
            items = parsed.get("recommendations")
        elif any(key in parsed for key in split_keys):
            items = []
            for key in split_keys:
                part = parsed.get(key) or []
                if not isinstance(part, list):
                    items = None
                    break
                items.extend(part)
        else:
            items = parsed.get("songs") or parsed.get("tracks")
        raw_name = parsed.get("playlist_name")
        if isinstance(raw_name, str):
            cleaned_name = " ".join(raw_name.strip().strip("\"'").split())
            playlist_name = cleaned_name[:80] or None
        raw_description = parsed.get("playlist_description")
        if isinstance(raw_description, str):
            cleaned_description = " ".join(raw_description.strip().split())
            playlist_description = cleaned_description[:300] or None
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
    return suggestions, playlist_name, playlist_description


def parse_suggestions(raw_text: str) -> list[Suggestion]:
    """Parse LLM JSON output into deduplicated Suggestion objects."""
    return parse_recommendations(raw_text)[0]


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
                raw_bytes = resp.read()
            try:
                raw_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RuntimeError(f"{provider_label} returned invalid UTF-8: {exc}") from exc
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"{provider_label} returned invalid JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise RuntimeError(f"{provider_label} returned an unexpected response")
            return payload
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
    if (
        not isinstance(candidates, list)
        or not candidates
        or not isinstance(candidates[0], dict)
    ):
        raise RuntimeError(f"Gemini returned no candidates: {response}")
    content = candidates[0].get("content") or {}
    if not isinstance(content, dict):
        raise RuntimeError(f"Gemini returned an unexpected response: {response}")
    parts = content.get("parts") or []
    if not isinstance(parts, list):
        raise RuntimeError(f"Gemini returned an unexpected response: {response}")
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
    if (
        not isinstance(choices, list)
        or not choices
        or not isinstance(choices[0], dict)
    ):
        raise RuntimeError(f"{provider_label} returned no choices: {response}")
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        raise RuntimeError(f"{provider_label} returned an unexpected response: {response}")
    content = message.get("content") or ""
    if not isinstance(content, str):
        raise RuntimeError(f"{provider_label} returned an unexpected response: {response}")
    content = content.strip()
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


def _call_llm_text(
    prompt: str,
    *,
    provider: str,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> str:
    if provider == "gemini":
        return call_gemini(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    if provider == "openai":
        return call_openai(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    if provider == "opencode":
        return call_opencode(
            prompt, api_key=api_key, model=model, opener=opener, temperature=temperature
        )
    raise RuntimeError(f"Unsupported LLM provider: {provider!r}")


def build_refine_prompt(
    liked_tracks: list[Track],
    *,
    limit: int,
    artist_limit: int = ARTIST_SAMPLE_SIZE,
    vibe: str | None = None,
    prefer_genres: Sequence[str] | None = None,
    exclude_genres: Sequence[str] | None = None,
) -> str:
    artist_names = sorted({t.primary_artist for t in liked_tracks if t.primary_artist})
    sections = [
        "You are an expert music curator. From the user's Liked Songs and Liked Artists "
        f"lists below, select up to {limit} songs and up to {artist_limit} artists that "
        "best fit the requested vibe and genre preferences.",
        "",
    ]
    if vibe:
        sections += [f"VIBE: {vibe}", ""]
    if prefer_genres:
        sections += [f"PRIORITIZE GENRES: {', '.join(prefer_genres)}", ""]
    if exclude_genres:
        sections += [f"EXCLUDE GENRES: {', '.join(exclude_genres)}", ""]
    sections += [
        "Rules:",
        "- Choose only from the numbered songs below and return their numbers in keep_ids.",
        "- Choose only from the numbered artists below and return their numbers in keep_artists.",
        "- Favor songs and artists that match the vibe and prioritized genres; skip excluded genres.",
        "- Prefer a balanced selection across artists and eras.",
        '- Return strict JSON only, e.g. {"keep_ids": [1, 12, 27], '
        '"keep_artists": [2, 5, 9]}.',
        "",
        "LIKED SONGS:",
    ]
    sections += [
        f"{index}. {track.display()}" for index, track in enumerate(liked_tracks, start=1)
    ]
    sections += ["", "LIKED ARTISTS:"]
    sections += [
        f"{index}. {artist}" for index, artist in enumerate(artist_names, start=1)
    ]
    return "\n".join(sections)


def _parse_llm_json(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise RuntimeError(f"LLM returned invalid JSON: {exc}") from exc
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as inner_exc:
            raise RuntimeError(f"LLM returned invalid JSON: {inner_exc}") from inner_exc
    if not isinstance(parsed, dict):
        raise RuntimeError("LLM returned an unexpected JSON payload.")
    return parsed


def _parse_id_list(items: list[Any], max_id: int) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= value <= max_id and value not in seen:
            seen.add(value)
            ids.append(value)
    return ids


def parse_keep_ids(raw_text: str, max_id: int) -> list[int]:
    parsed = _parse_llm_json(raw_text)
    if not isinstance(parsed.get("keep_ids"), list):
        raise RuntimeError("LLM JSON response did not contain a 'keep_ids' list.")
    return _parse_id_list(parsed["keep_ids"], max_id)


def parse_refine_selection(
    raw_text: str, *, max_id: int, max_artist_id: int
) -> tuple[list[int], list[int]]:
    parsed = _parse_llm_json(raw_text)
    if not isinstance(parsed.get("keep_ids"), list):
        raise RuntimeError("LLM JSON response did not contain a 'keep_ids' list.")
    keep_ids = _parse_id_list(parsed["keep_ids"], max_id)
    raw_artists = parsed.get("keep_artists")
    keep_artists = (
        _parse_id_list(raw_artists, max_artist_id)
        if isinstance(raw_artists, list)
        else []
    )
    return keep_ids, keep_artists


def select_liked_tracks(
    liked_tracks: list[Track],
    *,
    limit: int,
    artist_limit: int = ARTIST_SAMPLE_SIZE,
    provider: str,
    api_key: str,
    model: str,
    vibe: str | None = None,
    prefer_genres: Sequence[str] | None = None,
    exclude_genres: Sequence[str] | None = None,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> tuple[list[Track], list[str]]:
    artist_names = sorted({t.primary_artist for t in liked_tracks if t.primary_artist})
    prompt = build_refine_prompt(
        liked_tracks,
        limit=limit,
        artist_limit=artist_limit,
        vibe=vibe,
        prefer_genres=prefer_genres,
        exclude_genres=exclude_genres,
    )
    raw_text = _call_llm_text(
        prompt,
        provider=provider,
        api_key=api_key,
        model=model,
        opener=opener,
        temperature=temperature,
    )
    keep_ids, keep_artist_ids = parse_refine_selection(
        raw_text,
        max_id=len(liked_tracks),
        max_artist_id=len(artist_names),
    )
    selected_tracks = [liked_tracks[index - 1] for index in keep_ids][:limit]
    selected_artists = [artist_names[index - 1] for index in keep_artist_ids][:artist_limit]
    return selected_tracks, selected_artists


def request_suggestions(
    prompt: str,
    *,
    provider: str,
    api_key: str,
    model: str,
    opener: Callable[..., Any] = urlopen,
    temperature: float = 0.9,
) -> tuple[list[Suggestion], str | None, str | None]:
    raw_text = _call_llm_text(
        prompt,
        provider=provider,
        api_key=api_key,
        model=model,
        opener=opener,
        temperature=temperature,
    )
    return parse_recommendations(raw_text)


def generate_unique_tracks(
    liked_tracks: list[Track],
    searcher: TrackSearcher,
    *,
    provider: str,
    api_key: str,
    model: str,
    target_count: int = 20,
    max_liked_in_prompt: int = 250,
    suggest_fn: Callable[..., Any] = request_suggestions,
    on_status: Callable[[str], None] | None = None,
    seed: int | None = None,
    temperature: float = 0.9,
    vibe: str | None = None,
    avoid_artists: Sequence[str] | None = None,
    excluded_track_ids: set[str] | None = None,
    excluded_dedup_keys: set[tuple[str, str]] | None = None,
    half_life_days: float = 365.0,
    max_per_artist: int = 0,
    on_round: Callable[[dict], None] | None = None,
    new_artist_ratio: float = 0.5,
    exclude_live: bool = False,
    exclude_explicit: bool = False,
    min_year: int | None = None,
    max_year: int | None = None,
    max_track_minutes: float | None = None,
    bpm_min: int | None = None,
    bpm_max: int | None = None,
    exclude_genres: Sequence[str] | None = None,
    prefer_genres: Sequence[str] | None = None,
    sample_override: list[Track] | None = None,
    artist_sample_override: Sequence[str] | None = None,
) -> tuple[list[Track], dict[str, str], str | None, str | None]:
    """Ask the LLM for recommendations and resolve target_count tracks not in liked_tracks.

    Returns (selected_tracks, reasons_by_track_id, suggested_playlist_name,
    suggested_playlist_description).
    """
    liked_ids = {t.id for t in liked_tracks}
    liked_keys = {t.dedup_key for t in liked_tracks}
    liked_artists = {normalize_text(a) for t in liked_tracks for a in t.artists if a}
    new_quota = int(target_count * new_artist_ratio + 1e-9)
    known_quota = target_count - new_quota
    known_selected = 0
    rng = random.Random(seed) if seed is not None else None
    avoid_norm = {normalize_text(a) for a in avoid_artists or ()}
    excluded_ids = excluded_track_ids or set()
    excluded_keys = excluded_dedup_keys or set()

    selected: list[Track] = []
    reasons: dict[str, str] = {}
    selected_ids: set[str] = set()
    selected_keys: set[tuple[str, str]] = set()
    selected_artists: set[str] = set()
    tried_suggestions: list[Suggestion] = []
    tried_keys: set[tuple[str, str]] = set()
    playlist_name: str | None = None
    playlist_description: str | None = None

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
            vibe=vibe,
            avoid_artists=avoid_artists,
            half_life_days=half_life_days,
            max_per_artist=max_per_artist,
            new_artist_ratio=new_artist_ratio,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            exclude_genres=exclude_genres,
            prefer_genres=prefer_genres,
            sampled_tracks=sample_override,
            artist_sample_override=artist_sample_override,
        )
        response = suggest_fn(
            prompt, provider=provider, api_key=api_key, model=model, temperature=temperature
        )
        suggested_description = None
        if isinstance(response, tuple):
            if len(response) == 3:
                suggestions, suggested_name, suggested_description = response
            else:
                suggestions, suggested_name = response
        else:
            suggestions, suggested_name = response, None
        if playlist_name is None and suggested_name:
            playlist_name = suggested_name
        if playlist_description is None and suggested_description:
            playlist_description = suggested_description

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
                if suggestion.dedup_key not in tried_keys:
                    tried_keys.add(suggestion.dedup_key)
                    tried_suggestions.append(suggestion)
                continue
            if suggestion.dedup_key in liked_keys:
                entry["outcome"] = "liked"
                if suggestion.dedup_key not in tried_keys:
                    tried_keys.add(suggestion.dedup_key)
                    tried_suggestions.append(suggestion)
                continue
            if suggestion.dedup_key in excluded_keys:
                entry["outcome"] = "history"
                if suggestion.dedup_key not in tried_keys:
                    tried_keys.add(suggestion.dedup_key)
                    tried_suggestions.append(suggestion)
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

            filter_reason = None
            if exclude_live and is_live_title(track.name):
                filter_reason = "live recording"
            elif exclude_explicit and track.explicit:
                filter_reason = "explicit lyrics"
            elif (
                min_year is not None
                and track.release_year is not None
                and track.release_year < min_year
            ):
                filter_reason = f"released {track.release_year} (before {min_year})"
            elif (
                max_year is not None
                and track.release_year is not None
                and track.release_year > max_year
            ):
                filter_reason = f"released {track.release_year} (after {max_year})"
            elif (
                max_track_minutes is not None
                and track.duration_ms is not None
                and track.duration_ms > max_track_minutes * 60_000
            ):
                minutes = track.duration_ms / 60_000
                filter_reason = f"length {minutes:.1f}m exceeds {max_track_minutes:g}m"
            if filter_reason:
                entry["outcome"] = "filtered"
                entry["detail"] = filter_reason
                continue

            artist_key = normalize_text(track.primary_artist)
            if artist_key and artist_key in selected_artists:
                entry["outcome"] = "artist_cap"
                entry["detail"] = track.primary_artist
                continue
            is_known_artist = any(
                normalize_text(a) in liked_artists for a in track.artists
            )
            if is_known_artist and known_selected >= known_quota:
                entry["outcome"] = "known_artist_quota"
                continue

            entry["outcome"] = "selected"
            if is_known_artist:
                known_selected += 1
            if artist_key:
                selected_artists.add(artist_key)
            selected.append(track)
            selected_ids.add(track.id)
            selected_keys.add(track.dedup_key)
            if suggestion.reason:
                reasons[track.id] = suggestion.reason

        if on_round is not None:
            on_round({"round": round_num, "prompt": prompt, "suggestions": outcomes})

        if on_status:
            on_status(f"Matched {len(selected)}/{target_count} unique Spotify tracks so far.")

    return selected, reasons, playlist_name, playlist_description
