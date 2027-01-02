"""Use the real finalize worker entry point without launching an OS process."""

import argparse
import os
import unittest
from functools import wraps
from unittest.mock import patch
from unittest.mock import Mock

from agoralib import cli, detach, jobs


def run_fake_finalize_worker(argv, cwd, stdout, stderr, **kwargs):
    args = argparse.Namespace(
        thread=argv[argv.index("_finalize-worker") + 1],
        dispatch_id=argv[argv.index("--dispatch-id") + 1],
        job_id=argv[argv.index("--job-id") + 1],
    )
    with patch.object(detach, "accept"):
        try:
            cli.cmd_finalize_worker(cli.Workspace(cwd), args)
        except SystemExit:
            # The foreground reads the recorded worker result independently.
            pass
    return detach.Takeover(pid=os.getpid(), pid_started=jobs.pid_started(os.getpid()), method="fake")


def use_fake_finalize_launcher(test):
    @wraps(test)
    def wrapped(*args, **kwargs):
        with patch.object(detach, "launch", side_effect=run_fake_finalize_worker):
            return test(*args, **kwargs)

    return wrapped


class FinalizeWorkerEntryTests(unittest.TestCase):
    def test_takeover_rejection_precedes_thread_or_git_access(self):
        ws = Mock(spec=cli.Workspace)
        with patch.object(detach, "accept", side_effect=detach.DetachError("expired")), \
                patch.object(cli.worktree, "git") as git:
            with self.assertRaisesRegex(SystemExit, "expired"):
                cli.cmd_finalize_worker(ws, argparse.Namespace(thread="t", dispatch_id="d", job_id="f" * 32))
        ws.resolve_thread.assert_not_called()
        git.assert_not_called()
