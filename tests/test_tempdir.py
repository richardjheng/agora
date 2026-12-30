"""Regression tests for shared temporary-directory cleanup."""

import io
import os
import stat
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

try:
    from . import _tempdir
except ImportError:
    import _tempdir


def _windows_error(error_type, code):
    error = error_type("simulated deletion failure")
    error.winerror = code
    return error


class TestResilientTemporaryDirectory(unittest.TestCase):
    def setUp(self):
        self.temp = _tempdir.ResilientTemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "file").write_text("fixture", encoding="utf-8")

    def test_transient_sharing_violation_retries_and_removes_directory(self):
        error = _windows_error(PermissionError, 32)
        real_rmtree = _tempdir.shutil.rmtree
        failures = iter((error, error))

        def fail_twice(path, **kwargs):
            failure = next(failures, None)
            if failure is not None:
                raise failure
            real_rmtree(path, **kwargs)

        with patch.object(_tempdir, "_WINDOWS", True), patch.object(_tempdir.time, "sleep") as sleep, \
                patch.object(_tempdir.shutil, "rmtree", side_effect=fail_twice):
            self.temp.cleanup()
        self.assertFalse(self.root.exists())
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.125, 0.25])

    def test_persistent_access_denied_warns_once_with_path_and_last_error(self):
        error = _windows_error(OSError, 5)
        stderr = io.StringIO()
        with patch.object(_tempdir, "_WINDOWS", True), patch.object(_tempdir.time, "sleep") as sleep, \
                patch.object(_tempdir.shutil, "rmtree", side_effect=error) as remove, redirect_stderr(stderr):
            self.temp.cleanup()
        self.assertEqual(remove.call_count, sleep.call_count + 1)
        self.assertGreater(sleep.call_count, 0)
        self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 10)
        self.assertTrue(self.root.is_dir())
        warnings = stderr.getvalue().splitlines()
        self.assertEqual(len(warnings), 1)
        self.assertIn(self.temp.name, warnings[0])
        self.assertIn(str(error), warnings[0])

    def test_other_errors_and_non_windows_permission_error_propagate(self):
        for windows, error in (
            (True, _windows_error(PermissionError, 123)),
            (True, OSError("disk error")),
            (False, _windows_error(PermissionError, 32)),
        ):
            with self.subTest(windows=windows, error=error):
                with patch.object(_tempdir, "_WINDOWS", windows), patch.object(_tempdir.time, "sleep") as sleep, \
                        patch.object(_tempdir.shutil, "rmtree", side_effect=error), self.assertRaises(OSError) as caught:
                    self.temp.cleanup()
                self.assertIs(caught.exception, error)
                sleep.assert_not_called()

    def test_many_readonly_files_are_removed_without_using_sharing_retries(self):
        paths = [self.root / "file"]
        for index in range(len(_tempdir._RETRY_DELAYS) + 1):
            path = self.root / f"git-object-{index}"
            path.touch()
            paths.append(path)
        for path in paths:
            self.addCleanup(lambda file=path: file.exists() and file.chmod(stat.S_IREAD | stat.S_IWRITE))
            path.chmod(stat.S_IREAD)
        error = PermissionError("read-only file")
        real_rmtree = _tempdir.shutil.rmtree

        def remove(path_to_remove, *, onerror):
            for path in paths:
                if not path.stat().st_mode & stat.S_IWRITE:
                    onerror(os.unlink, str(path), (type(error), error, None))
            real_rmtree(path_to_remove, onerror=onerror)

        with patch.object(_tempdir, "_WINDOWS", True), patch.object(_tempdir.time, "sleep") as sleep, \
                patch.object(_tempdir.shutil, "rmtree", side_effect=remove):
            self.temp.cleanup()
        self.assertFalse(self.root.exists())
        sleep.assert_not_called()
