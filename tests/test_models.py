import unittest

from spotify_taste.models import Suggestion, Track, normalize_title


class ModelsTest(unittest.TestCase):
    def test_normalize_title_strips_edition_and_feat(self):
        self.assertEqual(normalize_title("Dreams (2004 Remaster)"), "dreams")
        self.assertEqual(normalize_title("Dreams - Remastered 2004"), "dreams")
        self.assertEqual(normalize_title("Dreams - 2004 Remaster"), "dreams")
        self.assertEqual(normalize_title("Iron Man - 2009 Remaster"), "iron man")
        self.assertEqual(normalize_title("Song - 2011 Remastered Version"), "song")
        self.assertEqual(normalize_title("Midnight City (feat. Someone)"), "midnight city")
        self.assertEqual(normalize_title("Song Title ft. Guest"), "song title")

    def test_dedup_key_matches_remaster_variants(self):
        original = Track(id="1", uri="spotify:track:1", name="Dreams", artists=("Fleetwood Mac",))
        remaster = Track(
            id="2",
            uri="spotify:track:2",
            name="Dreams (2004 Remaster)",
            artists=("Fleetwood Mac",),
        )
        suggestion = Suggestion(title="Dreams - Remastered", artist="Fleetwood Mac")
        self.assertEqual(original.dedup_key, remaster.dedup_key)
        self.assertEqual(original.dedup_key, suggestion.dedup_key)

    def test_dedup_key_matches_year_first_remaster(self):
        liked = Track(
            id="1",
            uri="spotify:track:1",
            name="Iron Man - 2009 Remaster",
            artists=("Black Sabbath",),
        )
        resolved = Track(
            id="2",
            uri="spotify:track:2",
            name="Iron Man (2012 Remaster)",
            artists=("Black Sabbath",),
        )
        self.assertEqual(liked.dedup_key, resolved.dedup_key)

    def test_normalize_text_keeps_non_latin_scripts_and_symbols(self):
        self.assertEqual(normalize_title("夜に駆ける"), "夜に駆ける")
        self.assertNotEqual(normalize_title("夜に駆ける"), normalize_title("群青"))
        self.assertEqual(normalize_title("!!!"), "!!!")
        self.assertNotEqual(normalize_title("!!!"), normalize_title("???"))
        self.assertEqual(normalize_title("SIGUE ＡＤＥＬＡＮＴＥ"), "sigue adelante")

    def test_display_formats_multiple_artists(self):
        track = Track(
            id="1",
            uri="spotify:track:1",
            name="Get Lucky",
            artists=("Daft Punk", "Pharrell Williams"),
        )
        self.assertEqual(track.display(), "Daft Punk, Pharrell Williams - Get Lucky")


if __name__ == "__main__":
    unittest.main()
