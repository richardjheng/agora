"""Unit tests for handoff push formatting and completion description."""

import unittest
from pathlib import Path

from agoralib import completions, handoff


class HandoffFormattingTests(unittest.TestCase):
    def test_format_push_status_and_completions_describe(self):
        ref = "refs/heads/wip/agy/demo-1234567"
        sha = "a" * 40
        self.assertEqual(
            handoff.format_push_status({"status": "skipped"}),
            "handoff：未啟用 handoff",
        )
        self.assertIsNone(handoff.format_push_status({"status": "skipped"}, for_completion=True))
        self.assertEqual(
            handoff.format_push_status({"status": "pushed", "ref": ref, "sha": sha}),
            f"handoff：已推送 {ref}（{'a' * 12}）",
        )
        self.assertEqual(
            handoff.format_push_status({"status": "already", "ref": ref, "sha": sha}),
            f"handoff：已存在相同提交 {ref}（{'a' * 12}）",
        )
        self.assertIn(
            "handoff：推送衝突",
            handoff.format_push_status({"status": "conflict", "ref": ref, "sha": sha, "error": "diff"}),
        )
        self.assertIn(
            "agora handoff push t1 --dispatch-id d1",
            handoff.format_push_status(
                {"status": "failed", "ref": ref, "sha": sha, "error": "net"},
                thread="t1",
                dispatch_id="d1",
            ),
        )

        skipped_item = completions.event(
            Path("t1"),
            "relay",
            {
                "dispatch_id": "d1",
                "worker": "antigravity",
                "status": "done",
                "branch": "agy/demo-1234567",
                "commit_sha": sha,
                "commit_status": "committed",
                "handoff_push": {"status": "skipped", "ref": ref, "sha": sha, "time": "2026-12-19T00:00:00+00:00", "error": None},
            },
            "topic",
        )
        self.assertNotIn("未啟用 handoff", completions.describe(skipped_item))

        pushed_item = completions.event(
            Path("t1"),
            "relay",
            {
                "dispatch_id": "d1",
                "worker": "antigravity",
                "status": "done",
                "branch": "agy/demo-1234567",
                "commit_sha": sha,
                "commit_status": "committed",
                "handoff_push": {"status": "pushed", "ref": ref, "sha": sha, "time": "2026-12-19T00:00:00+00:00", "error": None},
            },
            "topic",
        )
        self.assertIn(f"handoff：已推送 {ref}", completions.describe(pushed_item))
