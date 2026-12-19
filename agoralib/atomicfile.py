"""Atomic replacement of UTF-8 text files."""

import os
import time
import uuid
from contextlib import suppress
from pathlib import Path

_WINDOWS = os.name == "nt"
_SHARING_ERRORS = (5, 32, 33)
# Retry quickly for short-lived readers, then at most every 500 ms.
# The 2.75 s sleep budget also gives scans time to finish.
_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.5, 0.5, 0.5, 0.5)


def atomic_write_text(path: Path, text: str, *, fsync: bool = False, mode: int = 0o666,
                      prepare=None) -> None:
    """Write a sibling temp file and replace path once its contents are flushed."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if prepare is not None:
                prepare(tmp)
            handle.write(text)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        delays = iter(_RETRY_DELAYS)
        while True:
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                if not _WINDOWS or not (
                    isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _SHARING_ERRORS
                ):
                    raise
                delay = next(delays, None)
                if delay is None:
                    raise
                time.sleep(delay)
    except BaseException:
        # A cleanup failure must not mask the write or replacement error.
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
