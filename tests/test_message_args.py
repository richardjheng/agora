import argparse
import io
import os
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


class MessageEncodingTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {cli.jobs.JOB_ENV: ""})
        environment.start()
        self.addCleanup(environment.stop)

    def test_lossy_message_is_rejected_from_all_sources(self):
        # 12 of 40 non-whitespace characters, exactly 30%.
        text = "?" * 12 + " \t\n" + "中" * 28
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message.md"
            path.write_text(text, encoding="utf-8")
            cases = {
                "message": argparse.Namespace(message=text),
                "file": argparse.Namespace(file=str(path)),
                "stdin": argparse.Namespace(),
            }
            for source, args in cases.items():
                with self.subTest(source=source), patch("sys.stdin", io.StringIO(text)):
                    with self.assertRaises(SystemExit) as exc:
                        cli.read_message(args)
                    error = str(exc.exception.code)
                    self.assertIn("疑似編碼損壞", error)
                    self.assertIn("$OutputEncoding = New-Object System.Text.UTF8Encoding($false)", error)
                    self.assertIn("--file", error)
                    self.assertIn("--allow-lossy", error)

    def test_accepted_messages_are_unchanged_and_do_not_warn(self):
        cases = {
            "nine question marks": "?????????",
            "29 percent": "?" * 29 + "a" * 71,
            "no adjacent question marks": "? " * 10,
            "normal bilingual questions": "可以重試嗎？ Can we retry? What failed?",
            "fenced question marks and replacement character": "  ```text\n??????????\ufffd\n  ```\nOK",
            "longer fence with a shorter fence inside": "````\n```\n??????????\n````",
            "unclosed fence": "範例\n```\n??????????",
        }
        for case, text in cases.items():
            with self.subTest(case=case), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.read_message(argparse.Namespace(message=text)), text)
                self.assertEqual(stderr.getvalue(), "")

    def test_question_marks_after_closing_fence_are_checked(self):
        text = "```text\n" + "a" * 100 + "\n```\n??????????"
        with self.assertRaisesRegex(SystemExit, "疑似編碼損壞"):
            cli.read_message(argparse.Namespace(message=text))

    def test_replacement_character_warns_and_preserves_message(self):
        text = "編碼\ufffd異常??"
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.read_message(argparse.Namespace(message=text)), text)
        self.assertIn("警告", stderr.getvalue())
        self.assertIn("U+FFFD", stderr.getvalue())

    def test_allow_lossy_is_available_on_each_message_command(self):
        text = " ?????????? "
        cases = (("send", "cmd_send"), ("assign", "cmd_assign"), ("relay", "cmd_assign"))
        for command, handler in cases:
            with self.subTest(command=command), patch.object(cli, "Workspace"), \
                    patch.object(cli, "resolve_workspace"), patch.object(cli, handler) as dispatch:
                cli.main([command, "thread", "--from", "claude", "--message", text, "--allow-lossy"])
                dispatch.assert_called_once()
                self.assertEqual(cli.read_message(dispatch.call_args.args[1]), text)

    def test_background_file_read_skips_rejection_and_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "job_input.md"
            with patch.dict(os.environ, {cli.jobs.JOB_ENV: directory}):
                for text in ("??????????", "編碼\ufffd異常"):
                    with self.subTest(text=text), redirect_stderr(io.StringIO()) as stderr:
                        path.write_text(text, encoding="utf-8")
                        self.assertEqual(cli.read_message(argparse.Namespace(file=str(path))), text)
                        self.assertEqual(stderr.getvalue(), "")
