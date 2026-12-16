"""``__FINISH_PLAN__`` marker parsing — the worker's finish
declaration the dispatcher scans out of journal message frames.

Run: uv run python -m unittest tests.test_finish_mark -v
"""

import unittest

from bluedirector import finish_mark


class ParseTest(unittest.TestCase):
    def test_fenced_yaml_block(self):
        text = (
            "All done.\n\n__FINISH_PLAN__\n"
            "```yaml\nbranch: feat-one\nstatus: done\n"
            "head: abc1234\n```\n"
        )
        self.assertEqual(
            finish_mark.parse(text),
            {"branch": "feat-one", "status": "done",
             "head": "abc1234"},
        )

    def test_no_marker_returns_none(self):
        self.assertIsNone(finish_mark.parse("just a reply"))
        self.assertIsNone(finish_mark.parse(""))
        self.assertIsNone(finish_mark.parse(None))

    def test_last_marker_wins(self):
        text = (
            "__FINISH_PLAN__\n```yaml\nbranch: old\n```\n"
            "more work happened...\n"
            "__FINISH_PLAN__\n```yaml\nbranch: new\nstatus: done\n```\n"
        )
        self.assertEqual(finish_mark.parse(text)["branch"], "new")

    def test_bare_marker_still_parses(self):
        self.assertEqual(
            finish_mark.parse("done\n__FINISH_PLAN__\n"), {}
        )

    def test_unclosed_fence_parses_what_arrived(self):
        out = finish_mark.parse(
            "__FINISH_PLAN__\n```yaml\nbranch: x\nstatus: done"
        )
        self.assertEqual(out["branch"], "x")

    def test_quoted_and_commented_scalars(self):
        out = finish_mark.parse(
            "__FINISH_PLAN__\n```yaml\n"
            'branch: "feat-two"\n'
            "status: done  # trailing\n"
            "head: 'a1b2'\n```\n"
        )
        self.assertEqual(
            out,
            {"branch": "feat-two", "status": "done", "head": "a1b2"},
        )

    def test_marker_inside_surrounding_text(self):
        text = (
            "summary first\n\n__FINISH_PLAN__\n"
            "```yaml\nbranch: b\nstatus: failed\n```\n\n"
            "notes after\n"
        )
        self.assertEqual(finish_mark.parse(text)["status"], "failed")


class CollectTest(unittest.TestCase):
    def test_newest_message_frame_wins(self):
        frames = [
            {"kind": "message", "data": {"text":
                "__FINISH_PLAN__\n```yaml\nbranch: old\n```"}},
            {"kind": "tool_call", "data": {"name": "x"}},
            {"kind": "message", "data": {"text":
                "__FINISH_PLAN__\n```yaml\nbranch: new\n```"}},
        ]
        self.assertEqual(
            finish_mark.collect(frames)["branch"], "new"
        )

    def test_non_message_frames_and_absent_marker(self):
        frames = [
            {"kind": "tool_call", "data": {"text":
                "__FINISH_PLAN__\n```yaml\nbranch: t\n```"}},
            {"kind": "message", "data": {"text": "no marker here"}},
        ]
        self.assertIsNone(finish_mark.collect(frames))
        self.assertIsNone(finish_mark.collect([]))
        self.assertIsNone(finish_mark.collect(None))


class TagNamingTest(unittest.TestCase):
    def test_session_tag(self):
        self.assertEqual(
            finish_mark.session_tag("devin-abc-123"),
            "session/devin-abc-123",
        )
        self.assertTrue(finish_mark.TAG_PREFIX == "session/")
        self.assertIn("done", finish_mark.DONE_STATUSES)
        self.assertNotIn("failed", finish_mark.DONE_STATUSES)


if __name__ == "__main__":
    unittest.main()
