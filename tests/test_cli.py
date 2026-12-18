"""Subprocess coverage for CLI stdout pipe failures and report drafting."""

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agoralib import report


ROOT = Path(__file__).resolve().parents[1]
PIPE_COMMAND = """
import sys
from agoralib import cli

# Wait until the parent has closed the only read end.
sys.stdin.buffer.read()
cli.main(["--workspace", sys.argv[1], "list"])
"""
FILE_ERROR_COMMAND = """
import sys
from agoralib import cli

def fail(ws, args):
    raise OSError(int(sys.argv[2]), "file operation failed", "example.txt")

sys.stdin.buffer.read()
cli.cmd_list = fail
cli.main(["--workspace", sys.argv[1], "list"])
"""


class TestStdoutPipe(unittest.TestCase):
    def run_with_closed_reader(self, root, script, *args, unbuffered=False):
        # A real anonymous pipe works on both Windows and POSIX without a shell.
        command = [sys.executable]
        if unbuffered:
            command.append("-u")
        command.extend(["-c", script, str(root), *args])
        env = os.environ.copy()
        env.pop("PYTHONUNBUFFERED", None)
        env[report.HISTORY_ENV] = str(root / "history.json")
        with subprocess.Popen(
            command, cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            proc.stdout.close()
            proc.stdout = None
            try:
                _, stderr = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            return proc.returncode, stderr

    def test_closed_reader_on_stdout_write_and_flush_is_quiet(self):
        for unbuffered in (True, False):
            with self.subTest(unbuffered=unbuffered), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                code, stderr = self.run_with_closed_reader(root, PIPE_COMMAND, unbuffered=unbuffered)
                self.assertEqual(stderr, b"")
                self.assertEqual(code, 1)
                self.assertEqual(report.list_drafts(root), [])

    def test_non_stdout_oserrors_still_draft_and_raise(self):
        for error in (errno.EINVAL, errno.EPIPE):
            with self.subTest(errno=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                code, stderr = self.run_with_closed_reader(root, FILE_ERROR_COMMAND, str(error))
                self.assertNotEqual(code, 0)
                self.assertIn(b"Traceback", stderr)
                self.assertIn(b"file operation failed", stderr)
                drafts = report.list_drafts(root)
                self.assertEqual([draft["meta"]["code"] for draft in drafts], ["AGORA-INTERNAL-ERROR"])
