import json
import stat
import tempfile
import unittest
from pathlib import Path

from spotify_taste.artifacts import RunRecorder, create_run_dir


class ArtifactsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name) / "runs"

    def test_create_run_dir_unique_existing_dirs(self):
        first = create_run_dir(self.base)
        second = create_run_dir(self.base)

        self.assertNotEqual(first, second)
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())
        self.assertTrue(first.name.startswith(second.name.split("-")[0]))
        self.assertEqual(first.parent, second.parent)

    def test_record_round_writes_prompt_and_suggestions(self):
        run_dir = create_run_dir(self.base)
        recorder = RunRecorder(run_dir)
        suggestion = {
            "title": "T",
            "artist": "A",
            "reason": "",
            "outcome": "selected",
            "detail": "",
        }

        recorder.record_round({"round": 1, "prompt": "PROMPT TEXT", "suggestions": [suggestion]})
        recorder.record_round({"round": 2, "prompt": "ROUND TWO", "suggestions": []})

        self.assertEqual((run_dir / "prompts" / "round-1.txt").read_text(), "PROMPT TEXT")
        self.assertEqual((run_dir / "prompts" / "round-2.txt").read_text(), "ROUND TWO")
        rounds = json.loads((run_dir / "suggestions.json").read_text())
        self.assertEqual(len(rounds), 2)
        self.assertEqual(rounds[0]["round"], 1)
        self.assertEqual(rounds[0]["suggestions"], [suggestion])
        self.assertNotIn("prompt", rounds[0])

    def test_artifacts_directories_and_files_are_private(self):
        run_dir = create_run_dir(self.base)
        recorder = RunRecorder(run_dir)
        recorder.record_round({"round": 1, "prompt": "PROMPT", "suggestions": []})
        recorder.write_metadata({"provider": "opencode"})

        self.assertEqual(stat.S_IMODE(self.base.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((run_dir / "prompts").stat().st_mode), 0o700)
        for path in (
            run_dir / "prompts" / "round-1.txt",
            run_dir / "suggestions.json",
            run_dir / "metadata.json",
        ):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_write_metadata_round_trip(self):
        run_dir = create_run_dir(self.base)
        recorder = RunRecorder(run_dir)

        recorder.write_metadata({"provider": "gemini", "dry_run": True})

        metadata = json.loads((run_dir / "metadata.json").read_text())
        self.assertEqual(metadata, {"provider": "gemini", "dry_run": True})


if __name__ == "__main__":
    unittest.main()
