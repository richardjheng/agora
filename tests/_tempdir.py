"""Temporary directories for fixtures that create Git repos or virtual environments."""

import os
import shutil
import stat
import sys
import tempfile
import time


_WINDOWS = os.name == "nt"
_RETRY_DELAYS = (0.125, 0.25, 0.5, 1, 2, 2, 2, 2)


def _is_sharing_error(error):
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in (5, 32)
    return isinstance(error, PermissionError)


def _remove_error(function, path, exc_info):
    error = exc_info[1]
    if isinstance(error, FileNotFoundError):
        return
    if _WINDOWS and _is_sharing_error(error):
        try:
            info = os.lstat(path)
            # Never chmod the target of a symlink or junction.
            reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if not reparse_point and not stat.S_ISLNK(info.st_mode) and not info.st_mode & stat.S_IWRITE:
                os.chmod(path, info.st_mode | stat.S_IWRITE)
                # Git repos can contain many read-only objects. Fix them in
                # this pass so they do not consume the sharing retry budget.
                if function in (os.unlink, os.rmdir):
                    function(path)
                    return
        except FileNotFoundError:
            return
    raise error


class ResilientTemporaryDirectory:
    """Use with a context manager or register cleanup explicitly with unittest."""

    def __init__(self, suffix=None, prefix=None, dir=None):
        self.name = tempfile.mkdtemp(suffix=suffix, prefix=prefix, dir=dir)

    def __enter__(self):
        return self.name

    def __exit__(self, exc_type, exc_value, traceback):
        self.cleanup()

    def cleanup(self):
        delays = iter(_RETRY_DELAYS)
        while True:
            try:
                shutil.rmtree(self.name, onerror=_remove_error)
                return
            except OSError as error:
                if not _WINDOWS or not _is_sharing_error(error):
                    raise
                delay = next(delays, None)
                if delay is None:
                    message = f"Warning: could not clean up test directory {self.name}: {error}"
                    print(" ".join(message.splitlines()), file=sys.stderr)
                    return
                time.sleep(delay)
