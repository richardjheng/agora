"""Claude Code status line cache regression tests."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import atomicfile, statusline  # noqa: E402


class TestStatusline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.snapshot = Path(temp.name) / ".claude" / "usage_snapshot.json"
        self.windows = {
            "five_hour": {"used_percentage": 42, "resets_at": 1760010000},
            "seven_day": {"used_percentage": 10, "resets_at": 1760500000},
        }
        self.payload = {
            "model": {"display_name": "Sonnet"},
            "session_id": "mock-session",
            "rate_limits": self.windows,
        }

    def run_statusline(self):
        output = io.BytesIO()
        with io.TextIOWrapper(io.BytesIO(json.dumps(self.payload).encode("utf-8"))) as stdin, \
                patch("sys.stdin", stdin), patch("sys.stdout") as stdout, \
                patch.object(statusline, "SNAPSHOT", self.snapshot), \
                patch.object(statusline.time, "time", return_value=1760000000):
            stdout.buffer = output
            statusline.main()
        line = output.getvalue().decode("utf-8")
        self.assertIn("Sonnet | 5h 42%", line)
        self.assertIn(" | 7d 10%", line)

    def test_statusline_writes_snapshot(self):
        self.run_statusline()
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), {
            "updated_at": 1760000000, "session_id": "mock-session", **self.windows,
        })
        self.assertEqual(list(self.snapshot.parent.iterdir()), [self.snapshot])

    def test_statusline_prints_when_replace_retries_are_exhausted(self):
        self.snapshot.parent.mkdir()
        self.snapshot.write_text('{"old": true}', encoding="utf-8")
        error = PermissionError("file busy")
        error.winerror = 5
        with patch.object(atomicfile, "_WINDOWS", True), \
                patch.object(os, "replace", side_effect=error) as replace, \
                patch.object(atomicfile.time, "sleep") as sleep:
            self.run_statusline()
        self.assertEqual(replace.call_count, len(atomicfile._RETRY_DELAYS) + 1)
        self.assertEqual(sleep.call_count, len(atomicfile._RETRY_DELAYS))
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), {"old": True})
        self.assertEqual(list(self.snapshot.parent.iterdir()), [self.snapshot])
