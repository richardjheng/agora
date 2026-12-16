"""Focused unittest target for the dispatch regressions in the larger suites."""

import unittest

try:
    from . import test_baseline, test_resume, test_worktree
except ImportError:
    import test_baseline
    import test_resume
    import test_worktree


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([
        test_worktree.WorktreeTests("test_missing_message_and_failed_check_do_not_commit"),
        test_baseline.BaselineTests("test_preexisting_requires_host_approval_and_audits_real_commit"),
        test_resume.ResumeTests("test_committed_dispatch_refuses_resume_including_recovered_commit"),
    ])
