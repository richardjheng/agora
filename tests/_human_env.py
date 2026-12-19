"""Per-test environment for CLI scenarios that model a human caller."""

import os
from unittest.mock import patch

from agoralib import jobs, parties, trust, worktree


def isolate_human_environment(test_case):
    env = patch.dict(os.environ)
    env.start()
    test_case.addCleanup(env.stop)
    for name in (
        *trust._AI_ENV,
        "TERM_PROGRAM",
        parties.NESTED_ENV,
        worktree.DISPATCH_ENV,
        worktree.MANIFEST_ENV,
        worktree.WORK_ENV,
        jobs.JOB_ENV,
    ):
        os.environ.pop(name, None)
