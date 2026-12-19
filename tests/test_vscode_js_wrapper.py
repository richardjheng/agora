"""Regression tests for the JavaScript suite's unittest reporting."""

import io
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_vscode_js as wrapper
from agoralib import baseline


class VSCodeJavaScriptWrapperTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.vscode = Path(contexts.enter_context(tempfile.TemporaryDirectory()))
        (self.vscode / "test").mkdir()
        contexts.enter_context(patch.object(wrapper, "VSCODE_DIR", self.vscode))
        self.which = contexts.enter_context(patch.object(wrapper.shutil, "which", return_value="fake-node"))
        self.run_node = contexts.enter_context(patch.object(wrapper, "run_verification_command"))

    def add_test(self, name):
        (self.vscode / "test" / name).touch()

    def run_wrapper(self):
        report = io.StringIO()
        stdout = io.StringIO()
        case = wrapper.VSCodeJavaScriptTests("test_node_suite")
        with redirect_stdout(stdout):
            result = unittest.TextTestRunner(stream=report).run(case)
        return result, report.getvalue(), stdout.getvalue()

    def assert_subtest_failure(self, expected):
        result, report, _ = self.run_wrapper()
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(len(result.failures), 1, report)
        self.assertFalse(result.errors, report)
        self.assertFalse(result.skipped, report)
        failed_test, _ = result.failures[0]
        self.assertIn("[VS Code JavaScript suite]", failed_test.id())
        self.assertIn(expected, report)
        self.assertFalse(baseline.parse(report, "unittest", 1)["complete"], report)
        return report

    def test_missing_node_is_a_subtest_failure(self):
        self.which.return_value = None
        self.assert_subtest_failure("Node.js is required on PATH")
        self.which.assert_called_once_with("node")
        self.run_node.assert_not_called()

    def test_no_test_files_is_a_subtest_failure(self):
        self.add_test("helper.js")
        (self.vscode / "test" / "directory.test.js").mkdir()
        self.assert_subtest_failure("No tests matched")
        self.run_node.assert_not_called()

    def test_nonzero_exit_is_a_subtest_failure_with_output(self):
        self.add_test("broken.test.js")
        self.run_node.return_value = subprocess.CompletedProcess(
            [], 1, "not ok 1 - broken assertion\n" + "x" * 13000, "Node stderr"
        )
        report = self.assert_subtest_failure("exited with code 1")
        self.assertIn("not ok 1 - broken assertion", report)
        self.assertIn("Node stderr", report)
        self.assertNotIn("x" * 12001, report)

    def test_timeout_is_a_subtest_failure_with_output(self):
        self.add_test("slow.test.js")

        def run_until_interrupted(command, *, interrupted, **kwargs):
            self.assertFalse(interrupted())
            self.assertTrue(interrupted())
            return subprocess.CompletedProcess(command, 0, "partial output", "")

        self.run_node.side_effect = run_until_interrupted
        with patch.object(wrapper, "monotonic", side_effect=[0, 299, 300]):
            report = self.assert_subtest_failure("timed out after 300s")
        self.assertIn("partial output", report)

    def test_success_runs_sorted_files_from_vscode_directory(self):
        for name in ("z.test.js", "helper.js", "a space.test.js"):
            self.add_test(name)
        self.run_node.return_value = subprocess.CompletedProcess([], 0, "# pass 2\n", "")
        result, report, stdout = self.run_wrapper()
        self.assertTrue(result.wasSuccessful(), report)
        self.assertIn("VS Code JavaScript suite passed (2 files).\n# pass 2", stdout)
        args, kwargs = self.run_node.call_args
        self.assertEqual(
            args,
            (["fake-node", "--test", "--test-reporter=tap", "test/a space.test.js", "test/z.test.js"],),
        )
        self.assertEqual(kwargs["cwd"], self.vscode)
        self.assertTrue(kwargs["capture_output"])
