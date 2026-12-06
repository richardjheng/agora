import argparse
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agoralib import cli


class MessageArgsTests(unittest.TestCase):
    def test_cli_rejects_both_options_before_dispatch(self):
        cases = (("send", []), ("assign", []), ("relay", []),
                 ("assign", ["--resume", "d1"]))
        for command, extra in cases:
            with self.subTest(command=command, extra=extra):
                stderr = io.StringIO()
                with redirect_stderr(stderr), patch.object(cli, "cmd_send") as send, \
                        patch.object(cli, "cmd_assign") as assign:
                    with self.assertRaises(SystemExit) as exc:
                        cli.main([command, "thread", "--from", "claude", *extra,
                                  "--file", "task.md", "--message", "note"])
                self.assertEqual(exc.exception.code, 2)
                error = stderr.getvalue().splitlines()[-1]
                self.assertIn("--file", error)
                self.assertIn("--message", error)
                send.assert_not_called()
                assign.assert_not_called()

    def test_readers_accept_either_option(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "task.md"
            path.write_text(" task \n", encoding="utf-8")
            cases = (
                argparse.Namespace(message=None, file=str(path)),
                argparse.Namespace(message=" task \n", file=None),
            )
            with patch("sys.stdin") as stdin:
                for args in cases:
                    with self.subTest(args=args):
                        self.assertEqual(cli.read_message(args), " task \n")
                        self.assertEqual(cli.read_optional_message(args), "task")
                stdin.read.assert_not_called()

    def test_readers_reject_empty_path_and_direct_conflicts(self):
        for reader in (cli.read_message, cli.read_optional_message):
            with self.subTest(reader=reader.__name__), patch("sys.stdin") as stdin:
                with self.assertRaisesRegex(SystemExit, "--file.*空字串"):
                    reader(argparse.Namespace(message=None, file=""))
                with self.assertRaisesRegex(SystemExit, "--file.*--message"):
                    reader(argparse.Namespace(message="", file="task.md"))
                stdin.read.assert_not_called()

    def test_no_options_reads_stdin_only_for_required_message(self):
        args = argparse.Namespace(message=None, file=None)
        with patch("sys.stdin") as stdin:
            self.assertEqual(cli.read_optional_message(args), "")
            stdin.read.assert_not_called()
            stdin.read.return_value = " stdin message \n"
            self.assertEqual(cli.read_message(args), " stdin message \n")
            stdin.read.assert_called_once_with()
