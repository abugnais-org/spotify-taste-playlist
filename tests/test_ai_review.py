import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch


def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "ai_review.py"
    spec = importlib.util.spec_from_file_location("ai_review_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class AiReviewScriptTest(unittest.TestCase):
    def setUp(self):
        self.script = _load_script()

    def test_parse_review_accepts_valid_json_and_code_fences(self):
        raw = (
            "```json\n"
            '{"approved": true, "summary": "Looks good.", "issues": []}\n'
            "```"
        )
        review = self.script.parse_review(raw)
        self.assertTrue(review["approved"])
        self.assertEqual(review["summary"], "Looks good.")
        self.assertEqual(review["issues"], [])

    def test_parse_review_rejects_invalid_and_high_severity_issues(self):
        with self.assertRaises(ValueError):
            self.script.parse_review("not json")
        review = self.script.parse_review(
            json.dumps(
                {
                    "approved": True,
                    "summary": "Hmm",
                    "issues": [
                        {
                            "file": "cli.py",
                            "severity": "high",
                            "comment": "Breaks auth.",
                        }
                    ],
                }
            )
        )
        self.assertFalse(review["approved"])
        self.assertEqual(review["issues"][0]["file"], "cli.py")
        critical = self.script.parse_review(
            json.dumps(
                {
                    "approved": True,
                    "summary": "Hmm",
                    "issues": [
                        {
                            "file": "cli.py",
                            "severity": "critical",
                            "comment": "Must block.",
                        }
                    ],
                }
            )
        )
        self.assertFalse(critical["approved"])
        self.assertEqual(critical["issues"][0]["severity"], "high")

    def test_build_prompt_includes_metadata_and_fails_closed_on_large_diff(
        self,
    ):
        prompt = self.script.build_prompt(
            title="Fix login",
            body="Details",
            files=[{"filename": "a.py", "status": "modified", "patch": "@@\n+x\n"}],
            diff="@@\n+x\n",
        )
        self.assertIn("Fix login", prompt)
        self.assertIn("Details", prompt)
        self.assertIn("a.py", prompt)
        with self.assertRaises(ValueError):
            self.script.build_prompt(
                title="Fix login",
                body="Details",
                files=[],
                diff="x" * (self.script.MAX_DIFF_CHARS + 100),
            )

    def test_main_posts_comment_and_passes_when_approved(self):
        requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Looks good.", "issues": []}
        )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix login", "body": "Details"})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "spotify_taste/cli.py",
                            "status": "modified",
                            "patch": "@@ -1 +1 @@\n-old\n+new",
                        }
                    ]
                )
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 1})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {
                        "choices": [
                            {"message": {"content": review_json}}
                        ]
                    }
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("AI Review: Approved", stdout.getvalue())
        comment_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/issues/7/comments")
        ]
        self.assertEqual(len(comment_posts), 1)
        self.assertIn("Looks good.", comment_posts[0][2])

    def test_main_fails_and_requests_changes_when_rejected(self):
        review_json = json.dumps(
            {
                "approved": False,
                "summary": "Needs work.",
                "issues": [
                    {
                        "file": "spotify_taste/cli.py",
                        "severity": "high",
                        "comment": "This breaks the parser.",
                    }
                ],
            }
        )
        posted = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix login", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [{"filename": "spotify_taste/cli.py", "patch": "+new"}]
                )
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                posted.append(data)
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(posted), 1)
        self.assertIn("AI Review: Changes Requested", posted[0])

    def test_build_diff_notes_binary_or_missing_patch(self):
        diff = self.script.build_diff(
            [
                {"filename": "image.png", "status": "added", "patch": None},
                {"filename": "data.json", "status": "modified"},
            ]
        )
        self.assertIn("image.png (added)", diff)
        self.assertIn("data.json (modified)", diff)
        self.assertIn("omitted", diff)

    def test_main_updates_existing_comment_and_paginates_files(self):
        requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "LGTM", "issues": []}
        )
        pages = {
            1: [
                {"filename": f"f{i}.py", "status": "modified", "patch": "+x"}
                for i in range(100)
            ],
            2: [
                {"filename": "last.py", "status": "modified", "patch": "+y"}
            ],
        }

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Big PR", "body": ""})
            if path.endswith("/pulls/7/files"):
                query = url.split("?", 1)[1] if "?" in url else ""
                params = dict(
                    part.split("=", 1)
                    for part in query.split("&")
                    if "=" in part
                )
                page = int(params.get("page", "1"))
                return _FakeResponse(pages.get(page, []))
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse(
                    [
                        {
                            "id": 99,
                            "user": {"login": "github-actions[bot]"},
                            "body": "<!-- ai-review -->\nold",
                        }
                    ]
                )
            if path.endswith("/issues/comments/99") and method == "PATCH":
                return _FakeResponse({"id": 99})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        opencode_requests = [
            data
            for _, url, data in requests
            if url == self.script.OPENCODE_CHAT_URL
        ]
        self.assertEqual(len(opencode_requests), 1)
        self.assertIn("last.py", opencode_requests[0])
        patches = [
            r for r in requests if r[0] == "PATCH" and r[1].endswith(
                "/issues/comments/99"
            )
        ]
        self.assertEqual(len(patches), 1)
        self.assertIn("AI Review: Approved", patches[0][2])

    def test_main_posts_failure_comment_on_api_error(self):
        posted = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse([{"filename": "a.py", "patch": "+x"}])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                posted.append(data)
                return _FakeResponse({"id": 3})
            if url == self.script.OPENCODE_CHAT_URL:
                raise self.script.URLError("boom")
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(posted), 1)
        self.assertIn("AI Review: Error", posted[0])

    def test_main_fails_without_opencode_key(self):
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
        }
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(
                env=env, opener=lambda *a, **k: (_ for _ in ()).throw(AssertionError())
            )
        self.assertEqual(code, 1)
        self.assertIn("OPENCODE_API_KEY", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
