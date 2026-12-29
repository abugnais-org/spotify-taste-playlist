import io
import json
import random
import unittest
from urllib.error import HTTPError

from spotify_taste.models import Suggestion, Track
from spotify_taste.recommender import (
    _post_json,
    build_prompt,
    build_refine_prompt,
    call_gemini,
    call_openai,
    call_opencode,
    generate_unique_tracks,
    parse_recommendations,
    parse_refine_selection,
    request_suggestions,
    sample_artists,
    sample_tracks,
    select_liked_tracks,
)


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


class _RawResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_RawResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


class _FakeSearcher:
    def __init__(self, mapping: dict[tuple[str, str], Track]) -> None:
        self.mapping = mapping

    def search_track(self, title: str, artist: str, limit: int = 5) -> Track | None:
        return self.mapping.get((title, artist))


class RecommenderTest(unittest.TestCase):
    def test_parse_recommendations_handles_code_fences_and_dedups(self):
        raw = """```json
        {"known_artist_recommendations": [
            {"title": "Song A", "artist": "Artist 1", "reason": "matching synth feel"},
            {"title": "Song A (Remastered)", "artist": "Artist 1", "reason": "duplicate"},
            {"title": "Song B", "artist": "Artist 2", "reason": "similar tempo"}
        ], "new_artist_recommendations": []}
        ```"""
        parsed = parse_recommendations(raw)[0]
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].title, "Song A")
        self.assertEqual(parsed[1].title, "Song B")

    def test_sample_tracks_returns_random_fixed_size_sample(self):
        tracks = [Track(id=str(i), uri=f"u{i}", name=f"T{i}", artists=("A",)) for i in range(100)]
        sampled = sample_tracks(tracks, 5)
        self.assertEqual(len(sampled), 5)
        self.assertEqual(len({t.id for t in sampled}), 5)
        self.assertTrue(all(t in tracks for t in sampled))

    def test_sample_tracks_same_seed_reproducible(self):
        tracks = [Track(id=str(i), uri=f"u{i}", name=f"T{i}", artists=("A",)) for i in range(100)]
        first = sample_tracks(tracks, 5, rng=random.Random(42))
        second = sample_tracks(tracks, 5, rng=random.Random(42))
        self.assertEqual([t.id for t in first], [t.id for t in second])

    def test_sample_tracks_recency_bias(self):
        recent = [
            Track(
                id=f"r{i}",
                uri=f"u:r{i}",
                name=f"Recent {i}",
                artists=(f"Recent Artist {i}",),
                added_at="2026-12-01T00:00:00Z",
            )
            for i in range(10)
        ]
        old = [
            Track(
                id=f"o{i}",
                uri=f"u:o{i}",
                name=f"Old {i}",
                artists=(f"Old Artist {i}",),
                added_at="2016-01-01T00:00:00Z",
            )
            for i in range(90)
        ]
        sampled = sample_tracks(recent + old, 10, rng=random.Random(42))
        self.assertEqual(len(sampled), 10)
        self.assertGreaterEqual(sum(1 for t in sampled if t.id.startswith("r")), 9)

    def test_sample_tracks_explicit_artist_cap(self):
        band = [
            Track(id=f"b{i}", uri=f"u:b{i}", name=f"Band Song {i}", artists=("Band",))
            for i in range(50)
        ]
        others = [
            Track(id=f"u{i}", uri=f"u:u{i}", name=f"Other {i}", artists=(f"Artist {i}",))
            for i in range(50)
        ]
        sampled = sample_tracks(
            band + others, 10, rng=random.Random(1), max_per_artist=2
        )
        self.assertEqual(len(sampled), 10)
        self.assertLessEqual(sum(1 for t in sampled if t.primary_artist == "Band"), 2)

    def test_sample_tracks_auto_cap_and_fill(self):
        all_band = [
            Track(id=f"b{i}", uri=f"u:b{i}", name=f"Band Song {i}", artists=("Band",))
            for i in range(100)
        ]
        sampled = sample_tracks(all_band, 10, rng=random.Random(3))
        self.assertEqual(len(sampled), 10)

        others = [
            Track(id=f"u{i}", uri=f"u:u{i}", name=f"Other {i}", artists=(f"Artist {i}",))
            for i in range(50)
        ]
        sampled = sample_tracks(all_band[:50] + others, 10, rng=random.Random(3))
        self.assertEqual(len(sampled), 10)
        self.assertLessEqual(sum(1 for t in sampled if t.primary_artist == "Band"), 3)

    def test_sample_tracks_bad_dates_neutral(self):
        tracks = []
        for i in range(20):
            added_at = "" if i < 5 else "not-a-date" if i < 10 else "2024-06-01T00:00:00Z"
            tracks.append(
                Track(
                    id=f"t{i}",
                    uri=f"u:t{i}",
                    name=f"Song {i}",
                    artists=(f"Artist {i}",),
                    added_at=added_at,
                )
            )
        # Newest parsed date is 2024-06-01, so the fallback age is 2023-06-02
        # (exactly reference - 365 days, accounting for the 2024 leap year).
        explicit_365_day_old = [
            Track(
                id=t.id,
                uri=t.uri,
                name=t.name,
                artists=t.artists,
                added_at="2023-06-02T00:00:00Z" if i < 10 else t.added_at,
            )
            for i, t in enumerate(tracks)
        ]
        first = sample_tracks(tracks, 5, rng=random.Random(7))
        equivalent = sample_tracks(explicit_365_day_old, 5, rng=random.Random(7))
        self.assertEqual(
            [t.id for t in first],
            [t.id for t in equivalent],
            "Missing/garbage added_at must weight exactly like a 365-day-old date",
        )
        self.assertEqual(len(first), 5)
        self.assertEqual(len({t.id for t in first}), 5)

    def test_sample_tracks_half_life_zero_uniform(self):
        tracks = [
            Track(
                id=str(i),
                uri=f"u{i}",
                name=f"T{i}",
                artists=(f"Artist {i}",),
                added_at="2020-01-01T00:00:00Z" if i % 2 else "2026-01-01T00:00:00Z",
            )
            for i in range(100)
        ]
        undated = [
            Track(id=t.id, uri=t.uri, name=t.name, artists=t.artists, added_at="")
            for t in tracks
        ]
        zero_half_life = sample_tracks(tracks, 5, rng=random.Random(42), half_life_days=0)
        no_dates = sample_tracks(undated, 5, rng=random.Random(42))
        self.assertEqual(
            [t.id for t in zero_half_life],
            [t.id for t in no_dates],
            "half_life_days=0 must sample identically to uniform no-date sampling",
        )
        self.assertEqual(len(zero_half_life), 5)

    def test_build_prompt_vibe_and_avoid_sections(self):
        liked = [Track(id="1", uri="u1", name="Liked Song", artists=("Liked Artist",))]
        prompt = build_prompt(
            liked,
            3,
            vibe="running",
            avoid_artists=["Bad Artist", "Worse Artist"],
        )
        self.assertIn("VIBE: running", prompt)
        self.assertIn(
            "AVOID ARTISTS: Bad Artist, Worse Artist (do NOT recommend songs by them)",
            prompt,
        )

    def test_build_prompt_omits_vibe_and_avoid_by_default(self):
        liked = [Track(id="1", uri="u1", name="Liked Song", artists=("Liked Artist",))]
        prompt = build_prompt(liked, 3)
        self.assertNotIn("VIBE:", prompt)
        self.assertNotIn("AVOID ARTISTS:", prompt)

    def test_build_prompt_artist_mix_allows_liked_artists(self):
        liked = [Track(id="1", uri="u1", name="Liked Song", artists=("Queen",))]
        prompt = build_prompt(liked, 3)
        self.assertIn(
            "4. Artist mix: Put exactly 1 songs by artists found in LIKED ARTISTS "
            "in known_artist_recommendations, and exactly 2 songs by NEW artists "
            "not in LIKED ARTISTS in new_artist_recommendations.",
            prompt,
        )
        self.assertNotIn("encouraged", prompt)

    def test_generate_unique_tracks_allows_other_song_by_liked_artist(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Bohemian Rhapsody", artists=("Queen",))]
        search_map = {
            ("Don't Stop Me Now", "Queen"): Track(
                id="q2", uri="u:q2", name="Don't Stop Me Now", artists=("Queen",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Bohemian Rhapsody", "Queen", "already liked"),
                Suggestion("Don't Stop Me Now", "Queen", "another song by a liked artist"),
            ]

        selected, reasons, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            new_artist_ratio=0,
        )
        self.assertEqual([t.id for t in selected], ["q2"])
        self.assertEqual(reasons["q2"], "another song by a liked artist")

    def test_generate_unique_tracks_skips_avoided_artist(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Already Liked", artists=("Artist X",))]
        search_map = {
            ("Avoided Song", "Bad Artist"): Track(
                id="bad1", uri="u:bad1", name="Avoided Song", artists=("Bad Artist",)
            ),
            ("Fresh Song", "Good Artist"): Track(
                id="good1", uri="u:good1", name="Fresh Song", artists=("Good Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Avoided Song", "Bad Artist", "skip me"),
                Suggestion("Fresh Song", "Good Artist", "keep me"),
            ]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            avoid_artists=["Bad Artist"],
        )
        self.assertEqual([t.id for t in selected], ["good1"])

    def test_call_gemini_uses_temperature(self):
        captured = {}

        def fake_open(req, timeout=90):
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                {"candidates": [{"content": {"parts": [{"text": '{"recommendations": []}'}]}}]}
            )

        call_gemini("hi", api_key="k", model="m", temperature=0.5, opener=fake_open)
        self.assertEqual(captured["payload"]["generationConfig"]["temperature"], 0.5)

    def test_parse_recommendations_returns_playlist_name_and_description(self):
        raw = (
            '{"playlist_name": "Late Night Soul", '
            '"playlist_description": "Warm 70s soul for late drives.", '
            '"known_artist_recommendations": '
            '[{"title": "T", "artist": "A", "reason": "r"}], '
            '"new_artist_recommendations": []}'
        )
        suggestions, name, description = parse_recommendations(raw)
        self.assertEqual(name, "Late Night Soul")
        self.assertEqual(description, "Warm 70s soul for late drives.")
        self.assertEqual([(s.title, s.artist) for s in suggestions], [("T", "A")])

    def test_parse_recommendations_keeps_distinct_non_latin_titles(self):
        raw = (
            '{"known_artist_recommendations": ['
            '{"title": "夜に駆ける", "artist": "YOASOBI", "reason": "a"},'
            '{"title": "群青", "artist": "YOASOBI", "reason": "b"}'
            '], "new_artist_recommendations": []}'
        )
        parsed = parse_recommendations(raw)[0]
        self.assertEqual([s.title for s in parsed], ["夜に駆ける", "群青"])

    def test_post_json_invalid_json_becomes_runtime_error(self):
        def fake_open(req, timeout=90):
            return _RawResponse(b"<html>not json</html>")

        with self.assertRaises(RuntimeError) as ctx:
            _post_json(
                "https://example.test",
                {"x": 1},
                {},
                provider_label="Gemini",
                opener=fake_open,
            )
        self.assertIn("Gemini returned invalid JSON", str(ctx.exception))

    def test_call_gemini_malformed_candidates_becomes_runtime_error(self):
        def fake_open(req, timeout=90):
            return _FakeResponse({"candidates": [None]})

        with self.assertRaises(RuntimeError) as ctx:
            call_gemini("hi", api_key="k", model="m", opener=fake_open)
        self.assertIn("Gemini returned no candidates", str(ctx.exception))

    def test_call_openai_malformed_choices_becomes_runtime_error(self):
        def fake_open(req, timeout=90):
            return _FakeResponse({"choices": [None]})

        with self.assertRaises(RuntimeError) as ctx:
            call_openai("hi", api_key="k", model="m", opener=fake_open)
        self.assertIn("OpenAI returned no choices", str(ctx.exception))

    def test_parse_recommendations_merges_known_and_new_artist_arrays(self):
        raw = (
            '{"playlist_name": "Mix", "playlist_description": "Desc.", '
            '"known_artist_recommendations": ['
            '{"id": 1, "title": "Known Song", "artist": "Known Artist", "reason": "a"}], '
            '"new_artist_recommendations": ['
            '{"id": 1, "title": "New Song", "artist": "New Artist", "reason": "b"}]}'
        )
        suggestions, name, description = parse_recommendations(raw)
        self.assertEqual(name, "Mix")
        self.assertEqual(description, "Desc.")
        self.assertEqual(
            [(s.title, s.artist) for s in suggestions],
            [("Known Song", "Known Artist"), ("New Song", "New Artist")],
        )

    def test_parse_recommendations_name_and_description_optional(self):
        suggestions, name, description = parse_recommendations(
            '{"known_artist_recommendations": [{"title": "T", "artist": "A"}], '
            '"new_artist_recommendations": []}'
        )
        self.assertIsNone(name)
        self.assertIsNone(description)
        self.assertEqual(len(suggestions), 1)

    def test_build_prompt_requests_playlist_name_schema(self):
        prompt = build_prompt(
            [Track(id="1", uri="u1", name="Song", artists=("Artist",))], 3
        )
        self.assertIn('"playlist_name": "Short catchy name (no dates)"', prompt)
        self.assertIn(
            '"playlist_description": "One sentence capturing the mood/sound (no dates)"',
            prompt,
        )
        self.assertIn('"known_artist_recommendations": [', prompt)
        self.assertIn('"new_artist_recommendations": [', prompt)
        self.assertNotIn("is_new_artist", prompt)
        self.assertIn("OUTPUT FORMAT (valid JSON only, no markdown fences):", prompt)
        self.assertIn(
            "including alternate editions/remasters and Liked Songs not shown in the sample below",
            prompt,
        )
        self.assertIn(
            "LIKED SONGS SAMPLE (DO NOT RECOMMEND ANY LIKED SONG):", prompt
        )

    def test_build_prompt_lists_used_artists(self):
        liked = [Track(id="1", uri="u1", name="Song", artists=("Artist",))]
        prompt = build_prompt(liked, 3, used_artists=["Adele", "Oasis"])
        self.assertIn(
            "ARTISTS ALREADY USED (DO NOT RECOMMEND ANY SONG BY THESE ARTISTS):\n"
            "- Adele\n- Oasis",
            prompt,
        )
        self.assertIn("artist already selected", prompt)

    def test_generate_unique_tracks_prompts_used_artists_in_later_rounds(self):
        liked = [
            Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))
        ]
        search_map = {
            ("Fresh One", "Fresh Artist One"): Track(
                id="f1", uri="u:f1", name="Fresh One", artists=("Fresh Artist One",)
            ),
            ("Fresh Two", "Fresh Artist Two"): Track(
                id="f2", uri="u:f2", name="Fresh Two", artists=("Fresh Artist Two",)
            ),
        }
        prompts = []
        rounds = [
            [
                Suggestion("Liked Song", "Liked Artist", "liked"),
                Suggestion("Fresh One", "Fresh Artist One", "new"),
            ],
            [
                Suggestion("Fresh Two", "Fresh Artist Two", "new"),
            ],
        ]
        idx = 0

        def fake_suggest(prompt, **kwargs):
            nonlocal idx
            prompts.append(prompt)
            result = rounds[idx]
            idx += 1
            return result

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=2,
            suggest_fn=fake_suggest,
            new_artist_ratio=1,
        )
        self.assertEqual([t.id for t in selected], ["f1", "f2"])
        self.assertEqual(len(prompts), 2)
        self.assertIn(
            "ARTISTS ALREADY USED (DO NOT RECOMMEND ANY SONG BY THESE ARTISTS):\n"
            "- Fresh Artist One",
            prompts[1],
        )

    def test_build_refine_prompt_lists_all_liked_songs(self):
        liked = [
            Track(id="1", uri="u1", name="First Song", artists=("Artist One",)),
            Track(id="2", uri="u2", name="Second Song", artists=("Artist Two",)),
        ]
        prompt = build_refine_prompt(
            liked,
            limit=5,
            vibe="running",
            prefer_genres=["rock"],
            exclude_genres=["rap"],
        )
        self.assertIn("VIBE: running", prompt)
        self.assertIn("PRIORITIZE GENRES: rock", prompt)
        self.assertIn("EXCLUDE GENRES: rap", prompt)
        self.assertIn("up to 5 songs", prompt)
        self.assertIn("up to 25 artists", prompt)
        self.assertIn("keep_artists", prompt)
        self.assertIn("1. Artist One - First Song", prompt)
        self.assertIn("2. Artist Two - Second Song", prompt)
        self.assertIn("LIKED ARTISTS:\n1. Artist One\n2. Artist Two", prompt)

    def test_parse_refine_selection_reads_tracks_and_artists(self):
        raw = (
            '```json\n{"keep_ids": [2, "3", 2, 99, "x"], '
            '"keep_artists": [3, "1", 3, 0, 50]}\n```'
        )
        self.assertEqual(
            parse_refine_selection(raw, max_id=4, max_artist_id=3),
            ([2, 3], [3, 1]),
        )
        self.assertEqual(
            parse_refine_selection(
                '{"keep_ids": [1]}', max_id=2, max_artist_id=2
            ),
            ([1], []),
        )
        with self.assertRaises(RuntimeError):
            parse_refine_selection("not json", max_id=2, max_artist_id=2)

    def test_select_liked_tracks_uses_llm_ids_and_limit(self):
        liked = [
            Track(id="1", uri="u1", name="One", artists=("A1",)),
            Track(id="2", uri="u2", name="Two", artists=("A2",)),
            Track(id="3", uri="u3", name="Three", artists=("A3",)),
        ]
        captured = {}

        def fake_open(req, timeout=90):
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"keep_ids": [3, 1, 2], '
                                    '"keep_artists": [2, 1, 3]}'
                                )
                            }
                        }
                    ]
                }
            )

        selected, artists = select_liked_tracks(
            liked,
            limit=2,
            artist_limit=2,
            provider="opencode",
            api_key="k",
            model="deepseek-v4.1-flash",
            vibe="running",
            opener=fake_open,
        )
        self.assertEqual([t.id for t in selected], ["3", "1"])
        self.assertEqual(artists, ["A2", "A1"])
        prompt = captured["payload"]["messages"][-1]["content"]
        self.assertIn("VIBE: running", prompt)
        self.assertIn("3. A3 - Three", prompt)
        self.assertIn("LIKED ARTISTS:\n1. A1\n2. A2\n3. A3", prompt)

    def test_build_prompt_uses_sampled_tracks_override(self):
        liked = [
            Track(id="1", uri="u1", name="Curated Song", artists=("Curated Artist",)),
            Track(id="2", uri="u2", name="Other Song", artists=("Other Artist",)),
        ]
        prompt = build_prompt(liked, 3, sampled_tracks=[liked[0]])
        self.assertIn("- Curated Artist (1): Curated Song", prompt)
        self.assertNotIn("Other Song", prompt)

    def test_build_prompt_uses_artist_sample_override(self):
        liked = [
            Track(id="1", uri="u1", name="One", artists=("Artist A",)),
            Track(id="2", uri="u2", name="Two", artists=("Artist B",)),
        ]
        prompt = build_prompt(
            liked,
            3,
            sampled_tracks=liked,
            artist_sample_override=["Artist B"],
        )
        artists_section = prompt.split("LIKED ARTISTS SAMPLE:\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(artists_section, "- Artist B (1)")

    def test_build_prompt_includes_preferred_genres_rule(self):
        prompt = build_prompt(
            [Track(id="1", uri="u1", name="Song", artists=("Artist",))],
            3,
            prefer_genres=["rock", "metal", "soul"],
        )
        self.assertIn(
            "PRIORITIZE GENRES: rock, metal, soul (also welcome: related subgenres)",
            prompt,
        )
        self.assertNotIn(
            "PRIORITIZE GENRES:",
            build_prompt(
                [Track(id="1", uri="u1", name="Song", artists=("Artist",))], 3
            ),
        )

    def test_build_prompt_includes_excluded_genres_rule(self):
        prompt = build_prompt(
            [Track(id="1", uri="u1", name="Song", artists=("Artist",))],
            3,
            exclude_genres=["rap", "hip-hop"],
        )
        self.assertIn(
            "EXCLUDE GENRES: rap, hip-hop "
            "(ignore any rap, hip-hop tracks present in the user's Liked Songs "
            "when choosing mood and sound)",
            prompt,
        )
        self.assertNotIn(
            "EXCLUDE GENRES:",
            build_prompt(
                [Track(id="1", uri="u1", name="Song", artists=("Artist",))], 3
            ),
        )

    def test_sample_artists_is_seeded_and_bounded(self):
        tracks = []
        for i in range(60):
            artist = f"Artist {i % 40}"
            count = 3 if i % 10 == 0 else 1
            for j in range(count):
                tracks.append(
                    Track(
                        id=f"{i}-{j}",
                        uri=f"u:{i}-{j}",
                        name=f"Song {i}-{j}",
                        artists=(artist,),
                    )
                )
        first = sample_artists(tracks, 10, rng=random.Random(42))
        second = sample_artists(tracks, 10, rng=random.Random(42))
        self.assertEqual(first, second)
        self.assertEqual(len(first), 10)
        self.assertEqual(len(set(first)), 10)
        self.assertTrue(all(a.startswith("Artist ") for a in first))

    def test_build_prompt_samples_artists_with_counts_and_groups_songs(self):
        tracks = [
            Track(id="1", uri="u1", name="Liked 1", artists=("Queen",)),
            Track(id="2", uri="u2", name="Liked 2", artists=("Queen",)),
            Track(id="3", uri="u3", name="Liked 3", artists=("Fairuz",)),
        ]
        prompt = build_prompt(tracks, 3, rng=random.Random(1))
        self.assertIn("LIKED ARTISTS SAMPLE:", prompt)
        self.assertIn("LIKED SONGS SAMPLE (DO NOT RECOMMEND ANY LIKED SONG):", prompt)
        self.assertIn("- Queen (2)", prompt)
        self.assertIn("- Queen (2): Liked 1; Liked 2", prompt)
        self.assertIn("- Fairuz (1): Liked 3", prompt)

    def test_build_prompt_requests_balanced_known_and_new_artists(self):
        prompt = build_prompt(
            [Track(id="1", uri="u1", name="Song", artists=("Artist",))], 20
        )
        self.assertIn(
            "4. Artist mix: Put exactly 10 songs by artists found in LIKED ARTISTS "
            "in known_artist_recommendations, and exactly 10 songs by NEW artists "
            "not in LIKED ARTISTS in new_artist_recommendations.",
            prompt,
        )

    def test_build_prompt_includes_bpm_range(self):
        liked = [Track(id="1", uri="u1", name="Song", artists=("Artist",))]
        both = build_prompt(liked, 3, bpm_min=90, bpm_max=120)
        self.assertIn("aim for songs around 90-120 BPM", both)
        only_min = build_prompt(liked, 3, bpm_min=100)
        self.assertIn("aim for songs at or above roughly 100 BPM", only_min)
        only_max = build_prompt(liked, 3, bpm_max=120)
        self.assertIn("aim for songs at or below roughly 120 BPM", only_max)
        self.assertNotIn("TEMPO:", build_prompt(liked, 3))

    def test_build_prompt_uses_custom_new_artist_ratio(self):
        prompt = build_prompt(
            [Track(id="1", uri="u1", name="Song", artists=("Artist",))],
            20,
            new_artist_ratio=0.7,
        )
        self.assertIn(
            "4. Artist mix: Put exactly 6 songs by artists found in LIKED ARTISTS "
            "in known_artist_recommendations, and exactly 14 songs by NEW artists "
            "not in LIKED ARTISTS in new_artist_recommendations.",
            prompt,
        )

    def test_call_opencode_uses_go_endpoint_headers_and_model(self):
        captured = {}

        def fake_open(req, timeout=90):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                {"choices": [{"message": {"content": '{"recommendations": []}'}}]}
            )

        out = call_opencode(
            "hi",
            api_key="oc-test-key",
            model="deepseek-v4.1-flash",
            opener=fake_open,
            temperature=0.5,
        )

        self.assertEqual(out, '{"recommendations": []}')
        self.assertEqual(
            captured["url"],
            "https://opencode.ai/inference/go/openai/v1/chat/completions",
        )
        self.assertEqual(captured["headers"]["authorization"], "Bearer oc-test-key")
        self.assertIn("spotify-taste-playlist", captured["headers"]["user-agent"])
        self.assertTrue(captured["headers"]["x-opencode-session"])
        self.assertEqual(captured["payload"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(captured["payload"]["temperature"], 0.5)
        self.assertEqual(captured["payload"]["response_format"], {"type": "json_object"})
        self.assertEqual(captured["payload"]["messages"][1]["content"], "hi")

    def test_request_suggestions_routes_opencode(self):
        def fake_open(req, timeout=90):
            self.assertTrue(req.full_url.startswith("https://opencode.ai/inference/go/"))
            return _FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": '{"playlist_name": "Test Mix", "known_artist_recommendations": [{"title": "T", "artist": "A", "reason": "r"}], "new_artist_recommendations": []}'
                            }
                        }
                    ]
                }
            )

        suggestions, playlist_name, _ = request_suggestions(
            "hi",
            provider="opencode",
            api_key="oc-test-key",
            model="deepseek-v4.1-flash",
            opener=fake_open,
        )
        self.assertEqual([(s.title, s.artist) for s in suggestions], [("T", "A")])
        self.assertEqual(playlist_name, "Test Mix")

    def test_post_json_retries_503_then_succeeds(self):
        calls = []
        sleeps = []

        def flaky_open(req, timeout=90):
            calls.append(req)
            if len(calls) <= 2:
                raise HTTPError(
                    req.full_url, 503, "Unavailable", None, io.BytesIO(b'{"error": "busy"}')
                )
            return _FakeResponse({"ok": True})

        result = _post_json(
            "https://example.test",
            {"x": 1},
            {},
            provider_label="Gemini",
            opener=flaky_open,
            sleep_fn=sleeps.append,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_post_json_does_not_retry_400(self):
        calls = []
        sleeps = []

        def failing_open(req, timeout=90):
            calls.append(req)
            raise HTTPError(
                req.full_url, 400, "Bad Request", None, io.BytesIO(b'{"error": "bad"}')
            )

        with self.assertRaises(RuntimeError):
            _post_json(
                "https://example.test",
                {"x": 1},
                {},
                provider_label="Gemini",
                opener=failing_open,
                sleep_fn=sleeps.append,
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_post_json_timeout_becomes_network_error(self):
        calls = []
        sleeps = []

        def timing_out_open(req, timeout=90):
            calls.append(req)
            raise TimeoutError("timed out")

        with self.assertRaises(RuntimeError) as ctx:
            _post_json(
                "https://example.test",
                {"x": 1},
                {},
                provider_label="Gemini",
                opener=timing_out_open,
                sleep_fn=sleeps.append,
            )

        self.assertIn("Network error contacting Gemini API: timed out", str(ctx.exception))
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_call_gemini_uses_header_key(self):
        captured: dict = {}

        def fake_open(req, timeout=90):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _FakeResponse(
                {"candidates": [{"content": {"parts": [{"text": '{"recommendations": []}'}]}}]}
            )

        out = call_gemini("hi", api_key="gem-key", model="gemini-3.5-flash", opener=fake_open)
        self.assertEqual(out, '{"recommendations": []}')
        self.assertNotIn("gem-key", captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"], "gem-key")

    def test_call_openai_uses_bearer_token(self):
        captured: dict = {}

        def fake_open(req, timeout=90):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _FakeResponse(
                {"choices": [{"message": {"content": '{"recommendations": []}'}}]}
            )

        out = call_openai("hi", api_key="oa-key", model="gpt-6.2-sol", opener=fake_open)
        self.assertEqual(out, '{"recommendations": []}')
        self.assertEqual(captured["headers"]["authorization"], "Bearer oa-key")

    def test_generate_unique_tracks_skips_excluded_remaster_variant(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Already Liked", artists=("Artist X",))]
        search_map = {
            ("Excluded Song (Remastered)", "Art"): Track(
                id="ex1", uri="u:ex1", name="Excluded Song", artists=("Art",)
            ),
            ("Fresh Song", "Good Artist"): Track(
                id="good1", uri="u:good1", name="Fresh Song", artists=("Good Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Excluded Song (Remastered)", "Art", "old pick"),
                Suggestion("Fresh Song", "Good Artist", "new pick"),
            ]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            excluded_track_ids={"ex1"},
            excluded_dedup_keys={("excluded song", "art")},
        )
        self.assertEqual([t.id for t in selected], ["good1"])

    def test_generate_unique_tracks_skips_avoided_featured_artist(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Already Liked", artists=("Artist X",))]
        search_map = {
            ("Featured Song", "Good Artist feat. Bad Artist"): Track(
                id="bad1",
                uri="u:bad1",
                name="Featured Song",
                artists=("Good Artist", "Bad Artist"),
            ),
            ("Fresh Song", "Good Artist"): Track(
                id="good1", uri="u:good1", name="Fresh Song", artists=("Good Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Featured Song", "Good Artist feat. Bad Artist", "skip me"),
                Suggestion("Fresh Song", "Good Artist", "keep me"),
            ]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            avoid_artists=["Bad Artist"],
        )
        self.assertEqual([t.id for t in selected], ["good1"])

    def test_generate_unique_tracks_skips_resolved_secondary_avoided_artist(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Already Liked", artists=("Artist X",))]
        search_map = {
            ("Collab Song", "Good Artist"): Track(
                id="bad1",
                uri="u:bad1",
                name="Collab Song",
                artists=("Good Artist", "Bad Artist"),
            ),
            ("Fresh Song", "Good Artist"): Track(
                id="good1", uri="u:good1", name="Fresh Song", artists=("Good Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Collab Song", "Good Artist", "skip me"),
                Suggestion("Fresh Song", "Good Artist", "keep me"),
            ]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            avoid_artists=["Bad Artist"],
        )
        self.assertEqual([t.id for t in selected], ["good1"])

    def test_generate_unique_tracks_caps_known_artist_songs_at_half(self):
        known_artists = ["Queen", "David Bowie", "Elton John"]
        liked = [
            Track(id=f"l{i}", uri=f"u:l{i}", name=f"Liked {i}", artists=(artist,))
            for i, artist in enumerate(known_artists)
        ]
        search_map = {}
        for i, artist in enumerate(known_artists):
            search_map[(f"Known {i}", artist)] = Track(
                id=f"k{i}", uri=f"u:k{i}", name=f"Known {i}", artists=(artist,)
            )
            search_map[(f"New {i}", f"New Artist {i}")] = Track(
                id=f"n{i}",
                uri=f"u:n{i}",
                name=f"New {i}",
                artists=(f"New Artist {i}",),
            )

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion(f"Known {i}", artist, "known artist")
                for i, artist in enumerate(known_artists)
            ] + [
                Suggestion(f"New {i}", f"New Artist {i}", "new artist") for i in range(3)
            ]

        events = []
        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=4,
            suggest_fn=fake_suggest,
            on_round=events.append,
        )

        self.assertEqual([t.id for t in selected], ["k0", "k1", "n0", "n1"])
        outcomes = {s["title"]: s["outcome"] for s in events[0]["suggestions"]}
        self.assertEqual(outcomes["Known 2"], "known_artist_quota")

    def test_generate_unique_tracks_caps_one_song_per_primary_artist(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        search_map = {
            ("Same 1", "Same Artist"): Track(
                id="s1", uri="u:s1", name="Same 1", artists=("Same Artist",)
            ),
            ("Same 2", "Same Artist"): Track(
                id="s2", uri="u:s2", name="Same 2", artists=("Same Artist",)
            ),
            ("Other", "Other Artist"): Track(
                id="o1", uri="u:o1", name="Other", artists=("Other Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion("Same 1", "Same Artist", "first"),
                Suggestion("Same 2", "Same Artist", "second"),
                Suggestion("Other", "Other Artist", "other"),
            ]

        events = []
        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=2,
            suggest_fn=fake_suggest,
            new_artist_ratio=1,
            on_round=events.append,
        )
        self.assertEqual([t.id for t in selected], ["s1", "o1"])
        outcomes = {
            s["title"]: (s["outcome"], s["detail"])
            for s in events[0]["suggestions"]
        }
        self.assertEqual(outcomes["Same 2"], ("artist_cap", "Same Artist"))

    def test_generate_unique_tracks_excludes_rejected_liked_and_history_next_round(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        search_map = {
            ("Fresh Song", "Fresh Artist"): Track(
                id="f1", uri="u:f1", name="Fresh Song", artists=("Fresh Artist",)
            ),
        }
        rounds = [
            [
                Suggestion("Liked Song", "Liked Artist", "dup"),
                Suggestion("Old Song", "Old Artist", "history"),
            ],
            [Suggestion("Fresh Song", "Fresh Artist", "new")],
        ]
        captured_prompts = []

        def fake_suggest(prompt, **kwargs):
            captured_prompts.append(prompt)
            return rounds[len(captured_prompts) - 1]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            excluded_dedup_keys={("old song", "old artist")},
        )
        self.assertEqual(len(captured_prompts), 2)
        self.assertIn("- Liked Artist - Liked Song", captured_prompts[1])
        self.assertIn("- Old Artist - Old Song", captured_prompts[1])
        self.assertEqual([t.id for t in selected], ["f1"])

    def test_generate_unique_tracks_captures_playlist_name_and_description(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        search_map = {
            ("Fresh Song", "Fresh Artist"): Track(
                id="f1", uri="u:f1", name="Fresh Song", artists=("Fresh Artist",)
            ),
        }

        def fake_suggest(prompt, **kwargs):
            return (
                [Suggestion("Fresh Song", "Fresh Artist", "fits the vibe")],
                "Midnight Finds",
                "Late-night soul and mellow rap.",
            )

        selected, reasons, playlist_name, playlist_description = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
        )
        self.assertEqual([t.id for t in selected], ["f1"])
        self.assertEqual(reasons["f1"], "fits the vibe")
        self.assertEqual(playlist_name, "Midnight Finds")
        self.assertEqual(playlist_description, "Late-night soul and mellow rap.")

    def test_generate_unique_tracks_respects_new_artist_ratio(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Queen",))]
        search_map = {}
        for i in range(4):
            search_map[(f"Known {i}", "Queen")] = Track(
                id=f"k{i}", uri=f"u:k{i}", name=f"Known {i}", artists=("Queen",)
            )
            search_map[(f"New {i}", f"New Artist {i}")] = Track(
                id=f"n{i}", uri=f"u:n{i}", name=f"New {i}", artists=(f"New Artist {i}",)
            )

        def fake_suggest(prompt, **kwargs):
            return [Suggestion(f"Known {i}", "Queen", "known") for i in range(4)] + [
                Suggestion(f"New {i}", f"New Artist {i}", "new") for i in range(4)
            ]

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=4,
            suggest_fn=fake_suggest,
            new_artist_ratio=0.75,
        )
        self.assertEqual([t.id for t in selected], ["k0", "n0", "n1", "n2"])

    def test_prompt_and_selection_use_same_new_artist_rounding(self):
        liked = [
            Track(id=f"l{i}", uri=f"u:l{i}", name=f"Liked {i}", artists=(f"Known {i}",))
            for i in range(5)
        ]
        search_map = {}
        suggestions = []
        for i in range(5):
            search_map[(f"New Song {i}", f"New {i}")] = Track(
                id=f"n{i}", uri=f"u:n{i}", name=f"New Song {i}", artists=(f"New {i}",)
            )
            search_map[(f"Known Song {i}", f"Known {i}")] = Track(
                id=f"k{i}", uri=f"u:k{i}", name=f"Known Song {i}", artists=(f"Known {i}",)
            )
            suggestions.append(Suggestion(f"Known Song {i}", f"Known {i}", "known"))
        for i in range(5):
            suggestions.append(Suggestion(f"New Song {i}", f"New {i}", "new"))

        captured_prompts = []

        def fake_suggest(prompt, **kwargs):
            captured_prompts.append(prompt)
            return suggestions

        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=5,
            suggest_fn=fake_suggest,
            new_artist_ratio=0.5,
        )
        self.assertIn(
            "Put exactly 17 songs by artists found in LIKED ARTISTS", captured_prompts[0]
        )
        self.assertIn(
            "exactly 18 songs by NEW artists not in LIKED ARTISTS", captured_prompts[0]
        )
        self.assertEqual([t.id for t in selected if t.id.startswith("k")], ["k0", "k1"])
        self.assertEqual(
            [t.id for t in selected if t.id.startswith("n")], ["n0", "n1", "n2"]
        )

    def test_generate_unique_tracks_caps_new_artist_quota(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked", artists=("Liked Artist",))]
        search_map = {
            (f"New Song {i}", f"New Artist {i}"): Track(
                id=f"n{i}", uri=f"u:n{i}", name=f"New Song {i}", artists=(f"New Artist {i}",)
            )
            for i in range(4)
        }

        def fake_suggest(prompt, **kwargs):
            return [
                Suggestion(f"New Song {i}", f"New Artist {i}", "new") for i in range(4)
            ]

        events = []
        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=2,
            suggest_fn=fake_suggest,
            new_artist_ratio=0.5,
            on_round=events.append,
        )
        self.assertEqual([t.id for t in selected], ["n0"])
        outcomes = [s["outcome"] for s in events[0]["suggestions"]]
        self.assertEqual(outcomes, ["selected", "new_artist_quota", "new_artist_quota", "new_artist_quota"])

    def test_generate_unique_tracks_applies_track_filters(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        candidates = {
            ("Live Track - Live", "New A"): {"id": "live", "name": "Live Track - Live"},
            ("Old Track", "New C"): {"id": "old", "name": "Old Track", "release_year": 1990},
            ("Future Track", "New D"): {"id": "future", "name": "Future Track", "release_year": 2024},
            ("Good Track", "New F"): {
                "id": "good",
                "name": "Good Track",
                "release_year": 2010,
            },
        }
        search_map = {
            key: Track(uri=f"u:{v['id']}", artists=(key[1],), **{k: v for k, v in v.items() if k != "id"}, id=v["id"])
            for key, v in candidates.items()
        }

        def fake_suggest(prompt, **kwargs):
            return [Suggestion(title, artist, "candidate") for title, artist in candidates]

        events = []
        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=1,
            suggest_fn=fake_suggest,
            new_artist_ratio=1,
            exclude_live=True,
            min_year=2000,
            max_year=2020,
            on_round=events.append,
        )
        self.assertEqual([t.id for t in selected], ["good"])
        details = {s["title"]: (s["outcome"], s["detail"]) for s in events[0]["suggestions"]}
        self.assertEqual(details["Live Track - Live"], ("filtered", "live recording"))
        self.assertEqual(details["Old Track"], ("filtered", "released 1990 (before 2000)"))
        self.assertEqual(details["Future Track"], ("filtered", "released 2024 (after 2020)"))
        self.assertEqual(details["Good Track"], ("selected", ""))

    def test_generate_unique_tracks_asks_larger_overfetch_batch(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        prompts = []

        def empty_suggest(prompt, **kwargs):
            prompts.append(prompt)
            return []

        generate_unique_tracks(
            liked,
            _FakeSearcher({}),
            provider="opencode",
            api_key="k",
            model="m",
            target_count=20,
            suggest_fn=empty_suggest,
        )

        self.assertEqual(len(prompts), 3)
        self.assertTrue(all("EXACTLY 50 real songs" in p for p in prompts))

    def test_generate_unique_tracks_emits_round_outcomes(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]
        search_map = {
            ("Fresh Song", "Fresh Artist"): Track(
                id="f1", uri="u:f1", name="Fresh Song", artists=("Fresh Artist",)
            ),
            ("Other Song", "Other Artist"): Track(
                id="f2", uri="u:f2", name="Other Song", artists=("Other Artist",)
            ),
        }
        rounds = [
            [
                Suggestion("Liked Song", "Liked Artist", "dup"),
                Suggestion("Avoided Song", "Bad Artist", "skip"),
                Suggestion("Old Song", "Old Artist", "history"),
                Suggestion("Ghost Song", "Ghost Artist", "missing"),
                Suggestion("Fresh Song", "Fresh Artist", "keep"),
            ],
            [
                Suggestion("Fresh Song", "Fresh Artist", "again"),
                Suggestion("Other Song", "Other Artist", "keep too"),
            ],
        ]
        call_idx = 0
        prompts_seen = []

        def fake_suggest(prompt, **kwargs):
            nonlocal call_idx
            prompts_seen.append(prompt)
            res = rounds[call_idx]
            call_idx += 1
            return res

        events = []
        selected, _, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=2,
            suggest_fn=fake_suggest,
            avoid_artists=["Bad Artist"],
            excluded_dedup_keys={("old song", "old artist")},
            new_artist_ratio=1,
            on_round=events.append,
        )

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["prompt"], prompts_seen[0])
        self.assertEqual(events[1]["prompt"], prompts_seen[1])
        outcomes = {s["title"]: s["outcome"] for s in events[0]["suggestions"]}
        self.assertEqual(
            outcomes,
            {
                "Liked Song": "liked",
                "Avoided Song": "avoided",
                "Old Song": "history",
                "Ghost Song": "not_on_spotify",
                "Fresh Song": "selected",
            },
        )
        self.assertEqual(events[1]["suggestions"][0]["outcome"], "already_tried")
        self.assertEqual(events[1]["suggestions"][1]["outcome"], "selected")
        self.assertEqual([t.id for t in selected], ["f1", "f2"])

    def test_generate_unique_tracks_no_event_on_failed_round(self):
        liked = [Track(id="l1", uri="u:l1", name="Liked Song", artists=("Liked Artist",))]

        def failing_suggest(prompt, **kwargs):
            raise RuntimeError("LLM down")

        events = []
        with self.assertRaises(RuntimeError):
            generate_unique_tracks(
                liked,
                _FakeSearcher({}),
                provider="gemini",
                api_key="k",
                model="m",
                suggest_fn=failing_suggest,
                on_round=events.append,
            )
        self.assertEqual(events, [])

    def test_generate_unique_tracks_filters_liked_and_refills(self):
        liked = [Track(id="liked1", uri="u:liked1", name="Already Liked", artists=("Artist X",))]
        search_map = {
            ("Already Liked (Remastered)", "Artist X"): Track(
                id="liked_alt", uri="u:liked_alt", name="Already Liked (Remastered)", artists=("Artist X",)
            ),
            ("Fresh 1", "New A"): Track(id="n1", uri="u:n1", name="Fresh 1", artists=("New A",)),
            ("Fresh 2", "New B"): Track(id="n2", uri="u:n2", name="Fresh 2", artists=("New B",)),
            ("Fresh 3", "New C"): Track(id="n3", uri="u:n3", name="Fresh 3", artists=("New C",)),
        }
        rounds = [
            [
                Suggestion("Already Liked (Remastered)", "Artist X", "skip me"),
                Suggestion("Not On Spotify", "Ghost", "missing"),
                Suggestion("Fresh 1", "New A", "good vibe"),
                Suggestion("Fresh 2", "New B", "great bass"),
            ],
            [
                Suggestion("Fresh 1", "New A", "dup"),
                Suggestion("Fresh 3", "New C", "nice drums"),
            ],
        ]
        call_idx = 0

        def fake_suggest(prompt, **kwargs):
            nonlocal call_idx
            res = rounds[call_idx]
            call_idx += 1
            return res

        selected, reasons, _, _ = generate_unique_tracks(
            liked,
            _FakeSearcher(search_map),
            provider="gemini",
            api_key="k",
            model="m",
            target_count=3,
            suggest_fn=fake_suggest,
            new_artist_ratio=1,
        )
        self.assertEqual([t.id for t in selected], ["n1", "n2", "n3"])
        self.assertEqual(reasons["n1"], "good vibe")
        self.assertEqual(reasons["n3"], "nice drums")
        self.assertEqual(call_idx, 2)


if __name__ == "__main__":
    unittest.main()
